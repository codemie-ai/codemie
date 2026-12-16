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

"""An automatic resume must not run a step that waits for the user's confirmation."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from codemie.core.exceptions import InterruptedException
from codemie.workflows.ownership import Ownership
from codemie.workflows.workflow import WorkflowExecutor


def _checkpoint(next_nodes):
    return SimpleNamespace(next=tuple(next_nodes), values={"messages": [SimpleNamespace(content="last output")]})


def _executor(*, automatic: bool, next_nodes, gated=("gate",)):
    executor = object.__new__(WorkflowExecutor)
    executor._ownership = Ownership.none()
    executor.workflow_config = SimpleNamespace(
        states=[SimpleNamespace(id=s, interrupt_before=s in gated) for s in ("step", "gate")]
    )
    executor.automatic_resume = automatic
    executor.resume_execution = True
    executor.execution_id = "exec-1"
    executor.workflow_execution_config = SimpleNamespace(checkpoints=[])
    graph = MagicMock(name="graph")
    graph.get_state.return_value = _checkpoint(next_nodes)
    executor._compiled_graph = graph
    executor.on_workflow_start = MagicMock(return_value=None)
    executor._inject_user_context = MagicMock()
    executor._inject_resume_input = MagicMock()
    executor._process_workflow_chunks = MagicMock()
    return executor


def _run(executor):
    with patch("codemie.workflows.workflow.workflow_recovery.is_workflow_recovery_enabled", return_value=True):
        executor._run_workflow_execution({"configurable": {}}, [])


def test_automatic_resume_stops_before_a_gated_step_instead_of_running_it():
    executor = _executor(automatic=True, next_nodes=["gate"])

    with pytest.raises(InterruptedException) as raised:
        _run(executor)

    assert raised.value.interrupted_state == "gate"
    executor._process_workflow_chunks.assert_not_called()


def test_automatic_resume_runs_when_the_next_step_is_not_gated():
    executor = _executor(automatic=True, next_nodes=["step"])
    # Before the run the checkpoint points at an ordinary step; after the run the graph has finished.
    executor._compiled_graph.get_state.side_effect = [_checkpoint(["step"]), _checkpoint([])]

    _run(executor)

    executor._process_workflow_chunks.assert_called_once()


def test_automatic_resume_of_a_workflow_without_gates_never_reads_the_checkpoint_first():
    executor = _executor(automatic=True, next_nodes=["step"], gated=())

    _run(executor)

    executor._process_workflow_chunks.assert_called_once()
    executor._compiled_graph.get_state.assert_not_called()


def test_manual_resume_still_runs_a_gated_step_the_user_confirmed():
    executor = _executor(automatic=False, next_nodes=["gate"])
    executor._check_for_interruption = MagicMock()

    _run(executor)

    executor._process_workflow_chunks.assert_called_once()
    executor._check_for_interruption.assert_called_once()


def test_child_of_a_recovered_run_stops_before_a_gated_step():
    executor = _executor(automatic=False, next_nodes=["gate"])

    with patch("codemie.workflows.workflow.is_recovered_run", return_value=True), pytest.raises(InterruptedException):
        _run(executor)

    executor._process_workflow_chunks.assert_not_called()
