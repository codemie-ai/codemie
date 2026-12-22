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

"""POST /v1/conversations/{conversation_id}/decisions: authz (owner, assistant READ, conversation WRITE for assistant
items), the stored-conversation check (AC25), 409/422, the NDJSON answer (the ack line with ``context.decision``, then
the turn the sender's ``continue_after`` resumes when the group is complete: AC9, AC19, AR-10), and the decided item
answered by the real service on a real store (AC17, AC27, AC30)."""

from __future__ import annotations

import json
import types

import pytest
from fastapi.testclient import TestClient

from codemie.core.ability import Action
from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.tool_call_pending import ToolCallPendingEvent
from codemie.rest_api.main import app
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.routers.conversation import decisions as decisions_router
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.repository.conversation_decision_repository import ConversationDecisionRepository
from codemie.rest_api.models.conversation_decision import ConversationDecision, DecisionSource
from codemie.service.conversation.decisions import (
    DecideOutcome,
    DecisionContext,
    DecisionItemNotFound,
    DecisionNotPending,
    DecisionService,
    PendingDecision,
    RequestedBy,
    ResolvedItem,
)
from codemie.service.conversation.turns import TurnRow, TurnRunning
from tests.codemie.decision_rows import DECISION_TABLES
from tests.codemie.sqlite_harness import constrained_sqlite_engine

client = TestClient(app)
OWNER = User(id="u-owner", username="owner", name="Owner")
STRANGER = User(id="u-other", username="other", name="Other")
CONV_A = "c-a"
CONV_B = "c-b"


def _item(item_id: str, kind: str = "assistant", state: str = "approved") -> PendingDecision:
    return PendingDecision(
        item_id=item_id,
        requested_by=RequestedBy(kind=kind, id="asst-1", name="Helper"),
        card=ToolCallPendingEvent(pending_tool_call_id="call-1", tool_name="write_file", tool_args={}),
        state=state,
        updated_at="2026-12-01T00:00:00+00:00",
    )


class FakeService:
    """The decision service over ``{item_id: (conversation_id, source)}``; ``outcome`` / ``error`` drive ``decide``."""

    def __init__(self, rows: dict[str, tuple[str, str]], assistant_id: str = "asst-1"):
        self.rows = rows
        self.assistant_id = assistant_id
        self.outcome: DecideOutcome | None = None
        self.error: Exception | None = None
        self.decided: list[tuple] = []
        self.reason: str | None = None

    def not_pending_reason(self, item):
        return self.reason

    def resolve(self, item_id):
        found = self.rows.get(item_id)
        return ResolvedItem(found[0], item_id, found[1], self.assistant_id) if found else None

    def decide(self, resolved, action, decided_by):
        self.decided.append((resolved.decision_id, action, decided_by))
        if self.error is not None:
            raise self.error
        return self.outcome or DecideOutcome(item=_item(resolved.decision_id, kind=resolved.source))


@pytest.fixture
def as_user():
    def _as(user: User) -> None:
        app.dependency_overrides[authenticate] = lambda: user

    yield _as
    app.dependency_overrides = {}


@pytest.fixture(autouse=True)
def stored(monkeypatch):
    rows = {
        CONV_A: Conversation(id=CONV_A, conversation_id=CONV_A, user_id=OWNER.id),
        CONV_B: Conversation(id=CONV_B, conversation_id=CONV_B, user_id=OWNER.id),
    }
    monkeypatch.setattr(Conversation, "find_owner_ref", classmethod(lambda cls, id_: rows.get(id_)))
    assistants = {"asst-1": Assistant(id="asst-1", name="Helper", description="d", system_prompt="p")}
    monkeypatch.setattr(Assistant, "find_by_id", classmethod(lambda cls, id_: assistants.get(id_)))
    return rows


@pytest.fixture
def denied(monkeypatch):
    """``denied.add((Action, type))`` makes Ability refuse that action on that type; everything else is allowed."""
    refused: set[tuple] = set()
    monkeypatch.setattr(
        decisions_router.Ability, "can", lambda self, action, instance: (action, type(instance)) not in refused
    )
    return refused


@pytest.fixture
def sources(monkeypatch, denied):
    service = FakeService({"a-1": (CONV_A, "assistant"), "b-1": (CONV_B, "assistant"), "m-1": (CONV_A, "codeminion")})
    monkeypatch.setattr(decisions_router, "DecisionService", lambda: service)
    return service, service


class FakeTurns:
    """The ``turns`` module as the route reads it: one row per conversation, ``live`` its liveness."""

    def __init__(self) -> None:
        self.rows: dict[str, TurnRow] = {}
        self.live = True

    def read(self, conversation_id) -> TurnRow:
        return self.rows.get(conversation_id) or TurnRow(conversation_id, None, None, None, False)

    def alive(self, row: TurnRow) -> bool:
        return row.turn_id is not None and self.live


@pytest.fixture(autouse=True)
def turn_columns(monkeypatch) -> FakeTurns:
    columns = FakeTurns()
    monkeypatch.setattr(decisions_router, "turns", columns)
    return columns


class FakeSender:
    """A turn sender: ``continue_after`` records its call in ``log`` (``started``) and returns ``lines``; ``error``
    makes it raise instead."""

    def __init__(self, log: list[str]) -> None:
        self.log = log
        self.lines = [json.dumps({"generated_chunk": "resumed"}), json.dumps({"generated": "done", "last": True})]
        self.error: Exception | None = None
        self.calls: list[tuple] = []

    async def continue_after(self, outcome, context):
        self.calls.append((outcome, context))
        if self.error is not None:
            raise self.error
        self.log.append("started")
        lines = self.lines

        async def stream():
            for line in lines:
                yield line + "\n"

        return stream()


class StreamsNothingHere:
    """A registered sender with no ``continue_after`` (a CodeMinion sender of !4988)."""

    async def send(self, message):  # pragma: no cover - never called here
        raise AssertionError


@pytest.fixture(autouse=True)
def sender(monkeypatch) -> FakeSender:
    log: list[str] = []
    found = FakeSender(log)
    monkeypatch.setattr(decisions_router.turn_senders, "sender_for", lambda assistant: found)
    real = decisions_router.StreamingResponse

    def response(*args, **kwargs):
        log.append("response")
        return real(*args, **kwargs)

    monkeypatch.setattr(decisions_router, "StreamingResponse", response)
    return found


def _post(conversation_id: str, item_id: str, action: str = "allow", headers=None, **extra):
    return client.post(
        f"/v1/conversations/{conversation_id}/decisions",
        json={"item_id": item_id, "action": action, **extra},
        headers=headers,
    )


def _lines(response) -> list[dict]:
    assert response.headers["content-type"].startswith("application/x-ndjson")
    return [json.loads(line) for line in response.text.splitlines() if line]


def _ack(item: PendingDecision, last: bool) -> dict:
    return {"generated": "", "context": {"decision": item.model_dump(mode="json")}, "last": last}


def _ack_of(line: dict) -> dict:
    return {key: line.get(key) for key in ("generated", "context", "last")}


# --- access ---------------------------------------------------------------------------------------------------------


def test_owner_decides_an_assistant_item(as_user, sources):
    assistant, _ = sources
    as_user(OWNER)

    response = _post(CONV_A, "a-1")

    assert response.status_code == 200
    assert [_ack_of(line) for line in _lines(response)] == [_ack(_item("a-1"), last=True)]
    assert assistant.decided == [("a-1", "allow", OWNER.id)]


def test_missing_conversation_is_404(as_user, sources):
    as_user(OWNER)
    assert _post("c-missing", "a-1").status_code == 404


def test_non_owner_is_404_and_nothing_is_decided(as_user, sources):
    assistant, _ = sources
    as_user(STRANGER)

    assert _post(CONV_A, "a-1").status_code == 404
    assert assistant.decided == []


def test_assistant_item_without_conversation_write_is_403(as_user, sources, denied):
    assistant, _ = sources
    denied.add((Action.WRITE, Conversation))
    as_user(OWNER)

    assert _post(CONV_A, "a-1").status_code == 403
    assert assistant.decided == []


def test_any_item_without_conversation_write_is_403_before_its_kind_is_looked_at(as_user, sources, denied):
    """The WRITE check is kind-neutral and comes first: a CodeMinion item needs it like an assistant one."""
    assistant, _ = sources
    denied.add((Action.WRITE, Conversation))
    as_user(OWNER)

    assert _post(CONV_A, "m-1").status_code == 403
    assert _post(CONV_A, "a-1").status_code == 403
    assert assistant.decided == []


@pytest.mark.parametrize("item_id", ["a-1", "m-1"])
def test_without_assistant_read_is_403(as_user, sources, denied, item_id):
    assistant, minion = sources
    denied.add((Action.READ, Assistant))
    as_user(OWNER)

    assert _post(CONV_A, item_id).status_code == 403
    assert assistant.decided == minion.decided == []


def test_a_missing_requesting_assistant_is_404(as_user, sources):
    assistant, _ = sources
    assistant.assistant_id = "asst-gone"
    as_user(OWNER)

    assert _post(CONV_A, "a-1").status_code == 404
    assert assistant.decided == []


def test_an_item_of_another_conversation_is_404(as_user, sources):
    assistant, _ = sources
    as_user(OWNER)

    assert _post(CONV_A, "b-1").status_code == 404
    assert assistant.decided == []


@pytest.mark.parametrize("item_id", ["garbage", "assistant:", "a-missing"])
def test_an_unknown_or_malformed_item_is_404(as_user, sources, item_id):
    as_user(OWNER)
    assert _post(CONV_A, item_id).status_code == 404


# --- body and outcomes -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("extra", [{"scope": "session"}, {"scope": "always"}])
def test_a_scope_other_than_once_is_422(as_user, sources, extra):
    as_user(OWNER)
    assert _post(CONV_A, "a-1", **extra).status_code == 422


def test_scope_once_is_accepted(as_user, sources):
    as_user(OWNER)
    assert _post(CONV_A, "a-1", scope="once").status_code == 200


def test_an_unknown_action_is_422(as_user, sources):
    as_user(OWNER)
    assert _post(CONV_A, "a-1", action="maybe").status_code == 422


def test_a_batch_body_is_422(as_user, sources):
    as_user(OWNER)
    response = client.post(
        f"/v1/conversations/{CONV_A}/decisions",
        json=[{"item_id": "a-1", "action": "allow"}],
    )
    assert response.status_code == 422


def test_not_pending_is_409(as_user, sources):
    assistant, _ = sources
    assistant.error = DecisionNotPending("decided")
    as_user(OWNER)

    assert _post(CONV_A, "a-1").status_code == 409


def test_a_decision_a_clear_closed_is_409_stale_after_reset(as_user, sources):
    assistant, _ = sources
    assistant.error = DecisionNotPending("closed")
    assistant.reason = "stale_after_reset"
    as_user(OWNER)

    response = _post(CONV_A, "a-1")

    assert response.status_code == 409
    assert response.json()["error"]["details"] == {"reason": "stale_after_reset"}


def test_an_item_gone_since_resolve_is_404(as_user, sources):
    assistant, _ = sources
    assistant.error = DecisionItemNotFound("gone")
    as_user(OWNER)

    assert _post(CONV_A, "a-1").status_code == 404


def test_an_incomplete_group_answers_with_the_ack_alone(as_user, sources, sender):
    """AC9: the group still has pending items, so nothing follows the ack and nothing is resumed."""
    as_user(OWNER)

    response = _post(CONV_A, "a-1")

    [ack] = _lines(response)
    assert _ack_of(ack) == _ack(_item("a-1"), last=True)
    assert sender.calls == []


def test_a_completed_group_streams_the_resumed_turn_after_the_ack(as_user, sources, sender):
    """AC9, AC19: the decision completing its group continues through the sender's ``continue_after``; the ack comes
    first and does not claim ``last``, the resumed lines follow and end with ``last``."""
    assistant, _ = sources
    assistant.outcome = DecideOutcome(item=_item("a-1"), group_complete=True)
    as_user(OWNER)

    response = _post(CONV_A, "a-1")

    ack, *resumed = _lines(response)
    assert _ack_of(ack) == _ack(_item("a-1"), last=False)
    assert resumed == [{"generated_chunk": "resumed"}, {"generated": "done", "last": True}]
    [(outcome, context)] = sender.calls
    assert outcome == assistant.outcome
    assert isinstance(context, DecisionContext)
    assert (context.user, context.conversation_id) == (OWNER, CONV_A) and context.request is not None


class _SenderColumns:
    """The turn columns the real assistant sender writes, in memory."""

    def __init__(self) -> None:
        self.turn_id: str | None = None

    def read(self, conversation_id) -> TurnRow:
        return TurnRow(conversation_id, self.turn_id, "assistant", None, False)

    def claim(self, conversation_id, turn_id, source, owner, *, hold=False) -> None:
        self.turn_id = turn_id

    def release(self, turn_id) -> None:
        pass

    def owned(self, turn_id) -> None:
        return None

    def end(self, conversation_id, turn_id) -> bool:
        self.turn_id = None
        return True


@pytest.fixture
def real_sender(monkeypatch):
    """The real assistant sender over in-memory turn columns and a recorded resume whose generator registers under
    the request id and sends its chunks, as the handler does; the turn ids it ran under."""
    from starlette.datastructures import State

    from codemie.core.thread import ThreadedGenerator
    from codemie.rest_api.routers.assistant import execution
    from codemie.service.conversation import assistant_turns
    from codemie.service.generation_manager import GenerationManager

    conftest_getattr = State.__getattr__
    monkeypatch.setattr(
        State, "__getattr__", lambda self, key: self._state[key] if key in self._state else conftest_getattr(self, key)
    )
    monkeypatch.setattr(assistant_turns, "turns", _SenderColumns())
    monkeypatch.setattr(assistant_turns.live_runtime, "listens_on_postgres", lambda: False)
    found = assistant_turns.AssistantTurnSender()
    monkeypatch.setattr(decisions_router.turn_senders, "sender_for", lambda assistant: found)
    turn_ids: list[str] = []

    async def resume(raw_request, assistant_id, background, request, user, *, recorded=False, admitted=False):
        turn_ids.append(raw_request.state.uuid)
        generator = ThreadedGenerator(request_uuid=raw_request.state.uuid, conversation_id=CONV_A)
        GenerationManager().register(CONV_A, generator)

        async def body():
            try:
                for chunk in ({"generated_chunk": "resumed"}, {"generated": "done", "last": True}):
                    generator.send(json.dumps(chunk))
                    yield generator.get(timeout=1)
            finally:
                GenerationManager().unregister(CONV_A, generator)

        return types.SimpleNamespace(body_iterator=body())

    monkeypatch.setattr(execution, "resume_assistant_tool_call", resume)
    return turn_ids


def test_the_ack_is_unchanged_and_the_first_resumed_line_carries_history_ref(as_user, sources, real_sender):
    """AC10: the decide stream's ack line is unchanged; the resumed lines carry ``assistant:<turn_id>:<n>`` and the
    first of them ``history_ref``."""
    assistant, _ = sources
    assistant.outcome = DecideOutcome(item=_item("a-1"), group_complete=True)
    as_user(OWNER)

    response = _post(CONV_A, "a-1")

    ack, *resumed = _lines(response)
    assert ack == _ack(_item("a-1"), last=False)
    [turn_id] = real_sender
    assert resumed == [
        {
            "generated_chunk": "resumed",
            "frame_id": f"assistant:{turn_id}:0",
            "history_ref": {"kind": "assistant", "ref": turn_id},
        },
        {"generated": "done", "last": True, "frame_id": f"assistant:{turn_id}:1"},
    ]


def test_the_resume_starts_before_the_response_is_returned(as_user, sources, sender):
    """AR-10: the claim and the resume start happen before the ``StreamingResponse`` is built, as on ``/messages``."""
    assistant, _ = sources
    assistant.outcome = DecideOutcome(item=_item("a-1"), group_complete=True)
    as_user(OWNER)

    _post(CONV_A, "a-1")

    assert sender.log == ["started", "response"]


def test_a_same_action_repeat_on_a_complete_unused_group_resumes_again(as_user, sources, sender):
    """A resume that was lost is retried by approving again: the same one continuation path."""
    assistant, _ = sources
    assistant.outcome = DecideOutcome(item=_item("a-1"), group_complete=True)
    as_user(OWNER)

    _post(CONV_A, "a-1")
    _post(CONV_A, "a-1")

    assert len(sender.calls) == 2


def test_a_source_that_streams_nothing_here_ends_with_the_ack(as_user, sources, monkeypatch):
    """A registered sender without ``continue_after`` (a CodeMinion's) streams nothing here: ack with ``last``."""
    _, minion = sources
    minion.outcome = DecideOutcome(item=_item("m-1", kind="codeminion"), group_complete=True)
    monkeypatch.setattr(decisions_router.turn_senders, "sender_for", lambda assistant: StreamsNothingHere())
    as_user(OWNER)

    response = _post(CONV_A, "m-1", action="deny")

    assert response.status_code == 200
    [ack] = _lines(response)
    assert ack["context"]["decision"]["requested_by"]["kind"] == "codeminion"
    assert ack["last"] is True
    assert minion.decided == [("m-1", "deny", OWNER.id)]


def test_a_live_turn_is_409_turn_running_before_anything_is_recorded(as_user, sources, turn_columns):
    assistant, _ = sources
    turn_columns.rows[CONV_A] = TurnRow(CONV_A, "r-1", "assistant", None, False)
    as_user(OWNER)

    response = _post(CONV_A, "a-1")

    assert response.status_code == 409
    assert response.json()["error"]["details"] == {"reason": "turn_running"}
    assert assistant.decided == []


def test_a_decision_of_the_running_turns_own_flagged_source_is_no_409(as_user, sources, turn_columns, monkeypatch):
    _, minion = sources
    turn_columns.rows[CONV_A] = TurnRow(CONV_A, "conv-id", "codeminion", None, False)
    monkeypatch.setattr(decisions_router.turn_senders, "decides_during_own_turn", lambda source: source == "codeminion")
    as_user(OWNER)

    assert _post(CONV_A, "m-1").status_code == 200
    assert minion.decided == [("m-1", "allow", OWNER.id)]


def test_a_decision_of_another_source_during_a_flagged_turn_is_still_409(as_user, sources, turn_columns, monkeypatch):
    assistant, _ = sources
    turn_columns.rows[CONV_A] = TurnRow(CONV_A, "conv-id", "codeminion", None, False)
    monkeypatch.setattr(decisions_router.turn_senders, "decides_during_own_turn", lambda source: source == "codeminion")
    as_user(OWNER)

    assert _post(CONV_A, "a-1").status_code == 409
    assert assistant.decided == []


def test_a_decision_of_the_running_turns_own_unflagged_source_is_409(as_user, sources, turn_columns):
    assistant, _ = sources
    turn_columns.rows[CONV_A] = TurnRow(CONV_A, "r-1", "assistant", None, False)
    as_user(OWNER)

    assert _post(CONV_A, "a-1").status_code == 409
    assert assistant.decided == []


def test_a_dead_turn_is_no_409(as_user, sources, turn_columns):
    assistant, _ = sources
    turn_columns.rows[CONV_A] = TurnRow(CONV_A, "r-1", "assistant", 7, False)
    turn_columns.live = False
    as_user(OWNER)

    assert _post(CONV_A, "a-1").status_code == 200
    assert assistant.decided == [("a-1", "allow", OWNER.id)]


def test_a_claim_race_lost_after_recording_ends_with_a_turn_running_line(as_user, sources, sender):
    assistant, _ = sources
    assistant.outcome = DecideOutcome(item=_item("a-1"), group_complete=True)
    sender.error = TurnRunning("running")
    as_user(OWNER)

    response = _post(CONV_A, "a-1")

    assert response.status_code == 200
    ack, error = _lines(response)
    assert _ack_of(ack) == _ack(_item("a-1"), last=False)
    assert error == {"execution_error": "turn_running", "last": True}
    assert assistant.decided == [("a-1", "allow", OWNER.id)]


def test_a_resume_refused_after_recording_ends_with_an_error_line(as_user, sources, sender):
    """AC18: the resume refuses (a pause of another root assistant); the decision is recorded, so the ack stays first
    and the refusal follows it as an ``execution_error`` line."""
    assistant, _ = sources
    assistant.outcome = DecideOutcome(item=_item("a-1"), group_complete=True)
    sender.error = ExtendedHTTPException(code=403, message="Access denied")
    as_user(OWNER)

    response = _post(CONV_A, "a-1")

    assert response.status_code == 200
    ack, error = _lines(response)
    assert _ack_of(ack) == _ack(_item("a-1"), last=False)
    assert error == {
        "execution_error": "resume_refused",
        "error_details": {"code": 403, "message": "Access denied"},
        "last": True,
    }


def test_any_other_continuation_failure_after_recording_ends_with_an_error_line(as_user, sources, sender):
    """CR-003: the decision is recorded, so a failure to continue that is no HTTP refusal (the conversation gone, a
    database error) is still a line after the ack, not a 500."""
    assistant, _ = sources
    assistant.outcome = DecideOutcome(item=_item("a-1"), group_complete=True)
    sender.error = LookupError("Conversation c-a not found")
    as_user(OWNER)

    response = _post(CONV_A, "a-1")

    assert response.status_code == 200
    ack, error = _lines(response)
    assert _ack_of(ack) == _ack(_item("a-1"), last=False)
    assert error == {"execution_error": "resume_refused", "last": True}
    assert assistant.decided == [("a-1", "allow", OWNER.id)]


class Lines:
    """The continued turn's lines; records whether they were closed."""

    def __init__(self) -> None:
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_a_reader_gone_at_the_ack_still_closes_the_continued_lines():
    """CR-005: the continued turn's lines are closed even when the answer ends at its first line."""
    lines = Lines()
    answer = decisions_router._answer(_item("a-1"), lines, None)

    await answer.__anext__()
    await answer.aclose()

    assert lines.closed is True


def test_the_continued_lines_are_closed_after_the_response(as_user, sources, sender, monkeypatch):
    """CR-005: the response closes the lines after it ends, also when its body was never read."""
    assistant, _ = sources
    assistant.outcome = DecideOutcome(item=_item("a-1"), group_complete=True)
    lines = Lines()

    async def continue_after(outcome, context):
        return lines

    monkeypatch.setattr(sender, "continue_after", continue_after)
    monkeypatch.setattr(decisions_router, "_answer", _ack_only)
    as_user(OWNER)

    response = _post(CONV_A, "a-1")

    assert response.status_code == 200 and lines.closed is True


async def _ack_only(item, lines, failure):
    yield "{}\n"


# --- the real decision service on a real store (AC17, AC27, AC30) ----------------------------------------------------


@pytest.fixture
def current_pause() -> dict[str, str | None]:
    """The new-form group of ``CONV_A``'s pause as the pause repository reads it: ``pause-1``; None for no pause or a
    legacy one."""
    return {CONV_A: "pause-1"}


@pytest.fixture
def real_assistant(monkeypatch, denied, current_pause):
    """Two calls of one assistant pause of ``CONV_A`` in a sqlite store, decided through the real service and the
    registered assistant hooks."""
    from sqlmodel import SQLModel

    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=DECISION_TABLES)
    with engine.begin() as connection:
        connection.exec_driver_sql(f"INSERT INTO conversations (id) VALUES ('{CONV_A}')")
    repository = ConversationDecisionRepository(engine=engine)
    rows = [
        ConversationDecision(
            conversation_id=CONV_A,
            group_id="pause-1",
            source=DecisionSource.ASSISTANT,
            action="write_file",
            subject={},
            subject_key=thought_id,
            assistant_id="asst-1",
            source_ref={
                "card": {"pending_tool_call_id": f"call-{thought_id}", "tool_name": "write_file", "tool_args": {}},
            },
        )
        for thought_id in ("t1", "t2")
    ]
    stored = repository.request(rows)
    service = DecisionService(
        repository=lambda: repository,
        owner_of=lambda conversation_id: OWNER.id,
        assistant_name=lambda _: "Helper",
        pause_group=current_pause.get,
    )
    monkeypatch.setattr(decisions_router, "DecisionService", lambda: service)
    yield [row.id for row in stored]
    engine.dispose()


def test_the_last_assistant_item_is_answered_with_its_decision(as_user, real_assistant, sender):
    first, last = real_assistant
    as_user(OWNER)

    earlier = _post(CONV_A, first)
    final = _post(CONV_A, last, action="deny")

    assert earlier.status_code == 200
    [ack] = _lines(earlier)
    assert ack["context"]["decision"]["state"] == "approved" and ack["last"] is True
    assert final.status_code == 200
    assert _lines(final)[0]["context"]["decision"]["state"] == "denied"


def test_a_same_action_repeat_on_an_unused_pause_answers_as_the_first_did_and_a_different_one_is_409(
    as_user, real_assistant
):
    first, last = real_assistant
    as_user(OWNER)
    _post(CONV_A, first)
    completed = _post(CONV_A, last)

    repeat = _post(CONV_A, last)
    flipped = _post(CONV_A, last, action="deny")

    assert repeat.status_code == 200
    assert _lines(repeat) == _lines(completed)
    assert flipped.status_code == 409


def test_a_repeat_after_the_resume_used_the_pause_is_409(as_user, real_assistant):
    first, last = real_assistant
    as_user(OWNER)
    _post(CONV_A, first)
    _post(CONV_A, last)
    repository = decisions_router.DecisionService()._repository()
    assert repository.consume(first, "resume") and repository.consume(last, "resume")

    assert _post(CONV_A, last).status_code == 409


@pytest.mark.parametrize("group", [None, "pause-2"], ids=["no-or-legacy-pause", "another-group"])
def test_an_item_outside_the_current_new_form_pause_group_is_409_and_nothing_is_recorded(
    as_user, real_assistant, sender, current_pause, group
):
    first, _ = real_assistant
    current_pause[CONV_A] = group
    as_user(OWNER)

    response = _post(CONV_A, first)

    assert response.status_code == 409
    assert decisions_router.DecisionService()._repository().get(first).state == "pending"


def test_the_resumed_turn_is_requested_as_ndjson_whatever_the_accept_header(as_user, sources, real_sender, monkeypatch):
    """The resume runs through the shared assistant helper, which would honour ``Accept: text/event-stream``."""
    from codemie.rest_api.routers.assistant import execution
    from codemie.rest_api.sse_adapter import negotiate

    seen = []
    inner = execution.resume_assistant_tool_call

    async def spy(raw_request, assistant_id, background, request, user, **kwargs):
        seen.append((request, raw_request.headers.get("accept")))
        return await inner(raw_request, assistant_id, background, request, user, **kwargs)

    monkeypatch.setattr(execution, "resume_assistant_tool_call", spy)
    assistant, _ = sources
    assistant.outcome = DecideOutcome(item=_item("a-1"), group_complete=True)
    as_user(OWNER)

    response = _post(CONV_A, "a-1", headers={"Accept": "text/event-stream"})

    assert response.headers["content-type"].startswith("application/x-ndjson")
    assert all(line.startswith("{") for line in response.text.splitlines() if line)
    [(request, accept)] = seen
    assert request.stream_format == "ndjson"
    assert negotiate(True, request.stream_format, accept) is False
