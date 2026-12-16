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

"""Runtime contract fields on the execution GET, list and create responses."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from codemie.core.workflow_models import WorkflowExecution, WorkflowExecutionResponse
from codemie.core.workflow_models.workflow_execution_findings import WorkflowExecutionStateFinding
from codemie.rest_api.routers.workflow_executions import get_workflow_execution
from codemie.rest_api.security.user import User
from codemie.service.workflow_service import WorkflowService

RUNTIME_KEYS = {"findings", "findings_total", "dropped_count"}
PROVENANCE = {"source": "node-a", "kind": "output"}


def _execution(findings_total: int = 0) -> WorkflowExecution:
    return WorkflowExecution(
        id="row-1",
        workflow_id="wf-1",
        execution_id="exec-1",
        config_hash="secret-hash",
        findings_total=findings_total,
    )


def _finding() -> WorkflowExecutionStateFinding:
    return WorkflowExecutionStateFinding(
        id="f-1",
        execution_id="exec-1",
        execution_state_id="es-1",
        state_id="node-b",
        iteration_key="|0|0",
        check="input",
        field="topic",
        expected="string",
        actual="int",
        mode="warn",
        message="topic is not a string",
        provenance=PROVENANCE,
    )


def _dump(response: WorkflowExecutionResponse) -> dict:
    return response.model_dump(mode="json", by_alias=True)


@pytest.fixture
def flag():
    with patch("codemie.service.workflow_service.runtime_checks_enabled") as enabled:
        yield enabled


def _get(execution: WorkflowExecution) -> WorkflowExecutionResponse:
    with (
        patch("codemie.rest_api.routers.workflow_executions.WorkflowService") as service,
        patch("codemie.rest_api.routers.workflow_executions.Ability") as ability,
    ):
        ability.return_value.can.return_value = True
        service.return_value.find_workflow_execution_by_id.return_value = execution
        service.hydrate_execution_cost = AsyncMock(return_value=None)
        service.build_execution_response = WorkflowService.build_execution_response
        return asyncio.run(get_workflow_execution("exec-1", user=User(id="u-1")))


def test_get_with_flag_on_returns_findings_total_and_dropped_count(flag):
    flag.return_value = True
    with patch.object(WorkflowService, "_load_findings", return_value=(4, [_finding()])):
        body = _dump(_get(_execution(findings_total=4)))

    assert body["findings_total"] == 4
    assert body["dropped_count"] == 3
    [finding] = body["findings"]
    assert finding["id"] == "f-1"
    assert finding["execution_state_id"] == "es-1"
    assert finding["state_id"] == "node-b"
    assert finding["iteration_key"] == "|0|0"
    assert finding["check"] == "input"
    assert finding["field"] == "topic"
    assert finding["expected"] == "string"
    assert finding["actual"] == "int"
    assert finding["mode"] == "warn"
    assert finding["message"] == "topic is not a string"
    assert finding["provenance"] == PROVENANCE


def test_get_takes_the_total_from_the_findings_snapshot_not_the_execution_row_read_before(flag):
    """A first finding committed between the execution read and the findings read must not show with a total of 0."""
    flag.return_value = True
    with patch.object(WorkflowService, "_load_findings", return_value=(1, [_finding()])):
        body = _dump(_get(_execution(findings_total=0)))

    assert (body["findings_total"], body["dropped_count"], len(body["findings"])) == (1, 0, 1)


def test_list_takes_the_total_from_the_counts_snapshot_not_the_execution_rows_read_before(flag):
    flag.return_value = True
    with patch.object(WorkflowService, "_saved_finding_counts", return_value={"exec-1": (3, 1)}):
        [item] = WorkflowService.build_execution_responses([_execution(findings_total=0)])

    body = _dump(item)
    assert (body["findings_total"], body["dropped_count"]) == (3, 2)


def test_get_with_flag_off_has_none_of_the_runtime_keys(flag):
    flag.return_value = False
    with patch.object(WorkflowService, "_load_findings") as load:
        body = _dump(_get(_execution(findings_total=4)))

    assert not RUNTIME_KEYS & body.keys()
    load.assert_not_called()


def test_list_with_flag_on_returns_counts_per_item_and_no_findings(flag):
    flag.return_value = True
    first, second = _execution(findings_total=5), _execution(findings_total=0)
    second.execution_id = "exec-2"
    with patch.object(WorkflowService, "_saved_finding_counts", return_value={"exec-1": (5, 2)}) as counts:
        items = WorkflowService.build_execution_responses([first, second])

    counts.assert_called_once_with(["exec-1", "exec-2"])
    bodies = [_dump(item) for item in items]
    assert [(b["findings_total"], b["dropped_count"]) for b in bodies] == [(5, 3), (0, 0)]
    assert all("findings" not in b for b in bodies)


def test_list_with_flag_off_has_none_of_the_runtime_keys(flag):
    flag.return_value = False
    with patch.object(WorkflowService, "_saved_finding_counts") as counts:
        items = WorkflowService.build_execution_responses([_execution(findings_total=5)])

    assert not RUNTIME_KEYS & _dump(items[0]).keys()
    counts.assert_not_called()


def test_config_hash_is_never_exposed(flag):
    flag.return_value = True
    with patch.object(WorkflowService, "_load_findings", return_value=(0, [])):
        get_body = _dump(_get(_execution()))
    with patch.object(WorkflowService, "_saved_finding_counts", return_value={}):
        list_body = _dump(WorkflowService.build_execution_responses([_execution()])[0])

    assert "config_hash" not in get_body
    assert "config_hash" not in list_body


def test_get_survives_a_findings_read_error(flag):
    flag.return_value = True
    with patch.object(WorkflowService, "_load_findings", side_effect=RuntimeError("no such table")):
        body = _dump(_get(_execution(findings_total=2)))

    assert not RUNTIME_KEYS & {key for key, value in body.items() if value not in (None, [])}


def test_list_survives_a_findings_count_error(flag):
    flag.return_value = True
    with patch.object(WorkflowService, "_saved_finding_counts", side_effect=RuntimeError("db")):
        items = WorkflowService.build_execution_responses([_execution(findings_total=2)])

    assert len(items) == 1
    assert not _dump(items[0]).get("findings_total")


def _create(flag_enabled: bool, execution: WorkflowExecution) -> dict:
    """Call the create route in background mode with its collaborators stubbed; return the response body."""
    from fastapi import BackgroundTasks, Request

    from codemie.core.workflow_models import CreateWorkflowExecutionRequest
    from codemie.core.workflow_models.workflow_config import WorkflowConfig, WorkflowMode
    from codemie.rest_api.routers.workflow_executions import create_workflow_execution

    config = WorkflowConfig(name="wf", description="d", mode=WorkflowMode.SEQUENTIAL, project="p")
    module = "codemie.rest_api.routers.workflow_executions"
    with (
        patch(f"{module}._validate_workflow_supports_files_and_raise"),
        patch(f"{module}._validate_remote_entities_and_raise"),
        patch(f"{module}.Ability") as ability,
        patch(f"{module}.request_summary_manager_module"),
        patch(f"{module}.set_disable_prompt_cache"),
        patch(f"{module}.WorkflowExecutor"),
        patch(f"{module}.WorkflowService") as service,
        patch("codemie.service.workflow_service.runtime_checks_enabled", return_value=flag_enabled),
    ):
        # The runtime fields come from the real builder that GET and list use
        service.build_execution_response.side_effect = WorkflowService.build_execution_response
        ability.return_value.can.return_value = True
        service.return_value.get_workflow.return_value = config
        service.return_value.create_workflow_execution.return_value = execution
        return create_workflow_execution(
            request=CreateWorkflowExecutionRequest(user_input="hi"),
            workflow_id="wf-1",
            background_tasks=MagicMock(spec=BackgroundTasks),
            raw_request=MagicMock(spec=Request),
            user=User(id="u-1"),
        )


@pytest.mark.parametrize("flag_enabled", [True, False])
def test_create_never_exposes_config_hash(flag_enabled):
    body = _create(flag_enabled, _execution())

    assert body["execution_id"] == "exec-1"
    assert "config_hash" not in body


def test_create_with_flag_on_has_the_runtime_fields_like_get():
    body = _create(True, _execution())

    assert body["findings_total"] == 0
    assert body["dropped_count"] == 0


def test_create_with_flag_off_has_no_runtime_fields():
    body = _create(False, _execution(findings_total=3))

    assert not RUNTIME_KEYS & body.keys()


STOP_PAYLOAD = '{"error": "authentication_required", "cause": "user_token_required", "node_name": "step_2"}'


def test_get_returns_the_output_so_the_ui_can_read_the_cause_of_a_sign_in_stop(flag):
    flag.return_value = False
    execution = _execution()
    execution.output = STOP_PAYLOAD

    body = _dump(_get(execution))

    assert body["output"] == STOP_PAYLOAD


def test_get_returns_a_null_output_for_a_run_with_no_output(flag):
    flag.return_value = False

    body = _dump(_get(_execution()))

    assert "output" in body
    assert body["output"] is None
