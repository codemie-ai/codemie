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

"""A resume whose startup failed puts its pause back (AC4): the pause row and the group rows the consume used.

Live only (TEST_LOCAL_PG_URL or HOSTED_TEST_DATABASE_URL); every test runs on a throwaway schema.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

import codemie.repository.conversation_pause_repository as pause_repository_module
from codemie.agents.tool_confirmation.models import DecisionItem, StoredPendingToolCall, ToolCallPendingEvent
from codemie.repository.conversation_decision_repository import ConversationDecisionRepository
from codemie.repository.conversation_pause_repository import ConversationPauseRepository
from codemie.rest_api.models.conversation_decision import DecisionState
from codemie.service.conversation_checkpoint_service import ConsumedPause, ConversationCheckpointService
from tests.codemie.service.pg_conversations import live, pg_conversations

pytestmark = live

CONV = "conv-restore"
CHECKPOINT = {"checkpoint_id": "c1", "checkpoint": "cp", "metadata": "m"}


@pytest.fixture
def db():
    with pg_conversations() as conversations:
        yield conversations


def _item(index: int) -> DecisionItem:
    return DecisionItem(
        thought_id=f"thought_{index}",
        tool_call_id=f"call_{index}",
        location_key="",
        checkpoint_ns="post_model_hook:1",
        event=ToolCallPendingEvent(pending_tool_call_id=f"call_{index}", tool_name="write", tool_args={}),
    )


def _stored() -> StoredPendingToolCall:
    return StoredPendingToolCall(
        items=[_item(0), _item(1)],
        root_assistant_id="a",
        history_index=1,
        original_user_message="go",
        thoughts=[{"id": "thought_0", "interrupted": True}],
        payload={"carried_ids": ["c1"]},
    )


def _pause(db) -> ConversationCheckpointService:
    db.insert(CONV)
    service = ConversationCheckpointService()
    service.write_pause(CONV, _stored())
    ConversationPauseRepository().put_checkpoint(CONV, "s:1", CHECKPOINT)
    return service


def _decide(thought_id: str, state: str) -> str:
    pause = ConversationCheckpointService().get_pending(CONV)
    decision_id = pause.decision_ids[thought_id]
    ConversationDecisionRepository().decide(decision_id, state, "u")
    return decision_id


def _marks(db) -> dict[str, tuple]:
    return {row["subject_key"]: (row["state"], row["consumed_by"]) for row in db.decision_rows(CONV)}


def _consume(service: ConversationCheckpointService) -> ConsumedPause:
    taken = ConsumedPause()
    assert service.consume(CONV, lambda _record: None, taken=taken) is not None
    return taken


def test_a_restore_brings_back_the_pause_row_and_the_unused_group(db):
    service = _pause(db)
    before = db.pending_row(CONV)
    _decide("thought_0", DecisionState.DENIED)
    _decide("thought_1", DecisionState.APPROVED)
    taken = _consume(service)
    assert db.pending_row(CONV) is None
    assert _marks(db)["thought_1"] == ("consumed", "tool-call-resume")

    assert service.restore(taken) is True

    assert db.pending_row(CONV) == before
    assert _marks(db) == {"thought_0": ("denied", None), "thought_1": ("approved", None)}
    assert all(row["consumed_at"] is None for row in db.decision_rows(CONV))


def test_a_restored_pause_resumes_again_with_its_recorded_decisions(db):
    service = _pause(db)
    _decide("thought_0", DecisionState.APPROVED)
    _decide("thought_1", DecisionState.APPROVED)
    service.restore(_consume(service))

    record = service.consume(CONV, lambda _record: None)

    assert record is not None and record.decisions == {"thought_0": "allow", "thought_1": "allow"}


def test_a_group_row_used_before_the_consume_stays_used(db):
    service = _pause(db)
    first = _decide("thought_0", DecisionState.APPROVED)
    _decide("thought_1", DecisionState.APPROVED)
    assert ConversationDecisionRepository().consume(first, "someone-else") is True
    taken = _consume(service)

    service.restore(taken)

    assert _marks(db) == {"thought_0": ("consumed", "someone-else"), "thought_1": ("approved", None)}


def test_nothing_is_written_when_a_new_pause_row_exists(db):
    service = _pause(db)
    _decide("thought_0", DecisionState.APPROVED)
    _decide("thought_1", DecisionState.APPROVED)
    taken = _consume(service)
    service.write_pause(CONV, _stored())
    new_row = db.pending_row(CONV)

    assert service.restore(taken) is False

    assert db.pending_row(CONV) == new_row
    rows = db.decision_rows(CONV)
    assert sorted((row["state"], row["consumed_by"]) for row in rows) == [
        ("consumed", "tool-call-resume"),
        ("consumed", "tool-call-resume"),
        ("pending", None),
        ("pending", None),
    ]


def test_nothing_is_restored_and_a_line_is_logged_when_the_checkpoint_rows_are_gone(db):
    service = _pause(db)
    _decide("thought_0", DecisionState.APPROVED)
    _decide("thought_1", DecisionState.APPROVED)
    taken = _consume(service)
    ConversationPauseRepository().delete_checkpoints(CONV)

    with patch.object(pause_repository_module, "logger") as log:
        assert service.restore(taken) is False

    assert db.pending_row(CONV) is None
    assert {value[0] for value in _marks(db).values()} == {"consumed"}
    log.warning.assert_called_once()


def test_restoring_nothing_consumed_is_a_no_op(db):
    _pause(db)

    assert ConversationCheckpointService().restore(ConsumedPause()) is False
