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

import socket

import pytest

from codemie.configs import config
from codemie.enterprise.workflow_recovery_service.port import BackendRecoveryPort, WorkflowRecoveryNotImplementedError
from codemie.workflows.execution_registry import ExecutionRegistry, execution_registry


def test_pod_id_prefers_pod_name(monkeypatch) -> None:
    monkeypatch.setenv("POD_NAME", "pod-1")
    assert BackendRecoveryPort().pod_id() == "pod-1"


def test_pod_id_falls_back_to_hostname(monkeypatch) -> None:
    monkeypatch.delenv("POD_NAME", raising=False)
    assert BackendRecoveryPort().pod_id() == socket.gethostname()


@pytest.fixture
def registry() -> ExecutionRegistry:
    previous = execution_registry.enabled
    execution_registry.set_enabled(True)
    yield execution_registry
    execution_registry.set_enabled(previous)


def _set_limit(monkeypatch, limit: int) -> None:
    monkeypatch.setattr(config, "WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD", limit)


def test_has_local_capacity_count_below_limit(monkeypatch, registry) -> None:
    port = BackendRecoveryPort()
    _set_limit(monkeypatch, 2)
    with registry.run("e1"):
        assert port.has_local_capacity() is True
        assert registry.reserve_slot("e2", 2) is True
        assert port.has_local_capacity() is False
        # The setting is read per call: a new limit applies without a restart.
        _set_limit(monkeypatch, 3)
        assert port.has_local_capacity() is True
        registry.release_slot("e2")


def test_is_execution_live(registry) -> None:
    port = BackendRecoveryPort()
    with registry.run("e1"):
        assert port.is_execution_live("e1") is True
        assert port.is_execution_live("unknown") is False
        assert port.is_execution_live("") is False
    assert port.is_execution_live("e1") is False


def test_is_draining_is_false() -> None:
    assert BackendRecoveryPort().is_draining() is False


def test_reserve_and_release_slot_delegate_with_the_config_limit(monkeypatch, registry) -> None:
    port = BackendRecoveryPort()
    _set_limit(monkeypatch, 1)
    assert port.reserve_slot("e1") is True
    assert port.reserve_slot("e1") is True  # a held id takes no second slot
    assert port.reserve_slot("e2") is False
    port.release_slot("e1")
    assert port.reserve_slot("e2") is True
    port.release_slot("e2")
    port.release_slot("e2")  # idempotent


def test_pending_slot_is_not_live_but_a_running_id_is(monkeypatch, registry) -> None:
    port = BackendRecoveryPort()
    _set_limit(monkeypatch, 2)
    assert port.reserve_slot("e1") is True
    assert port.is_execution_live("e1") is False
    port.release_slot("e1")
    with registry.run("e1"):
        assert port.is_execution_live("e1") is True


def test_an_id_held_by_recovery_but_not_running_is_not_live(monkeypatch, registry) -> None:
    from codemie.enterprise.workflow_recovery_service import hooks as recovery_hooks

    # The recovery service holds a claim on the id (HeldExecutions), but no run of it is active in this process.
    monkeypatch.setattr(recovery_hooks, "held_generation", lambda execution_id: 3)
    assert BackendRecoveryPort().is_execution_live("e1") is False


@pytest.mark.asyncio
async def test_mark_execution_triage_raises_when_awaited() -> None:
    with pytest.raises(WorkflowRecoveryNotImplementedError):
        await BackendRecoveryPort().mark_execution_triage("e", "r")


def test_is_notimplementederror_subclass() -> None:
    assert issubclass(WorkflowRecoveryNotImplementedError, NotImplementedError)


# --- resume_locally and the signatures of the package port -------------------------------------------


def _params(function) -> list[str]:
    import inspect

    return [name for name in inspect.signature(function).parameters if name != "self"]


def test_port_members_match_the_installed_package_protocol() -> None:
    models = pytest.importorskip("codemie_enterprise.workflow_recovery.models")
    protocol = models.RecoveryBackendPort
    members = [name for name in vars(protocol) if not name.startswith("_") and callable(getattr(protocol, name))]
    assert "is_execution_live" in members
    for name in members:
        assert _params(getattr(BackendRecoveryPort, name)) == _params(getattr(protocol, name)), name


def test_mark_execution_members_still_raise() -> None:
    import asyncio

    port = BackendRecoveryPort()
    with pytest.raises(WorkflowRecoveryNotImplementedError):
        asyncio.run(port.mark_execution_triage("e", "r"))


# --- list_recovery_candidates and mark_execution_recovering ------------------------------------------


@pytest.mark.asyncio
async def test_list_recovery_candidates_maps_rows_and_running_steps() -> None:
    from unittest.mock import patch

    from codemie.core.workflow_models.workflow_execution import (
        WorkflowExecution,
        WorkflowExecutionState,
        WorkflowExecutionStatusEnum,
    )

    roots = [
        ("e1", WorkflowExecutionStatusEnum.RECOVERING, 2),
        ("e2", WorkflowExecutionStatusEnum.RECOVERING, 5),
    ]
    with (
        patch.object(WorkflowExecution, "list_managed_roots", return_value=roots) as list_roots,
        patch.object(WorkflowExecutionState, "latest_in_progress_step_names", return_value={"e1": "step-a"}) as steps,
    ):
        result = await BackendRecoveryPort().list_recovery_candidates("RECOVERING")

    list_roots.assert_called_once_with(WorkflowExecutionStatusEnum.RECOVERING)
    steps.assert_called_once_with(["e1", "e2"])
    assert [(c.execution_id, c.status, c.running_step, c.generation) for c in result] == [
        ("e1", "RECOVERING", "step-a", 2),
        ("e2", "RECOVERING", None, 5),
    ]


@pytest.mark.asyncio
async def test_list_recovery_candidates_rejects_unknown_status_before_any_query() -> None:
    from unittest.mock import patch

    from codemie.core.workflow_models.workflow_execution import WorkflowExecution

    with patch.object(WorkflowExecution, "list_managed_roots") as list_roots:
        with pytest.raises(ValueError):
            await BackendRecoveryPort().list_recovery_candidates("SUCCEEDED")  # type: ignore[arg-type]
    list_roots.assert_not_called()


@pytest.mark.asyncio
async def test_mark_execution_recovering_delegates_and_returns_the_bool() -> None:
    from unittest.mock import patch

    from codemie.core.workflow_models.workflow_execution import WorkflowExecution

    with patch.object(WorkflowExecution, "mark_recovering", side_effect=[True, False]) as mark:
        port = BackendRecoveryPort()
        assert await port.mark_execution_recovering("e", "lease expired", 3) is True
        assert await port.mark_execution_recovering("e", "lease expired", 4) is False
    assert [c.args for c in mark.call_args_list] == [("e", 3), ("e", 4)]


@pytest.mark.asyncio
async def test_resume_locally_runs_the_service_under_the_passed_generation_without_a_second_claim() -> None:
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from codemie.service.workflow_recovery import automatic_resume
    from codemie.service.workflow_recovery import resume_locally as module

    executor = SimpleNamespace(progress_written=False)
    prepare, start = MagicMock(return_value=executor), MagicMock()
    row = MagicMock(id="row-1", recovery_generation=4)

    with (
        patch.object(automatic_resume, "build_callbacks", return_value=(prepare, start)) as build,
        patch.object(module.WorkflowService, "find_workflow_execution_by_id", return_value=row),
        patch.object(module.WorkflowExecution, "set_recovery_generation") as cas,
        patch.object(module.WorkflowExecution, "mark_in_progress_from_recovering", return_value=True) as mark,
        patch.object(module.recovery_hooks, "manual_resume_claim") as manual,
        patch.object(module.recovery_hooks, "operator_resume_claim") as operator,
    ):
        await BackendRecoveryPort().resume_locally("e", 4)

    build.assert_called_once_with("e")
    manual.assert_not_called()
    operator.assert_not_called()
    cas.assert_not_called()
    mark.assert_called_once_with("e", 4)
    assert prepare.call_args.args[0].held == 4
    start.assert_called_once_with(executor)


@pytest.mark.asyncio
async def test_resume_locally_returns_start_result() -> None:
    from unittest.mock import patch

    from codemie_enterprise.workflow_recovery.models import StartResult

    from codemie.service.workflow_recovery import automatic_resume
    from codemie.service.workflow_recovery import resume_locally as module

    started = module.ResumeLocallyOutcome(module.ResumeResult.STARTED)
    refused = module.ResumeLocallyOutcome(module.ResumeResult.NOT_APPLIED, "ownership_lost")
    port = BackendRecoveryPort()
    with patch.object(automatic_resume, "build_callbacks", return_value=(None, None)):
        with patch.object(module, "resume_locally", return_value=started):
            assert await port.resume_locally("e", 4) is StartResult.STARTED
        with patch.object(module, "resume_locally", return_value=refused):
            assert await port.resume_locally("e", 4) is StartResult.NOT_APPLIED


@pytest.mark.asyncio
async def test_resume_locally_error_releases_the_slot_and_raises(monkeypatch, registry) -> None:
    from unittest.mock import patch

    from codemie.service.workflow_recovery import automatic_resume
    from codemie.service.workflow_recovery import resume_locally as module

    _set_limit(monkeypatch, 1)
    port = BackendRecoveryPort()
    assert port.reserve_slot("e") is True
    error = module.ResumeLocallyOutcome(module.ResumeResult.ERROR, "start_error", error=ValueError("boom"))
    with (
        patch.object(automatic_resume, "build_callbacks", return_value=(None, None)),
        patch.object(module, "resume_locally", return_value=error),
    ):
        with pytest.raises(RuntimeError):
            await port.resume_locally("e", 4)
    assert port.has_local_capacity() is True


@pytest.mark.asyncio
async def test_resume_locally_calls_are_not_serialised() -> None:
    import asyncio
    import threading
    from unittest.mock import patch

    from codemie.service.workflow_recovery import automatic_resume
    from codemie.service.workflow_recovery import resume_locally as module

    running, peak, lock = 0, 0, threading.Lock()
    all_in = threading.Barrier(6, timeout=5)

    def slow_service(*args, **kwargs):
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        all_in.wait()  # only passes when all six calls run at once
        with lock:
            running -= 1
        return module.ResumeLocallyOutcome(module.ResumeResult.STARTED)

    port = BackendRecoveryPort()
    with (
        patch.object(automatic_resume, "build_callbacks", return_value=(None, None)),
        patch.object(module, "resume_locally", side_effect=slow_service),
    ):
        await asyncio.gather(*(port.resume_locally(f"e{i}", 1) for i in range(6)))

    assert peak == 6
