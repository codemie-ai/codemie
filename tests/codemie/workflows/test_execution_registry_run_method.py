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

"""WorkflowExecutor._execute_workflow_stream counts each root run in the execution registry."""

from contextlib import ExitStack
from unittest.mock import Mock, patch

import pytest

from codemie.core.exceptions import InterruptedException
from codemie.core.workflow_models import WorkflowConfig
from codemie.rest_api.routers.utils import _serve_workflow_stream
from codemie.workflows.execution_registry import execution_registry
from codemie.workflows.workflow import WorkflowExecutor

EXECUTION_ID = "exec_registry_1"
CHILD_EXECUTION_ID = "exec_registry_child"


@pytest.fixture(autouse=True)
def enabled_registry():
    previous = execution_registry.enabled
    execution_registry.set_enabled(True)
    yield execution_registry
    execution_registry.set_enabled(previous)


@pytest.fixture
def mock_user():
    user = Mock()
    user.id = "user_123"
    user.username = "test_user"
    return user


def _config():
    config = Mock(spec=WorkflowConfig)
    config.id = "wf_registry_001"
    config.name = "Registry Workflow"
    config.project = "test_project"
    config.states = []
    config.assistants = []
    config.tools = []
    config.enable_summarization_node = False
    config.is_global = False
    return config


def _make_executor(user, execution_id=EXECUTION_ID):
    queue = Mock()
    queue.set_context = Mock()
    with patch('codemie.workflows.workflow.WorkflowExecutionService'):
        return WorkflowExecutor(
            workflow_config=_config(),
            user_input="test",
            user=user,
            thought_queue=queue,
            execution_id=execution_id,
        )


@pytest.fixture
def run_patches():
    """Patch everything around the graph run; yield the mock of _run_workflow_execution (autospec: gets self)."""
    with ExitStack() as stack:
        stack.enter_context(patch('codemie.workflows.workflow.get_observability_provider'))
        stack.enter_context(patch('codemie.workflows.workflow.VirtualAssistantService'))
        stack.enter_context(patch.object(WorkflowExecutor, '_auto_delete_execution'))
        stack.enter_context(patch.object(WorkflowExecutor, '_build_graph_config'))
        stack.enter_context(patch.object(WorkflowExecutor, '_start_thought_consumer_if_enabled'))
        stack.enter_context(patch.object(WorkflowExecutor, '_drain_thought_consumer'))
        stack.enter_context(patch.object(WorkflowExecutor, '_handle_interrupt'))
        stack.enter_context(patch.object(WorkflowExecutor, '_handle_task_exception'))
        yield stack.enter_context(patch.object(WorkflowExecutor, '_run_workflow_execution', autospec=True))


def _record_mid_run(run_mock):
    seen = {}

    def record(self, *args, **kwargs):
        seen["count"] = execution_registry.count()
        seen["live"] = execution_registry.is_live(self.execution_id)

    run_mock.side_effect = record
    return seen


def test_stream_counts_run(run_patches, mock_user):
    seen = _record_mid_run(run_patches)

    _make_executor(mock_user).stream()

    assert seen == {"count": 1, "live": True}
    assert execution_registry.count() == 0
    assert not execution_registry.is_live(EXECUTION_ID)


def test_stream_to_client_counts_run(run_patches, mock_user):
    seen = _record_mid_run(run_patches)

    _make_executor(mock_user).stream_to_client()

    assert seen == {"count": 1, "live": True}
    assert execution_registry.count() == 0


@pytest.mark.parametrize(
    "error",
    [Exception("boom"), InterruptedException("stop", "state", None)],
    ids=["exception", "interrupt"],
)
def test_entry_removed_on_error_and_interrupt(run_patches, mock_user, error):
    seen = {}

    def fail(self, *args, **kwargs):
        seen["count"] = execution_registry.count()
        raise error

    run_patches.side_effect = fail

    _make_executor(mock_user).stream()

    assert seen["count"] == 1
    assert execution_registry.count() == 0


def test_setup_failure_releases_and_thread_reusable(run_patches, mock_user):
    executor = _make_executor(mock_user)
    with patch('codemie.rest_api.security.user_context.set_current_user', side_effect=RuntimeError("setup")):
        with pytest.raises(RuntimeError):
            executor.stream()
    assert execution_registry.count() == 0

    seen = _record_mid_run(run_patches)
    _make_executor(mock_user).stream()

    assert seen == {"count": 1, "live": True}
    assert execution_registry.count() == 0


def test_sub_workflow_child_not_counted(run_patches, mock_user):
    child = _make_executor(mock_user, execution_id=CHILD_EXECUTION_ID)
    seen = {}

    def run(self, *args, **kwargs):
        if self.execution_id == EXECUTION_ID:
            child.stream()
        else:
            seen["count"] = execution_registry.count()
            seen["child_live"] = execution_registry.is_live(CHILD_EXECUTION_ID)
            seen["parent_live"] = execution_registry.is_live(EXECUTION_ID)

    run_patches.side_effect = run

    _make_executor(mock_user).stream()

    assert seen == {"count": 1, "child_live": False, "parent_live": True}
    assert execution_registry.count() == 0


def test_flag_off_no_entry(run_patches, mock_user):
    execution_registry.set_enabled(False)
    seen = _record_mid_run(run_patches)

    _make_executor(mock_user).stream()

    assert seen == {"count": 0, "live": False}


def test_unread_streaming_response_no_entry(mock_user):
    workflow = Mock()

    body = _serve_workflow_stream(workflow, Mock(), EXECUTION_ID)

    assert body is not None
    assert execution_registry.count() == 0
    workflow.stream_to_client.assert_not_called()
