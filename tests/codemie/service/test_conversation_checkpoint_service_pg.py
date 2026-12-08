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

"""The checkpoint service's SQL on a real Postgres (AC4, rule 9): namespace merge rules, the pending row, old records.

Live only (TEST_LOCAL_PG_URL or HOSTED_TEST_DATABASE_URL); every test runs on a throwaway table, dropped afterwards. Run it with
``HOSTED_TEST_DATABASE_URL=postgresql://postgres:password@localhost:5432/postgres poetry run pytest <this file>``.
"""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace
from typing import Optional
from unittest.mock import MagicMock, patch

import pytest
from pydantic import BaseModel
from sqlalchemy import event, text

from codemie.chains.base import Thought
from codemie.rest_api.models.conversation import Conversation, GeneratedMessage

from codemie.agents.tool_confirmation.models import (
    DecisionItem,
    StoredPendingToolCall,
    ToolCallPendingEvent,
    applied_decisions,
)
import codemie.repository.conversation_pause_repository as pause_repository_module
import codemie.rest_api.handlers.tool_call_resume as tool_call_resume_module
from codemie.rest_api.handlers.tool_call_resume import ToolCallResumeMixin
from codemie.rest_api.models.assistant import ToolCallResumeRequest
from codemie.repository.conversation_decision_repository import ConversationDecisionRepository
from codemie.rest_api.models.conversation_decision import DecisionState
from codemie.service.conversation.assistant_decisions import AssistantDecisionHooks
from codemie.service.conversation.assistant_decisions import register as register_assistant_decisions
from codemie.service.conversation.decisions import DecisionNotPending, DecisionService
from codemie.repository.conversation_pause_repository import ConversationPauseRepository
from codemie.service.conversation_checkpoint_service import ConversationCheckpointService
from tests.codemie.service.pg_conversations import live, pg_conversations

pytestmark = live

CONV = "conv-pg"
NS = "s:1"


@pytest.fixture
def db():
    with pg_conversations() as conversations:
        yield conversations


def _write(cid: str, idx: int, task: str = "t1", channel: str = "messages") -> dict:
    return {
        f"{cid}|{task}|{idx}": {
            "checkpoint_id": cid,
            "task_id": task,
            "idx": idx,
            "channel": channel,
            "value": f"{cid}/{idx}",
        }
    }


def _entry(cid: str) -> dict:
    return {"checkpoint_id": cid, "checkpoint": f"cp-{cid}", "metadata": "m"}


# --- the checkpoint rows: put_checkpoint / put_writes merge rules on the conversation_checkpoints table -----


def _repo() -> ConversationPauseRepository:
    return ConversationPauseRepository()


def _row(db, ns: str = NS) -> dict:
    return db.checkpoint_rows(CONV)[ns]


# --- concurrent connections: each statement merges inside the database --------------------------------------


# --- the pending row -----------------------------------------------------------------------------------------


def _item(index: int, auto_allowed: bool = False) -> DecisionItem:
    return DecisionItem(
        thought_id=f"thought_{index}",
        tool_call_id=f"call_{index}",
        location_key="",
        checkpoint_ns="post_model_hook:1",
        event=ToolCallPendingEvent(pending_tool_call_id=f"call_{index}", tool_name="write", tool_args={}),
        auto_allowed=auto_allowed,
    )


def _stored(history_index: int | None = 1, items: list[DecisionItem] | None = None) -> StoredPendingToolCall:
    return StoredPendingToolCall(
        items=items or [_item(0)],
        root_assistant_id="a",
        history_index=history_index,
        original_user_message="go",
        thoughts=[{"id": "thought_0", "interrupted": True}],
        payload={"carried_ids": ["c1"]},
    )


def _pause(db, history_index: int | None = 1) -> ConversationCheckpointService:
    db.insert(CONV)
    service = ConversationCheckpointService()
    service.write_pause(CONV, _stored(history_index))
    return service


def test_the_orm_does_not_map_the_old_columns_so_a_whole_row_save_cannot_restore_them():
    columns = {column.name for column in Conversation.__table__.columns}
    assert "pending_tool_call" not in columns and "pending_checkpoint" not in columns


# --- consume: one transaction, select for update, validate, delete returning ------------------------------------


# --- cancel_pause (rule 7) ------------------------------------------------------------------------------------


def _thought(step_id: str, interrupted: bool, message: str | None = None, children=None) -> Thought:
    return Thought(id=step_id, interrupted=interrupted, message=message, children=children or [])


def _conversation(history_index: int = 1) -> Conversation:
    nested = _thought("delegation", False, children=[_thought("w0", True), _thought("done", False, "result")])
    other = _thought("w9", True)
    return Conversation(
        id=CONV,
        conversation_id=CONV,
        user_id="u",
        history=[
            GeneratedMessage(role="User", message="a", history_index=0),
            GeneratedMessage(role="Assistant", message="", history_index=0, thoughts=[other]),
            GeneratedMessage(role="User", message="b", history_index=history_index),
            # two variants of the paused turn (a regeneration keeps the older one)
            GeneratedMessage(role="Assistant", message="", history_index=history_index, thoughts=[nested]),
            GeneratedMessage(
                role="Assistant", message="", history_index=history_index, thoughts=[_thought("w1", True)]
            ),
        ],
    )


def _cancel(conversation: Conversation) -> tuple[bool, MagicMock]:
    with patch.object(Conversation, "update") as update:
        return ConversationCheckpointService().cancel_pause(conversation), update


# --- the pause's calls as decision rows (Part 3.3, AC27, AC28) ------------------------------------------------


def _two_shown_pause(db) -> ConversationCheckpointService:
    db.insert(CONV)
    service = ConversationCheckpointService()
    service.write_pause(CONV, _stored(items=[_item(0), _item(1), _item(2, auto_allowed=True)]))
    return service


def _decide(thought_id: str, action: str):
    """Decide one shown call of ``CONV``'s pause the way the decide route does: by its row, under its group."""
    pause = ConversationCheckpointService().get_pending(CONV)
    decision_id = pause.decision_ids[thought_id] if pause is not None else "gone"
    state = DecisionState.APPROVED if action == "allow" else DecisionState.DENIED
    return ConversationDecisionRepository().decide(
        decision_id, state, "u", on_group_complete=AssistantDecisionHooks().on_group_complete
    )


def _states(db) -> dict[str, str]:
    return {row["subject_key"]: row["state"] for row in db.decision_rows(CONV)}


def test_a_new_pause_has_one_pending_row_per_shown_call_and_no_recorded_decisions(db):
    service = _two_shown_pause(db)

    assert _states(db) == {"thought_0": "pending", "thought_1": "pending"}
    pause = service.get_pending(CONV)
    assert pause.decisions == {}
    assert [item.thought_id for item in pause.items] == ["thought_0", "thought_1", "thought_2"]
    assert db.pending_row(CONV)["group_id"] == pause.group_id


def test_deciding_persists_and_completes_with_the_last_shown_call(db):
    service = _two_shown_pause(db)

    first = _decide("thought_0", "allow")
    second = _decide("thought_1", "deny")

    assert (first.status, first.group_complete, first.extra) == ("recorded", False, None)
    assert (second.status, second.group_complete, second.extra) == ("recorded", True, None)
    assert service.get_pending(CONV).decisions == {"thought_0": "allow", "thought_1": "deny"}


def test_a_replaced_pause_cancels_the_old_rows_and_starts_with_no_decisions(db):
    service = _two_shown_pause(db)
    _decide("thought_0", "allow")

    service.write_pause(CONV, _stored(items=[_item(7)]))

    assert _states(db) == {"thought_0": "cancelled", "thought_1": "cancelled", "thought_7": "pending"}
    assert service.get_pending(CONV).decisions == {}


def test_a_repeat_is_repeated_and_a_different_action_is_a_conflict(db):
    service = _two_shown_pause(db)
    _decide("thought_0", "allow")
    _decide("thought_1", "allow")

    repeat = _decide("thought_1", "allow")
    conflict = _decide("thought_1", "deny")

    assert (repeat.status, repeat.group_complete) == ("repeated", True)
    assert conflict.status == "conflict"
    assert service.get_pending(CONV).decisions == {"thought_0": "allow", "thought_1": "allow"}


def _waiting_on_locks(db) -> int:
    return db.connection.execute(
        text("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND datname = current_database()")
    ).scalar_one()


def test_two_concurrent_decisions_both_persist_and_exactly_one_reports_the_group_complete(db):
    service = _two_shown_pause(db)
    ids = service.get_pending(CONV).decision_ids
    outcomes: list = []

    def decide(thought_id: str) -> None:
        outcomes.append(
            ConversationDecisionRepository().decide(
                ids[thought_id], DecisionState.APPROVED, "u", on_group_complete=lambda db_, group: "complete"
            )
        )

    # Hold the group's rows from another connection so both decisions queue on SELECT ... FOR UPDATE together.
    with db.engine.connect() as holder:
        holder.execute(text("SELECT 1 FROM conversation_decisions WHERE conversation_id = :c FOR UPDATE"), {"c": CONV})
        threads = [threading.Thread(target=decide, args=(f"thought_{index}",)) for index in (0, 1)]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + 10
        while _waiting_on_locks(db) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert _waiting_on_locks(db) >= 2
        holder.commit()
    for thread in threads:
        thread.join(timeout=10)

    assert sorted(outcome.status for outcome in outcomes) == ["recorded", "recorded"]
    assert sorted(outcome.group_complete for outcome in outcomes) == [False, True]
    assert sorted(str(outcome.extra) for outcome in outcomes) == ["None", "complete"]
    assert _states(db) == {"thought_0": "approved", "thought_1": "approved"}


def test_consume_returns_the_recorded_decisions_and_marks_the_rows_used(db):
    service = _two_shown_pause(db)
    _decide("thought_0", "deny")
    _decide("thought_1", "allow")

    record = service.consume(CONV, lambda _: None)

    assert record is not None and record.decisions == {"thought_0": "deny", "thought_1": "allow"}
    assert [(a.item.thought_id, a.action) for a in record.recorded_applied()] == [
        ("thought_0", "deny"),
        ("thought_1", "allow"),
        ("thought_2", "allow"),
    ]
    assert db.pending_row(CONV) is None
    rows = db.decision_rows(CONV)
    assert {row["subject_key"]: row["state"] for row in rows} == {"thought_0": "denied", "thought_1": "consumed"}
    assert all(row["consumed_at"] is not None for row in rows)


def test_consume_records_the_decisions_a_resume_body_carries(db):
    service = _two_shown_pause(db)

    def validate(record):
        return applied_decisions(record.items, {"thought_0": "allow", "thought_1": "deny"})

    service.consume(CONV, validate)

    assert _states(db) == {"thought_0": "consumed", "thought_1": "denied"}


def test_cancel_pause_closes_the_rows_of_the_pause(db):
    _two_shown_pause(db)
    _decide("thought_0", "allow")

    cancelled, _ = _cancel(_conversation())

    assert cancelled is True
    assert _states(db) == {"thought_0": "cancelled", "thought_1": "cancelled"}


def _marked_keys(action) -> list[str]:
    with patch.object(pause_repository_module, "mark", wraps=pause_repository_module.mark) as mark:
        action()
    return [call.args[1] for call in mark.call_args_list]


def test_writing_or_replacing_a_pause_wakes_the_conversation(db):
    db.insert(CONV)
    service = ConversationCheckpointService()
    assert _marked_keys(lambda: service.write_pause(CONV, _stored())) == [f"conversation:{CONV}"]
    assert _marked_keys(lambda: service.write_pause(CONV, _stored(items=[_item(5)]))) == [f"conversation:{CONV}"]


def test_cancel_pause_wakes_the_conversation_only_when_it_ended_a_pause(db):
    _pause(db)
    with patch.object(Conversation, "update"):
        assert _marked_keys(lambda: ConversationCheckpointService().cancel_pause(_conversation())) == [
            f"conversation:{CONV}"
        ]
        assert _marked_keys(lambda: ConversationCheckpointService().cancel_pause(_conversation())) == []


def test_a_pause_stores_the_access_of_its_calls(db):
    db.insert(CONV)
    service = ConversationCheckpointService()
    record = _stored(items=[_item(0), _item(1)]).model_copy(
        update={"access": {"thought_0": "read", "thought_1": "write"}}
    )
    service.write_pause(CONV, record)

    assert service.get_pending(CONV).access == {"thought_0": "read", "thought_1": "write"}
    assert {row["subject_key"]: row["access"] for row in db.decision_rows(CONV)} == {
        "thought_0": "read",
        "thought_1": "write",
    }


# --- pauses across versions: main's ``items`` beside the decision rows (AR-1) -----------------------------------


class _MainEvent(BaseModel):
    """Main's ``ToolCallPendingEvent``, copied: what an old pod validates a pause's calls as."""

    pending_tool_call_id: str
    tool_name: str
    tool_args: dict
    display_name: Optional[str] = None
    history_index: Optional[int] = None
    original_user_message: str = ""
    all_tool_call_ids: list[str] = []
    location: dict | None = None


class _MainItem(BaseModel):
    """Main's ``DecisionItem``, copied."""

    thought_id: str
    tool_call_id: str
    location_key: str
    checkpoint_ns: str
    event: _MainEvent
    auto_allowed: bool = False
    auto_denied: bool = False


class _MainStoredItems(BaseModel):
    """Main's ``StoredPendingToolCall.items``."""

    items: list[_MainItem]


def _raw_row(db) -> dict:
    found = db.connection.execute(
        text("SELECT group_id, items, payload FROM conversation_pending_tool_calls WHERE conversation_id = :c"),
        {"c": CONV},
    )
    return dict(found.mappings().first())


def _main_items(*indexes: int) -> list[dict]:
    return [_item(index).model_dump(mode="json") for index in indexes]


def _old_pod_upsert(db, items: list[dict], payload: dict) -> None:
    """What main's ``write_pause`` does: an upsert of its columns that leaves ``group_id`` as it was."""
    db.connection.execute(
        text(
            "INSERT INTO conversation_pending_tool_calls "
            "(conversation_id, root_assistant_id, history_index, original_user_message, items, thoughts, payload) "
            "VALUES (:c, 'a', 1, 'go', CAST(:i AS jsonb), '[]'::jsonb, CAST(:p AS jsonb)) "
            "ON CONFLICT (conversation_id) DO UPDATE SET items = excluded.items, payload = excluded.payload"
        ),
        {"c": CONV, "i": json.dumps(items), "p": json.dumps(payload)},
    )


def test_a_new_pod_pause_writes_items_an_old_pod_can_read_and_marks_its_group(db):
    service = _two_shown_pause(db)

    row = _raw_row(db)
    assert row["items"] is not None
    stored = _MainStoredItems.model_validate({"items": row["items"]})
    assert [item.thought_id for item in stored.items] == ["thought_0", "thought_1", "thought_2"]
    assert stored.items[2].auto_allowed is True
    assert row["payload"]["pause_group"] == row["group_id"] == service.get_pending(CONV).group_id


def test_a_pause_an_old_pod_wrote_reads_back_with_all_its_calls_from_items(db):
    db.insert(CONV)
    items = _main_items(0, 1)
    _old_pod_upsert(db, items, {"carried_ids": []})

    pause = ConversationCheckpointService().get_pending(CONV)

    assert [item.model_dump(mode="json") for item in pause.items] == items
    assert (pause.group_id, pause.decisions, pause.decision_ids) == (None, {}, {})
    assert pause.payload == {"carried_ids": []}


def test_an_old_pod_upsert_over_a_new_form_pause_reads_its_items_and_resumes_without_the_stale_group(db):
    service = _two_shown_pause(db)
    _decide("thought_0", "allow")
    items = _main_items(5)
    _old_pod_upsert(db, items, {"carried_ids": []})
    assert _raw_row(db)["group_id"] is not None  # the stale group stays on the row

    pause = service.get_pending(CONV)
    assert [item.model_dump(mode="json") for item in pause.items] == items
    assert (pause.group_id, pause.decisions) == (None, {})

    consumed = service.consume(CONV, lambda record: applied_decisions(record.items, {"thought_5": "allow"}))

    assert [item.model_dump(mode="json") for item in consumed.items] == items
    assert _states(db) == {"thought_0": "approved", "thought_1": "pending"}
    assert all(row["consumed_at"] is None for row in db.decision_rows(CONV))


def test_a_pause_reusing_a_thought_id_of_an_orphaned_pending_row_ends_the_orphan(db):
    service = _two_shown_pause(db)
    # An old pod deleted the row: the group's rows stay pending with no pause.
    db.connection.execute(text("DELETE FROM conversation_pending_tool_calls WHERE conversation_id = :c"), {"c": CONV})

    service.write_pause(CONV, _stored(items=[_item(0)]))

    rows = db.decision_rows(CONV)
    group = service.get_pending(CONV).group_id
    assert sorted((row["subject_key"], row["state"], row["group_id"] == group) for row in rows) == [
        ("thought_0", "cancelled", False),
        ("thought_0", "pending", True),
        ("thought_1", "cancelled", False),
    ]


def test_ending_a_conversation_without_a_pause_row_ends_its_orphaned_decisions(db):
    _two_shown_pause(db)
    _decide("thought_0", "allow")
    db.connection.execute(text("DELETE FROM conversation_pending_tool_calls WHERE conversation_id = :c"), {"c": CONV})

    cancelled, _ = _cancel(_conversation())

    assert cancelled is False
    assert _states(db) == {"thought_0": "cancelled", "thought_1": "cancelled"}


# --- /decisions takes only the current new-form pause group; a legacy pause resumes by the legacy route (AR-1) ----


def _decision_service() -> DecisionService:
    register_assistant_decisions()
    return DecisionService(owner_of=lambda _conversation_id: "u", assistant_name=lambda _assistant_id: "A")


def _decide_by_route(decision_id: str):
    """``service.decide`` as ``POST /v1/conversations/{id}/decisions`` calls it, after ``resolve``."""
    service = _decision_service()
    return service.decide(service.resolve(decision_id), "allow", "u")


def _open_ids(conversation_id: str = CONV) -> list[str]:
    """The ids ``/events`` shows the owner as open."""
    reader = SimpleNamespace(id="u")
    return [item.item_id for item in _decision_service().open_items(SimpleNamespace(id=conversation_id), reader).items]


def _old_pod_turn_start(db) -> None:
    """A pod of the previous release starting a turn: it deletes the pause row and leaves the decision rows alone."""
    db.connection.execute(text("DELETE FROM conversation_pending_tool_calls WHERE conversation_id = :c"), {"c": CONV})


class _LegacyResumeHandler(ToolCallResumeMixin):
    """The handler behind main's ``POST /v1/assistants/{id}/model/tool-call/resume``: the real ``resume_tool_call``
    and the real consume; the hook records what it got instead of running the turn."""

    supports_tool_call_resume = True

    def __init__(self) -> None:
        self.assistant = SimpleNamespace(id="a", project="p")
        self.user = SimpleNamespace(as_user_model=lambda: None)
        self.request_uuid = "r"
        self.resumed: list = []

    def handle_tool_call_resume(self, request, conversation, pending, raw_request):
        self.resumed.append(pending)
        return "streamed"


def _legacy_resume(decisions: list[tuple[str, str]]) -> _LegacyResumeHandler:
    handler = _LegacyResumeHandler()
    request = ToolCallResumeRequest(
        conversation_id=CONV, decisions=[{"thought_id": tid, "action": act} for tid, act in decisions]
    )
    with (
        patch.object(ToolCallResumeMixin, "_authorize_tool_call_resume", return_value=_conversation()),
        patch.object(tool_call_resume_module, "request_summary_manager"),
    ):
        handler.resume_tool_call(request, MagicMock())
    return handler


def test_decisions_takes_an_item_of_the_current_new_form_pause_group(db):
    _two_shown_pause(db)
    decision_id = ConversationCheckpointService().get_pending(CONV).decision_ids["thought_0"]

    outcome = _decide_by_route(decision_id)

    assert outcome.item.state == "approved"
    assert _states(db) == {"thought_0": "approved", "thought_1": "pending"}


def test_decisions_refuses_an_item_when_the_conversation_has_no_pause_and_a_new_turn_ends_the_orphans(db):
    # AC5: an old pod deleted the row; the group's rows stay pending with no pause (orphans).
    _two_shown_pause(db)
    ids = ConversationCheckpointService().get_pending(CONV).decision_ids
    _old_pod_turn_start(db)

    with pytest.raises(DecisionNotPending):
        _decide_by_route(ids["thought_0"])
    assert _states(db) == {"thought_0": "pending", "thought_1": "pending"}

    _cancel(_conversation())  # a new pod starts a turn: take_pause ends the orphans

    assert _open_ids() == []
    assert _states(db) == {"thought_0": "cancelled", "thought_1": "cancelled"}


def test_decisions_refuses_an_item_of_a_stale_group_under_a_legacy_pause(db):
    # An old pod upserted over a new-form pause: the row keeps the stale group_id but is legacy.
    _two_shown_pause(db)
    decision_id = ConversationCheckpointService().get_pending(CONV).decision_ids["thought_0"]
    _old_pod_upsert(db, _main_items(5), {"carried_ids": []})

    with pytest.raises(DecisionNotPending):
        _decide_by_route(decision_id)
    assert _states(db) == {"thought_0": "pending", "thought_1": "pending"}


def test_decisions_refuses_an_item_of_an_older_group_than_the_current_pause(db):
    _two_shown_pause(db)
    old_id = ConversationCheckpointService().get_pending(CONV).decision_ids["thought_0"]
    _old_pod_turn_start(db)
    # The orphan survives a raw insert of a new-form pause row under another group (no write_pause cleanup).
    db.connection.execute(
        text(
            "INSERT INTO conversation_pending_tool_calls "
            "(conversation_id, group_id, root_assistant_id, history_index, original_user_message, items, thoughts, "
            "payload) VALUES (:c, 'g-new', 'a', 1, 'go', '[]'::jsonb, '[]'::jsonb, "
            "'{\"pause_group\": \"g-new\"}'::jsonb)"
        ),
        {"c": CONV},
    )

    with pytest.raises(DecisionNotPending):
        _decide_by_route(old_id)
    assert _states(db) == {"thought_0": "pending", "thought_1": "pending"}


def test_an_items_only_pause_an_old_pod_wrote_resumes_by_the_legacy_route_and_never_by_decisions(db):
    # AC15, a rolling deploy: a new pod paused (decision rows), an old pod's turn start deleted the row and its turn
    # paused again, writing an items-only row (group_id NULL, no marker), as main writes it.
    _two_shown_pause(db)
    orphan_id = ConversationCheckpointService().get_pending(CONV).decision_ids["thought_0"]
    _old_pod_turn_start(db)
    rows_before = db.decision_rows(CONV)
    items = _main_items(5, 6)
    _old_pod_upsert(db, items, {"carried_ids": []})
    assert _raw_row(db)["group_id"] is None and "pause_group" not in _raw_row(db)["payload"]

    pause = ConversationCheckpointService().get_pending(CONV)
    assert [item.model_dump(mode="json") for item in pause.items] == items
    assert (pause.group_id, pause.decisions, pause.decision_ids) == (None, {}, {})

    with pytest.raises(DecisionNotPending):
        _decide_by_route(orphan_id)

    handler = _legacy_resume([("thought_5", "allow"), ("thought_6", "deny")])

    [pending] = handler.resumed
    assert [(d.item.thought_id, d.action) for d in pending.decisions] == [("thought_5", "allow"), ("thought_6", "deny")]
    assert db.pending_row(CONV) is None
    assert db.decision_rows(CONV) == rows_before  # the legacy pause wrote, settled and consumed no decision row

    _cancel(_conversation())  # the next message

    assert [row["state"] for row in db.decision_rows(CONV) if row["state"] == "pending"] == []
    assert _open_ids() == []


# --- orphaned assistant decisions: the open read leaves them out and the owner's feed closes them (P7) -------------


def _minion_row(db) -> None:
    """A pending decision of another source, with no pause: never an orphan."""
    db.connection.execute(
        text(
            "INSERT INTO conversation_decisions (id, conversation_id, group_id, source, action, subject, subject_key, "
            "state, created_at) VALUES ('m-1', :c, 'g-minion', 'codeminion', 'git_push', '{}'::jsonb, 'm-1', "
            "'pending', timezone('UTC', now()))"
        ),
        {"c": CONV},
    )


def test_open_for_leaves_out_assistant_rows_without_a_current_new_form_pause_and_reports_them(db):
    _two_shown_pause(db)
    ids = ConversationCheckpointService().get_pending(CONV).decision_ids
    _minion_row(db)

    current = ConversationDecisionRepository().open_for(CONV)
    assert sorted(row.id for row in current.rows) == sorted([*ids.values(), "m-1"])
    assert (current.extra.legacy_pause_with_calls, current.extra.orphans) == (False, False)

    _old_pod_turn_start(db)
    orphaned = ConversationDecisionRepository().open_for(CONV)

    assert [row.id for row in orphaned.rows] == ["m-1"]
    assert (orphaned.extra.legacy_pause_with_calls, orphaned.extra.orphans) == (None, True)


def test_open_items_closes_the_orphans_once_wakes_the_feed_and_reports_them_closed(db, monkeypatch):
    _two_shown_pause(db)
    ids = ConversationCheckpointService().get_pending(CONV).decision_ids
    _old_pod_turn_start(db)
    marked: list[list[str]] = []
    real_mark_changed = pause_repository_module.mark_changed

    def spy(session, rows):
        marked.append(sorted(row.id for row in rows))
        real_mark_changed(session, rows)

    monkeypatch.setattr(pause_repository_module, "mark_changed", spy)

    assert _open_ids() == []
    assert _states(db) == {"thought_0": "cancelled", "thought_1": "cancelled"}
    assert {row["decided_by"] for row in db.decision_rows(CONV)} == {"pause-cancelled"}
    assert marked == [sorted(ids.values())]
    closed = _decision_service().closed_since(SimpleNamespace(id=CONV), SimpleNamespace(id="u"), set(ids.values()))
    assert sorted((item.item_id, item.state) for item in closed) == sorted(
        (item_id, "closed") for item_id in ids.values()
    )

    assert _open_ids() == []
    assert marked == [sorted(ids.values())]  # the second read finds no orphan and writes nothing


def test_a_legacy_pause_over_a_stale_group_is_promoted_first_and_its_new_rows_stay_open(db):
    _two_shown_pause(db)
    stale = set(ConversationCheckpointService().get_pending(CONV).decision_ids.values())
    _old_pod_upsert(db, _main_items(5), {"carried_ids": []})
    assert ConversationDecisionRepository().open_for(CONV).extra.orphans is True

    ids = _open_ids()

    assert len(ids) == 1 and not set(ids) & stale
    group = ConversationCheckpointService().get_pending(CONV).group_id
    assert sorted((row["subject_key"], row["state"], row["group_id"] == group) for row in db.decision_rows(CONV)) == [
        ("thought_0", "cancelled", False),
        ("thought_1", "cancelled", False),
        ("thought_5", "pending", True),
    ]


def test_a_pause_written_between_the_read_and_the_close_keeps_its_rows(db):
    _two_shown_pause(db)
    _old_pod_turn_start(db)
    service = ConversationCheckpointService()

    def pause_then_close(conversation_id: str) -> None:
        # Another pod pauses the conversation after the first read saw orphans and before the close.
        service.write_pause(conversation_id, _stored(items=[_item(7)]))
        ConversationPauseRepository().end_orphans(conversation_id)

    register_assistant_decisions()
    decision_service = DecisionService(
        owner_of=lambda _conversation_id: "u", assistant_name=lambda _assistant_id: "A", end_orphans=pause_then_close
    )

    opened = decision_service.open_items(SimpleNamespace(id=CONV), SimpleNamespace(id="u"))

    live = service.get_pending(CONV)
    assert [item.item_id for item in opened.items] == [live.decision_ids["thought_7"]]
    assert _states(db) == {"thought_0": "cancelled", "thought_1": "cancelled", "thought_7": "pending"}


# --- a legacy pause is promoted to the new form when the owner's feed reads it (thread 5) -------------------------


def test_a_legacy_pause_shows_in_open_items_and_can_be_decided_once(db):
    db.insert(CONV)
    _old_pod_upsert(db, _main_items(0, 1), {"carried_ids": []})
    assert db.decision_rows(CONV) == []

    ids = _open_ids()

    assert len(ids) == 2
    assert _states(db) == {"thought_0": "pending", "thought_1": "pending"}
    assert _open_ids() == ids  # a second read finds the group and promotes nothing
    first = _decide_by_route(ids[0])
    assert first.item.state == "approved"
    assert sorted(_states(db).values()) == ["approved", "pending"]
    with pytest.raises(DecisionNotPending):
        _decision_service().decide(_decision_service().resolve(ids[0]), "deny", "u")


def test_a_second_promote_changes_nothing(db):
    db.insert(CONV)
    _old_pod_upsert(db, _main_items(0), {"carried_ids": []})
    service = ConversationCheckpointService()

    assert service.promote_legacy(CONV) is True
    rows, row = db.decision_rows(CONV), _raw_row(db)

    assert service.promote_legacy(CONV) is False
    assert (db.decision_rows(CONV), _raw_row(db)) == (rows, row)
    assert row["payload"]["pause_group"] == row["group_id"]


def test_a_conversation_without_a_pause_promotes_and_lists_nothing(db):
    db.insert(CONV)

    assert _open_ids() == []
    assert ConversationCheckpointService().promote_legacy(CONV) is False
    assert db.decision_rows(CONV) == []


def test_reading_a_new_form_pause_sends_one_statement(db):
    _two_shown_pause(db)
    statements: list[str] = []

    def record(conn, cursor, statement, *args):  # noqa: ARG001
        statements.append(statement)

    event.listen(db.engine, "before_cursor_execute", record)
    try:
        ids = _open_ids()
    finally:
        event.remove(db.engine, "before_cursor_execute", record)

    assert len(ids) == 2
    assert len(statements) == 1, statements


def test_a_conversation_without_a_pause_row_promotes_nothing(db):
    _two_shown_pause(db)
    db.connection.execute(text("DELETE FROM conversation_pending_tool_calls WHERE conversation_id = :c"), {"c": CONV})
    rows = db.decision_rows(CONV)
    assert sorted(row["state"] for row in rows) == ["pending", "pending"]

    assert ConversationCheckpointService().promote_legacy(CONV) is False
    assert db.decision_rows(CONV) == rows


def test_reading_a_promoted_legacy_pause_again_sends_one_statement(db):
    db.insert(CONV)
    _old_pod_upsert(db, _main_items(0, 1), {"carried_ids": []})
    assert len(_open_ids()) == 2  # the first read promotes it
    statements: list[str] = []

    def record(conn, cursor, statement, *args):  # noqa: ARG001
        statements.append(statement)

    event.listen(db.engine, "before_cursor_execute", record)
    try:
        ids = _open_ids()
    finally:
        event.remove(db.engine, "before_cursor_execute", record)

    assert len(ids) == 2
    assert len(statements) == 1, statements
