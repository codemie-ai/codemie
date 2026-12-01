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

import pytest
from httpx import AsyncClient, ASGITransport
from unittest.mock import patch, MagicMock

from codemie.core.workflow_models.workflow_execution import ResumeWorkflowExecutionRequest
from codemie.rest_api.main import app
from codemie.rest_api.security.user import User

WORKFLOW_ID = 'test_workflow_id'
EXECUTION_ID = 'test_execution_id'
USER_ID = 'test_user_id'
USER = User(id=USER_ID)
RESUME_URL = f'/v1/workflows/{WORKFLOW_ID}/executions/{EXECUTION_ID}/resume'


def test_resume_request_accepts_file_names():
    req = ResumeWorkflowExecutionRequest(file_names=['encoded-url-1', 'encoded-url-2'])
    assert req.file_names == ['encoded-url-1', 'encoded-url-2']


def test_resume_request_file_names_defaults_to_none():
    req = ResumeWorkflowExecutionRequest()
    assert req.file_names is None


def test_resume_request_file_names_accepts_empty_list():
    req = ResumeWorkflowExecutionRequest(file_names=[])
    assert req.file_names == []


@patch('codemie.rest_api.routers.workflow_executions.WorkflowExecutor')
@patch('codemie.rest_api.routers.workflow_executions.Ability')
@patch('codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user')
@patch('codemie.rest_api.routers.workflow_executions.WorkflowService')
@patch('codemie.rest_api.routers.workflow_executions.request_summary_manager_module')
@pytest.mark.asyncio
async def test_resume_router_passes_file_names_to_executor(
    mock_request_summary_manager,
    mock_workflow_service_cls,
    mock_authenticate,
    mock_ability_cls,
    mock_workflow_executor_cls,
):
    """Verify file_names from request body are forwarded to WorkflowExecutor.create_executor."""
    mock_authenticate.return_value = USER
    mock_ability_cls.return_value.can.return_value = True

    mock_service = MagicMock()
    mock_service.get_workflow.return_value = MagicMock(mode='sequential', project='test')
    mock_execution = MagicMock()
    mock_execution.execution_id = EXECUTION_ID
    mock_execution.history = []
    mock_service.find_workflow_execution_by_id.return_value = mock_execution
    mock_workflow_service_cls.return_value = mock_service

    mock_executor_instance = MagicMock()
    mock_workflow_executor_cls.create_executor.return_value = mock_executor_instance

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url='http://testserver') as ac:
        response = await ac.put(
            RESUME_URL,
            json={'user_input': 'my message', 'file_names': ['url-1', 'url-2']},
            headers={'user-id': USER_ID},
        )

    assert response.status_code == 200
    mock_workflow_executor_cls.create_executor.assert_called_once()
    assert mock_workflow_executor_cls.create_executor.call_args.kwargs['file_names'] == ['url-1', 'url-2']


@patch('codemie.rest_api.routers.workflow_executions.WorkflowExecutor')
@patch('codemie.rest_api.routers.workflow_executions.Ability')
@patch('codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user')
@patch('codemie.rest_api.routers.workflow_executions.WorkflowService')
@patch('codemie.rest_api.routers.workflow_executions.request_summary_manager_module')
@pytest.mark.asyncio
async def test_resume_router_passes_empty_file_names_when_none(
    mock_request_summary_manager,
    mock_workflow_service_cls,
    mock_authenticate,
    mock_ability_cls,
    mock_workflow_executor_cls,
):
    """Verify that when file_names is omitted, an empty list is passed to create_executor."""
    mock_authenticate.return_value = USER
    mock_ability_cls.return_value.can.return_value = True

    mock_service = MagicMock()
    mock_service.get_workflow.return_value = MagicMock(mode='sequential', project='test')
    mock_execution = MagicMock()
    mock_execution.execution_id = EXECUTION_ID
    mock_execution.history = []
    mock_service.find_workflow_execution_by_id.return_value = mock_execution
    mock_workflow_service_cls.return_value = mock_service

    mock_executor_instance = MagicMock()
    mock_workflow_executor_cls.create_executor.return_value = mock_executor_instance

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url='http://testserver') as ac:
        response = await ac.put(
            RESUME_URL,
            json={'user_input': 'msg'},
            headers={'user-id': USER_ID},
        )

    assert response.status_code == 200
    mock_workflow_executor_cls.create_executor.assert_called_once()
    assert mock_workflow_executor_cls.create_executor.call_args.kwargs['file_names'] == []


ROUTER = 'codemie.rest_api.routers.workflow_executions'


@pytest.fixture
def resume_deps():
    """Patch the resume endpoint's collaborators; attach the ones whose call order matters to one parent."""
    from codemie.core.workflow_models.workflow_config import WorkflowMode

    with (
        patch(f'{ROUTER}.WorkflowService') as mock_workflow_service_cls,
        patch(f'{ROUTER}.Ability') as mock_ability_cls,
        patch(f'{ROUTER}.WorkflowExecutor') as mock_workflow_executor_cls,
        patch(f'{ROUTER}.request_summary_manager_module'),
        patch(f'{ROUTER}.set_disable_prompt_cache'),
        patch(f'{ROUTER}.ThreadedGenerator'),
        patch(f'{ROUTER}.ThoughtQueue'),
        patch(f'{ROUTER}.DualQueue'),
        patch(f'{ROUTER}._handle_streaming_execution') as mock_handle_streaming,
    ):
        mock_ability_cls.return_value.can.return_value = True
        mock_service = mock_workflow_service_cls.return_value
        mock_service.get_workflow.return_value = MagicMock(mode=WorkflowMode.SEQUENTIAL, project='test')
        mock_service.find_workflow_execution_by_id.return_value = MagicMock(execution_id=EXECUTION_ID, history=[])

        parent = MagicMock()
        workflow = parent.workflow
        workflow.workflow_execution_service.start_progress.return_value = 'Interrupted'
        mock_workflow_executor_cls.create_executor.return_value = workflow
        parent.attach_mock(mock_handle_streaming, 'handle_streaming')

        yield parent, mock_workflow_executor_cls


def _resume(background_tasks, stream=False):
    from fastapi import Request

    from codemie.rest_api.routers.workflow_executions import resume_workflow_execution

    return resume_workflow_execution(
        workflow_id=WORKFLOW_ID,
        execution_id=EXECUTION_ID,
        background_tasks=background_tasks,
        raw_request=MagicMock(spec=Request),
        user=USER,
        propagate_headers=False,
        disable_cache=True,
        stream=stream,
        body=None,
    )


def _call_names(parent):
    return [c[0] for c in parent.mock_calls]


def test_resume_sets_in_progress_before_scheduling_background_run(resume_deps):
    parent, _ = resume_deps

    response = _resume(parent.background_tasks)

    names = _call_names(parent)
    assert names.index('workflow.workflow_execution_service.start_progress') < names.index('background_tasks.add_task')
    assert response.message == 'Workflow execution has been resumed'
    parent.workflow.workflow_execution_service.revert_progress.assert_not_called()


def test_resume_stream_sets_in_progress_before_building_streaming_response(resume_deps):
    parent, _ = resume_deps

    response = _resume(parent.background_tasks, stream=True)

    names = _call_names(parent)
    assert names.index('workflow.workflow_execution_service.start_progress') < names.index('handle_streaming')
    assert response is parent.handle_streaming.return_value


def test_resume_reverts_status_and_returns_500_when_scheduling_fails(resume_deps):
    from codemie.core.exceptions import ExtendedHTTPException

    parent, _ = resume_deps
    parent.background_tasks.add_task.side_effect = RuntimeError('boom')

    with pytest.raises(ExtendedHTTPException) as exc_info:
        _resume(parent.background_tasks)

    assert exc_info.value.code == 500
    parent.workflow.workflow_execution_service.revert_progress.assert_called_once_with('Interrupted')


def test_resume_keeps_original_500_when_revert_fails(resume_deps):
    from codemie.core.exceptions import ExtendedHTTPException

    parent, _ = resume_deps
    parent.background_tasks.add_task.side_effect = RuntimeError('boom')
    parent.workflow.workflow_execution_service.revert_progress.side_effect = OSError('db down')

    with pytest.raises(ExtendedHTTPException) as exc_info:
        _resume(parent.background_tasks)

    assert exc_info.value.code == 500
    assert 'boom' in exc_info.value.details


def test_resume_does_not_touch_status_when_create_executor_fails(resume_deps):
    from codemie.core.exceptions import ExtendedHTTPException

    parent, mock_workflow_executor_cls = resume_deps
    mock_workflow_executor_cls.create_executor.side_effect = RuntimeError('cannot build')

    with pytest.raises(ExtendedHTTPException) as exc_info:
        _resume(parent.background_tasks)

    assert exc_info.value.code == 500
    parent.workflow.workflow_execution_service.start_progress.assert_not_called()
    parent.workflow.workflow_execution_service.revert_progress.assert_not_called()
