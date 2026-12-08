# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

from unittest.mock import patch

import pytest

from codemie.core.tool_step_states import cancel_waiting_steps
from codemie.agents.tool_confirmation.models import (
    DecisionItem,
    StoredPendingToolCall,
    ToolCallPendingEvent,
    applied_decisions,
)
from codemie.chains.base import Thought
from codemie.core.tool_step_states import CANCELLED_MESSAGE
from codemie.rest_api.models.conversation import Conversation, GeneratedMessage
from codemie.repository.conversation_pause_repository import PauseRead
from codemie.rest_api.models.conversation_decision import DecisionState
from codemie.service.conversation_checkpoint_service import ConversationCheckpointService

_REPOSITORY = "codemie.service.conversation_checkpoint_service.ConversationPauseRepository"


@pytest.fixture
def svc():
    return ConversationCheckpointService()


def _stored() -> StoredPendingToolCall:
    item = DecisionItem(
        thought_id="t0",
        tool_call_id="call_0",
        location_key="",
        checkpoint_ns="ns",
        event=ToolCallPendingEvent(pending_tool_call_id="call_0", tool_name="w", tool_args={}),
    )
    return StoredPendingToolCall(
        items=[item],
        root_assistant_id="a",
        history_index=1,
        original_user_message="go",
        thoughts=[{"id": "t0", "interrupted": True}],
        payload={"carried_ids": []},
    )


def _conversation(index: int) -> Conversation:
    return Conversation(
        id="conv_1",
        conversation_id="conv_1",
        user_id="u",
        history=[
            GeneratedMessage(
                role="Assistant", message="", history_index=index, thoughts=[Thought(id="w", interrupted=True)]
            ),
            GeneratedMessage(
                role="Assistant", message="", history_index=index + 1, thoughts=[Thought(id="x", interrupted=True)]
            ),
        ],
    )


def test_cancel_pause_with_nothing_pending_and_nothing_waiting_writes_nothing(svc):
    conversation = Conversation(
        id="conv_1",
        conversation_id="conv_1",
        user_id="u",
        history=[GeneratedMessage(role="Assistant", message="", history_index=0, thoughts=[Thought(id="done")])],
    )
    with patch(_REPOSITORY) as repository, patch.object(Conversation, "update") as update:
        repository.return_value.take_pause.return_value = None
        cancelled = svc.cancel_pause(conversation)
    assert cancelled is False
    repository.return_value.take_pause.assert_called_once_with("conv_1")
    update.assert_not_called()


# --- the pure step helper ----------------------------------------------------------------------------------


def _step(step_id: str, children=None, **fields) -> dict:
    return {"id": step_id, "interrupted": False, "children": children or [], **fields}


def test_cancel_waiting_steps_cancels_only_waiting_steps_at_any_depth():
    thoughts = [
        _step("a", [_step("b", interrupted=True, message=None)]),
        _step("done", message="result"),
        _step("top", interrupted=True),
    ]

    cancel_waiting_steps(thoughts)

    nested = thoughts[0]["children"][0]
    assert (nested["interrupted"], nested["aborted"], nested["in_progress"], nested["message"]) == (
        False,
        True,
        False,
        CANCELLED_MESSAGE,
    )
    assert thoughts[1] == _step("done", message="result")
    assert thoughts[2]["message"] == CANCELLED_MESSAGE


# --- the pause as decision rows (one group per pause) ----------------------------------------------------------


def _two_shown() -> dict:
    record = _stored()
    second = record.items[0].model_copy(update={"thought_id": "t1", "tool_call_id": "call_1"})
    auto = record.items[0].model_copy(update={"thought_id": "t2", "tool_call_id": "call_2", "auto_allowed": True})
    record.items = [record.items[0], second, auto]
    return record.model_dump(mode="json")


def _written(svc, record: StoredPendingToolCall) -> tuple[dict, list]:
    """``write_pause`` over a fake repository: the pause row and the decision rows it was handed."""
    with patch(_REPOSITORY) as repository:
        svc.write_pause("conv_1", record)
    ((conversation_id, pause, rows), _) = repository.return_value.write_pause.call_args
    assert conversation_id == "conv_1"
    return pause, rows


def test_write_pause_makes_one_pending_row_per_shown_call_under_a_new_group(svc):
    record = StoredPendingToolCall.model_validate({**_two_shown(), "access": {"t0": "read", "t1": "write"}})

    pause, rows = _written(svc, record)

    assert [row.subject_key for row in rows] == ["t0", "t1"]
    assert {row.group_id for row in rows} == {pause["group_id"]}
    assert all(row.state == DecisionState.PENDING and row.source == "assistant" for row in rows)
    assert [row.access for row in rows] == ["read", "write"]
    assert rows[0].turn_index == 1 and rows[0].assistant_id == "a" and rows[0].action == "w"
    assert rows[0].ref("card")["pending_tool_call_id"] == "call_0"
    assert rows[0].ref("continuation") is None  # the server resumes the pause itself (on_group_complete)
    [auto] = pause["payload"]["auto_items"]
    assert (auto["position"], auto["item"]["thought_id"]) == (2, "t2")
    assert pause["payload"]["carried_ids"] == []
    assert pause["payload"]["pause_group"] == pause["group_id"]
    assert pause["items"] == record.model_dump(mode="json")["items"]


def test_get_pending_puts_the_calls_back_in_order_with_their_recorded_decisions(svc):
    record = StoredPendingToolCall.model_validate({**_two_shown(), "access": {"t0": "read"}})
    pause, rows = _written(svc, record)
    rows[0].id, rows[1].id = "d-0", "d-1"
    rows[1].state = DecisionState.DENIED

    with patch(_REPOSITORY) as repository:
        repository.return_value.get_pending.return_value = PauseRead(
            {**pause, "conversation_id": "conv_1"}, rows, pause["group_id"]
        )
        read = svc.get_pending("conv_1")

    assert [item.thought_id for item in read.items] == ["t0", "t1", "t2"]
    assert read.items[2].auto_allowed is True
    assert read.decisions == {"t1": "deny"}
    assert read.access == {"t0": "read"}
    assert read.decision_ids == {"t0": "d-0", "t1": "d-1"}
    assert read.group_id == pause["group_id"]
    assert read.payload == {"carried_ids": []}
    assert read.model_dump(exclude={"group_id", "decision_ids", "decisions", "access"}) == record.model_dump(
        exclude={"group_id", "decision_ids", "decisions", "access"}
    )


def test_consume_settles_the_calls_the_resume_body_decided(svc):
    record = StoredPendingToolCall.model_validate(_two_shown())
    pause, rows = _written(svc, record)
    settled = {}

    def consume(conversation_id, check, consumed_by):
        settled.update(check(PauseRead(pause, rows, pause["group_id"])))
        return PauseRead(pause, rows, pause["group_id"])

    def validate(read):
        return applied_decisions(read.items, {"t0": "allow", "t1": "deny"})

    with patch(_REPOSITORY) as repository:
        repository.return_value.consume.side_effect = consume
        svc.consume("conv_1", validate)

    assert settled == {"t0": DecisionState.APPROVED, "t1": DecisionState.DENIED}


def test_a_row_without_the_decisions_column_reads_as_no_decisions():
    row = {**_stored().model_dump(mode="json"), "decisions": None}
    assert StoredPendingToolCall.model_validate(row).decisions == {}


def test_recorded_applied_pairs_every_item_with_its_recorded_action():
    row = {**_two_shown(), "decisions": {"t0": "allow", "t1": "deny"}}
    record = StoredPendingToolCall.model_validate(row)
    assert record.decisions_complete() is True
    assert [(a.item.thought_id, a.action) for a in record.recorded_applied()] == [
        ("t0", "allow"),
        ("t1", "deny"),
        ("t2", "allow"),
    ]


def test_recorded_applied_refuses_an_incomplete_set():
    record = StoredPendingToolCall.model_validate({**_two_shown(), "decisions": {"t0": "allow"}})
    assert record.decisions_complete() is False
    with pytest.raises(ValueError):
        record.recorded_applied()


def test_a_legacy_pause_reads_its_calls_from_items_and_ignores_stale_decision_rows(svc):
    record = StoredPendingToolCall.model_validate(_two_shown())
    pause, rows = _written(svc, record)
    legacy = {**pause, "items": _two_shown()["items"][:1], "payload": {"carried_ids": ["c"]}}

    with patch(_REPOSITORY) as repository:
        repository.return_value.get_pending.return_value = PauseRead(legacy, [], None)
        read = svc.get_pending("conv_1")

    assert [item.thought_id for item in read.items] == ["t0"]
    assert (read.group_id, read.decision_ids, read.decisions) == (None, {}, {})
    assert read.payload == {"carried_ids": ["c"]}
