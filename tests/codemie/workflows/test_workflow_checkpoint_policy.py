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

"""Execution-boundary checkpoint policy with actual compiled LangGraph graphs."""

from types import SimpleNamespace
from typing import TypedDict
from unittest.mock import MagicMock, patch

import pytest
from langgraph.graph import END, StateGraph

from codemie.service.workflow_pool import WorkflowPool
from codemie.workflows.checkpoint_saver import CheckpointSaver
from codemie.workflows.nodes.node_slot import NodeSlot
from codemie.workflows.nodes.sub_workflow_node import SubWorkflowNode
from codemie.workflows.ownership import Ownership
from codemie.workflows.workflow import WorkflowExecutor


class GraphState(TypedDict):
    value: str


def make_config(pause=False):
    return SimpleNamespace(
        states=[SimpleNamespace(id="step", interrupt_before=pause)],
        yaml_config="stable graph",
        pool_config=SimpleNamespace(enabled=True, min_size=0, max_size=4),
    )


def make_executor(config, *, resume=False, checkpoints=(), graph=None, execution_id="child-execution"):
    executor = object.__new__(WorkflowExecutor)
    executor._ownership = Ownership.none()
    executor.workflow_config = config
    executor.resume_execution = resume
    executor.execution_id = execution_id
    executor.workflow_execution_config = SimpleNamespace(checkpoints=list(checkpoints))
    executor._compiled_graph = graph
    executor.init_state_graph = lambda: StateGraph(GraphState)

    def initialize_slots(workflow, _config):
        slot = NodeSlot("step")
        workflow.add_node("step", slot)
        return {"step": slot}

    executor._initialize_node_slots = initialize_slots
    executor.init_workflow_edges = lambda workflow, _config: workflow.add_edge("step", END)
    executor.on_workflow_start = MagicMock(return_value={"value": "initial"})
    executor._inject_user_context = MagicMock(
        side_effect=lambda compiled: compiled._node_slots["step"].set_delegate(lambda state: state)
    )
    executor._inject_resume_input = MagicMock()
    executor._process_workflow_chunks = MagicMock()
    executor._check_for_interruption = MagicMock()
    return executor


def run_and_capture(executor):
    graph_config = {"configurable": {"thread_id": executor.execution_id}}
    executor._run_workflow_execution(graph_config, [])
    return executor._process_workflow_chunks.call_args.args[0], graph_config


@pytest.mark.parametrize("flag", [False, True])
@pytest.mark.parametrize("pause", [False, True])
@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("has_checkpoint", [False, True])
def test_stream_durability_at_production_boundary(flag, pause, resume, has_checkpoint):
    executor = make_executor(make_config(pause), resume=resume, checkpoints=["old"] if has_checkpoint else [])
    executor._process_workflow_chunks = WorkflowExecutor._process_workflow_chunks.__get__(executor)
    graph = MagicMock()
    graph.checkpointer = object() if (pause or flag or (resume and has_checkpoint)) else None
    graph.stream.return_value = iter([{"step": {"final_summary": "finished"}}])
    executor._compiled_graph = graph
    executor._inject_user_context = MagicMock()
    chunks = []
    config = {"configurable": {"thread_id": executor.execution_id}}
    with patch("codemie.enterprise.workflow_recovery.is_workflow_recovery_enabled", return_value=flag):
        executor._run_workflow_execution(config, chunks)
    expected = {"config": config}
    if flag or (resume and has_checkpoint):
        expected["durability"] = "sync"
    graph.stream.assert_called_once_with({"value": "initial"}, **expected)
    assert chunks == ["finished"]


@pytest.mark.parametrize(
    "enterprise,flag,pause,resume,checkpoints,expected",
    [
        (True, True, False, False, [], True),
        (True, False, False, False, [], False),
        (True, None, False, False, [], False),
        (False, True, False, False, [], False),
        (False, False, True, False, [], True),
        (True, True, True, False, [], True),
        (True, False, False, True, ["old"], True),
        (False, True, False, True, ["old"], True),
        (True, False, False, True, [], False),
        (True, False, False, False, ["old"], False),
    ],
)
def test_checkpoint_policy_matrix(enterprise, flag, pause, resume, checkpoints, expected):
    executor = make_executor(make_config(pause), resume=resume, checkpoints=checkpoints)
    with (
        patch("codemie.enterprise.loader.has_enterprise", return_value=enterprise),
        patch("codemie.configs.customer_config.CustomerConfig.is_feature_enabled", return_value=flag),
    ):
        graph, graph_config = run_and_capture(executor)
    assert isinstance(graph.checkpointer, CheckpointSaver) is expected
    assert list(graph.interrupt_before_nodes or []) == (["step"] if pause else [])
    assert graph_config["configurable"]["thread_id"] == "child-execution"


def test_missing_feature_defaults_off_even_in_enterprise():
    executor = make_executor(make_config())
    with (
        patch("codemie.enterprise.loader.has_enterprise", return_value=True),
        patch("codemie.configs.customer_config.CustomerConfig.resolve_component", return_value=None),
    ):
        graph, _ = run_and_capture(executor)
    assert graph.checkpointer is None


def test_new_execution_thread_id_is_bound_after_creation():
    executor = make_executor(make_config(), execution_id=None)

    def start():
        executor.execution_id = "created-execution"
        return {"value": "initial"}

    executor.on_workflow_start.side_effect = start
    with patch("codemie.enterprise.loader.has_enterprise", return_value=False):
        _, graph_config = run_and_capture(executor)
    assert graph_config["configurable"]["thread_id"] == "created-execution"


@pytest.mark.parametrize("initially_enabled", [False, True])
def test_pooled_subworkflow_policy_and_reset(initially_enabled):
    config = make_config()
    builder = make_executor(config)
    pool = WorkflowPool()
    with (
        patch.object(WorkflowPool, "_pools", {}),
        patch("codemie.service.workflow_pool.config") as pool_config,
        patch("codemie.enterprise.loader.has_enterprise", return_value=True),
        patch("codemie.configs.customer_config.CustomerConfig.is_feature_enabled") as flag,
    ):
        pool_config.SUBWORKFLOW_POOL_ENABLED = True
        pool_config.SUBWORKFLOW_POOL_MAX_SIZE = 4
        # Warmup has no execution and therefore produces the pause-only policy.
        pooled = builder._compile_graph(config)
        pool.release("child-workflow", config, pooled)
        flag.return_value = initially_enabled
        acquired = pool.acquire("child-workflow", config)
        first = make_executor(config, graph=acquired, execution_id="child-1")
        first_graph, first_config = run_and_capture(first)
        assert isinstance(first_graph.checkpointer, CheckpointSaver) is initially_enabled
        assert first_config["configurable"]["thread_id"] == "child-1"
        if initially_enabled:
            assert first_graph is not pooled
            assert pooled._node_slots["step"]._delegate is None
        else:
            assert first_graph is pooled
        pool.release("child-workflow", config, acquired)
        assert pooled._node_slots["step"]._delegate is None

        flag.return_value = not initially_enabled
        acquired_again = pool.acquire("child-workflow", config)
        second = make_executor(config, graph=acquired_again, execution_id="child-2")
        second_graph, second_config = run_and_capture(second)
        assert isinstance(second_graph.checkpointer, CheckpointSaver) is (not initially_enabled)
        assert second_config["configurable"]["thread_id"] == "child-2"
        if not initially_enabled:
            assert second_graph is not pooled
            assert pooled._node_slots["step"]._delegate is None
        else:
            assert second_graph is pooled
        pool.release("child-workflow", config, acquired_again)
        assert pooled._node_slots["step"]._delegate is None


def test_resume_after_restart_bypasses_incompatible_pooled_graph():
    config = make_config()
    pooled = make_executor(config)._compile_graph(config)
    executor = make_executor(config, resume=True, checkpoints=["old"], graph=pooled)
    with patch("codemie.enterprise.loader.has_enterprise", return_value=False):
        graph, graph_config = run_and_capture(executor)
    assert graph is not pooled
    assert isinstance(graph.checkpointer, CheckpointSaver)
    assert pooled.checkpointer is None
    assert pooled._node_slots["step"]._delegate is None
    executor._inject_resume_input.assert_called_once_with(graph, graph_config)


def test_saver_enabled_pool_graph_is_not_used_when_policy_switches_off():
    config = make_config()
    pooled = make_executor(config)._compile_graph(config, checkpoint_enabled=True)
    executor = make_executor(config, graph=pooled)
    with patch("codemie.enterprise.loader.has_enterprise", return_value=False):
        graph, _ = run_and_capture(executor)
    assert graph is not pooled
    assert graph.checkpointer is None
    assert isinstance(pooled.checkpointer, CheckpointSaver)
    assert pooled._node_slots["step"]._delegate is None


def test_subworkflow_create_uses_execution_policy_and_clears_pooled_user_context():
    config = make_config()
    config.max_nesting_level = None
    pool = WorkflowPool()
    parent = MagicMock(active_sub_execution_id=None)
    node = SubWorkflowNode(
        callbacks=[],
        workflow_execution_service=MagicMock(),
        thought_queue=MagicMock(),
        workflow_state=SimpleNamespace(workflow_id="child-workflow"),
        node_name="child",
        execution_id="parent-execution",
    )
    users = [MagicMock(), MagicMock(), MagicMock()]
    captures = []

    def create_executor(child_config, _input, user, **kwargs):
        executor = make_executor(child_config, graph=kwargs["compiled_graph"], execution_id=kwargs["execution_id"])
        executor._inject_user_context = lambda graph: graph._node_slots["step"].set_delegate(user)
        executor._process_workflow_chunks.side_effect = lambda graph, inputs, graph_config, chunks: captures.append(
            (graph, graph_config["configurable"]["thread_id"], graph._node_slots["step"]._delegate)
        )
        executor.stream = lambda: run_and_capture(executor)
        return executor

    with (
        patch.object(WorkflowPool, "_pools", {}),
        patch("codemie.service.workflow_pool.config") as pool_config,
        patch("codemie.workflows.nodes.sub_workflow_node.workflow_pool", pool),
        patch("codemie.workflows.nodes.sub_workflow_node.WorkflowService") as service,
        patch.object(WorkflowExecutor, "create_executor", side_effect=create_executor),
        patch("codemie.enterprise.loader.has_enterprise", return_value=True),
        patch("codemie.configs.customer_config.CustomerConfig.is_feature_enabled") as flag,
    ):
        pool_config.SUBWORKFLOW_POOL_ENABLED = True
        pool_config.SUBWORKFLOW_POOL_MAX_SIZE = 4
        pooled = make_executor(config)._compile_graph(config)
        pool.release("child-workflow", config, pooled)
        service.return_value.get_workflow.return_value = config
        service.get_nesting_depth.return_value = 0
        service.create_workflow_execution.side_effect = [
            SimpleNamespace(execution_id=f"child-{index}") for index in range(3)
        ]
        for index, enabled in enumerate((False, True, False)):
            flag.return_value = enabled
            node._create_child(parent, {}, users[index])
            assert pooled._node_slots["step"]._delegate is None

    assert [item[1] for item in captures] == ["child-0", "child-1", "child-2"]
    assert [item[2] for item in captures] == users
    assert captures[0][0] is pooled
    assert captures[1][0] is not pooled
    assert isinstance(captures[1][0].checkpointer, CheckpointSaver)
    assert captures[2][0] is pooled


def test_non_pause_flag_off_graph_runs_without_checkpoint_writes():
    executor = make_executor(make_config())
    with patch("codemie.enterprise.loader.has_enterprise", return_value=False):
        graph, graph_config = run_and_capture(executor)
    with patch.object(CheckpointSaver, "put") as put:
        assert graph.invoke({"value": "hello"}, graph_config) == {"value": "hello"}
    put.assert_not_called()


def test_resume_without_checkpoint_nonempty_input_matches_main_error():
    """Pinned LangGraph 1.2.4 and main raise this exact error without a saver."""
    executor = make_executor(make_config(), resume=True)
    executor.user_input = "resume input"
    graph = executor._compile_graph(executor.workflow_config)
    with pytest.raises(ValueError) as error:
        WorkflowExecutor._inject_resume_input(executor, graph, {"configurable": {"thread_id": "child-execution"}})
    assert type(error.value) is ValueError
    assert str(error.value) == "No checkpointer set"


def test_graph_writer_timestamp_survives_definition_save():
    from datetime import datetime

    from codemie.service.workflow_execution.workflow_execution_service import WorkflowExecutionService

    t1, t2 = datetime(2026, 1, 2), datetime(2026, 1, 3)
    config = make_config()
    config.update_date = t1
    executor = make_executor(config)
    graph = executor._compile_graph(config, checkpoint_enabled=True)
    graph._node_slots["step"].set_delegate(lambda state: state)
    execution = MagicMock(workflow_id="workflow", checkpoints=[])
    graph_config = {"configurable": {"thread_id": "execution"}}
    config.update_date = t2  # same YAML saved after the graph loaded its definition
    with (
        patch("codemie.core.workflow_models.WorkflowExecution.get_by_execution_id", return_value=[execution]),
        patch("codemie.core.workflow_models.WorkflowConfig.find_by_id", return_value=config),
    ):
        graph.invoke({"value": "hello"}, graph_config)
        metadata = graph.checkpointer.get_tuple(graph_config).metadata
        assert WorkflowExecutionService.get_checkpoint_definition_change("execution") == "may_have_changed"
    assert metadata.get("workflow_definition_update_date") == t1.isoformat()


def test_pooled_graph_uses_its_original_definition_after_same_yaml_save():
    from datetime import datetime

    from codemie.service.workflow_execution.workflow_execution_service import WorkflowExecutionService

    t1, t2 = datetime(2026, 1, 2), datetime(2026, 1, 3)
    config = make_config(pause=True)
    config.update_date = t1
    pool = WorkflowPool()
    execution = MagicMock(workflow_id="child-workflow", checkpoints=[])
    graph_config = {"configurable": {"thread_id": "child-execution"}}
    with (
        patch.object(WorkflowPool, "_pools", {}),
        patch("codemie.service.workflow_pool.config") as pool_config,
        patch("codemie.core.workflow_models.WorkflowExecution.get_by_execution_id", return_value=[execution]),
        patch("codemie.core.workflow_models.WorkflowConfig.find_by_id", return_value=config),
    ):
        pool_config.SUBWORKFLOW_POOL_ENABLED = True
        pool_config.SUBWORKFLOW_POOL_MAX_SIZE = 4
        original = make_executor(config)._compile_graph(config)
        pool.release("child-workflow", config, original)
        config.update_date = t2  # configuration content and pool key remain unchanged
        pooled = pool.acquire("child-workflow", config)
        executor = make_executor(config, graph=pooled)
        executor._inject_user_context(pooled)
        pooled.invoke({"value": "hello"}, graph_config)
        metadata = pooled.checkpointer.get_tuple(graph_config).metadata
        assert WorkflowExecutionService.get_checkpoint_definition_change("child-execution") == "may_have_changed"
        pool.release("child-workflow", config, pooled)
    assert pooled is original
    assert metadata["workflow_definition_update_date"] == t1.isoformat()
    assert pooled._node_slots["step"]._delegate is None


def test_subworkflow_writes_child_graph_timestamp_to_child_execution_only():
    from datetime import datetime

    t1, t2 = datetime(2026, 1, 2), datetime(2026, 1, 3)
    config = make_config(pause=True)
    config.update_date = t1
    config.max_nesting_level = None
    pool = WorkflowPool()
    parent = MagicMock(active_sub_execution_id=None, checkpoints=[])
    child = MagicMock(execution_id="child-execution", checkpoints=[])
    node = SubWorkflowNode(
        callbacks=[],
        workflow_execution_service=MagicMock(),
        thought_queue=MagicMock(),
        workflow_state=SimpleNamespace(workflow_id="child-workflow"),
        node_name="child",
        execution_id="parent-execution",
    )

    def create_executor(child_config, _input, user, **kwargs):
        executor = make_executor(child_config, graph=kwargs["compiled_graph"], execution_id=kwargs["execution_id"])
        executor._process_workflow_chunks.side_effect = lambda graph, inputs, graph_config, chunks: graph.invoke(
            inputs, graph_config
        )
        executor.stream = lambda: run_and_capture(executor)
        return executor

    with (
        patch.object(WorkflowPool, "_pools", {}),
        patch("codemie.service.workflow_pool.config") as pool_config,
        patch("codemie.workflows.nodes.sub_workflow_node.workflow_pool", pool),
        patch("codemie.workflows.nodes.sub_workflow_node.WorkflowService") as service,
        patch.object(WorkflowExecutor, "create_executor", side_effect=create_executor),
        patch(
            "codemie.core.workflow_models.WorkflowExecution.get_by_execution_id",
            side_effect=lambda execution_id: [child] if execution_id == "child-execution" else [parent],
        ),
    ):
        pool_config.SUBWORKFLOW_POOL_ENABLED = True
        pool_config.SUBWORKFLOW_POOL_MAX_SIZE = 4
        graph = make_executor(config)._compile_graph(config)
        pool.release("child-workflow", config, graph)
        config.update_date = t2
        service.return_value.get_workflow.return_value = config
        service.get_nesting_depth.return_value = 0
        service.create_workflow_execution.return_value = child
        node._create_child(parent, {}, MagicMock())
        metadata = graph.checkpointer.get_tuple({"configurable": {"thread_id": "child-execution"}}).metadata
    assert parent.checkpoints == []
    assert child.checkpoints
    assert metadata["workflow_definition_update_date"] == t1.isoformat()
    assert graph._node_slots["step"]._delegate is None


def test_resume_update_state_uses_newly_compiled_graph_timestamp_not_forged_input():
    from datetime import datetime

    from langchain_core.messages import HumanMessage

    from codemie.workflows.models import AgentMessages

    t1, t2 = datetime(2026, 1, 2), datetime(2026, 1, 3)
    config = make_config()
    config.update_date = t1
    execution = MagicMock(checkpoints=[])
    graph_config = {
        "configurable": {"thread_id": "child-execution", "workflow_definition_update_date": "forged-config"},
        "metadata": {"workflow_definition_update_date": "forged-metadata"},
    }
    original_executor = make_executor(config)
    original_executor.init_state_graph = lambda: StateGraph(AgentMessages)
    first = original_executor._compile_graph(config, checkpoint_enabled=True)
    first._node_slots["step"].set_delegate(lambda state: {"context_store": {"step": "first"}})
    with patch("codemie.core.workflow_models.WorkflowExecution.get_by_execution_id", return_value=[execution]):
        first.invoke({"messages": [HumanMessage(content="start")], "context_store": {}}, graph_config)
        assert first.checkpointer.get_tuple(graph_config).metadata["workflow_definition_update_date"] == t1.isoformat()
        config.update_date = t2
        resumed_executor = make_executor(config, resume=True, checkpoints=execution.checkpoints)
        resumed_executor.init_state_graph = lambda: StateGraph(AgentMessages)
        resumed_executor.user_input = '{"answer":"resumed"}'
        resumed_executor.on_workflow_start.return_value = None
        resumed_executor._inject_resume_input = lambda graph, cfg: WorkflowExecutor._inject_resume_input(
            resumed_executor, graph, cfg
        )
        resumed_executor._process_workflow_chunks.side_effect = lambda graph, inputs, cfg, chunks: graph.invoke(
            inputs, cfg
        )
        resumed_executor._run_workflow_execution(graph_config, [])
        resumed = resumed_executor._process_workflow_chunks.call_args.args[0]
        assert resumed is not first
        written = resumed.checkpointer.get_tuple(graph_config)
    assert written.metadata["workflow_definition_update_date"] == t2.isoformat()
    assert written.checkpoint["channel_values"]["context_store"]["answer"] == "resumed"
