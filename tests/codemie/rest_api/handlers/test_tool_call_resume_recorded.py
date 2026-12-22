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

"""The two decision sources of a resume: the body (the public route) and the recorded rows (``recorded=True``).

``resume_tool_call`` runs on a minimal mixin host; the request summary is replaced, and
``ConversationCheckpointService.consume`` is a store that locks, validates and takes the row as the SQL does, so the
check runs inside the consume. ``validate``'s return (the actions a resume settles the rows with) is kept.
"""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
from typing import Optional
from unittest.mock import MagicMock, patch

import pytest

from codemie.agents.tool_confirmation.models import DecisionItem, StoredPendingToolCall, ToolCallPendingEvent
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.handlers import tool_call_resume
from codemie.rest_api.handlers.tool_call_resume import ToolCallResumeMixin
from codemie.rest_api.models.assistant import ToolCallDecision, ToolCallResumeRequest
from codemie.rest_api.routers.assistant import execution
from codemie.service.conversation_checkpoint_service import ConsumedPause, ConversationCheckpointService

CONV_ID = "conv_1"
ASSISTANT_ID = "asst_1"
_RESUME = "codemie.rest_api.handlers.tool_call_resume"


class PauseStore:
    """The pending row; ``consume`` validates it under the lock and takes it only when validation passes."""

    def __init__(self, row: Optional[StoredPendingToolCall]):
        self.row = row
        self.applied: list | None = None

    def consume(self, conversation_id, validate, taken=None):
        if self.row is None:
            return None
        self.applied = validate(self.row.model_copy(deep=True))
        row, self.row = self.row, None
        if taken is not None:
            taken.read = row
        return row


class Host(ToolCallResumeMixin):
    supports_tool_call_resume = True

    def __init__(self, authorize_error: Exception | None = None):
        self.assistant = MagicMock(id=ASSISTANT_ID, project="proj")
        self.user = MagicMock()
        self.request_uuid = "req_1"
        self.consumed: list = []
        self.authorized = 0
        self._authorize_error = authorize_error

    def _authorize_tool_call_resume(self, request):
        self.authorized += 1
        if self._authorize_error is not None:
            raise self._authorize_error
        return MagicMock()

    def handle_tool_call_resume(self, request, conversation, pending, raw_request):
        self.consumed.append(pending)
        return MagicMock()


def _item(index: int, ids: list[str], auto_allowed: bool = False) -> DecisionItem:
    return DecisionItem(
        thought_id=f"thought_{index}",
        tool_call_id=ids[index],
        location_key="",
        checkpoint_ns="agent:1|post_model_hook:1",
        event=ToolCallPendingEvent(
            pending_tool_call_id=ids[index],
            tool_name="write_file",
            tool_args={"path": f"f{index}"},
            all_tool_call_ids=ids,
        ),
        auto_allowed=auto_allowed,
    )


def _record(
    items: int = 2, auto: tuple[int, ...] = (), decisions: dict | None = None, root: str = ASSISTANT_ID
) -> StoredPendingToolCall:
    ids = [f"call_{index}" for index in range(items)]
    return StoredPendingToolCall(
        items=[_item(index, ids, auto_allowed=index in auto) for index in range(items)],
        root_assistant_id=root,
        history_index=0,
        original_user_message="please write",
        thoughts=[],
        payload={"carried_ids": []},
        decisions=decisions or {},
    )


@pytest.fixture
def resume():
    """Runs a resume against ``row``; returns (host, store, error-or-None)."""

    def run(row: StoredPendingToolCall, *, recorded: bool = False, host: Host | None = None, **body):
        store = PauseStore(row)
        host = host or Host()
        request = ToolCallResumeRequest(conversation_id=CONV_ID, **body)
        with (
            patch(f"{_RESUME}.request_summary_manager.create_request_summary"),
            patch(f"{_RESUME}._cancel_stale_steps"),
            patch.object(ConversationCheckpointService, "consume", side_effect=store.consume),
        ):
            try:
                if recorded:
                    host.resume_tool_call(request, MagicMock(), recorded=True)
                else:
                    host.resume_tool_call(request, MagicMock())
            except ExtendedHTTPException as error:
                return host, store, error
        return host, store, None

    return run


def _pairs(decisions) -> list[tuple[str, str]]:
    return [(d.item.thought_id, d.action) for d in decisions]


# --- recorded=True: the decisions come from the rows -------------------------------------------------------------


def test_a_recorded_resume_applies_the_decisions_read_from_the_rows_inside_the_consume(resume):
    row = _record(items=3, auto=(1,), decisions={"thought_0": "deny", "thought_2": "allow"})

    host, store, error = resume(row, recorded=True)

    assert error is None and store.row is None
    (pending,) = host.consumed
    assert _pairs(pending.decisions) == [("thought_0", "deny"), ("thought_1", "allow"), ("thought_2", "allow")]
    assert _pairs(store.applied) == _pairs(pending.decisions)


def test_a_recorded_resume_ignores_decisions_on_the_request(resume):
    row = _record(items=1, decisions={"thought_0": "deny"})

    host, store, error = resume(row, recorded=True, action="allow")

    assert error is None
    (pending,) = host.consumed
    assert _pairs(pending.decisions) == [("thought_0", "deny")]


@pytest.mark.parametrize("decisions", [{}, {"thought_0": "allow"}], ids=["empty", "incomplete"])
def test_a_recorded_resume_of_an_incomplete_group_gives_409_and_keeps_the_row(resume, decisions):
    row = _record(items=2, decisions=decisions)
    before = row.model_dump()

    host, store, error = resume(row, recorded=True)

    assert error is not None and error.code == 409
    assert store.row is not None and store.row.model_dump() == before
    assert host.consumed == []


def test_a_recorded_resume_of_another_root_assistant_gives_409_and_keeps_the_row(resume):
    """AC18: the decision's assistant must be the pause's root."""
    row = _record(items=1, decisions={"thought_0": "allow"}, root="other_root")

    host, store, error = resume(row, recorded=True)

    assert error is not None and error.code == 409
    assert error.message == tool_call_resume.OTHER_ROOT_ASSISTANT_MESSAGE
    assert store.row is not None and host.consumed == []


def test_a_recorded_resume_is_authorised_before_the_consume(resume):
    denied = ExtendedHTTPException(code=403, message="denied")
    host = Host(authorize_error=denied)
    row = _record(items=1, decisions={"thought_0": "allow"})

    _, store, error = resume(row, recorded=True, host=host)

    assert error is denied
    assert host.authorized == 1 and store.row is not None and host.consumed == []


# --- the public resume: the decisions come from the body ---------------------------------------------------------


def test_a_public_resume_with_an_empty_body_gives_422_before_the_consume(resume):
    row = _record(items=1, decisions={"thought_0": "allow"})

    host, store, error = resume(row)

    assert error is not None and error.code == 422
    assert store.row is not None and store.applied is None and host.consumed == []


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"action": "deny"}, [("thought_0", "deny")]),
        ({"decisions": [ToolCallDecision(thought_id="thought_0", action="allow")]}, [("thought_0", "allow")]),
    ],
    ids=["action-disagrees", "decisions-agree"],
)
def test_a_public_resume_applies_the_body_even_when_decisions_are_recorded(resume, body, expected):
    """AC20: the body wins; the rows are settled with its actions (``consume_group`` cancels a disagreeing one)."""
    row = _record(items=1, decisions={"thought_0": "allow"})

    host, store, error = resume(row, **body)

    assert error is None and store.row is None
    (pending,) = host.consumed
    assert _pairs(pending.decisions) == expected
    assert _pairs(store.applied) == expected


def test_the_resume_does_not_run_the_chat_gate():
    """The run-path gate is off the resume (main's route); only the access checks and the pause guard it."""
    assert not hasattr(tool_call_resume, "ensure_runs")


# --- a recorded resume whose startup fails puts the pause back (AC1-AC3, AC15) ----------------------------------


class _Fail(Exception):
    pass


def _run_route(*, recorded: bool = True, resume_error: Exception | None = None, **patches):
    """``_ask_assistant_resume`` over a handler whose hook outcome is set; returns (result-or-error, restore mock)."""
    handler = MagicMock()

    def hook(*_args, consumed=None, **_kwargs):
        if consumed is not None:
            consumed.conversation_id, consumed.read = CONV_ID, MagicMock()
        if resume_error is not None:
            raise resume_error
        return MagicMock(), MagicMock()

    handler.resume_tool_call.side_effect = hook
    request = ToolCallResumeRequest(conversation_id=CONV_ID)
    entries = {
        "codemie.rest_api.handlers.assistant_handlers.get_request_handler": {"return_value": handler},
        f"{execution.__name__}._effective_hide_tool_outputs": {"return_value": False},
        f"{execution.__name__}._record_hide_decision": {},
        "codemie.rest_api.sse_adapter.strip_response": {},
        **patches,
    }
    with ExitStack() as stack:
        mocks = {name: stack.enter_context(patch(name, **kwargs)) for name, kwargs in entries.items()}
        restore = stack.enter_context(patch.object(ConversationCheckpointService, "restore", return_value=True))
        try:
            result = execution._ask_assistant_resume(
                MagicMock(), MagicMock(), request, MagicMock(), MagicMock(), recorded=recorded
            )
        except BaseException as error:  # noqa: BLE001 - the test reads which error got out
            return error, restore, mocks
        return result, restore, mocks


def test_a_failing_hook_restores_the_pause_and_the_original_error_propagates():
    error, restore, _ = _run_route(resume_error=_Fail("hook"))

    assert isinstance(error, _Fail)
    restore.assert_called_once()
    assert restore.call_args.args[0].conversation_id == CONV_ID


@pytest.mark.parametrize("failing", ["_effective_hide_tool_outputs", "_record_hide_decision", "strip_response"])
def test_a_failure_after_the_hook_restores_the_pause(failing):
    module = "codemie.rest_api.sse_adapter" if failing == "strip_response" else execution.__name__
    target = f"{module}.{failing}"
    patches = {target: {"side_effect": _Fail(failing)}}
    if failing == "strip_response":
        patches[f"{execution.__name__}._effective_hide_tool_outputs"] = {"return_value": True}

    error, restore, _ = _run_route(**patches)

    assert isinstance(error, _Fail)
    restore.assert_called_once()


def test_a_cancelled_startup_does_not_restore():
    error, restore, _ = _run_route(resume_error=asyncio.CancelledError())

    assert isinstance(error, asyncio.CancelledError)
    restore.assert_not_called()


def test_a_successful_startup_does_not_restore():
    _, restore, _ = _run_route()

    restore.assert_not_called()


def test_the_public_route_never_restores():
    error, restore, _ = _run_route(recorded=False, resume_error=_Fail("hook"))

    assert isinstance(error, _Fail)
    restore.assert_not_called()


def test_a_failure_that_consumed_nothing_restores_nothing():
    handler = MagicMock()
    handler.resume_tool_call.side_effect = ExtendedHTTPException(code=409, message="no")
    with (
        patch("codemie.rest_api.handlers.assistant_handlers.get_request_handler", return_value=handler),
        patch.object(ConversationCheckpointService, "restore") as restore,
        pytest.raises(ExtendedHTTPException),
    ):
        execution._ask_assistant_resume(
            MagicMock(),
            MagicMock(),
            ToolCallResumeRequest(conversation_id=CONV_ID),
            MagicMock(),
            MagicMock(),
            recorded=True,
        )

    restore.assert_not_called()


def test_a_failing_restore_is_logged_and_does_not_hide_the_original_error():
    handler = MagicMock()

    def fail(*_args, consumed=None, **_kwargs):
        consumed.conversation_id, consumed.read = CONV_ID, MagicMock()
        raise _Fail("hook")

    handler.resume_tool_call.side_effect = fail
    with (
        patch("codemie.rest_api.handlers.assistant_handlers.get_request_handler", return_value=handler),
        patch.object(ConversationCheckpointService, "restore", side_effect=RuntimeError("db down")),
        patch.object(execution.logger, "exception") as log,
        pytest.raises(_Fail),
    ):
        execution._ask_assistant_resume(
            MagicMock(),
            MagicMock(),
            ToolCallResumeRequest(conversation_id=CONV_ID),
            MagicMock(),
            MagicMock(),
            recorded=True,
        )

    log.assert_called_once()


def test_the_handler_fills_the_holder_as_soon_as_the_consume_returns():
    row = _record(items=1, decisions={"thought_0": "allow"})
    holder = ConsumedPause()
    host = Host()
    host.handle_tool_call_resume = MagicMock(side_effect=_Fail("hook"))
    request = ToolCallResumeRequest(conversation_id=CONV_ID)
    store = PauseStore(row)
    with (
        patch(f"{_RESUME}.request_summary_manager.create_request_summary"),
        patch.object(ConversationCheckpointService, "consume", side_effect=store.consume),
        pytest.raises(_Fail),
    ):
        host.resume_tool_call(request, MagicMock(), recorded=True, consumed=holder)

    assert holder.read is row
