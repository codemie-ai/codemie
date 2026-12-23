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

"""``CodeMinionUserSessions``: acting on a session (messages, answers, stop, continue), its approvals and the long
poll of its events (plan s1-3 task 8)."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest
from sqlalchemy import event as sa_event
from sqlmodel import Session, SQLModel, select

from codemie.service.codeminions.channel.content import MessageContent
from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsOwnerLease,
    CodeMinionsSessionEvent,
    SessionState,
)
from codemie.service.codeminions.sessions.errors import SessionNotFound
from codemie.service.codeminions_chat.page_context import configured_repositories
from codemie.service.codeminions_chat.user_sessions import CodeMinionUserSessions, visible_page
from tests.codemie.service.codeminions_chat.test_user_sessions_start import (
    TABLES as START_TABLES,
)
from tests.codemie.service.codeminions_chat.test_user_sessions_start import (
    USER,
    FakeConversations,
    FakeSessionService,
    _assistant,
    _event,
    _row,
)
from tests.codemie.sqlite_harness import constrained_sqlite_engine
from tests.codemie.codeminions_approval_rows import approval_row

pytestmark = pytest.mark.asyncio

TABLES = [
    *START_TABLES,  # the bindings, positions and outbox among them
    CodeMinionsOwnerLease.__table__,
]


class RecordingS0(FakeSessionService):
    def __init__(self, repo):
        super().__init__(repo)
        self.calls: list[tuple] = []

    async def stop(self, session_id, stop_reason="admin", *, after_step=False):
        self.calls.append(("stop", session_id, stop_reason))
        self.after_step = after_step

    async def continue_session(self, session_id, content=None, *, epoch=None, apply_answers=True):
        self.calls.append(("continue", session_id, content))


class RecordingMessages:
    def __init__(self):
        self.calls: list[tuple] = []
        self.epochs: list[int | None] = []

    async def send_message(self, session_id, content, *, record=False, epoch=None):
        self.epochs.append(epoch)
        self.calls.append(("message", session_id, content, record))

    async def send_answer(self, session_id, question_id, answer, *, record=False, epoch=None):
        self.epochs.append(epoch)
        self.calls.append(("answer", session_id, question_id, answer, record))


class FakeHost:
    def __init__(self):
        self.delivered: list = []

    async def deliver(self, session_id):
        self.delivered.append(session_id)


class HeldResume:
    def __init__(self):
        self.calls: list[str] = []

    async def __call__(self, session_id):
        self.calls.append(session_id)


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def world(engine):
    repo = CodeMinionsSessionRepository(engine=engine)
    approvals = CodeMinionsApprovalRepository(engine=engine)
    events = CodeMinionsEventRepository(engine=engine)
    s0 = RecordingS0(repo)
    resume = HeldResume()
    s0.resume = resume
    world = SimpleNamespace(
        repo=repo,
        s0=s0,
        resume=resume,
        messages=RecordingMessages(),
        readable={"a-1"},
        enabled={"p-1"},
        aliases={"s-1": "My GitLab"},
        events=events,
        approvals=approvals,
    )
    world.service = CodeMinionUserSessions(
        s0,
        repo,
        events,
        approvals,
        assistants={"a-1": _assistant()}.get,
        can_read=lambda _user, assistant: assistant.id in world.readable,
        conversations=FakeConversations(),
        project_enabled=lambda project: project in world.enabled,
        messages=world.messages,
    )
    return world


def _session(engine, state=SessionState.WORK):
    return _row(engine, assistant_id="a-1", conversation_id="c-1", project="p-1", state=state, phase="work")


def _pending(engine, session_id, scope, scope_hash="h-1") -> str:
    row = approval_row(session_id=session_id, kind="git_push", scope=scope, scope_hash=scope_hash)
    with Session(engine) as db:
        db.add(row)
        db.commit()
        db.refresh(row)
        return row.id


async def test_message_and_answer_record_user_events(world, engine):
    row = _session(engine)

    view = await world.service.message(USER, row.id, MessageContent.of_text("hello"))
    await world.service.answer(USER, row.id, "q-1", "yes")

    assert view.id == row.id
    hello = MessageContent.of_text("hello")
    assert world.messages.calls == [("message", row.id, hello, True), ("answer", row.id, "q-1", "yes", True)]


async def test_stop_is_user_stop_and_continue_passes_text(world, engine):
    row = _session(engine)

    await world.service.stop(USER, row.id)
    await world.service.continue_(USER, row.id, MessageContent.of_text("again"))

    assert world.s0.calls == [("stop", row.id, "user"), ("continue", row.id, MessageContent.of_text("again"))]


@pytest.mark.parametrize("after_step", [False, True])
async def test_stop_passes_the_chats_after_step_to_the_session_stop(world, engine, after_step):
    row = _session(engine)

    await world.service.stop(USER, row.id, after_step=after_step)

    assert world.s0.after_step is after_step


@pytest.mark.parametrize(
    ("state", "live"), [(SessionState.WORK, True), (SessionState.STOPPED, False), (SessionState.FAILED, False)]
)
async def test_live_in_chat_is_the_chats_session_unless_it_ended(world, engine, state, live):
    row = _session(engine, state)

    assert world.service.live_in_chat(USER, "c-1") == (row.id if live else None)
    assert world.service.live_in_chat(USER, "c-other") is None


async def test_stop_not_refused_on_lost_access(world, engine):
    row = _session(engine)
    world.readable.clear()

    await world.service.stop(USER, row.id)

    assert world.s0.calls == [("stop", row.id, "user")]


async def test_continue_refused_when_project_disabled(world, engine):
    from codemie.service.codeminions.sessions.refusals import ProjectNotEnabled

    row = _session(engine, SessionState.STOPPED)
    world.enabled.clear()

    with pytest.raises(ProjectNotEnabled):
        await world.service.continue_(USER, row.id, None)
    assert world.s0.calls == []


async def _call_message(world, session_id):
    await world.service.message(USER, session_id, MessageContent.of_text("hi"))


async def _call_answer(world, session_id):
    await world.service.answer(USER, session_id, "q-1", "yes")


async def _call_continue(world, session_id):
    await world.service.continue_(USER, session_id, MessageContent.of_text("again"))


@pytest.mark.parametrize(
    "call",
    [_call_message, _call_answer, _call_continue],
    ids=["message", "answer", "continue"],
)
async def test_lost_assistant_access_404(world, engine, call):
    row = _session(engine)
    world.readable.clear()

    with pytest.raises(SessionNotFound):
        await call(world, row.id)

    assert world.messages.calls == []
    assert world.s0.calls == []


async def test_foreign_session_404_on_every_action(world, engine):
    foreign = _row(engine, user_id="u-2", assistant_id="a-1", conversation_id="c-9", project="p-1")

    for call in (_call_message, _call_answer, _call_continue):
        with pytest.raises(SessionNotFound):
            await call(world, foreign.id)
    with pytest.raises(SessionNotFound):
        await world.service.stop(USER, foreign.id)


def _visible(world, session_id: str, after: int, limit: int) -> SimpleNamespace:
    """One ``visible_page`` read as the owner's page used to be read (previews on, the session's repositories)."""
    events, cursor = visible_page(
        world.events,
        world.approvals,
        session_id,
        after,
        limit,
        aliases=lambda ids: {i: world.aliases[i] for i in ids if i in world.aliases},
        with_previews=True,
        repositories=lambda: configured_repositories(world.repo.get(session_id).configuration),
    )
    return SimpleNamespace(events=events, last_seq=cursor)


async def test_events_page_skips_hidden_kinds(world, engine):
    row = _session(engine)
    _event(engine, row.id, 1, "agent.update", {"text": "a"})
    _event(engine, row.id, 2, "session.checkpoint_done", {})
    _event(engine, row.id, 3, "agent.turn_end", {})
    _event(engine, row.id, 4, "session.checkpoint_done", {})

    page = _visible(world, row.id, 0, 100)

    assert [(e.seq, e.kind) for e in page.events] == [(1, "agent.update"), (3, "agent.turn_end")]
    assert page.events[0].chat is None
    assert page.events[0].source == "agent"
    assert page.events[0].payload == {"text": "a"}
    assert page.last_seq == 4


async def test_events_redacts_a_raw_stored_setup_row_without_touching_the_store(world, engine):
    secret = "fake-" + "token"
    raw = {"phase": "clone", "state": "started", "command": f"git clone https://u:{secret}@h.example/p.git"}
    row = _session(engine)
    _event(engine, row.id, 1, "setup.phase", raw)

    page = _visible(world, row.id, 0, 100)

    assert page.events[0].kind == "setup.phase"
    assert secret not in str(page.events[0].payload)
    assert page.events[0].payload["phase"] == "clone"
    with Session(engine) as db:
        stored = db.exec(select(CodeMinionsSessionEvent)).one()
    assert stored.payload == raw


async def test_events_empty_page_keeps_after_seq(world, engine):
    row = _session(engine)

    page = _visible(world, row.id, 7, 100)

    assert page.events == []
    assert page.last_seq == 7


def _update(session_update: str, **fields) -> dict:
    return {"sessionId": "acp-1", "update": {"sessionUpdate": session_update, **fields}}


def _hosted(engine, session_id, ordinal, kind, payload, *, generation, seq):
    with Session(engine) as db:
        db.add(
            CodeMinionsSessionEvent(
                session_id=session_id,
                origin="host",
                generation=generation,
                seq=seq,
                ordinal=ordinal,
                time="2026-11-22T10:00:00Z",
                kind=kind,
                source="agent",
                payload=payload,
            )
        )
        db.commit()


def _dumped(events) -> list:
    return [None if e.chat is None else [frame.model_dump() for frame in e.chat] for e in events]


async def test_events_page_carries_chat_frames(world, engine):
    row = _session(engine)
    _event(engine, row.id, 1, "agent.update", _update("tool_call", toolCallId="tc-1", title="Read file"))
    _event(engine, row.id, 2, "agent.turn_end", {"stopReason": "end_turn"})
    _event(engine, row.id, 3, "user.message", {"text": "next"}, source="user")

    page = _visible(world, row.id, 0, 100)

    [tool] = page.events[0].chat
    assert tool.thought.id == "agent:tc-1"
    assert tool.thought.author_name == "Read file"
    assert tool.thought.in_progress is True
    [end] = page.events[1].chat
    assert end.last is True
    assert end.generated is None
    assert page.events[2].chat is None


async def test_events_reload_matches_live_frames(world, engine):
    """AC20: each event's frames are the same on one page and live one at a time, a grouped setup run with
    setup-time gateway records (one before its clone step, one phase-less) included."""
    row = _row(
        engine,
        assistant_id="a-1",
        conversation_id="c-1",
        project="p-1",
        state=SessionState.WORK,
        phase="work",
        configuration={"repositories": [{"name": "app", "url": "https://GitHub.com:443/org/app/"}]},
    )
    approval_id = _pending(engine, row.id, {"branch": "main"})
    refs = {"decision": "allow", "route": "integration", "method": "GET", "phase": "setup"}
    refs["url"] = "https://github.com/org/app/info/refs?service=***"
    _event(engine, row.id, 1, "gateway.decision", refs, source="gateway")
    _event(engine, row.id, 2, "setup.phase", {"phase": "clone", "state": "started", "name": "app"}, source="host")
    pack = {"decision": "allow", "route": "integration", "method": "POST"}
    pack["url"] = "https://github.com/org/app/git-upload-pack"
    _event(engine, row.id, 3, "gateway.decision", pack, source="gateway")
    _event(engine, row.id, 4, "setup.log", {"phase": "clone", "name": "app", "line": "cloned"}, source="host")
    _event(engine, row.id, 5, "setup.phase", {"phase": "clone", "state": "done", "name": "app"}, source="host")
    _event(engine, row.id, 6, "setup.phase", {"phase": "plugins", "state": "started"}, source="host")
    _event(engine, row.id, 7, "setup.log", {"line": "script"}, source="host")
    _event(engine, row.id, 8, "setup.done", {"result": "ok"}, source="host")
    _event(engine, row.id, 9, "agent.update", _update("agent_thought_chunk", content={"type": "text", "text": "a"}))
    _event(engine, row.id, 10, "agent.turn_end", {})
    _event(engine, row.id, 11, "agent.update", _update("agent_thought_chunk", content={"type": "text", "text": "b"}))
    _event(engine, row.id, 12, "setup.done", {"result": "ok"})
    _event(engine, row.id, 13, "setup.log", {"line": "again"})
    requested = {"approval_id": approval_id, "kind": "git_push", "scope": {"branch": "main"}}
    _event(engine, row.id, 14, "approval.requested", requested, source="gateway")
    decided = {"approval_id": approval_id, "decision": "approved"}
    _event(engine, row.id, 15, "approval.decided", decided, source="gateway")

    whole = _visible(world, row.id, 0, 100)
    live, cursor = [], 0
    while True:
        page = _visible(world, row.id, cursor, 1)
        if not page.events:
            break
        live.extend(page.events)
        cursor = page.last_seq

    assert _dumped(live) == _dumped(whole.events)
    parents = {frame.thought.id: frame.thought.parent_id for e in whole.events[:8] for frame in e.chat}
    assert parents == {
        "gw:1": "setup:clone:app",
        "setup": None,
        "setup:clone:app": "setup",
        "gw:3": "setup:clone:app",
        "setup:plugins": "setup",
        "setup:script": "setup",
    }
    assert whole.events[10].chat[0].thought.id == "agent:thinking:1"
    assert whole.events[12].chat[0].thought.id == "setup:2"
    decided_frame = live[14].chat[0]
    assert decided_frame.thought.id == approval_id
    assert decided_frame.thought.metadata["kind"] == "codeminion_approval"
    assert decided_frame.thought.message == "Allowed"


async def test_events_page_cards_carry_the_stored_preview_and_alias(world, engine):
    row = _session(engine)
    scope = {"binding_kind": "api_write", "integration": "s-1"}
    preview = {"method": "POST", "url": "https://h.example/api/v4/projects/1/issues", "body": "{}"}
    with Session(engine) as db:
        approval = approval_row(
            session_id=row.id, kind="api_write", scope=scope, scope_hash="h-1", request_preview=preview
        )
        db.add(approval)
        db.commit()
        approval_id = approval.id
    requested = {"approval_id": approval_id, "kind": "api_write", "scope": scope}
    _event(engine, row.id, 1, "approval.requested", requested, source="gateway")
    _event(
        engine, row.id, 2, "approval.decided", {"approval_id": approval_id, "decision": "approved"}, source="gateway"
    )

    page = _visible(world, row.id, 0, 100)

    for event in page.events:
        metadata = event.chat[0].thought.metadata
        assert metadata["request"] == preview
        assert metadata["integration_name"] == "My GitLab"


async def test_events_chat_ids_use_ordinal_across_generations(world, engine):
    row = _session(engine)
    plan = _update("plan", entries=[{"status": "pending", "content": "step"}])
    _hosted(engine, row.id, 1, "agent.update", plan, generation=1, seq=1)
    _hosted(engine, row.id, 2, "agent.update", plan, generation=2, seq=1)

    page = _visible(world, row.id, 0, 100)

    assert [e.chat[0].thought.id for e in page.events] == ["agent:plan:1", "agent:plan:2"]


async def test_events_page_query_count_is_fixed(world, engine):
    small, large, empty = (
        _row(engine, assistant_id="a-1", conversation_id=f"c-{n}", project="p-1", state=SessionState.WORK, phase="work")
        for n in (1, 2, 3)
    )
    # Both pages start with a message chunk, so both also read the text tail before the page (``visible_tail``, one
    # bounded query plus its transaction): a page that may continue a run of text pays that query whatever its size.
    for row, size in ((small, 2), (large, 50)):
        approval_id = _pending(engine, row.id, {"branch": "main"})
        for ordinal in range(1, size):
            _event(engine, row.id, ordinal, "agent.update", _update("agent_message_chunk", text="x"))
        decided = {"approval_id": approval_id, "decision": "approved"}
        _event(engine, row.id, size, "approval.decided", decided, source="gateway")
    statements: list[str] = []

    def _count(_conn, _cursor, statement, *_args):
        statements.append(statement)

    async def _statements_of(session_id: str) -> int:
        statements.clear()
        page = _visible(world, session_id, 0, 100)
        assert page.events or session_id == empty.id
        return len(statements)

    sa_event.listen(engine, "before_cursor_execute", _count)
    try:
        one = await _statements_of(small.id)
        fifty = await _statements_of(large.id)
        none = await _statements_of(empty.id)
    finally:
        sa_event.remove(engine, "before_cursor_execute", _count)

    assert one == fifty
    assert none < one


async def test_wiring_user_sessions_uses_hooked_approvals_and_shutdown():
    from codemie.service.codeminions import wiring
    from codemie.service.codeminions_chat import wiring as chat_wiring

    current = wiring.CodeMinionsWiring(None, SimpleNamespace(), lambda _binding: None)
    built = chat_wiring.chat_for(current).user_sessions()

    assert built._messages._host is current.host
    assert not current.shutdown.is_set()

    await current.close()

    assert current.shutdown.is_set()


# --- question, sleep, answer: wake the session, wait for its host to ask the question again, then answer it ------------


class _Reports:
    """What the woken host reports, one answer per read: True (asks the question), False (does not), None (silent)."""

    def __init__(self, *reports):
        self.reports = list(reports)

    def __call__(self, session_id, question_id):
        return self.reports.pop(0) if len(self.reports) > 1 else self.reports[0]


_WAKE_DEADLINE = "codemie.service.codeminions_chat.sleep_answer.config.CODEMINIONS_CHAT_WAKE_ANSWER_DEADLINE_S"


@pytest.fixture
def woken(world, monkeypatch):
    # Polls run back to back; the deadline is generous so a busy runner never cuts a host that does report short.
    # Only the silent-host test, which waits the deadline out, shortens it.
    monkeypatch.setattr("codemie.service.codeminions_chat.sleep_answer.WAKE_POLL_S", 0.0)
    monkeypatch.setattr(_WAKE_DEADLINE, 30.0)
    return world


async def _answer_asleep(world, row, *reports):
    world.service._question_state = _Reports(*reports)
    fallback = MessageContent.of_text("Yes\n\n[Structured response]").shown_as("Yes")
    return await world.service.answer_after_sleep(USER, row.id, "q-1", "Yes", fallback), fallback


async def test_a_question_that_survived_the_sleep_is_answered_as_an_answer_after_the_wake(woken, engine):
    row = _session(engine, SessionState.SUSPENDED)

    await _answer_asleep(woken, row, None, None, True)

    assert woken.resume.calls == [row.id]
    assert woken.messages.calls == [("answer", row.id, "q-1", "Yes", True)]


async def test_a_question_the_woken_host_does_not_ask_falls_back_to_the_message(woken, engine):
    row = _session(engine, SessionState.SUSPENDED)

    _, fallback = await _answer_asleep(woken, row, False)

    assert woken.messages.calls == [("message", row.id, fallback, True)]


async def test_a_deferred_fallback_is_built_only_when_it_becomes_a_message(woken, engine):
    row = _session(engine, SessionState.SUSPENDED)
    built = []

    async def later():
        built.append(1)
        return MessageContent.of_text("Yes").with_options({"model": "m-1"})

    woken.service._question_state = _Reports(True)
    await woken.service.answer_after_sleep(USER, row.id, "q-1", "Yes", later)
    assert built == [] and woken.messages.calls == [("answer", row.id, "q-1", "Yes", True)]

    woken.messages.calls.clear()
    woken.service._question_state = _Reports(False)
    await woken.service.answer_after_sleep(USER, row.id, "q-1", "Yes", later)

    assert built == [1]
    assert woken.messages.calls[0][0] == "message" and woken.messages.calls[0][2].options == {"model": "m-1"}


async def test_a_host_that_stays_silent_past_the_deadline_falls_back_to_the_message(woken, engine, monkeypatch):
    monkeypatch.setattr(_WAKE_DEADLINE, 0.05)
    row = _session(engine, SessionState.SUSPENDED)

    _, fallback = await _answer_asleep(woken, row, None)

    assert woken.resume.calls == [row.id]
    assert woken.messages.calls == [("message", row.id, fallback, True)]


async def test_an_answer_the_session_refuses_as_closed_falls_back_to_the_message(woken, engine):
    from codemie.service.codeminions.sessions.refusals import QuestionClosed

    async def closed(*args, **kwargs):
        raise QuestionClosed("closed")

    row = _session(engine, SessionState.SUSPENDED)
    woken.messages.send_answer = closed

    _, fallback = await _answer_asleep(woken, row, True)

    assert woken.messages.calls == [("message", row.id, fallback, True)]


async def test_a_session_already_waking_is_not_resumed_again(woken, engine):
    row = _session(engine, SessionState.RESUMING)

    await _answer_asleep(woken, row, True)

    assert woken.resume.calls == []
    assert [call[0] for call in woken.messages.calls] == ["answer"]


async def test_a_second_answer_while_the_first_is_waking_the_session_is_refused_and_sends_nothing(woken, engine):
    from codemie.service.codeminions.sessions.refusals import QuestionClosed
    from codemie.service.codeminions_chat import sleep_answer

    # The host reports the question only once the second answer has been refused, so the first answer is still
    # waking the session while the second one arrives: the gate, not the clock, decides.
    second_refused = threading.Event()
    woken.service._question_state = lambda session_id, question_id: True if second_refused.is_set() else None

    row = _session(engine, SessionState.SUSPENDED)
    fallback = MessageContent.of_text("Yes")

    first = asyncio.create_task(woken.service.answer_after_sleep(USER, row.id, "q-1", "Yes", fallback))
    try:
        # The first answer reads the session in a worker thread before it marks it as waking: wait for the mark
        async with asyncio.timeout(10):
            while row.id not in sleep_answer._WAKING:
                await asyncio.sleep(0.001)
        with pytest.raises(QuestionClosed):
            await woken.service.answer_after_sleep(USER, row.id, "q-1", "Yes", fallback)
    finally:
        second_refused.set()
    await first

    assert [call[0] for call in woken.messages.calls] == ["answer"]


# --- a question asked before a Clear is stale (EPMCDME-19144) -------------------------------------------------------


def _asked_then_cleared(world, engine, session_id, *, owed=None):
    """The session asked ``q-old``, then the chat was cleared (and ``q-old`` listed again after it)."""
    from sqlalchemy import update  # noqa: PLC0415

    from codemie.rest_api.models.codeminions import CodeMinionsSession  # noqa: PLC0415

    def question(seq, question_id):
        return {
            "seq": seq,
            "time": f"2026-12-16T00:00:{seq:02d}Z",
            "kind": "agent.question",
            "source": "agent",
            "payload": {"question_id": question_id},
        }

    world.events.open_generation(session_id, 0, "st-1", 0)
    world.events.store_events(session_id, 1, [question(1, "q-old")])
    cleared = world.events.last_ordinals([session_id])[session_id]
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSession)
            .where(CodeMinionsSession.id == session_id)
            .values(reset_epoch=1, reset_seq=cleared, reset_owed=owed)
        )
        db.commit()
    world.events.store_events(session_id, 1, [question(2, "q-old")])


async def test_a_sleeping_session_does_not_offer_a_question_asked_before_the_clear(world, engine):
    row = _session(engine, SessionState.SUSPENDED)
    world.events.open_generation(row.id, 0, "st-1", 0)
    assert world.service.get(USER, row.id).asleep_question_id is None  # nothing asked yet
    _asked_then_cleared(world, engine, row.id)

    assert world.service.get(USER, row.id).asleep_question_id is None


async def test_an_answer_to_a_question_asked_before_the_clear_is_stale_and_sends_nothing(world, engine):
    from codemie.service.codeminions.sessions.refusals import StaleAfterReset  # noqa: PLC0415

    row = _session(engine)
    _asked_then_cleared(world, engine, row.id)

    with pytest.raises(StaleAfterReset):
        await world.service.answer(USER, row.id, "q-old", "yes")

    assert world.messages.calls == []


async def test_an_answer_after_sleep_to_a_stale_question_wakes_nothing_and_falls_back_to_nothing(world, engine):
    from codemie.service.codeminions.sessions.refusals import StaleAfterReset  # noqa: PLC0415

    row = _session(engine, SessionState.SUSPENDED)
    _asked_then_cleared(world, engine, row.id)

    with pytest.raises(StaleAfterReset):
        await world.service.answer_after_sleep(USER, row.id, "q-old", "yes", MessageContent.of_text("yes"))

    assert world.resume.calls == []
    assert world.messages.calls == []


async def test_every_question_is_stale_while_the_reset_is_still_owed(world, engine):
    from codemie.service.codeminions.sessions.refusals import StaleAfterReset  # noqa: PLC0415

    row = _session(engine, SessionState.SUSPENDED)
    _asked_then_cleared(world, engine, row.id, owed="reset")

    with pytest.raises(StaleAfterReset):
        await world.service.answer_after_sleep(USER, row.id, "q-never-listed", "yes", MessageContent.of_text("yes"))

    assert world.messages.calls == []
    assert world.resume.calls == []
