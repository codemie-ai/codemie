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

"""Tests for the history materializer registry and the workflow materializer."""

from unittest.mock import MagicMock, patch

import pytest

from codemie.core.workflow_models import WorkflowExecutionStatusEnum
from codemie.rest_api.models.conversation import Conversation, GeneratedMessage
from codemie.rest_api.models.conversation import ChatRole, HistoryRef
from codemie.service.conversation import history_materializer
from codemie.service.conversation.history_materializer import materialize, reference_kind, register


def _conversation(initial_assistant_id: str | None = None) -> Conversation:
    return Conversation(id="conv-1", conversation_id="conv-1", initial_assistant_id=initial_assistant_id)


def _plain_message(index: int = 0) -> GeneratedMessage:
    return GeneratedMessage(role="User", message=f"msg-{index}", history_index=index)


def _execution_ref(execution_id: str = "exec-1", index: int = 1) -> GeneratedMessage:
    return GeneratedMessage(
        role="Assistant",
        message=None,
        history_index=index,
        workflow_execution_ref=True,
        execution_id=execution_id,
    )


def _mock_execution(
    status: WorkflowExecutionStatusEnum = WorkflowExecutionStatusEnum.SUCCEEDED,
    output: str = "final output",
    thoughts: list | None = None,
) -> MagicMock:
    execution = MagicMock()
    execution.overall_status = status
    execution.output = output
    execution.update_date = None
    execution.date = None
    execution.tokens_usage = None
    return execution


def _mock_state(
    *,
    state_id: str = "state-1",
    name: str = "Find Items Todo",
    output: str | None = None,
    status: WorkflowExecutionStatusEnum = WorkflowExecutionStatusEnum.IN_PROGRESS,
    task: str | None = "Find changes to do in the document.",
    history_index: int | None = 1,
    truncated: bool = False,
):
    state = MagicMock()
    state.id = state_id
    state.name = name
    state.output = output
    state.status = status
    state.task = task
    state.history_index = history_index
    state.truncated = truncated
    return state


@pytest.fixture
def mock_workflow_service():
    with patch("codemie.service.workflow_service.WorkflowService") as mock_service:
        yield mock_service


@pytest.fixture
def mock_get_thoughts():
    with patch(
        "codemie.service.conversation.history_materializer._get_execution_thoughts",
        return_value=[],
    ) as mock:
        yield mock


class TestMaterializeWorkflowConversation:
    def test_empty_history_returns_empty_result(self):
        result = materialize([], _conversation())

        assert result == []

    def test_returns_materialized_conversation_instance(self):
        result = materialize([_plain_message()], _conversation())

        assert isinstance(result, list)

    def test_plain_messages_pass_through_unchanged(self):
        messages = [_plain_message(0), _plain_message(1)]

        result = materialize(messages, _conversation())

        assert len(result) == 2
        assert result[0].message == "msg-0"
        assert result[1].message == "msg-1"

    def test_execution_reference_is_replaced_with_materialized_message(self, mock_workflow_service, mock_get_thoughts):
        mock_workflow_service.find_workflow_execution_by_id.return_value = _mock_execution(
            status=WorkflowExecutionStatusEnum.SUCCEEDED, output="done"
        )

        result = materialize([_execution_ref("exec-1")], _conversation())

        assert len(result) == 1
        assert result[0].message == "done"
        assert result[0].workflow_execution_ref is True
        assert result[0].execution_id == "exec-1"

    def test_missing_execution_keeps_original_message(self, mock_workflow_service, mock_get_thoughts):
        mock_workflow_service.find_workflow_execution_by_id.return_value = None
        ref = _execution_ref("missing-exec")

        result = materialize([ref], _conversation())

        assert result[0] is ref

    def test_materialization_exception_keeps_original_and_continues(self, mock_workflow_service, mock_get_thoughts):
        mock_workflow_service.find_workflow_execution_by_id.side_effect = [
            RuntimeError("db error"),
            _mock_execution(status=WorkflowExecutionStatusEnum.SUCCEEDED, output="ok"),
        ]
        ref1 = _execution_ref("exec-1", index=0)
        ref2 = _execution_ref("exec-2", index=1)

        result = materialize([ref1, ref2], _conversation())

        assert result[0] is ref1  # original preserved on error
        assert result[1].message == "ok"

    def test_workflow_id_set_as_assistant_id_on_materialized_message(self, mock_workflow_service, mock_get_thoughts):
        mock_workflow_service.find_workflow_execution_by_id.return_value = _mock_execution()

        result = materialize([_execution_ref()], _conversation("wf-42"))

        assert result[0].assistant_id == "wf-42"

    def test_no_output_falls_back_to_last_thought_message(self, mock_workflow_service):
        execution = _mock_execution(output="")
        mock_workflow_service.find_workflow_execution_by_id.return_value = execution

        with patch(
            "codemie.service.conversation.history_materializer._get_execution_thoughts",
            return_value=[
                {
                    "id": "s1",
                    "author_name": "SomeState",
                    "author_type": "WorkflowState",
                    "message": "thought text",
                    "input_text": None,
                    "children": [],
                    "in_progress": False,
                    "interrupted": False,
                    "aborted": False,
                }
            ],
        ):
            result = materialize([_execution_ref()], _conversation())

        assert result[0].message == "thought text"

    def test_tokens_mapped_from_execution(self, mock_workflow_service, mock_get_thoughts):
        execution = _mock_execution()
        execution.tokens_usage = MagicMock(input_tokens=100, output_tokens=50, money_spent=0.01)
        mock_workflow_service.find_workflow_execution_by_id.return_value = execution

        result = materialize([_execution_ref()], _conversation())

        msg = result[0]
        assert msg.input_tokens == 100
        assert msg.output_tokens == 50
        assert msg.money_spent == 0.01

    def test_mixed_plain_and_reference_messages(self, mock_workflow_service, mock_get_thoughts):
        mock_workflow_service.find_workflow_execution_by_id.return_value = _mock_execution(
            status=WorkflowExecutionStatusEnum.SUCCEEDED, output="result"
        )
        messages = [
            _plain_message(0),
            _execution_ref("exec-1", index=1),
            _plain_message(2),
        ]

        result = materialize(messages, _conversation())

        assert len(result) == 3
        assert result[0].message == "msg-0"
        assert result[1].message == "result"
        assert result[2].message == "msg-2"

    def test_in_progress_state_without_output_is_included(self, mock_workflow_service):
        mock_workflow_service.find_workflow_execution_by_id.return_value = _mock_execution(
            status=WorkflowExecutionStatusEnum.IN_PROGRESS, output=""
        )
        in_progress = _mock_state(output=None, status=WorkflowExecutionStatusEnum.IN_PROGRESS)

        with patch(
            "codemie.core.workflow_models.WorkflowExecutionState.get_all_by_fields",
            return_value=[in_progress],
        ):
            result = materialize([_execution_ref(index=1)], _conversation())

        thoughts = result[0].thoughts
        assert len(thoughts) == 1
        assert thoughts[0].id == "state-1"
        assert thoughts[0].author_name == "Find Items Todo"
        assert thoughts[0].author_type == "WorkflowState"
        assert thoughts[0].message == ""
        assert thoughts[0].in_progress is True
        assert thoughts[0].interrupted is False
        assert thoughts[0].aborted is False
        assert thoughts[0].input_text == "Find changes to do in the document."

    def test_completed_state_with_output_is_not_in_progress(self, mock_workflow_service):
        mock_workflow_service.find_workflow_execution_by_id.return_value = _mock_execution(
            status=WorkflowExecutionStatusEnum.SUCCEEDED, output="done"
        )
        completed = _mock_state(
            output="step result",
            status=WorkflowExecutionStatusEnum.SUCCEEDED,
            task="Do the step",
        )

        with patch(
            "codemie.core.workflow_models.WorkflowExecutionState.get_all_by_fields",
            return_value=[completed],
        ):
            result = materialize([_execution_ref()], _conversation())

        thought = result[0].thoughts[0]
        assert thought.message == "step result"
        assert thought.in_progress is False

    def test_aborted_state_without_output_is_included(self, mock_workflow_service):
        mock_workflow_service.find_workflow_execution_by_id.return_value = _mock_execution(
            status=WorkflowExecutionStatusEnum.ABORTED, output=""
        )
        aborted = _mock_state(output=None, status=WorkflowExecutionStatusEnum.ABORTED, task=None)

        with patch(
            "codemie.core.workflow_models.WorkflowExecutionState.get_all_by_fields",
            return_value=[aborted],
        ):
            result = materialize([_execution_ref()], _conversation())

        thought = result[0].thoughts[0]
        assert thought.aborted is True
        assert thought.in_progress is False
        assert thought.message == ""

    def test_failed_state_without_output_is_included(self, mock_workflow_service):
        mock_workflow_service.find_workflow_execution_by_id.return_value = _mock_execution(
            status=WorkflowExecutionStatusEnum.FAILED, output=""
        )
        failed = _mock_state(output=None, status=WorkflowExecutionStatusEnum.FAILED)

        with patch(
            "codemie.core.workflow_models.WorkflowExecutionState.get_all_by_fields",
            return_value=[failed],
        ):
            result = materialize([_execution_ref()], _conversation())

        thought = result[0].thoughts[0]
        assert thought.in_progress is False
        assert thought.interrupted is False
        assert thought.aborted is False
        assert thought.message == ""
        assert thought.id == "state-1"
        assert result[0].execution_status == WorkflowExecutionStatusEnum.FAILED

    def test_interrupted_state_without_output_is_included(self, mock_workflow_service):
        mock_workflow_service.find_workflow_execution_by_id.return_value = _mock_execution(
            status=WorkflowExecutionStatusEnum.INTERRUPTED, output=""
        )
        interrupted = _mock_state(output=None, status=WorkflowExecutionStatusEnum.INTERRUPTED)

        with patch(
            "codemie.core.workflow_models.WorkflowExecutionState.get_all_by_fields",
            return_value=[interrupted],
        ):
            result = materialize([_execution_ref()], _conversation())

        thought = result[0].thoughts[0]
        assert thought.interrupted is True
        assert thought.in_progress is False
        assert thought.aborted is False
        assert thought.message == ""

    def test_history_index_filters_thoughts_to_current_turn(self, mock_workflow_service):
        mock_workflow_service.find_workflow_execution_by_id.return_value = _mock_execution(
            status=WorkflowExecutionStatusEnum.IN_PROGRESS, output=""
        )
        prior = _mock_state(
            state_id="state-old",
            name="Prior Step",
            output="old output",
            status=WorkflowExecutionStatusEnum.SUCCEEDED,
            history_index=0,
        )
        current = _mock_state(
            state_id="state-new",
            name="Current Step",
            output=None,
            status=WorkflowExecutionStatusEnum.IN_PROGRESS,
            history_index=1,
        )

        with patch(
            "codemie.core.workflow_models.WorkflowExecutionState.get_all_by_fields",
            return_value=[prior, current],
        ):
            result = materialize([_execution_ref(index=1)], _conversation())

        thoughts = result[0].thoughts
        assert len(thoughts) == 1
        assert thoughts[0].id == "state-new"
        assert thoughts[0].in_progress is True

    def test_in_progress_turn_does_not_use_prior_state_output_as_message(self, mock_workflow_service):
        mock_workflow_service.find_workflow_execution_by_id.return_value = _mock_execution(
            status=WorkflowExecutionStatusEnum.IN_PROGRESS, output=""
        )
        prior = _mock_state(
            state_id="state-old",
            name="Prior Step",
            output="old output",
            status=WorkflowExecutionStatusEnum.SUCCEEDED,
            history_index=0,
        )
        current = _mock_state(
            state_id="state-new",
            name="Current Step",
            output=None,
            status=WorkflowExecutionStatusEnum.IN_PROGRESS,
            history_index=1,
        )

        with patch(
            "codemie.core.workflow_models.WorkflowExecutionState.get_all_by_fields",
            return_value=[prior, current],
        ):
            result = materialize([_execution_ref(index=1)], _conversation())

        msg = result[0]
        assert msg.execution_status == WorkflowExecutionStatusEnum.IN_PROGRESS
        assert msg.thoughts[0].in_progress is True
        assert msg.message == ""

    def test_between_steps_in_progress_turn_keeps_message_empty(self, mock_workflow_service):
        mock_workflow_service.find_workflow_execution_by_id.return_value = _mock_execution(
            status=WorkflowExecutionStatusEnum.IN_PROGRESS, output=""
        )
        completed = _mock_state(
            state_id="state-done",
            name="Completed Step",
            output="step result",
            status=WorkflowExecutionStatusEnum.SUCCEEDED,
            history_index=1,
        )

        with patch(
            "codemie.core.workflow_models.WorkflowExecutionState.get_all_by_fields",
            return_value=[completed],
        ):
            result = materialize([_execution_ref(index=1)], _conversation())

        msg = result[0]
        assert msg.execution_status == WorkflowExecutionStatusEnum.IN_PROGRESS
        assert msg.thoughts[0].in_progress is False
        assert msg.thoughts[0].message == "step result"
        assert msg.message == ""

    def test_hydrated_thoughts_serialize_as_snake_case(self, mock_workflow_service):
        mock_workflow_service.find_workflow_execution_by_id.return_value = _mock_execution(
            status=WorkflowExecutionStatusEnum.IN_PROGRESS, output=""
        )
        in_progress = _mock_state(output=None, status=WorkflowExecutionStatusEnum.IN_PROGRESS)

        with patch(
            "codemie.core.workflow_models.WorkflowExecutionState.get_all_by_fields",
            return_value=[in_progress],
        ):
            result = materialize([_execution_ref(index=1)], _conversation())

        dumped = result[0].model_dump(by_alias=True)
        thought = dumped["thoughts"][0]
        assert "in_progress" in thought
        assert "author_name" in thought
        assert "input_text" in thought
        assert "inProgress" not in thought
        assert "authorName" not in thought
        assert thought["in_progress"] is True
        assert thought["author_name"] == "Find Items Todo"

    def test_materialized_message_carries_in_progress_execution_status(self, mock_workflow_service):
        mock_workflow_service.find_workflow_execution_by_id.return_value = _mock_execution(
            status=WorkflowExecutionStatusEnum.IN_PROGRESS, output=""
        )

        with patch(
            "codemie.core.workflow_models.WorkflowExecutionState.get_all_by_fields",
            return_value=[],
        ):
            result = materialize([_execution_ref()], _conversation())

        msg = result[0]
        assert msg.execution_status == WorkflowExecutionStatusEnum.IN_PROGRESS
        dumped = msg.model_dump(by_alias=True)
        assert dumped["executionStatus"] == "In Progress"

    def test_materialized_message_carries_succeeded_execution_status(self, mock_workflow_service, mock_get_thoughts):
        mock_workflow_service.find_workflow_execution_by_id.return_value = _mock_execution(
            status=WorkflowExecutionStatusEnum.SUCCEEDED, output="done"
        )

        result = materialize([_execution_ref()], _conversation())

        assert result[0].execution_status == WorkflowExecutionStatusEnum.SUCCEEDED


class TestMaterializeExecutionReferenceRunStatus:
    """A leftover IN_PROGRESS step row must not make a finished run look still in progress."""

    @pytest.mark.parametrize(
        "run_status",
        [
            WorkflowExecutionStatusEnum.SUCCEEDED,
            WorkflowExecutionStatusEnum.FAILED,
            WorkflowExecutionStatusEnum.ABORTED,
            WorkflowExecutionStatusEnum.INTERRUPTED,
            WorkflowExecutionStatusEnum.AUTHENTICATION_REQUIRED,
        ],
    )
    def test_leftover_in_progress_step_does_not_block_finished_run(self, mock_workflow_service, run_status):
        mock_workflow_service.find_workflow_execution_by_id.return_value = _mock_execution(
            status=run_status, output="final output"
        )
        leftover = _mock_state(output=None, status=WorkflowExecutionStatusEnum.IN_PROGRESS)

        with patch(
            "codemie.core.workflow_models.WorkflowExecutionState.get_all_by_fields",
            return_value=[leftover],
        ):
            result = materialize([_execution_ref()], _conversation())

        msg = result[0]
        assert msg.thoughts[0].in_progress is False
        assert msg.message == "final output"

    def test_in_progress_run_with_in_progress_step_is_unchanged(self, mock_workflow_service):
        mock_workflow_service.find_workflow_execution_by_id.return_value = _mock_execution(
            status=WorkflowExecutionStatusEnum.IN_PROGRESS, output=""
        )
        in_progress = _mock_state(output=None, status=WorkflowExecutionStatusEnum.IN_PROGRESS)

        with patch(
            "codemie.core.workflow_models.WorkflowExecutionState.get_all_by_fields",
            return_value=[in_progress],
        ):
            result = materialize([_execution_ref()], _conversation())

        msg = result[0]
        assert msg.thoughts[0].in_progress is True
        assert msg.message == ""


class TestGetExecutionThoughts:
    """EPMCDME-14145: WorkflowState-authored thoughts surface truncated."""

    def test_includes_truncated_from_state(self):
        from codemie.service.conversation.history_materializer import _get_execution_thoughts

        state = MagicMock()
        state.id = "state-1"
        state.name = "Some State"
        state.output = "cut off output"
        state.status = WorkflowExecutionStatusEnum.SUCCEEDED
        state.history_index = None
        state.truncated = True

        with patch(
            "codemie.core.workflow_models.WorkflowExecutionState.get_all_by_fields",
            return_value=[state],
        ):
            thoughts = _get_execution_thoughts("exec-1")

        assert thoughts[0]["truncated"] is True

    def test_defaults_when_state_not_truncated(self):
        from codemie.service.conversation.history_materializer import _get_execution_thoughts

        state = MagicMock()
        state.id = "state-1"
        state.name = "Some State"
        state.output = "complete output"
        state.status = WorkflowExecutionStatusEnum.SUCCEEDED
        state.history_index = None
        state.truncated = False

        with patch(
            "codemie.core.workflow_models.WorkflowExecutionState.get_all_by_fields",
            return_value=[state],
        ):
            thoughts = _get_execution_thoughts("exec-1")

        assert thoughts[0]["truncated"] is False


class TestMaterializeRecoveringRun:
    """A RECOVERING run is still waiting: empty output, visible, its running step shown interrupted."""

    def test_recovering_run_is_waiting_with_interrupted_step(self, mock_workflow_service):
        mock_workflow_service.find_workflow_execution_by_id.return_value = _mock_execution(
            status=WorkflowExecutionStatusEnum.RECOVERING, output="stale output"
        )
        running = _mock_state(output=None, status=WorkflowExecutionStatusEnum.IN_PROGRESS)

        with patch(
            "codemie.core.workflow_models.WorkflowExecutionState.get_all_by_fields",
            return_value=[running],
        ):
            result = materialize([_execution_ref()], _conversation())

        msg = result[0]
        assert msg.message == ""
        assert msg.execution_status == WorkflowExecutionStatusEnum.RECOVERING
        assert len(msg.thoughts) == 1
        assert msg.thoughts[0].interrupted is True
        assert msg.thoughts[0].in_progress is False

    def test_in_progress_run_step_stays_live(self, mock_workflow_service):
        mock_workflow_service.find_workflow_execution_by_id.return_value = _mock_execution(
            status=WorkflowExecutionStatusEnum.IN_PROGRESS, output=""
        )
        running = _mock_state(output=None, status=WorkflowExecutionStatusEnum.IN_PROGRESS)

        with patch(
            "codemie.core.workflow_models.WorkflowExecutionState.get_all_by_fields",
            return_value=[running],
        ):
            result = materialize([_execution_ref()], _conversation())

        msg = result[0]
        assert msg.thoughts[0].in_progress is True
        assert msg.thoughts[0].interrupted is False


_KIND = "codeminion"


def _turn_ref(session_id: str = "sess-1", ordinal: int = 0, index: int = 2) -> GeneratedMessage:
    return GeneratedMessage(
        role="Assistant",
        message=None,
        history_index=index,
        history_ref=HistoryRef(kind=_KIND, ref=f"{session_id}:{ordinal}"),
    )


@pytest.fixture
def isolated_registry():
    with (
        patch.dict(history_materializer._MATERIALIZERS, clear=False),
        patch.dict(history_materializer._LIGHT_MATERIALIZERS, clear=False),
    ):
        history_materializer._MATERIALIZERS.pop(_KIND, None)
        history_materializer._LIGHT_MATERIALIZERS.pop(_KIND, None)
        yield


class TestReferenceKind:
    def test_plain_message_has_no_kind(self):
        assert reference_kind(_plain_message()) is None

    def test_workflow_ref_maps_to_workflow(self):
        assert reference_kind(_execution_ref()) == "workflow"

    def test_workflow_flag_without_execution_id_is_not_a_reference(self):
        message = GeneratedMessage(role="Assistant", message="x", history_index=1, workflow_execution_ref=True)

        assert reference_kind(message) is None

    def test_history_ref_maps_to_its_kind(self):
        assert reference_kind(_turn_ref()) == _KIND


class TestMaterializerRegistry:
    def test_workflow_is_registered_at_import(self):
        assert "workflow" in history_materializer._MATERIALIZERS

    def test_mixed_history_workflow_expands_unknown_passes_failing_stays_raw(
        self, isolated_registry, mock_workflow_service, mock_get_thoughts
    ):
        mock_workflow_service.find_workflow_execution_by_id.return_value = _mock_execution(output="wf out")
        calls = []

        def boom(entries, conversation):
            calls.append(entries)
            raise RuntimeError("secret content from the turn")

        register(_KIND, boom)
        unknown = GeneratedMessage.model_construct(
            role="Assistant",
            message=None,
            history_index=5,
            history_ref=HistoryRef(kind="future_kind", ref="s-x:0"),
        )
        workflow = _execution_ref("exec-1", index=1)
        failing = _turn_ref("sess-9", 3, index=3)
        plain = _plain_message(0)

        with patch.object(history_materializer, "logger") as log:
            result = materialize([plain, workflow, failing, unknown], _conversation())

        assert [m.history_index for m in result] == [0, 1, 3, 5]
        assert result[0] is plain
        assert result[1].message == "wf out"
        assert result[2] is failing
        assert result[3] is unknown
        assert calls == [[failing]]
        log_text = " ".join(str(c) for c in log.error.call_args_list)
        assert _KIND in log_text
        assert "conv-1" in log_text
        assert "secret content" not in log_text

    def test_registered_fn_receives_all_entries_of_its_kind_in_order(self, isolated_registry):
        seen = []

        def expand(entries, conversation):
            seen.append((list(entries), conversation.id))
            return [e.model_copy(update={"message": f"turn-{e.history_ref.ref.rpartition(':')[2]}"}) for e in entries]

        register(_KIND, expand)
        history = [_plain_message(0), _turn_ref("s", 0, 1), _plain_message(2), _turn_ref("s", 1, 3)]

        result = materialize(history, _conversation())

        assert [m.message for m in result] == ["msg-0", "turn-0", "msg-2", "turn-1"]
        assert [e.history_index for e in seen[0][0]] == [1, 3]
        assert seen[0][1] == "conv-1"

    def test_materializer_returning_wrong_length_keeps_entries_raw(self, isolated_registry):
        register(_KIND, lambda entries, conversation: [])
        ref = _turn_ref()

        assert materialize([ref], _conversation()) == [ref]

    def test_a_load_without_content_uses_the_light_materializer(self, isolated_registry):
        register(
            _KIND,
            lambda entries, conversation: [e.model_copy(update={"message": "full"}) for e in entries],
            light=lambda entries, conversation: [e.model_copy(update={"message": "light"}) for e in entries],
        )
        ref = _turn_ref()

        assert materialize([ref], _conversation())[0].message == "full"
        assert materialize([ref], _conversation(), content=False)[0].message == "light"

    def test_a_load_without_content_leaves_a_kind_without_a_light_materializer_raw(self, isolated_registry):
        register(_KIND, lambda entries, conversation: [e.model_copy(update={"message": "full"}) for e in entries])
        ref = _turn_ref()

        assert materialize([ref], _conversation(), content=False) == [ref]

    def test_to_chat_history_of_a_raw_reference_yields_empty_assistant_text(self):
        conversation = Conversation(
            id="c",
            conversation_id="c",
            history=[
                GeneratedMessage(role="User", message="hi", history_index=0),
                _turn_ref(index=0),
            ],
        )

        chat = conversation.to_chat_history()

        assert [(m.role, m.message) for m in chat] == [(ChatRole.USER, "hi"), (ChatRole.ASSISTANT, "")]


class TestMaterializedReferenceCacheTokens:
    def test_carries_the_execution_cache_counts(self, mock_workflow_service, mock_get_thoughts):
        from codemie.core.models import TokensUsage

        execution = _mock_execution()
        execution.tokens_usage = TokensUsage(
            input_tokens=5141, output_tokens=6, cached_tokens=5131, cache_creation_tokens=8, money_spent=0.0
        )
        mock_workflow_service.find_workflow_execution_by_id.return_value = execution

        message = materialize([_execution_ref("exec-1")], _conversation())[0]

        assert message.cache_read_input_tokens == 5131
        assert message.cache_creation_input_tokens == 8

    def test_has_no_cache_counts_without_stored_usage(self, mock_workflow_service, mock_get_thoughts):
        mock_workflow_service.find_workflow_execution_by_id.return_value = _mock_execution()

        message = materialize([_execution_ref("exec-1")], _conversation())[0]

        assert message.cache_read_input_tokens is None
        assert message.cache_creation_input_tokens is None
