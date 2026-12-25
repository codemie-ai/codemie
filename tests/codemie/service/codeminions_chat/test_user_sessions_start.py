# Copyright 2026 EPAM Systems, Inc. ("EPAM")
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""``CodeMinionUserSessions``: start's checks and config copy, the owner scope and the §3.2 view (plan s1-3 task 7)."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlmodel import Session, SQLModel

from codemie.service.codeminions.channel.content import MessageContent
from codemie.core.models import ToolCallPolicy
from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.assistant import AssistantType, ToolPermissionsConfig
from codemie.rest_api.models.codeminion_config import CodeMinionConfig
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    SessionState,
)
from codemie.rest_api.security.user import User
from codemie.service.codeminions.sessions.errors import CodeMinionsUnavailable, SessionNotFound
from codemie.service.codeminions.sessions.events import open_question_in
from codemie.service.codeminions.sessions.refusals import ProjectNotEnabled, TooManySessions
from codemie.service.codeminions.sessions.service import SessionView
from codemie.service.codeminions_chat.user_sessions import CodeMinionUserSessions, ConversationOfAnotherAssistant
from codemie.service.codeminions_chat.user_sessions import start_request
from tests.codemie.sqlite_harness import constrained_sqlite_engine
from tests.codemie.codeminions_approval_rows import DECISION_TABLES, approval_row

pytestmark = pytest.mark.asyncio

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsOutboxMessage.__table__,
    *DECISION_TABLES,
]
USER = User(id="u-1", username="u1")
OTHER = User(id="u-2", username="u2")
UNTIL = datetime(2026, 12, 1, tzinfo=UTC)
LONG_TEXT = "Fix the flaky login test and open a merge request with the change please"


def _assistant(assistant_id="a-1", **extra):
    fields = {
        "id": assistant_id,
        "type": AssistantType.CODEMINION,
        "project": "p-1",
        "llm_model_type": "claude-x",
        "system_prompt": "Be brief.",
        "tool_permissions": ToolPermissionsConfig(tool_call_policy=ToolCallPolicy.AUTO_APPROVE),
        "codeminion": CodeMinionConfig(
            repositories=[{"url": "https://git.example.invalid/grp/app.git", "branch": "main"}],
            integrations=["s-work"],
            setup_integrations=["s-setup"],
            setup_script="make deps",
            plugins=[{"marketplace": "https://plugins.example.com/org/market", "plugin": "lint"}],
            public_hosts={"setup": ["npm"], "work": ["npm", "gone"]},
        ),
    }
    fields.update(extra)
    return SimpleNamespace(**fields)


class FakeConversations:
    def __init__(self):
        self.rows: dict[str, SimpleNamespace] = {}
        self.deleted: list[str] = []

    def add(self, conversation_id, user_id, assistant_id):
        self.rows[conversation_id] = SimpleNamespace(
            id=conversation_id, user_id=user_id, initial_assistant_id=assistant_id, conversation_name=""
        )

    def find(self, conversation_id):
        return self.rows.get(conversation_id)

    def create(self, user, assistant_id, name):
        conversation_id = f"conv-{len(self.rows) + 1}"
        self.add(conversation_id, user.id, assistant_id)
        self.rows[conversation_id].conversation_name = name
        return conversation_id

    def delete(self, conversation_id):
        self.deleted.append(conversation_id)
        self.rows.pop(conversation_id, None)


class FakeSessionService:
    """The S0 start writes a row; ``fail`` raises before the insert, as a 503 does."""

    def __init__(self, repo: CodeMinionsSessionRepository):
        self.repo = repo
        self.requests = []
        self.fail: Exception | None = None

    async def start(self, user, request):
        self.requests.append(request)
        if self.fail is not None:
            raise self.fail
        row = CodeMinionsSession(
            size="standard",
            user_id=user.id,
            task=request.task,
            project=request.project,
            assistant_id=request.assistant_id,
            conversation_id=request.conversation_id,
            model=request.model,
        )
        with Session(self.repo.engine) as db:
            db.add(row)
            db.commit()
            db.refresh(row)
        return SimpleNamespace(id=row.id)


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def world(engine):
    repo = CodeMinionsSessionRepository(engine=engine)
    s0 = FakeSessionService(repo)
    assistants = {"a-1": _assistant(), "a-2": _assistant("a-2")}
    world = SimpleNamespace(
        repo=repo,
        s0=s0,
        assistants=assistants,
        readable={"a-1", "a-2"},
        enabled={"p-1"},
        conversations=FakeConversations(),
    )
    world.service = CodeMinionUserSessions(
        s0,
        repo,
        CodeMinionsEventRepository(engine=engine),
        CodeMinionsApprovalRepository(engine=engine),
        assistants=assistants.get,
        can_read=lambda _user, assistant: assistant.id in world.readable,
        conversations=world.conversations,
        project_enabled=lambda project: project in world.enabled,
    )
    return world


def _row(engine, **fields) -> CodeMinionsSession:
    fields.setdefault("user_id", USER.id)
    fields.setdefault("task", "t")
    fields.setdefault("size", "standard")
    row = CodeMinionsSession(**fields)
    with Session(engine) as db:
        db.add(row)
        db.commit()
        db.refresh(row)
    return row


def _event(engine, session_id, ordinal, kind, payload, source="agent", generation=1):
    with Session(engine) as db:
        db.add(
            CodeMinionsSessionEvent(
                session_id=session_id,
                origin="host",
                generation=generation,
                seq=ordinal,
                ordinal=ordinal,
                time="2026-11-22T10:00:00Z",
                kind=kind,
                source=source,
                payload=payload,
            )
        )
        db.commit()


def _approval(engine, session_id, state, scope_hash):
    with Session(engine) as db:
        db.add(approval_row(session_id=session_id, kind="git_push", scope={}, scope_hash=scope_hash, state=state))
        db.commit()


def _missing(world):
    world.assistants.pop("a-1")


def _not_codeminion(world):
    world.assistants["a-1"] = _assistant(type=AssistantType.CODEMIE)


def _unreadable(world):
    world.readable.discard("a-1")


def _disabled(world):
    world.enabled.clear()


@pytest.mark.parametrize(
    ("arrange", "conversation_id", "expected"),
    [
        (_missing, None, SessionNotFound),
        (_not_codeminion, None, SessionNotFound),
        (_unreadable, None, SessionNotFound),
        (_disabled, None, ProjectNotEnabled),
        (lambda w: w.conversations.add("c-x", OTHER.id, "a-1"), "c-x", SessionNotFound),
        (lambda w: w.conversations.add("c-x", USER.id, "a-2"), "c-x", ConversationOfAnotherAssistant),
        (lambda _w: None, "c-none", SessionNotFound),
    ],
    ids=["missing", "not-codeminion", "unreadable", "disabled", "foreign-chat", "other-assistant", "no-chat"],
)
async def test_start_refusals(world, arrange, conversation_id, expected):
    arrange(world)

    with pytest.raises(expected):
        await world.service.start(USER, "a-1", MessageContent.of_text("do it"), conversation_id)

    assert world.s0.requests == []
    assert all(c.startswith("c-") for c in world.conversations.rows)


async def test_start_refused_by_the_ceiling_discards_the_chat_it_created(world):
    world.s0.fail = TooManySessions("most allowed is 3")

    with pytest.raises(TooManySessions):
        await world.service.start(USER, "a-1", MessageContent.of_text("do it"), None)

    assert world.conversations.deleted == ["conv-1"]
    assert world.conversations.rows == {}


async def test_failing_chat_discard_does_not_mask_the_ceiling_refusal(world):
    world.s0.fail = TooManySessions("most allowed is 3")

    def broken_delete(conversation_id):
        raise RuntimeError("db down")

    world.conversations.delete = broken_delete

    with pytest.raises(TooManySessions):
        await world.service.start(USER, "a-1", MessageContent.of_text("do it"), None)


async def test_start_without_conversation_creates_named_chat(world):
    view = await world.service.start(USER, "a-1", MessageContent.of_text(LONG_TEXT), None)

    [conversation] = world.conversations.rows.values()
    assert conversation.conversation_name == LONG_TEXT[:50] + "..."
    assert conversation.initial_assistant_id == "a-1"
    assert conversation.user_id == USER.id
    assert view.conversation_id == conversation.id
    assert view.assistant_id == "a-1"
    assert view.status == "starting"


async def test_start_in_own_conversation_uses_it(world):
    world.conversations.add("c-1", USER.id, "a-1")

    view = await world.service.start(USER, "a-1", MessageContent.of_text("go"), "c-1")

    assert view.conversation_id == "c-1"
    assert list(world.conversations.rows) == ["c-1"]


async def test_start_copies_assistant_config(world):
    await world.service.start(USER, "a-1", MessageContent.of_text("fix it"), None)

    [request] = world.s0.requests
    assert request.task == "fix it"
    assert request.first_message == "fix it"
    assert request.configuration == {
        "repositories": [{"url": "https://git.example.invalid/grp/app.git", "branch": "main", "name": "app"}],
        "setup": "make deps",
    }
    assert request.setting_ids == {"setup": ["s-setup"], "work": ["s-work"]}
    assert request.public_hosts == {"setup": ["npm"], "work": ["npm", "gone"]}
    assert request.project == "p-1"
    assert request.tool_call_policy == "auto_approve"
    assert request.model == "claude-x"
    assert request.assistant_id == "a-1"
    assert request.instructions.startswith("Be brief.\n\n## Workspace for the user\n")
    assert "/var/work/workspace" in request.instructions and "32 MB" in request.instructions
    assert request.plugins == [{"marketplace": "https://plugins.example.com/org/market", "plugin": "lint"}]


async def test_start_setup_integrations_default_to_integrations_and_policy_asks(world):
    world.assistants["a-1"] = _assistant(
        tool_permissions=ToolPermissionsConfig(tool_call_policy=ToolCallPolicy.ASK_FOR_APPROVAL),
        codeminion=CodeMinionConfig(
            repositories=[{"url": "https://git.example.invalid/grp/app.git"}], integrations=["s-w"]
        ),
    )

    await world.service.start(USER, "a-1", MessageContent.of_text("fix it"), None)

    [request] = world.s0.requests
    assert request.setting_ids == {"setup": ["s-w"], "work": ["s-w"]}
    assert request.tool_call_policy == "ask_for_approval"
    assert request.configuration["setup"] is None


@pytest.fixture(autouse=True)
def tool_permissions_enabled():
    """The customer feature is on and sets no floor, so the assistant's own policy is the effective one."""
    with patch("codemie.service.tool_permissions_service.customer_config") as customer:
        customer.is_feature_enabled.return_value = True
        customer.get_feature_setting.return_value = None
        yield customer


def _policy_request(assistant, floor=None):
    return start_request(assistant, "fix it", "c-1", floor)


def test_start_request_without_a_floor_keeps_the_assistants_policy():
    assistant = _assistant(tool_permissions=ToolPermissionsConfig(tool_call_policy=ToolCallPolicy.ASK_FOR_APPROVAL))

    request = _policy_request(assistant)

    assert request.tool_call_policy == "ask_for_approval"


def test_start_request_a_stricter_floor_wins():
    assistant = _assistant(tool_permissions=ToolPermissionsConfig(tool_call_policy=ToolCallPolicy.AUTO_APPROVE))

    request = _policy_request(assistant, ToolCallPolicy.ASK_FOR_APPROVAL)

    assert request.tool_call_policy == "ask_for_approval"


def test_start_request_a_weaker_floor_loses_to_the_assistant():
    assistant = _assistant(tool_permissions=ToolPermissionsConfig(tool_call_policy=ToolCallPolicy.ASK_FOR_APPROVAL))

    request = _policy_request(assistant, ToolCallPolicy.AUTO_APPROVE)

    assert request.tool_call_policy == "ask_for_approval"


def test_start_request_without_permissions_is_approve_for_me():
    request = _policy_request(_assistant(tool_permissions=None))

    assert request.tool_call_policy == "approve_for_me"


def test_start_request_without_permissions_still_yields_to_a_stricter_floor():
    request = _policy_request(_assistant(tool_permissions=None), ToolCallPolicy.ASK_FOR_APPROVAL)

    assert request.tool_call_policy == "ask_for_approval"


def test_start_request_without_permissions_obeys_the_customer_floor(tool_permissions_enabled):
    tool_permissions_enabled.get_feature_setting.return_value = "ask_for_approval"

    request = _policy_request(_assistant(tool_permissions=None))

    assert request.tool_call_policy == "ask_for_approval"


def test_start_request_without_permissions_and_feature_disabled_stays_approve_for_me(tool_permissions_enabled):
    tool_permissions_enabled.is_feature_enabled.return_value = False

    request = _policy_request(_assistant(tool_permissions=None))

    assert request.tool_call_policy == "approve_for_me"


async def test_insert_failure_deletes_created_conversation(world):
    world.s0.fail = CodeMinionsUnavailable("down")

    with pytest.raises(CodeMinionsUnavailable):
        await world.service.start(USER, "a-1", MessageContent.of_text("go"), None)

    assert world.conversations.deleted == ["conv-1"]
    assert world.conversations.rows == {}


async def test_insert_failure_keeps_given_conversation(world):
    world.conversations.add("c-1", USER.id, "a-1")
    world.s0.fail = CodeMinionsUnavailable("down")

    with pytest.raises(CodeMinionsUnavailable):
        await world.service.start(USER, "a-1", MessageContent.of_text("go"), "c-1")

    assert world.conversations.deleted == []


async def test_get_foreign_session_not_found(world, engine):
    foreign = _row(engine, user_id=OTHER.id, assistant_id="a-1", conversation_id="c-1")
    admin_started = _row(engine, assistant_id=None)
    own = _row(engine, assistant_id="a-1", conversation_id="c-2")

    for session_id in (foreign.id, admin_started.id, "no-such"):
        with pytest.raises(SessionNotFound):
            world.service.get(USER, session_id)
    assert world.service.get(USER, own.id).id == own.id
    assert [v.id for v in world.service.list(USER)] == [own.id]


async def test_reaccess_checks_assistant_and_project(world, engine):
    row = _row(engine, assistant_id="a-1", conversation_id="c-1", project="p-1")
    session = world.service._owned(USER, row.id)

    world.service._reaccess(USER, session)
    world.enabled.clear()
    world.service._reaccess(USER, session)
    with pytest.raises(ProjectNotEnabled):
        world.service._reaccess(USER, session, project=True)
    world.readable.clear()
    with pytest.raises(SessionNotFound):
        world.service._reaccess(USER, session)


async def test_view_status_and_failure_mapping(world, engine):
    sleeping = _row(engine, assistant_id="a-1", conversation_id="c-1", state=SessionState.SUSPENDED, phase="work")
    setup_failed = _row(engine, assistant_id="a-1", conversation_id="c-2", state=SessionState.FAILED, phase="setup")
    _event(engine, setup_failed.id, 1, "setup.done", {"result": "ok"})
    _event(engine, setup_failed.id, 2, "setup.done", {"result": "failed: setup exited 2"})
    unrecoverable = _row(engine, assistant_id="a-1", conversation_id="c-3", state=SessionState.FAILED)
    _event(engine, unrecoverable.id, 1, "setup.done", {"result": "ok"})

    views = {v.id: v for v in world.service.list(USER)}

    assert views[sleeping.id].status == "sleeping"
    assert views[sleeping.id].state == "suspended"
    assert views[sleeping.id].failure is None
    assert views[setup_failed.id].status == "failed"
    assert views[setup_failed.id].failure.model_dump() == {
        "reason": "setup_failed",
        "message": "failed: setup exited 2",
    }
    assert views[unrecoverable.id].failure.model_dump() == {
        "reason": "unrecoverable",
        "message": "the session failed",
    }


async def test_revoked_work_session_views_show_stopped_revoked(world, engine):
    revoked_at = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
    row = _row(
        engine,
        assistant_id="a-1",
        conversation_id="c-1",
        state=SessionState.WORK,
        phase="work",
        revoked=True,
        revoked_at=revoked_at,
        continue_until=UNTIL,
    )

    user_view = world.service.get(USER, row.id)

    assert user_view.status == "stopped"
    assert user_view.stop_reason == "revoked"
    assert user_view.status_since == revoked_at
    assert user_view.continue_until is None
    admin_view = SessionView.build(row, None, None)
    assert admin_view.stop_reason == "revoked"
    assert admin_view.state == "work"
    assert admin_view.revoked is True
    assert admin_view.revoked_at == revoked_at


async def test_view_stop_fields_and_counters(world, engine):
    stopped = _row(
        engine,
        assistant_id="a-1",
        conversation_id="c-1",
        state=SessionState.STOPPED,
        phase="work",
        stop_reason="admin",
        revoked=True,
        continue_until=UNTIL,
    )
    _event(engine, stopped.id, 1, "agent.question", {"question_id": "q-1"})
    _event(engine, stopped.id, 2, "user.answer", {"question_id": "q-1"}, source="user")
    _event(engine, stopped.id, 3, "agent.question", {"question_id": "q-2"})
    _event(engine, stopped.id, 9, "session.checkpoint_done", {})
    _approval(engine, stopped.id, "pending", "h-1")
    _approval(engine, stopped.id, "pending", "h-2")
    _approval(engine, stopped.id, "denied", "h-3")
    live = _row(engine, assistant_id="a-1", conversation_id="c-2", state=SessionState.WORK, phase="work")
    _event(engine, live.id, 1, "agent.question", {"question_id": "q-9"})
    _event(engine, live.id, 2, "user.answer", {"question_id": "q-9"}, source="user")

    views = {v.id: v for v in world.service.list(USER)}

    done = views[stopped.id]
    assert done.status == "stopped"
    assert done.stop_reason == "revoked"
    assert done.continue_until is None  # a revoked session has no window to continue within
    assert done.pending_approvals == 2
    assert done.open_question_id is None
    assert done.last_seq == 9
    working = views[live.id]
    assert working.status == "working"
    assert working.continue_until is None
    assert working.open_question_id is None
    assert working.pending_approvals == 0
    assert working.last_seq == 2
    assert world.service.get(USER, stopped.id) == done


# --- the open question is the agent's: the newest agent.state snapshot of the current generation (EPMCDME-17754) ------


def _position(engine, session_id: str, *, generation: int = 1, retired: tuple[int, int] | None = None) -> None:
    """The session's channel position at ``generation``, optionally with the retire mark of a slept or replaced host."""
    with Session(engine) as db:
        position = db.get(CodeMinionsChannelPosition, session_id)
        if position is None:
            position = CodeMinionsChannelPosition(
                session_id=session_id, generation=generation, stream=f"st-{generation}", stored_seq=0, acked_seq=0
            )
        position.generation = generation
        if retired is not None:
            position.retired_generation, position.retired_seq = retired
        db.add(position)
        db.commit()


def _snapshot(engine, session_id: str, seq: int, *question_ids: str, generation: int = 1) -> None:
    """A host ``agent.state`` snapshot listing ``question_ids`` as open."""
    _event(
        engine,
        session_id,
        seq,
        "agent.state",
        {"state": "work", "turn": "awaiting_reply", "open_question_ids": list(question_ids)},
        generation=generation,
    )


def _asked(engine, *question_ids: str, state: SessionState = SessionState.WORK) -> CodeMinionsSession:
    """A session on a generation-1 host whose newest snapshot, at seq 2, lists ``question_ids`` as open."""
    row = _row(engine, assistant_id="a-1", conversation_id="c-1", state=state, phase="work")
    _position(engine, row.id)
    _snapshot(engine, row.id, 2, *question_ids)
    return row


async def test_an_open_question_of_the_live_host_is_open(world, engine):
    row = _asked(engine, "q-1")

    view = world.service.get(USER, row.id)

    assert view.open_question_id == "q-1"
    assert view.agent.open_question_ids == ("q-1",)
    assert world.service.get(USER, row.id) == view
    with Session(engine) as db:
        assert open_question_in(db, row.id) == view.agent.open_question_ids


async def test_the_oldest_of_two_open_questions_is_the_open_question_id(world, engine):
    row = _asked(engine, "q-1", "q-2")

    view = world.service.get(USER, row.id)

    assert view.open_question_id == "q-1"
    assert view.agent.open_question_ids == ("q-1", "q-2")


async def test_a_session_without_a_snapshot_has_no_agent(world, engine):
    row = _row(engine, assistant_id="a-1", conversation_id="c-1", state=SessionState.WORK, phase="work")
    _position(engine, row.id)

    view = world.service.get(USER, row.id)

    assert view.agent is None
    assert view.open_question_id is None


@pytest.mark.parametrize(
    "state", [SessionState.SUSPENDED, SessionState.RESUMING, SessionState.STOPPED, SessionState.FAILED]
)
async def test_a_session_without_a_host_has_no_open_question(world, engine, state):
    row = _asked(engine, "q-1", state=state)

    view = world.service.get(USER, row.id)

    assert view.agent is None
    assert view.open_question_id is None


async def test_a_revoked_session_not_yet_stopped_is_judged_as_stopped(world, engine):
    row = _asked(engine, "q-1")
    with Session(engine) as db:
        stored = db.get(CodeMinionsSession, row.id)
        stored.revoked = True
        stored.revoked_at = datetime(2026, 11, 20, 9, 0)
        db.add(stored)
        db.commit()

    view = world.service.get(USER, row.id)

    assert view.state == "work"
    assert view.status == "stopped"
    assert view.agent is None
    assert view.open_question_id is None


async def test_a_snapshot_of_an_earlier_generation_is_not_the_agents(world, engine):
    row = _asked(engine, "q-1")
    _position(engine, row.id, generation=2)

    view = world.service.get(USER, row.id)

    assert view.agent is None
    assert view.open_question_id is None


async def test_a_snapshot_at_or_below_the_retire_mark_is_not_the_agents(world, engine):
    row = _asked(engine, "q-1")
    _position(engine, row.id, retired=(1, 2))

    assert world.service.get(USER, row.id).open_question_id is None


async def test_a_snapshot_above_the_retire_mark_is_the_agents(world, engine):
    row = _asked(engine, "q-1")
    _position(engine, row.id, retired=(1, 1))

    assert world.service.get(USER, row.id).open_question_id == "q-1"


async def test_an_answered_question_is_not_open(world, engine):
    row = _asked(engine, "q-1", "q-2")
    _event(engine, row.id, 3, "user.answer", {"question_id": "q-1"}, source="user")

    view = world.service.get(USER, row.id)

    assert view.open_question_id == "q-2"
    assert view.agent.open_question_ids == ("q-2",)
    with Session(engine) as db:
        assert open_question_in(db, row.id) == ("q-2",)
