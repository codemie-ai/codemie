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

from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.responses import Response
from fastapi.testclient import TestClient

from codemie.core.exceptions import ExtendedHTTPException, OwnershipLostError
from codemie.core.workflow_models import WorkflowExecutionStatusEnum as Status
from codemie.core.workflow_models.workflow_config import WorkflowMode
from codemie.rest_api.main import extended_http_exception_handler
from codemie.rest_api.routers.conversation import router as conversation_router
from codemie.rest_api.routers.workflow_executions import router
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service.workflow_service import WorkflowService


app = FastAPI()
app.add_exception_handler(ExtendedHTTPException, extended_http_exception_handler)
app.include_router(router)
app.include_router(conversation_router)
app.dependency_overrides[authenticate] = lambda: User(id="user")
client = TestClient(app)
BASE = "/v1/workflows/workflow-a/executions/execution-1"
MISMATCH_BODY = {
    "error": {
        "message": "Invalid Request",
        "details": "Execution execution-1 does not belong to workflow workflow-a.",
        "help": "Please verify the workflow_id and execution_id match.",
    }
}


@pytest.fixture
def boundaries():
    workflow = SimpleNamespace(id="workflow-a", mode=WorkflowMode.SEQUENTIAL, project="demo", states=[])
    execution = MagicMock(workflow_id="workflow-a", execution_id="execution-1", overall_status=Status.INTERRUPTED)
    state = MagicMock(execution_id="execution-1", output="original", truncated=True)
    thought = MagicMock(content="original")
    with ExitStack() as stack:
        mocks = SimpleNamespace(
            workflow=workflow,
            execution=execution,
            state=state,
            thought=thought,
            get_workflow=stack.enter_context(patch.object(WorkflowService, "get_workflow", return_value=workflow)),
            find_execution=stack.enter_context(
                patch.object(WorkflowService, "find_workflow_execution_by_id", return_value=execution)
            ),
            get_execution=stack.enter_context(
                patch("codemie.core.workflow_models.WorkflowExecution.get_by_execution_id", return_value=[execution])
            ),
            ability=stack.enter_context(patch("codemie.rest_api.routers.workflow_executions.Ability")),
            summary=stack.enter_context(
                patch("codemie.rest_api.routers.workflow_executions.request_summary_manager_module")
            ),
            history=stack.enter_context(patch.object(WorkflowService, "append_user_message_on_resume")),
            create=stack.enter_context(
                patch("codemie.rest_api.routers.workflow_executions.WorkflowExecutor.create_executor")
            ),
            stream=stack.enter_context(
                patch(
                    "codemie.rest_api.routers.workflow_executions._handle_streaming_execution",
                    return_value=Response("ok"),
                )
            ),
            schedule=stack.enter_context(patch("fastapi.BackgroundTasks.add_task")),
            cache=stack.enter_context(patch("codemie.rest_api.routers.workflow_executions.set_disable_prompt_cache")),
            generator=stack.enter_context(patch("codemie.rest_api.routers.workflow_executions.ThreadedGenerator")),
            thought_queue=stack.enter_context(patch("codemie.rest_api.routers.workflow_executions.ThoughtQueue")),
            dual_queue=stack.enter_context(patch("codemie.rest_api.routers.workflow_executions.DualQueue")),
            get_state=stack.enter_context(
                patch("codemie.core.workflow_models.WorkflowExecutionState.get_by_id", return_value=state)
            ),
            get_thought=stack.enter_context(
                patch("codemie.core.workflow_models.WorkflowExecutionStateThought.get_by_fields", return_value=thought)
            ),
            checkpoint_update=stack.enter_context(
                patch("codemie.workflows.checkpoint_saver.CheckpointSaver.update_last_checkpoint")
            ),
            checkpoint_get=stack.enter_context(patch("codemie.workflows.checkpoint_saver.CheckpointSaver.get_tuple")),
        )
        mocks.ability.return_value.can.return_value = True
        yield mocks


def assert_no_writes(b):
    b.summary.create_request_summary.assert_not_called()
    b.history.assert_not_called()
    b.create.assert_not_called()
    b.schedule.assert_not_called()
    b.stream.assert_not_called()
    b.cache.assert_not_called()
    b.generator.assert_not_called()
    b.thought_queue.assert_not_called()
    b.dual_queue.assert_not_called()
    b.state.save.assert_not_called()
    b.get_thought.assert_not_called()
    b.thought.save.assert_not_called()
    b.checkpoint_update.assert_not_called()
    b.checkpoint_get.assert_not_called()
    assert b.state.output == "original"
    assert b.state.truncated is True


@pytest.mark.parametrize("stream", [False, True])
def test_resume_mismatch_has_no_side_effects(boundaries, stream):
    boundaries.execution.workflow_id = "workflow-b"
    neighbor = client.get(f"{BASE}/transitions")
    response = client.put(f"{BASE}/resume?stream={str(stream).lower()}", json={"user_input": "user input"})
    assert neighbor.status_code == 400
    assert neighbor.json() == MISMATCH_BODY
    assert response.status_code == neighbor.status_code
    assert response.json() == neighbor.json()
    boundaries.get_state.assert_not_called()
    assert_no_writes(boundaries)


def test_output_mismatch_matches_neighbor_error_before_side_effects(boundaries):
    boundaries.execution.workflow_id = "workflow-b"
    neighbor = client.get(f"{BASE}/transitions")
    response = client.put(f"{BASE}/output", json={"state_id": "state-1", "output": "edited"})
    assert neighbor.status_code == response.status_code == 400
    assert neighbor.json() == response.json() == MISMATCH_BODY
    boundaries.get_state.assert_not_called()
    assert_no_writes(boundaries)


@pytest.mark.parametrize("status", [status for status in Status if status != Status.INTERRUPTED])
def test_output_rejects_non_interrupted_execution_before_writes(boundaries, status):
    boundaries.execution.overall_status = status
    response = client.put(f"{BASE}/output", json={"state_id": "state-1", "output": "edited"})
    assert response.status_code == 409
    assert response.json() == {
        "error": {
            "message": "Workflow execution is not interrupted",
            "details": f"Execution [execution-1] has status [{status}] and cannot be edited.",
            "help": "Only executions with status INTERRUPTED support output editing.",
        }
    }
    assert_no_writes(boundaries)


def test_output_rejects_state_from_other_execution_before_writes(boundaries):
    boundaries.state.execution_id = "another-execution"
    response = client.put(f"{BASE}/output", json={"state_id": "state-1", "output": "edited"})
    assert response.status_code == 400
    assert response.json()["error"]["message"] == "Invalid Request"
    assert_no_writes(boundaries)


def test_output_checks_state_association_before_execution_status(boundaries):
    boundaries.state.execution_id = "another-execution"
    boundaries.execution.overall_status = Status.SUCCEEDED
    response = client.put(f"{BASE}/output", json={"state_id": "state-1", "output": "edited"})
    assert response.status_code == 400
    assert response.json()["error"]["message"] == "Invalid Request"
    assert_no_writes(boundaries)


def test_output_rejects_missing_state_before_writes(boundaries):
    boundaries.get_state.side_effect = KeyError("missing")
    response = client.put(f"{BASE}/output", json={"state_id": "state-1", "output": "edited"})
    assert response.status_code == 404
    assert_no_writes(boundaries)


@pytest.mark.parametrize("path", ["resume", "output"])
def test_missing_execution_has_existing_not_found_error(boundaries, path):
    boundaries.find_execution.return_value = None
    payload = {"user_input": "hi"} if path == "resume" else {"state_id": "state-1", "output": "edited"}
    response = client.put(f"{BASE}/{path}", json=payload)
    assert response.status_code == 404
    assert response.json() == {
        "error": {"message": "Execution Not Found", "details": "The specified execution was not found.", "help": ""}
    }
    assert_no_writes(boundaries)


@pytest.mark.parametrize("path", ["resume", "output"])
def test_workflow_access_denial_has_no_side_effects(boundaries, path):
    boundaries.ability.return_value.can.return_value = False
    payload = {"user_input": "hi"} if path == "resume" else {"state_id": "state-1", "output": "edited"}
    response = client.put(f"{BASE}/{path}", json=payload)
    assert response.status_code == 401
    assert response.json()["error"]["message"] == "Access denied"
    boundaries.find_execution.assert_not_called()
    assert_no_writes(boundaries)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("recovery_enabled", [False, True])
def test_matching_resume_remains_allowed_including_in_progress(boundaries, stream, recovery_enabled):
    boundaries.execution.overall_status = Status.IN_PROGRESS
    with patch("codemie.enterprise.workflow_recovery.is_workflow_recovery_enabled", return_value=recovery_enabled):
        response = client.put(f"{BASE}/resume?stream={str(stream).lower()}", json={"user_input": "hello"})
    assert response.status_code == 200
    boundaries.summary.create_request_summary.assert_called_once()
    boundaries.history.assert_called_once()
    assert boundaries.history.call_args.args == (boundaries.execution, "hello")
    assert boundaries.history.call_args.kwargs["ownership"].held == boundaries.execution.recovery_generation
    assert boundaries.create.call_args.kwargs["execution_id"] == "execution-1"
    assert boundaries.create.call_args.kwargs["resume_execution"] is True
    assert boundaries.ability.return_value.can.call_count == 1  # unchanged: workflow authorization only
    if stream:
        boundaries.stream.assert_called_once()
        boundaries.schedule.assert_not_called()
    else:
        boundaries.schedule.assert_called_once()
        boundaries.stream.assert_not_called()


@pytest.mark.parametrize("recovery_enabled", [False, True])
def test_matching_interrupted_edit_remains_allowed(boundaries, recovery_enabled):
    with patch("codemie.enterprise.workflow_recovery.is_workflow_recovery_enabled", return_value=recovery_enabled):
        response = client.put(f"{BASE}/output", json={"state_id": "state-1", "output": "edited"})
    assert response.status_code == 200
    assert boundaries.state.output == "edited"
    assert boundaries.state.truncated is False
    boundaries.state.save.assert_called_once()
    boundaries.thought.save.assert_called_once()
    boundaries.checkpoint_update.assert_called_once()
    assert boundaries.ability.return_value.can.call_count == 1


@pytest.mark.parametrize("foreign_state", [False, True])
def test_conversation_output_uses_execution_workflow_and_checks_state(boundaries, foreign_state):
    conversation = SimpleNamespace(
        history=[SimpleNamespace(history_index=3, workflow_execution_ref=True, execution_id="execution-1")]
    )
    if foreign_state:
        boundaries.state.execution_id = "another-execution"
    with (
        patch("codemie.rest_api.routers.conversation.messages.Conversation.find_by_id", return_value=conversation),
        patch("codemie.rest_api.routers.conversation.messages.Ability") as ability,
    ):
        ability.return_value.can.return_value = True
        response = client.put(
            "/v1/conversations/conversation-1/messages/3/output",
            json={"state_id": "state-1", "output": "edited"},
        )
    if foreign_state:
        assert response.status_code == 400
        assert_no_writes(boundaries)
    else:
        assert response.status_code == 200
        boundaries.state.save.assert_called_once()
        boundaries.thought.save.assert_called_once()
        boundaries.checkpoint_update.assert_called_once()
        assert boundaries.state.output == "edited"
        boundaries.get_workflow.assert_called_with("workflow-a")


@pytest.mark.parametrize("stream", [False, True])
def test_resume_refused_when_the_guarded_write_finds_a_new_owner(boundaries, stream):
    boundaries.execution.overall_status = Status.INTERRUPTED
    boundaries.execution.recovery_generation = 1
    boundaries.history.side_effect = OwnershipLostError("execution-1", 1)
    hooks = "codemie.rest_api.routers.workflow_executions.recovery_hooks"
    with (
        patch(f"{hooks}.manual_resume_claim", return_value=MagicMock(result="applied")),
        patch(f"{hooks}.APPLIED", "applied"),
        patch(f"{hooks}.safe_release_interruption") as release_interruption,
        patch(f"{hooks}.safe_release_terminal") as release_terminal,
    ):
        response = client.put(f"{BASE}/resume?stream={str(stream).lower()}", json={"user_input": "hello"})
    assert response.status_code == 409
    boundaries.history.assert_called_once()
    boundaries.create.assert_not_called()
    boundaries.schedule.assert_not_called()
    boundaries.execution.start_progress.assert_not_called()
    boundaries.execution.update.assert_not_called()
    release_interruption.assert_not_called()
    release_terminal.assert_not_called()


@pytest.mark.parametrize("generation", [None, 3])
def test_resume_allowed_when_generation_is_unchanged(boundaries, generation):
    boundaries.execution.recovery_generation = generation
    boundaries.find_execution.side_effect = None
    boundaries.find_execution.return_value = boundaries.execution
    response = client.put(f"{BASE}/resume?stream=false", json={"user_input": "hello"})
    assert response.status_code == 200
    assert boundaries.history.call_args.kwargs["ownership"].held == generation
