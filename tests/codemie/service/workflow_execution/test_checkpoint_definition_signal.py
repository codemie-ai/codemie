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

from datetime import datetime, timezone
from inspect import signature
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from codemie.core.exceptions import NotFoundException
from codemie.core.workflow_models import WorkflowExecutionCheckpoint
from codemie.service.workflow_execution.workflow_execution_service import WorkflowExecutionService
from codemie.workflows.checkpoint_saver import CheckpointSaver


T1 = datetime(2026, 1, 2, 3, 4, 5)
T2 = datetime(2026, 1, 2, 3, 4, 6)
KEY = "workflow_definition_update_date"


def signal():
    method = getattr(WorkflowExecutionService, "get_checkpoint_definition_change", None)
    assert callable(method), "checkpoint definition change method is missing"
    return method("execution")


def checkpoint(metadata):
    return WorkflowExecutionCheckpoint(timestamp="1", data="unused", metadata=CheckpointSaver()._serialize(metadata))


def test_signal_accepts_only_execution_id_and_loads_execution_workflow():
    method = WorkflowExecutionService.get_checkpoint_definition_change
    assert list(signature(method).parameters) == ["execution_id"]
    execution = SimpleNamespace(workflow_id="actual-workflow", checkpoints=[checkpoint({KEY: T1.isoformat()})])
    with (
        patch(
            "codemie.core.workflow_models.WorkflowExecution.get_by_execution_id", return_value=[execution]
        ) as find_exec,
        patch(
            "codemie.core.workflow_models.WorkflowConfig.find_by_id", return_value=SimpleNamespace(update_date=T2)
        ) as find_workflow,
    ):
        assert method("execution") == "may_have_changed"
    find_exec.assert_called_once_with("execution")
    find_workflow.assert_called_once_with("actual-workflow")


@pytest.mark.parametrize(
    "current,metadata,expected",
    [
        (T1, {KEY: T1.isoformat()}, "not_changed"),
        (T2, {KEY: T1.isoformat()}, "may_have_changed"),
        (T1, {KEY: T2.isoformat()}, "unknown"),
        (None, {KEY: T1.isoformat()}, "unknown"),
        (T2, {}, "unknown"),
        (T2, {KEY: None}, "unknown"),
        (T2, {KEY: "invalid"}, "unknown"),
        (T2, {KEY: "2026-01-02"}, "unknown"),
        (T2, {KEY: 7}, "unknown"),
        (T2.replace(tzinfo=timezone.utc), {KEY: T1.isoformat()}, "unknown"),
    ],
)
def test_definition_change_value(current, metadata, expected):
    workflow = SimpleNamespace(update_date=current)
    execution = SimpleNamespace(workflow_id="workflow", checkpoints=[checkpoint(metadata)])
    with (
        patch("codemie.core.workflow_models.WorkflowConfig.find_by_id", return_value=workflow),
        patch("codemie.core.workflow_models.WorkflowExecution.get_by_execution_id", return_value=[execution]),
    ):
        assert signal() == expected


@pytest.mark.parametrize(
    "serialized", ["bad", '{"type": "unknown", "data": ""}', '{"type": "msgpack", "data": "AA=="}']
)
def test_bad_serialized_metadata_is_unknown(serialized):
    execution = SimpleNamespace(
        workflow_id="workflow",
        checkpoints=[WorkflowExecutionCheckpoint(timestamp="1", data="unused", metadata=serialized)],
    )
    with (
        patch("codemie.core.workflow_models.WorkflowConfig.find_by_id", return_value=SimpleNamespace(update_date=T2)),
        patch("codemie.core.workflow_models.WorkflowExecution.get_by_execution_id", return_value=[execution]),
    ):
        assert signal() == "unknown"


def test_missing_execution_is_not_found():
    with (
        patch("codemie.core.workflow_models.WorkflowExecution.get_by_execution_id", return_value=[]),
        patch("codemie.core.workflow_models.WorkflowConfig.find_by_id") as find_workflow,
    ):
        with pytest.raises(NotFoundException, match="[Ee]xecution"):
            signal()
    find_workflow.assert_not_called()


@pytest.mark.parametrize("checkpoints", [[], [checkpoint({KEY: T1.isoformat()})]])
def test_missing_workflow_is_not_found(checkpoints):
    execution = SimpleNamespace(workflow_id="missing-workflow", checkpoints=checkpoints)
    with (
        patch("codemie.core.workflow_models.WorkflowExecution.get_by_execution_id", return_value=[execution]),
        patch("codemie.core.workflow_models.WorkflowConfig.find_by_id", return_value=None) as find_workflow,
    ):
        with pytest.raises(NotFoundException, match="[Ww]orkflow"):
            signal()
    find_workflow.assert_called_once_with("missing-workflow")


@pytest.mark.parametrize(
    "executions",
    [
        [SimpleNamespace(workflow_id="workflow", checkpoints=[])],
        [SimpleNamespace(workflow_id="workflow", checkpoints=None)],
    ],
)
def test_missing_checkpoint_is_not_found(executions):
    with (
        patch("codemie.core.workflow_models.WorkflowConfig.find_by_id", return_value=SimpleNamespace(update_date=T2)),
        patch("codemie.core.workflow_models.WorkflowExecution.get_by_execution_id", return_value=executions),
    ):
        with pytest.raises(NotFoundException, match="[Cc]heckpoint"):
            signal()
