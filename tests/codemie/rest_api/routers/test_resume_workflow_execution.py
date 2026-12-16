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

import contextlib
from types import SimpleNamespace

import pytest
from httpx import AsyncClient, ASGITransport
from unittest.mock import patch, MagicMock

from codemie.core.models import BaseResponse
from codemie.core.workflow_models.workflow_execution import ResumeWorkflowExecutionRequest, WorkflowExecutionStatusEnum
from codemie.rest_api.main import app
from codemie.rest_api.security.authentication import authenticate as authenticate_dependency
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
    mock_execution.workflow_id = WORKFLOW_ID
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
    mock_execution.workflow_id = WORKFLOW_ID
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


@pytest.fixture(autouse=True)
def _core_row_store():
    """The resume service reads and writes the row itself: keep it off the database in every router test."""
    with patch('codemie.service.workflow_recovery.resume_locally.WorkflowService') as core_service_cls:
        yield core_service_cls


def _claim(result):
    from codemie.enterprise.workflow_recovery_service.hooks import ClaimOutcome

    return ClaimOutcome(result, 4 if result == 'applied' else None)


@contextlib.contextmanager
def _patched_hooks():
    """Patch the recovery primitives on the real hooks module, so its helpers still run."""
    from codemie.enterprise.workflow_recovery_service import hooks as real

    names = [
        'manual_resume_claim',
        'operator_resume_claim',
        'is_owned_by_running_pod',
        'release_interruption',
        'release_terminal',
        'held_generation',
    ]
    mocks = {n: MagicMock() for n in names}
    with patch.multiple(real, **mocks):
        yield SimpleNamespace(**mocks)


@pytest.fixture
def resume_env():
    with (
        patch('codemie.rest_api.routers.workflow_executions.WorkflowExecutor') as executor_cls,
        patch('codemie.rest_api.routers.workflow_executions.Ability') as ability_cls,
        patch(
            'codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user'
        ) as authenticate,
        patch('codemie.rest_api.routers.workflow_executions.WorkflowService') as service_cls,
        patch('codemie.rest_api.routers.workflow_executions.request_summary_manager_module'),
        patch('codemie.service.workflow_recovery.resume_locally.WorkflowService') as core_service_cls,
        patch('codemie.service.workflow_recovery.resume_locally.WorkflowExecution'),
        _patched_hooks() as hooks,
    ):
        authenticate.return_value = USER
        # Other router test modules leave their own authenticate override on the shared app: pin this user.
        previous_override = app.dependency_overrides.get(authenticate_dependency)
        app.dependency_overrides[authenticate_dependency] = lambda: USER
        ability_cls.return_value.can.return_value = True
        service = MagicMock()
        service.get_workflow.return_value = MagicMock(mode='sequential', project='test')
        execution = MagicMock()
        execution.execution_id = EXECUTION_ID
        execution.workflow_id = WORKFLOW_ID
        execution.history = []
        execution.overall_status = WorkflowExecutionStatusEnum.IN_PROGRESS
        service.find_workflow_execution_by_id.return_value = execution
        core_service_cls.find_workflow_execution_by_id.return_value = execution
        service_cls.return_value = service
        hooks.manual_resume_claim.return_value = _claim('unmanaged')
        hooks.is_owned_by_running_pod.return_value = False
        # Nothing is held before the claim of a request; after it, the generation of an applied _claim.
        hooks.held_generation.side_effect = lambda _id: 4 if hooks.manual_resume_claim.called else None
        try:
            yield executor_cls, service, hooks
        finally:
            if previous_override is None:
                app.dependency_overrides.pop(authenticate_dependency, None)
            else:
                app.dependency_overrides[authenticate_dependency] = previous_override


async def _resume(**params):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url='http://testserver') as ac:
        return await ac.put(RESUME_URL, params=params, json={'user_input': 'hi'}, headers={'user-id': USER_ID})


@pytest.mark.asyncio
@pytest.mark.parametrize('stream', [False, True])
async def test_resume_claim_applied_runs_executor_without_recovery_management(resume_env, stream):
    executor_cls, _, hooks = resume_env
    hooks.manual_resume_claim.return_value = _claim('applied')
    with patch('codemie.rest_api.routers.workflow_executions._handle_streaming_execution') as streaming:
        streaming.return_value = BaseResponse(message='streamed')
        response = await _resume(stream=str(stream).lower())
    assert response.status_code == 200
    executor_cls.create_executor.assert_called_once()
    assert not executor_cls.create_executor.call_args.kwargs.get('manage_recovery', False)
    hooks.release_interruption.assert_not_called()


@pytest.mark.asyncio
async def test_resume_not_applied_and_owned_returns_409(resume_env):
    executor_cls, service, hooks = resume_env
    hooks.manual_resume_claim.return_value = _claim('not_applied')
    hooks.is_owned_by_running_pod.return_value = True
    response = await _resume()
    assert response.status_code == 409
    assert response.json()['error']['message'] == 'execution is already owned by a running pod'
    executor_cls.create_executor.assert_not_called()
    service.append_user_message_on_resume.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'row_status',
    [
        WorkflowExecutionStatusEnum.INTERRUPTED,
        WorkflowExecutionStatusEnum.AUTHENTICATION_REQUIRED,
        WorkflowExecutionStatusEnum.SUCCEEDED,
        WorkflowExecutionStatusEnum.FAILED,
        WorkflowExecutionStatusEnum.ABORTED,
    ],
)
async def test_resume_owner_left_on_a_row_that_is_not_in_progress_runs(resume_env, row_status):
    executor_cls, service, hooks = resume_env
    service.find_workflow_execution_by_id.return_value.overall_status = row_status
    service.find_workflow_execution_by_id.return_value.created_by = SimpleNamespace(user_id=USER_ID)
    hooks.manual_resume_claim.return_value = _claim('not_applied')
    hooks.is_owned_by_running_pod.return_value = True  # a live owner pod, but not running this execution
    response = await _resume()
    assert response.status_code == 200
    hooks.is_owned_by_running_pod.assert_not_called()
    executor_cls.create_executor.assert_called_once()


@pytest.mark.asyncio
async def test_resume_refused_on_recovering_row_without_consulting_owner(resume_env):
    executor_cls, service, hooks = resume_env
    service.find_workflow_execution_by_id.return_value.overall_status = WorkflowExecutionStatusEnum.RECOVERING
    hooks.manual_resume_claim.return_value = _claim('not_applied')
    hooks.is_owned_by_running_pod.return_value = False  # no live owner, yet the detector owns the recovery
    response = await _resume()
    assert response.status_code == 409
    hooks.is_owned_by_running_pod.assert_not_called()
    executor_cls.create_executor.assert_not_called()
    service.append_user_message_on_resume.assert_not_called()


@pytest.mark.asyncio
async def test_resume_not_applied_and_not_owned_runs_as_today(resume_env):
    executor_cls, _, hooks = resume_env
    hooks.manual_resume_claim.return_value = _claim('not_applied')
    hooks.is_owned_by_running_pod.return_value = False  # no record, or an owner read error
    response = await _resume()
    assert response.status_code == 200
    executor_cls.create_executor.assert_called_once()
    hooks.release_interruption.assert_not_called()


@pytest.mark.asyncio
async def test_resume_unmanaged_runs_as_today(resume_env):
    executor_cls, _, hooks = resume_env
    response = await _resume()
    assert response.status_code == 200
    hooks.is_owned_by_running_pod.assert_not_called()
    executor_cls.create_executor.assert_called_once()


@pytest.mark.asyncio
async def test_resume_executor_failure_after_claim_releases_and_returns_500(resume_env):
    executor_cls, service, hooks = resume_env
    service.find_workflow_execution_by_id.return_value.overall_status = WorkflowExecutionStatusEnum.INTERRUPTED
    hooks.manual_resume_claim.return_value = _claim('applied')
    executor_cls.create_executor.side_effect = ValueError('boom')
    response = await _resume()
    assert response.status_code == 500
    hooks.release_interruption.assert_called_once_with(EXECUTION_ID)
    hooks.release_terminal.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('row_status', ['SUCCEEDED', 'FAILED', 'ABORTED'])
async def test_resume_executor_failure_after_claim_of_terminal_row_restores_terminal(resume_env, row_status):
    executor_cls, service, hooks = resume_env
    service.find_workflow_execution_by_id.return_value.overall_status = WorkflowExecutionStatusEnum[row_status]
    hooks.manual_resume_claim.return_value = _claim('applied')
    executor_cls.create_executor.side_effect = ValueError('boom')
    response = await _resume()
    assert response.status_code == 500
    assert 'error' in response.json()
    hooks.release_terminal.assert_called_once_with(EXECUTION_ID, row_status)
    hooks.release_interruption.assert_not_called()


@pytest.mark.asyncio
async def test_resume_executor_failure_without_claim_does_not_release(resume_env):
    executor_cls, _, hooks = resume_env
    executor_cls.create_executor.side_effect = ValueError('boom')
    response = await _resume()
    assert response.status_code == 500
    hooks.release_interruption.assert_not_called()


@pytest.mark.asyncio
async def test_resume_needs_triage_row_resumes_through_the_operator_source(resume_env):
    executor_cls, service, hooks = resume_env
    service.find_workflow_execution_by_id.return_value.overall_status = WorkflowExecutionStatusEnum.NEEDS_TRIAGE
    service.find_workflow_execution_by_id.return_value.recovery_generation = 3
    hooks.operator_resume_claim.return_value = _claim('applied')
    response = await _resume()
    assert response.status_code == 200
    hooks.operator_resume_claim.assert_called_once_with(EXECUTION_ID, 3)
    hooks.manual_resume_claim.assert_not_called()
    executor_cls.create_executor.assert_called_once()


@pytest.mark.asyncio
async def test_resume_needs_triage_refused_claim_returns_409_and_runs_nothing(resume_env):
    executor_cls, service, hooks = resume_env
    service.find_workflow_execution_by_id.return_value.overall_status = WorkflowExecutionStatusEnum.NEEDS_TRIAGE
    hooks.operator_resume_claim.return_value = _claim('not_applied')
    response = await _resume()
    assert response.status_code == 409
    executor_cls.create_executor.assert_not_called()


@pytest.mark.asyncio
async def test_resume_claim_error_returns_500_releases_claim_and_starts_nothing(resume_env):
    executor_cls, _, hooks = resume_env
    hooks.manual_resume_claim.return_value = _claim('error')
    response = await _resume()
    assert response.status_code == 500
    executor_cls.create_executor.assert_not_called()
    hooks.release_interruption.assert_called_once_with(EXECUTION_ID)


ROUTER = 'codemie.rest_api.routers.workflow_executions'


def _call_resume(background_tasks, stream=False):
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


@pytest.fixture
def resume_order(resume_env):
    """Record status writes on the row and the start of the run in one list, in call order."""
    executor_cls, service, _ = resume_env
    row = service.find_workflow_execution_by_id.return_value
    row.overall_status = WorkflowExecutionStatusEnum.INTERRUPTED
    order = []

    def record_write(*_args, **_kwargs):
        order.append(('write', row.overall_status))

    row.update.side_effect = record_write
    row.update_guarded.side_effect = record_write
    background_tasks = MagicMock()
    background_tasks.add_task.side_effect = lambda *_a, **_k: order.append(('schedule',))
    with (
        patch(f'{ROUTER}._handle_streaming_execution') as handle_streaming,
        patch(f'{ROUTER}.set_disable_prompt_cache'),
        patch(f'{ROUTER}.ThreadedGenerator'),
        patch(f'{ROUTER}.ThoughtQueue'),
        patch(f'{ROUTER}.DualQueue'),
    ):
        handle_streaming.side_effect = lambda *_a, **_k: order.append(('stream',)) or 'streaming-response'
        yield SimpleNamespace(order=order, row=row, background_tasks=background_tasks, executor_cls=executor_cls)


def test_resume_sets_in_progress_before_scheduling_background_run(resume_order):
    response = _call_resume(resume_order.background_tasks)

    assert resume_order.order == [('write', WorkflowExecutionStatusEnum.IN_PROGRESS), ('schedule',)]
    assert response.message == 'Workflow execution has been resumed'


def test_resume_stream_sets_in_progress_before_building_streaming_response(resume_order):
    response = _call_resume(resume_order.background_tasks, stream=True)

    assert resume_order.order == [('write', WorkflowExecutionStatusEnum.IN_PROGRESS), ('stream',)]
    assert response == 'streaming-response'


def test_resume_reverts_status_and_returns_500_when_scheduling_fails(resume_order):
    from codemie.core.exceptions import ExtendedHTTPException

    def fail_schedule(*_a, **_k):
        raise RuntimeError('boom')

    resume_order.background_tasks.add_task.side_effect = fail_schedule

    with pytest.raises(ExtendedHTTPException) as exc_info:
        _call_resume(resume_order.background_tasks)

    assert exc_info.value.code == 500
    assert resume_order.order[-1] == ('write', WorkflowExecutionStatusEnum.INTERRUPTED)


def test_resume_keeps_original_500_when_revert_fails(resume_order):
    from codemie.core.exceptions import ExtendedHTTPException

    writes = []

    def write_then_fail(*_a, **_k):
        writes.append(resume_order.row.overall_status)
        if len(writes) > 1:
            raise OSError('db down')

    resume_order.row.update.side_effect = write_then_fail
    resume_order.row.update_guarded.side_effect = write_then_fail

    def fail_schedule(*_a, **_k):
        raise RuntimeError('boom')

    resume_order.background_tasks.add_task.side_effect = fail_schedule

    with pytest.raises(ExtendedHTTPException) as exc_info:
        _call_resume(resume_order.background_tasks)

    assert exc_info.value.code == 500
    assert 'boom' in exc_info.value.details


def test_resume_does_not_touch_status_when_create_executor_fails(resume_order):
    from codemie.core.exceptions import ExtendedHTTPException

    resume_order.executor_cls.create_executor.side_effect = RuntimeError('cannot build')

    with pytest.raises(ExtendedHTTPException) as exc_info:
        _call_resume(resume_order.background_tasks)

    assert exc_info.value.code == 500
    assert resume_order.order == []


def test_resume_of_aborted_row_keeps_aborted(resume_order):
    """An abort wins over a resume: the row stays ABORTED and the executor skips the graph."""
    resume_order.row.overall_status = WorkflowExecutionStatusEnum.ABORTED

    _call_resume(resume_order.background_tasks)

    assert ('write', WorkflowExecutionStatusEnum.IN_PROGRESS) not in resume_order.order
    assert resume_order.row.overall_status == WorkflowExecutionStatusEnum.ABORTED


def _stopped_for_sign_in(service, created_by):
    execution = service.find_workflow_execution_by_id.return_value
    execution.overall_status = WorkflowExecutionStatusEnum.AUTHENTICATION_REQUIRED
    execution.created_by = created_by


@pytest.mark.asyncio
async def test_owner_only_resume_accepts_the_owner(resume_env):
    executor_cls, service, _ = resume_env
    _stopped_for_sign_in(service, SimpleNamespace(user_id=USER_ID))
    response = await _resume()
    assert response.status_code == 200
    executor_cls.create_executor.assert_called_once()


@pytest.mark.asyncio
async def test_owner_only_resume_refuses_another_user_with_403_and_builds_no_executor(resume_env):
    executor_cls, service, hooks = resume_env
    _stopped_for_sign_in(service, SimpleNamespace(user_id='someone-else'))
    response = await _resume()
    assert response.status_code == 403
    error = response.json()['error']
    assert error['message'] == 'Only the run owner can resume this execution'
    assert set(error) == {'message', 'details', 'help'}
    executor_cls.create_executor.assert_not_called()
    hooks.manual_resume_claim.assert_not_called()
    service.append_user_message_on_resume.assert_not_called()


@pytest.mark.asyncio
async def test_owner_only_resume_fails_closed_when_the_run_has_no_owner(resume_env):
    executor_cls, service, _ = resume_env
    _stopped_for_sign_in(service, None)
    response = await _resume()
    assert response.status_code == 403
    executor_cls.create_executor.assert_not_called()


@pytest.mark.asyncio
async def test_owner_only_resume_leaves_an_interrupted_run_open_to_another_user(resume_env):
    executor_cls, service, _ = resume_env
    execution = service.find_workflow_execution_by_id.return_value
    execution.overall_status = WorkflowExecutionStatusEnum.INTERRUPTED
    execution.created_by = SimpleNamespace(user_id='someone-else')
    response = await _resume()
    assert response.status_code == 200
    executor_cls.create_executor.assert_called_once()


def _waiting_for_triage(service, can_write):
    from codemie.core.ability import Action
    from codemie.rest_api.routers import workflow_executions as router

    service.find_workflow_execution_by_id.return_value.overall_status = WorkflowExecutionStatusEnum.NEEDS_TRIAGE
    router.Ability.return_value.can.side_effect = lambda action, _obj: action != Action.WRITE or can_write


@pytest.mark.asyncio
async def test_triage_resume_refuses_a_reader_without_write_with_403_and_builds_no_executor(resume_env):
    executor_cls, service, hooks = resume_env
    _waiting_for_triage(service, can_write=False)
    response = await _resume()
    assert response.status_code == 403
    error = response.json()['error']
    assert error['message'] == 'Only the run owner, a project manager or an admin can resume this execution'
    executor_cls.create_executor.assert_not_called()
    hooks.manual_resume_claim.assert_not_called()
    hooks.operator_resume_claim.assert_not_called()
    service.append_user_message_on_resume.assert_not_called()


@pytest.mark.asyncio
async def test_triage_resume_passes_the_check_for_a_user_with_write_on_the_execution(resume_env):
    executor_cls, service, hooks = resume_env
    _waiting_for_triage(service, can_write=True)
    service.find_workflow_execution_by_id.return_value.recovery_generation = 3
    hooks.operator_resume_claim.return_value = _claim('applied')
    response = await _resume()
    assert response.status_code == 200
    hooks.operator_resume_claim.assert_called_once_with(EXECUTION_ID, 3)
    executor_cls.create_executor.assert_called_once()


@pytest.mark.asyncio
async def test_resume_of_a_sign_in_stop_without_a_checkpoint_returns_409_and_keeps_the_status(resume_env):
    """Decision C: recovery off, no checkpointer: a stopped step cannot be resumed."""
    executor_cls, service, hooks = resume_env
    row = service.find_workflow_execution_by_id.return_value
    row.overall_status = WorkflowExecutionStatusEnum.AUTHENTICATION_REQUIRED
    row.created_by = SimpleNamespace(user_id=USER_ID)
    row.checkpoints = []
    response = await _resume()
    assert response.status_code == 409
    assert response.json()['error']['message'] == 'execution has no checkpoint to resume from'
    executor_cls.create_executor.assert_not_called()
    service.append_user_message_on_resume.assert_not_called()
    hooks.manual_resume_claim.assert_not_called()
    assert row.overall_status == WorkflowExecutionStatusEnum.AUTHENTICATION_REQUIRED


@pytest.mark.asyncio
async def test_resume_of_a_sign_in_stop_with_a_checkpoint_runs(resume_env):
    executor_cls, service, _ = resume_env
    row = service.find_workflow_execution_by_id.return_value
    row.overall_status = WorkflowExecutionStatusEnum.AUTHENTICATION_REQUIRED
    row.created_by = SimpleNamespace(user_id=USER_ID)
    row.checkpoints = [MagicMock()]
    response = await _resume()
    assert response.status_code == 200
    executor_cls.create_executor.assert_called_once()


@pytest.mark.asyncio
async def test_resume_of_a_sign_in_stop_is_refused_while_the_stopped_run_still_works(resume_env):
    """Thread 3: a parallel sibling still runs on this pod after the node wrote the stop."""
    executor_cls, service, hooks = resume_env
    row = service.find_workflow_execution_by_id.return_value
    row.overall_status = WorkflowExecutionStatusEnum.AUTHENTICATION_REQUIRED
    row.created_by = SimpleNamespace(user_id=USER_ID)
    row.checkpoints = [MagicMock()]
    with patch('codemie.rest_api.routers.workflow_executions.execution_registry') as registry:
        registry.is_live.return_value = True
        response = await _resume()
    assert response.status_code == 409
    assert response.json()['error']['message'] == 'execution is still ending its stop'
    executor_cls.create_executor.assert_not_called()
    hooks.manual_resume_claim.assert_not_called()


@pytest.mark.asyncio
async def test_resume_of_an_interrupted_run_without_a_checkpoint_is_not_touched(resume_env):
    executor_cls, service, _ = resume_env
    row = service.find_workflow_execution_by_id.return_value
    row.overall_status = WorkflowExecutionStatusEnum.INTERRUPTED
    row.checkpoints = []
    response = await _resume()
    assert response.status_code == 200
    executor_cls.create_executor.assert_called_once()
