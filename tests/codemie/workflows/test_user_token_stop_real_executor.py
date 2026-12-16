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

"""A step that needs the user's token stops the real executor and the saved checkpoint keeps that step next.

Real WorkflowExecutor (_execute_workflow_stream), real BaseNode, real routing, real CheckpointSaver and
WorkflowExecutionService. Only the node bodies, the database (in-memory) and telemetry are substituted.
"""

import json
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest
import yaml

from codemie.core.exceptions import MCPAuthenticationRequiredException, UserTokenRequiredException, parse_stop_cause
from codemie.core.workflow_models import WorkflowConfig, WorkflowExecution, WorkflowExecutionState
from codemie.core.workflow_models import WorkflowExecutionStatusEnum as Status
from codemie.enterprise.observability.noop_provider import NoOpObservabilityProvider
from codemie.enterprise.workflow_recovery_service import hooks as recovery_hooks
from codemie.rest_api.security.user import User
from codemie.rest_api.security.user_context import is_recovered_run
from codemie.service.workflow_service import WorkflowService
from codemie.workflows.models import AgentMessages
from codemie.workflows.nodes.base_node import BaseNode
from codemie.workflows.workflow import WorkflowExecutor
from tests.codemie.workflows.test_checkpoint_execution import (  # noqa: F401
    checkpoint_for,
    config_for,
    create_execution,
    load_execution,
    memory_workflow_db,
)

MCP_PAYLOAD = {
    "error": "authentication_required",
    "servers": [{"mcp_config_id": "m1", "status": "authentication_required"}],
}
TOKEN_PAYLOAD = {"error": "authentication_required", "cause": "user_token_required", "step_kind": "provider_tool"}


def _definition(states: list[dict], workflow_id: str = "workflow") -> WorkflowConfig:
    timestamp = datetime(2026, 1, 1)
    return WorkflowConfig(
        id=workflow_id,
        name="test workflow",
        description="token stop",
        project="demo",
        yaml_config=yaml.safe_dump(
            {
                "enable_summarization_node": False,
                "retry_policy": {"max_attempts": 3, "initial_interval": 0.01},
                "states": [
                    state if "workflow_id" in state else {"custom_node_id": "test_node", **state} for state in states
                ],
            }
        ),
        date=timestamp,
        update_date=timestamp,
    )


def _chain(*names: str) -> WorkflowConfig:
    return _definition(
        [
            {"id": name, "next": {"state_id": names[index + 1] if index + 1 < len(names) else "end"}}
            for index, name in enumerate(names)
        ]
    )


class _Node(BaseNode[AgentMessages]):
    """The real BaseNode lifecycle around a scripted body."""

    def __init__(self, *args, run, setup=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._run = run
        self._setup = setup

    def generate_execution_context(self, state_schema):
        """An agent step builds its assistant here and loads its MCP tools: a stop can leave this call."""
        if self._setup is not None:
            self._setup(self.node_name)
        return super().generate_execution_context(state_schema)

    def execute(self, state_schema, execution_context):
        return self._run(self.node_name)

    def get_task(self, state_schema, *args, **kwargs):
        return f"task {self.node_name}"


class Run:
    """One workflow with scripted node bodies; `calls` lists every body that ran, in order."""

    def __init__(
        self,
        config: WorkflowConfig,
        needs_token: set[str],
        children: dict | None = None,
        stop_kind: str = "token",
        stop_in_setup: bool = False,
    ):
        self.config = config
        self.stop_in_setup = stop_in_setup
        self.stop_kind = stop_kind
        self.children = children or {}
        self.needs_token = set(needs_token)
        self.calls: list[str] = []
        self.execution_id = create_execution()
        self.user = User(id="tester", project_names=["demo"])
        self.released = MagicMock()
        self.delete_on_completion = False

    def body(self, name: str) -> str:
        self.calls.append(name)
        self.maybe_stop(name)
        return f"out-{name}"

    def setup(self, name: str) -> None:
        """The scripted stop of a step whose context setup needs the token (an agent step with an MCP server)."""
        if name in self.needs_token:
            self.calls.append(name)
        self.maybe_stop(name)

    def maybe_stop(self, name: str) -> None:
        if name in self.needs_token:
            if self.stop_kind == "mcp":
                raise MCPAuthenticationRequiredException(MCP_PAYLOAD)
            raise UserTokenRequiredException(TOKEN_PAYLOAD)

    def executor(self, *, resume: bool, graph=None) -> WorkflowExecutor:
        executor = WorkflowExecutor.create_executor(
            self.config,
            None if resume else "seed",
            self.user,
            resume_execution=resume,
            execution_id=self.execution_id,
            compiled_graph=graph,
            delete_on_completion=self.delete_on_completion,
        )
        return executor

    def graph(self):
        return self.executor(resume=False)._init_workflow(checkpoint_enabled=True)

    def _node(self):
        """Every executor (the root and each sub-workflow child) builds its nodes on its own service."""
        return lambda executor, state: _Node(
            callbacks=executor.callbacks,
            workflow_execution_service=executor.workflow_execution_service,
            thought_queue=executor.thought_queue,
            node_name=state.id,
            execution_id=executor.execution_id,
            workflow_state=state,
            workflow_config=executor.workflow_config,
            run=self.body,
            setup=self.setup if self.stop_in_setup else None,
        )

    def _create_child_row(self, config, user, user_input="", parent_execution_id=None, attributes=None, **_):
        child_id = create_execution(workflow_id=config.id, parent_execution_id=parent_execution_id)
        return load_execution(child_id)

    def go(self, *, resume: bool, automatic: bool = False, recovery: bool = True):
        """Run the real executor to its end or its stop; return the compiled graph used."""
        executor = self.executor(resume=resume)
        executor.automatic_resume = automatic
        with (
            patch.object(WorkflowExecutor, "init_custom_node", autospec=True, side_effect=self._node()),
            patch(
                "codemie.workflows.nodes.sub_workflow_node.customer_config",
                MagicMock(is_feature_enabled=lambda _f: True),
            ),
            patch.object(
                WorkflowService, "get_workflow", side_effect=lambda workflow_id, user=None: self.children[workflow_id]
            ),
            patch.object(WorkflowService, "create_workflow_execution", side_effect=self._create_child_row),
            patch.object(WorkflowService, "get_nesting_depth", return_value=0),
            patch("codemie.workflows.nodes.sub_workflow_node.workflow_pool.acquire", return_value=None),
            patch("codemie.workflows.nodes.sub_workflow_node.workflow_pool.release"),
            patch("codemie.service.llm_service.utils.set_llm_context"),
            patch.object(BaseNode, "_apply_node_input_guardrails"),
            patch("codemie.workflows.workflow.get_observability_provider", return_value=NoOpObservabilityProvider()),
            patch(
                "codemie.service.workflow_execution.workflow_execution_service."
                "WorkflowMonitoringService.send_workflow_execution_metric"
            ),
            patch("codemie.enterprise.workflow_recovery.is_workflow_recovery_enabled", return_value=recovery),
            patch.object(recovery_hooks, "safe_release_interruption", self.released),
            patch.object(recovery_hooks, "safe_release_terminal"),
        ):
            graph = executor._init_workflow(checkpoint_enabled=recovery)
            executor._compiled_graph = graph
            executor._execute_workflow_stream(enable_verbose_consumer=False)
        return graph

    def next_steps(self, graph) -> tuple:
        return graph.get_state(config_for(self.execution_id)).next

    def status(self):
        return load_execution(self.execution_id).overall_status


@pytest.mark.parametrize("kind", ["token", "mcp"])
def test_sequential_stop_keeps_the_step_next_and_resume_repeats_only_it(memory_workflow_db, kind):  # noqa: F811
    run = Run(_chain("step_1", "step_2", "step_3", "step_4"), needs_token={"step_2"}, stop_kind=kind)

    graph = run.go(resume=False)

    assert run.calls == ["step_1", "step_2"], "step_3 and step_4 must not run after the stop"
    assert run.next_steps(graph) == ("step_2",)
    assert run.status() == Status.AUTHENTICATION_REQUIRED
    run.released.assert_called_once_with(run.execution_id)

    run.needs_token.clear()
    run.calls.clear()
    graph = run.go(resume=True)

    assert run.calls == ["step_2", "step_3", "step_4"], "step_1 is done and must not run again"
    assert run.next_steps(graph) == ()
    assert run.status() == Status.SUCCEEDED


@pytest.mark.parametrize("kind", ["token", "mcp"])
def test_first_step_stop_keeps_the_first_step_next(memory_workflow_db, kind):  # noqa: F811
    run = Run(_chain("step_1", "step_2"), needs_token={"step_1"}, stop_kind=kind)

    graph = run.go(resume=False)

    assert run.calls == ["step_1"]
    assert run.next_steps(graph) == ("step_1",)
    assert run.status() == Status.AUTHENTICATION_REQUIRED
    run.released.assert_called_once_with(run.execution_id)

    run.needs_token.clear()
    run.calls.clear()
    graph = run.go(resume=True)

    assert run.calls == ["step_1", "step_2"]
    assert run.status() == Status.SUCCEEDED


def _parallel() -> WorkflowConfig:
    return _definition(
        [
            {"id": "start", "next": {"state_ids": ["branch_a", "branch_b"]}},
            {"id": "branch_a", "next": {"state_id": "join"}},
            {"id": "branch_b", "next": {"state_id": "join"}},
            {"id": "join", "next": {"state_id": "end"}},
        ]
    )


@pytest.mark.parametrize("kind", ["token", "mcp"])
def test_parallel_branch_stop_does_not_repeat_the_finished_sibling(memory_workflow_db, kind):  # noqa: F811
    """The saver keeps the writes of a finished branch: only the stopped branch runs again on resume.

    Steps before the parallel step (start) and after it (join) keep their place.
    """
    run = Run(_parallel(), needs_token={"branch_a"}, stop_kind=kind)

    graph = run.go(resume=False)

    assert run.calls.count("start") == 1
    assert "branch_b" in run.calls, "the sibling branch ran in the first pass"
    assert "join" not in run.calls, "the join must not run while a branch waits"
    assert set(run.next_steps(graph)) == {"branch_a"}, "the finished sibling is no longer pending"
    assert run.status() == Status.AUTHENTICATION_REQUIRED
    run.released.assert_called_once_with(run.execution_id)

    run.needs_token.clear()
    run.calls.clear()
    run.go(resume=True)

    assert run.calls.count("start") == 0
    assert run.calls.count("branch_a") == 1
    assert run.calls.count("branch_b") == 0, "the finished sibling does not repeat"
    assert run.calls.count("join") == 1
    assert run.status() == Status.SUCCEEDED


def _iteration() -> WorkflowConfig:
    return _definition(
        [
            {"id": "producer", "next": {"state_id": "worker", "iter_key": "items"}},
            {"id": "worker", "next": {"state_id": "end"}},
        ]
    )


@pytest.mark.parametrize("kind", ["token", "mcp"])
def test_iteration_stop_keeps_the_iteration_step_next(memory_workflow_db, kind):  # noqa: F811
    run = Run(_iteration(), needs_token={"worker"}, stop_kind=kind)
    original_body = run.body

    def body(name):
        original_body(name)
        return {"items": ["a", "b", "c"]} if name == "producer" else f"out-{name}"

    run.body = body

    graph = run.go(resume=False)

    assert run.calls.count("producer") == 1
    assert run.status() == Status.AUTHENTICATION_REQUIRED
    assert "worker" in run.next_steps(graph)
    run.released.assert_called_once_with(run.execution_id)

    run.needs_token.clear()
    run.calls.clear()
    run.go(resume=True)

    assert run.calls.count("producer") == 0, "the producer is done and must not run again"
    assert run.calls.count("worker") == 3, "every item is processed after the resume"
    assert run.status() == Status.SUCCEEDED


def _parent_with_sub_workflow() -> WorkflowConfig:
    return _definition(
        [
            {"id": "before", "next": {"state_id": "sub"}},
            {"id": "sub", "workflow_id": "child", "next": {"state_id": "after"}},
            {"id": "after", "next": {"state_id": "end"}},
        ]
    )


def _sub_workflow_run(kind: str = "token") -> Run:
    child = _chain("c_1", "c_2", "c_3")
    child.id = "child"
    return Run(_parent_with_sub_workflow(), needs_token={"c_2"}, children={"child": child}, stop_kind=kind)


@pytest.mark.parametrize("kind", ["token", "mcp"])
def test_sub_workflow_stop_keeps_the_sub_workflow_step_next(memory_workflow_db, kind):  # noqa: F811
    run = _sub_workflow_run(kind)

    graph = run.go(resume=False)

    assert run.calls == ["before", "c_1", "c_2"], "nothing runs after the stop, in the child or in the parent"
    assert run.next_steps(graph) == ("sub",)
    assert run.status() == Status.AUTHENTICATION_REQUIRED
    run.released.assert_called_once_with(run.execution_id)


@pytest.mark.parametrize("kind", ["token", "mcp"])
def test_sub_workflow_resume_goes_back_into_the_stopped_child(memory_workflow_db, kind):  # noqa: F811
    run = _sub_workflow_run(kind)
    run.go(resume=False)
    first_pass = list(run.calls)
    run.needs_token.clear()
    run.calls.clear()

    run.go(resume=True)

    assert run.calls == ["c_2", "c_3", "after"], "before and c_1 are done and must not run again"
    assert (first_pass + run.calls).count("c_1") == 1
    assert run.status() == Status.SUCCEEDED


def test_child_mcp_stop_with_recovery_off_lets_the_parent_go_on_as_on_main(memory_workflow_db):  # noqa: F811
    """Parent with `interrupt_before`, child without: no resume is offered into a child that has no checkpoint."""
    parent = _definition(
        [
            {"id": "before", "next": {"state_id": "sub"}},
            {"id": "sub", "workflow_id": "child", "next": {"state_id": "after"}},
            {"id": "after", "interrupt_before": True, "next": {"state_id": "end"}},
        ]
    )
    child = _chain("c_1", "c_2")
    child.id = "child"
    run = Run(parent, needs_token={"c_2"}, children={"child": child}, stop_kind="mcp")

    graph = run.go(resume=False, recovery=False)

    assert run.next_steps(graph) == ("after",), "the parent waits at its own gate"
    assert run.status() == Status.INTERRUPTED
    assert load_execution(run.execution_id).active_sub_execution_id is None


def test_recovered_flag_reaches_a_step_inside_a_sub_workflow_and_is_reset_after_the_root(memory_workflow_db):  # noqa: F811
    """The child executor runs on the parent's thread: it must neither clear nor set the root's flag."""
    child = _chain("c_1", "c_2")
    child.id = "child"
    run = Run(_parent_with_sub_workflow(), needs_token={"before"}, children={"child": child})
    seen: dict[str, bool] = {}
    original = run.body

    def body(name):
        seen[name] = is_recovered_run()
        return original(name)

    run.body = body
    run.go(resume=False)  # stops at "before": a token step with the flag off behaves as today (see AC7 tests)
    run.needs_token.clear()
    run.calls.clear()
    seen.clear()

    assert is_recovered_run() is False
    run.go(resume=True, automatic=True)

    assert seen == {"before": True, "c_1": True, "c_2": True, "after": True}, "the child keeps the root's flag"
    assert is_recovered_run() is False, "the root resets the flag when the run ends"


def test_flag_is_off_for_a_run_that_is_not_recovered_and_for_its_sub_workflow(memory_workflow_db):  # noqa: F811
    child = _chain("c_1")
    child.id = "child"
    run = Run(_parent_with_sub_workflow(), needs_token=set(), children={"child": child})
    seen: dict[str, bool] = {}
    original = run.body

    def body(name):
        seen[name] = is_recovered_run()
        return original(name)

    run.body = body

    run.go(resume=False, automatic=False)

    assert seen == {"before": False, "c_1": False, "after": False}


def test_recovered_stop_inside_a_sub_workflow_stops_the_parent(memory_workflow_db):  # noqa: F811
    """Recovered run, a step inside the sub-workflow has no token: the stop reaches the parent, nothing runs on."""
    child = _chain("c_1", "c_2", "c_3")
    child.id = "child"
    run = Run(_parent_with_sub_workflow(), needs_token={"before"}, children={"child": child})
    original = run.body

    def body(name):
        if name == "c_2" and is_recovered_run():
            run.calls.append(name)
            raise UserTokenRequiredException(TOKEN_PAYLOAD)
        return original(name)

    run.body = body
    run.go(resume=False)  # first pass stops at "before"; this builds the checkpoint the recovery resumes from
    run.needs_token.clear()
    run.calls.clear()

    graph = run.go(resume=True, automatic=True)

    assert run.calls == ["before", "c_1", "c_2"], "c_3 and after did not run"
    assert run.next_steps(graph) == ("sub",)
    assert run.status() == Status.AUTHENTICATION_REQUIRED


def _with_history(run: Run) -> None:
    from codemie.core.constants import ChatRole
    from codemie.rest_api.models.conversation import GeneratedMessage

    row = load_execution(run.execution_id)
    row.history = [
        GeneratedMessage(role=ChatRole.USER.value, message="seed", date=datetime.now()),
        GeneratedMessage(role=ChatRole.ASSISTANT.value, message="", date=datetime.now()),
    ]
    row.update()


def _materialized_message(run: Run) -> str:
    from codemie.core.constants import ChatRole
    from codemie.rest_api.models.conversation import GeneratedMessage
    from codemie.rest_api.models.conversation import Conversation
    from codemie.service.conversation.history_materializer import materialize

    reference = GeneratedMessage(
        role=ChatRole.ASSISTANT.value,
        message="",
        date=datetime.now(),
        history_index=0,
        workflow_execution_ref=True,
        execution_id=run.execution_id,
    )
    conversation = Conversation(id="conv-1", conversation_id="conv-1")
    return materialize([reference], conversation)[0].message


def _assert_ends_like_a_normal_run(run: Run) -> None:
    finished = load_execution(run.execution_id)
    assert finished.overall_status == Status.SUCCEEDED
    assert finished.output is None, "no stop payload stays in the output field"
    assert [m.message for m in finished.history] == ["seed", ""], "the assistant message is empty, as in a normal run"
    assert _materialized_message(run) == '"out-step_3"', "the readers show the output of the last step"


@pytest.mark.parametrize("kind", ["token", "mcp"])
def test_resumed_run_keeps_no_stop_payload_in_its_output_or_chat_history(memory_workflow_db, kind):  # noqa: F811
    run = Run(_chain("step_1", "step_2", "step_3"), needs_token={"step_2"}, stop_kind=kind)
    _with_history(run)

    run.go(resume=False)

    stopped = load_execution(run.execution_id)
    assert stopped.overall_status == Status.AUTHENTICATION_REQUIRED
    assert stopped.output, "the stop payload is the waiting output"
    assert (json.loads(stopped.output).get("cause") == "user_token_required") == (kind == "token")

    run.needs_token.clear()
    run.go(resume=True)

    _assert_ends_like_a_normal_run(run)


def test_normal_run_has_the_same_end_shape(memory_workflow_db):  # noqa: F811
    run = Run(_chain("step_1", "step_2", "step_3"), needs_token=set())
    _with_history(run)

    run.go(resume=False)

    _assert_ends_like_a_normal_run(run)


def test_output_that_is_not_a_stop_payload_is_kept(memory_workflow_db):  # noqa: F811
    run = Run(_chain("step_1", "step_2", "step_3"), needs_token={"step_2"})
    _with_history(run)
    run.go(resume=False)
    row = load_execution(run.execution_id)
    row.output = "edited by an operator"
    row.update()

    run.needs_token.clear()
    run.go(resume=True)

    assert load_execution(run.execution_id).output == "edited by an operator"


@pytest.mark.parametrize("kind", ["token", "mcp"])
def test_stopped_step_runs_once_for_both_kinds(memory_workflow_db, kind):  # noqa: F811
    """The retry policy is on (max_attempts 3) and the stop must not use it: the stopped step runs once."""
    run = Run(_chain("step_1", "step_2", "step_3"), needs_token={"step_2"}, stop_kind=kind)

    run.go(resume=False)

    assert run.calls.count("step_2") == 1
    assert run.status() == Status.AUTHENTICATION_REQUIRED


def test_delete_on_completion_run_survives_the_stop(memory_workflow_db):  # noqa: F811
    run = Run(_chain("step_1", "step_2", "step_3"), needs_token={"step_2"})
    run.delete_on_completion = True

    with patch.object(WorkflowExecution, "delete", create=True) as delete:
        graph = run.go(resume=False)

        row = load_execution(run.execution_id)
        assert row.overall_status == Status.AUTHENTICATION_REQUIRED
        assert len(row.checkpoints) == 1, "the checkpoint is kept"
        assert run.next_steps(graph) == ("step_2",)
        assert memory_workflow_db.get_all_by_fields(WorkflowExecutionState, {"execution_id": run.execution_id})
        delete.assert_not_called()

        run.needs_token.clear()
        run.go(resume=True)

        assert run.status() == Status.SUCCEEDED
        delete.assert_called_once()


def test_recovered_run_that_needs_a_token_ends_authentication_required_not_failed(memory_workflow_db):  # noqa: F811
    run = Run(_chain("step_1", "step_2", "step_3"), needs_token={"step_2"})
    run.go(resume=False)  # builds the checkpoint the recovery resumes from
    run.needs_token.clear()
    original = run.body

    def body(name):
        if name == "step_2" and is_recovered_run():
            run.calls.append(name)
            raise UserTokenRequiredException(TOKEN_PAYLOAD)
        return original(name)

    run.body = body
    run.calls.clear()

    graph = run.go(resume=True, automatic=True)

    assert run.status() == Status.AUTHENTICATION_REQUIRED
    assert run.next_steps(graph) == ("step_2",)
    assert run.calls == ["step_2"]
    assert json.loads(load_execution(run.execution_id).output)["cause"] == "user_token_required"


def test_recovered_run_with_no_token_step_ends_succeeded(memory_workflow_db):  # noqa: F811
    run = Run(_chain("step_1", "step_2", "step_3"), needs_token={"step_2"})
    run.go(resume=False)
    run.needs_token.clear()
    run.calls.clear()

    run.go(resume=True, automatic=True)

    assert run.status() == Status.SUCCEEDED
    assert run.calls == ["step_2", "step_3"]


SECRET = "secret-user-token-for-ac6"


def _everything_stored(run: Run, memory) -> str:
    """Checkpoint, state rows, execution row and the recovery record calls, as one string."""
    stored = json.dumps(memory.export_snapshot(), default=str)
    recovery_calls = repr(run.released.call_args_list)
    return stored + recovery_calls


@pytest.mark.parametrize("kind", ["token", "mcp"])
def test_the_user_token_is_stored_nowhere(memory_workflow_db, kind):  # noqa: F811
    run = Run(_chain("step_1", "step_2", "step_3"), needs_token={"step_2"}, stop_kind=kind)
    seen_tokens: list[str | None] = []
    original = run.body

    def body(name):
        from codemie.rest_api.security.user_context import get_current_user

        seen_tokens.append(get_current_user().auth_token)
        return original(name)

    run.body = body

    run.go(resume=False)  # (a) after the stop: the token never existed here
    assert SECRET not in _everything_stored(run, memory_workflow_db)

    run.user = User(id="tester", project_names=["demo"], auth_token=SECRET)
    run.go(resume=True)  # (c) the resume stops again with a known token on the resuming user
    assert SECRET in seen_tokens, "the resuming user token was live while the step ran"
    assert run.status() == Status.AUTHENTICATION_REQUIRED
    assert SECRET not in _everything_stored(run, memory_workflow_db)

    run.needs_token.clear()
    run.go(resume=True)  # (b) the resume ends SUCCEEDED
    assert run.status() == Status.SUCCEEDED
    assert SECRET not in _everything_stored(run, memory_workflow_db)


def test_token_stop_payload_carries_the_node_name_and_no_secret(memory_workflow_db):  # noqa: F811
    run = Run(_chain("step_1", "step_2"), needs_token={"step_2"})

    run.go(resume=False)

    payload = json.loads(load_execution(run.execution_id).output)
    assert payload == {**TOKEN_PAYLOAD, "node_name": "step_2", "resumable": True}


def test_second_recovery_of_the_same_run_sets_the_flag_again(memory_workflow_db):  # noqa: F811
    run = Run(_chain("step_1", "step_2"), needs_token={"step_2"})
    seen: list[bool] = []
    original = run.body

    def body(name):
        seen.append(is_recovered_run())
        return original(name)

    run.body = body
    run.go(resume=False)
    seen.clear()
    run.go(resume=True, automatic=True)  # the recovered run stops again at the same step
    run.go(resume=True, automatic=True)

    assert seen == [True, True]
    assert is_recovered_run() is False


# --- the stop payload after a resume: any final status, but not when the run stops again -------------------------


def _stopped_run(kind: str = "token") -> Run:
    run = Run(_chain("step_1", "step_2", "step_3"), needs_token={"step_2"}, stop_kind=kind)
    run.go(resume=False)
    assert load_execution(run.execution_id).output, "the stop payload is the waiting output"
    return run


@pytest.mark.parametrize("kind", ["token", "mcp"])
def test_resume_that_fails_keeps_no_stop_payload(memory_workflow_db, kind):  # noqa: F811
    run = _stopped_run(kind)
    run.needs_token.clear()
    original = run.body

    def body(name):
        if name == "step_2":
            raise RuntimeError("step broke")
        return original(name)

    run.body = body
    run.go(resume=True)

    finished = load_execution(run.execution_id)
    assert finished.overall_status == Status.FAILED
    assert finished.output is not None
    assert "step broke" in finished.output
    assert parse_stop_cause(finished.output) is None
    assert "authentication_required" not in finished.output


@pytest.mark.parametrize("kind", ["token", "mcp"])
def test_resume_that_is_aborted_keeps_no_stop_payload(memory_workflow_db, kind):  # noqa: F811
    run = _stopped_run(kind)
    service = run.executor(resume=True).workflow_execution_service

    with (
        patch("codemie.service.workflow_execution.workflow_execution_service.WorkflowMonitoringService"),
        patch.object(recovery_hooks, "safe_release_terminal"),
    ):
        service.abort()

    aborted = load_execution(run.execution_id)
    assert aborted.overall_status == Status.ABORTED
    assert aborted.output is None


@pytest.mark.parametrize("kind", ["token", "mcp"])
def test_resume_that_succeeds_keeps_no_stop_payload(memory_workflow_db, kind):  # noqa: F811
    run = _stopped_run(kind)
    run.needs_token.clear()
    run.go(resume=True)

    finished = load_execution(run.execution_id)
    assert finished.overall_status == Status.SUCCEEDED
    assert finished.output is None


@pytest.mark.parametrize("kind", ["token", "mcp"])
def test_resume_that_stops_again_keeps_the_payload(memory_workflow_db, kind):  # noqa: F811
    run = _stopped_run(kind)
    run.go(resume=True)  # step_2 still needs the token

    again = load_execution(run.execution_id)
    assert again.overall_status == Status.AUTHENTICATION_REQUIRED
    assert again.output
    assert json.loads(again.output)["node_name"] == "step_2"


# --- AC5: a recovered run that needs no token ends SUCCEEDED ------------------------------------------------------


def test_recovered_run_with_no_token_step_ends_succeeded(memory_workflow_db):  # noqa: F811
    run = Run(_chain("step_1", "step_2"), needs_token=set())
    run.go(resume=False)

    run.go(resume=True, automatic=True)

    assert run.status() == Status.SUCCEEDED
    assert load_execution(run.execution_id).output is None


def test_recovered_run_with_an_mcp_server_without_placeholder_ends_succeeded(memory_workflow_db):  # noqa: F811
    """The step loads an MCP server whose headers have no token placeholder: no token is needed, no stop."""
    from codemie.service.mcp.toolkit_service import MCPToolkitService

    run = Run(_chain("step_1", "step_2"), needs_token=set())
    original = run.body

    def body(name):
        env: dict = {}
        MCPToolkitService._add_user_token_if_needed({"Authorization": "Bearer static"}, env)
        assert env == {}, "no placeholder: nothing is added and nothing stops"
        return original(name)

    run.body = body
    run.go(resume=False)
    run.go(resume=True, automatic=True)

    assert run.status() == Status.SUCCEEDED


# --- AC6: the token string stays out of every stored record -------------------------------------------------------

TOKEN_VALUE = "secret-test-token-ac6"


def _stored_text(run: Run) -> str:
    row = load_execution(run.execution_id)
    states = WorkflowExecutionState.get_all_by_fields(fields={"execution_id.keyword": run.execution_id})
    return (
        repr(row.model_dump(mode="json"))
        + repr([s.model_dump(mode="json") for s in states])
        + repr([c.model_dump(mode="json") if hasattr(c, "model_dump") else c for c in row.checkpoints])
    )


def _token_run() -> Run:
    run = Run(_chain("step_1", "step_2", "step_3"), needs_token={"step_2"})
    run.user = User(id="tester", project_names=["demo"], auth_token=TOKEN_VALUE)
    return run


def _recovery_record_text(run: Run) -> str:
    return repr(run.released.mock_calls)


def test_token_stays_out_of_every_record_after_stop_resume_success_and_second_stop(memory_workflow_db):  # noqa: F811
    run = _token_run()

    run.go(resume=False)
    assert TOKEN_VALUE not in _stored_text(run), "after the stop"
    assert TOKEN_VALUE not in _recovery_record_text(run)

    run.go(resume=True, automatic=True)  # recovered, no token: stops again
    assert run.status() == Status.AUTHENTICATION_REQUIRED
    assert TOKEN_VALUE not in _stored_text(run), "after a resume that stops again"
    assert TOKEN_VALUE not in _recovery_record_text(run)

    run.needs_token.clear()
    run.go(resume=True)
    assert run.status() == Status.SUCCEEDED
    assert TOKEN_VALUE not in _stored_text(run), "after a resume that succeeds"
    assert TOKEN_VALUE not in _recovery_record_text(run)


# --- a stop that no node recorded is not a success ----------------------------------------------------------------


def test_stop_without_a_recorded_stop_state_logs_a_warning_and_takes_the_error_path(memory_workflow_db):  # noqa: F811
    """A stop raised outside a node body: no AUTHENTICATION_REQUIRED row exists, so the run FAILS."""
    run = Run(_chain("step_1", "step_2"), needs_token=set())
    executor = run.executor(resume=False)

    def stop_outside_a_node(*_args, **_kwargs):
        raise UserTokenRequiredException(TOKEN_PAYLOAD)

    with (
        patch.object(WorkflowExecutor, "_run_workflow_execution", stop_outside_a_node),
        patch("codemie.workflows.workflow.logger") as log,
        patch("codemie.workflows.workflow.get_observability_provider", return_value=NoOpObservabilityProvider()),
        patch(
            "codemie.service.workflow_execution.workflow_execution_service."
            "WorkflowMonitoringService.send_workflow_execution_metric"
        ),
        patch("codemie.enterprise.workflow_recovery.is_workflow_recovery_enabled", return_value=True),
        patch.object(recovery_hooks, "safe_release_interruption", run.released),
        patch.object(recovery_hooks, "safe_release_terminal"),
    ):
        executor._execute_workflow_stream(enable_verbose_consumer=False)

    assert any("not AUTHENTICATION_REQUIRED" in str(call) for call in log.warning.call_args_list)
    assert run.status() == Status.FAILED


# --- review of MR !5062 -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["token", "mcp"])
def test_stop_while_the_step_builds_its_context_ends_authentication_required_not_failed(memory_workflow_db, kind):  # noqa: F811
    """Thread 1: an agent step loads its MCP tools in generate_execution_context, before the node lifecycle."""
    run = Run(_chain("step_1", "step_2", "step_3"), needs_token={"step_2"}, stop_kind=kind, stop_in_setup=True)

    graph = run.go(resume=False, automatic=True)

    assert run.status() == Status.AUTHENTICATION_REQUIRED
    assert run.calls == ["step_1", "step_2"], "step_2 stopped while it built its context; step_3 did not run"
    assert run.next_steps(graph) == ("step_2",)
    stopped = load_execution(run.execution_id)
    assert (parse_stop_cause(stopped.output) == "user_token_required") == (kind == "token")
    assert json.loads(stopped.output)["node_name"] == "step_2"


@pytest.mark.parametrize("kind", ["token", "mcp"])
def test_stop_while_the_step_builds_its_context_resumes_from_the_same_step(memory_workflow_db, kind):  # noqa: F811
    run = Run(_chain("step_1", "step_2", "step_3"), needs_token={"step_2"}, stop_kind=kind, stop_in_setup=True)
    run.go(resume=False, automatic=True)
    run.needs_token.clear()
    run.calls.clear()

    run.go(resume=True)

    assert run.calls == ["step_2", "step_3"], "step_1 is done and does not run again"
    assert run.status() == Status.SUCCEEDED


def _four_steps(kind: str = "mcp") -> Run:
    return Run(_chain("s1", "s2", "s3", "s4"), needs_token={"s2"}, stop_kind=kind)


def test_mcp_stop_without_a_checkpointer_behaves_as_before_and_the_graph_goes_on(memory_workflow_db):  # noqa: F811
    """Thread 2 (decision C): recovery off and no interrupt_before means no checkpointer: nothing changes."""
    run = _four_steps("mcp")

    graph = run.go(resume=False, recovery=False)

    assert graph.checkpointer is None
    assert run.calls == ["s1", "s2", "s3", "s4"], "as at the base: the steps after the stop still run"
    assert run.status() == Status.AUTHENTICATION_REQUIRED


def _chain_with_gate_at_the_end() -> WorkflowConfig:
    return _definition(
        [
            {"id": "s1", "next": {"state_id": "s2"}},
            {"id": "s2", "next": {"state_id": "s3"}},
            {"id": "s3", "next": {"state_id": "s4"}},
            {"id": "s4", "interrupt_before": True, "next": {"state_id": "end"}},
        ]
    )


def _parallel_with_gate_after_the_join() -> WorkflowConfig:
    return _definition(
        [
            {"id": "start", "next": {"state_ids": ["branch_a", "branch_b"]}},
            {"id": "branch_a", "next": {"state_id": "join"}},
            {"id": "branch_b", "next": {"state_id": "join"}},
            {"id": "join", "next": {"state_id": "last"}},
            {"id": "last", "interrupt_before": True, "next": {"state_id": "end"}},
        ]
    )


@pytest.mark.parametrize(
    ("recovery_enabled", "checkpoint_enabled", "expected"),
    [(True, True, True), (True, False, False), (False, True, False), (False, False, False)],
)
def test_stop_is_resumable_only_with_recovery_on_and_a_checkpointer(recovery_enabled, checkpoint_enabled, expected):
    """Flag on but no checkpointer: the stop is not resumable, or its resume would end in a 409 (no checkpoint)."""
    assert (
        WorkflowExecutor._stop_can_be_resumed(recovery_enabled=recovery_enabled, checkpoint_enabled=checkpoint_enabled)
        is expected
    )


def test_executor_passes_the_flag_and_its_checkpoint_decision_to_the_resumable_check(memory_workflow_db):  # noqa: F811
    """The executor feeds the check with the flag and with whether it built a checkpointer."""
    run = Run(_chain("s1", "s2"), needs_token={"s2"}, stop_kind="mcp")
    with patch.object(WorkflowExecutor, "_stop_can_be_resumed", wraps=WorkflowExecutor._stop_can_be_resumed) as spy:
        run.go(resume=False, recovery=True)

    assert spy.call_args.kwargs == {"recovery_enabled": True, "checkpoint_enabled": True}


def test_mcp_stop_with_recovery_off_and_interrupt_before_in_a_chain_behaves_as_on_main(memory_workflow_db):  # noqa: F811
    """`interrupt_before` gives the run a checkpointer, but with the flag off the stop only ends the node."""
    run = Run(_chain_with_gate_at_the_end(), needs_token={"s2"}, stop_kind="mcp")

    graph = run.go(resume=False, recovery=False)

    assert graph.checkpointer is not None, "interrupt_before gives the run a checkpointer"
    assert run.calls == ["s1", "s2", "s3"], "as on main: the run goes on past the stopped step to the gate"
    assert run.next_steps(graph) == ("s4",), "the run waits at its own gate, not at the stopped step"
    assert run.status() == Status.INTERRUPTED


def test_mcp_stop_with_recovery_off_and_interrupt_before_in_a_parallel_join_behaves_as_on_main(
    memory_workflow_db,  # noqa: F811
):
    run = Run(_parallel_with_gate_after_the_join(), needs_token={"branch_a"}, stop_kind="mcp")

    graph = run.go(resume=False, recovery=False)

    assert "branch_b" in run.calls, "the other branch is not cut off by the stop"
    assert "join" in run.calls, "as on main: the join runs after the stopped branch ends"
    assert run.next_steps(graph) == ("last",), "the run waits at its own gate, not at the stopped branch"
    assert run.status() == Status.INTERRUPTED


@pytest.mark.parametrize("flag", [False, True])
def test_a_run_holds_the_stop_for_resume_only_when_recovery_manages_it(memory_workflow_db, flag):  # noqa: F811
    run = Run(_chain_with_gate_at_the_end(), needs_token={"s2"}, stop_kind="mcp")

    graph = run.go(resume=False, recovery=flag)

    held = "s2" in run.next_steps(graph)
    assert held is flag


@pytest.mark.parametrize("kind", ["token", "mcp"])
def test_stop_payload_marks_resumable_false_when_recovery_is_off(memory_workflow_db, kind):  # noqa: F811
    run = Run(_chain("s1", "s2"), needs_token={"s2"}, stop_kind=kind)

    run.go(resume=False, recovery=False)

    assert json.loads(load_execution(run.execution_id).output)["resumable"] is False


@pytest.mark.parametrize("kind", ["token", "mcp"])
def test_stop_payload_marks_resumable_true_when_recovery_is_on(memory_workflow_db, kind):  # noqa: F811
    run = Run(_chain("s1", "s2"), needs_token={"s2"}, stop_kind=kind)

    run.go(resume=False, recovery=True)

    assert json.loads(load_execution(run.execution_id).output)["resumable"] is True


def test_foreign_resumable_key_in_a_resumable_stop_payload_is_overwritten(memory_workflow_db):  # noqa: F811
    run = Run(_chain("s1", "s2"), needs_token={"s2"})
    original = TOKEN_PAYLOAD.copy()
    with patch.dict(TOKEN_PAYLOAD, {"resumable": False}):
        run.go(resume=False, recovery=True)

    assert json.loads(load_execution(run.execution_id).output)["resumable"] is True
    assert original == TOKEN_PAYLOAD


def test_mcp_stop_with_a_checkpointer_still_halts_the_run(memory_workflow_db):  # noqa: F811
    run = _four_steps("mcp")

    graph = run.go(resume=False, recovery=True)

    assert run.calls == ["s1", "s2"]
    assert run.next_steps(graph) == ("s2",)


@pytest.mark.parametrize("stop_in_setup", [False, True])
def test_mcp_stop_without_a_checkpointer_goes_on_for_a_stop_in_the_context_setup_too(memory_workflow_db, stop_in_setup):  # noqa: F811
    run = Run(_chain("s1", "s2", "s3"), needs_token={"s2"}, stop_kind="mcp", stop_in_setup=stop_in_setup)

    run.go(resume=False, recovery=False)

    assert run.calls[-1] == "s3"
    assert run.status() == Status.AUTHENTICATION_REQUIRED


def test_run_that_was_resumed_while_its_stopped_run_ended_is_not_overwritten(memory_workflow_db):  # noqa: F811
    """Thread 3: the node wrote the stop, a resume took the row (IN_PROGRESS), and then the first run ends."""
    run = Run(_chain("step_1", "step_2"), needs_token={"step_2"}, stop_kind="token")
    run.go(resume=False)
    executor = run.executor(resume=False)
    service = executor.workflow_execution_service
    service.stop_recorded = True  # this executor's own node wrote the stop

    row = load_execution(run.execution_id)
    row.overall_status = Status.IN_PROGRESS  # the resume claimed the row and runs
    row.output = None
    row.update()

    with patch("codemie.service.workflow_execution.workflow_execution_service.WorkflowMonitoringService"):
        service.finish()

    assert run.status() == Status.IN_PROGRESS, "the stopped run writes no status over the resumed run"
    assert executor._stop_was_recorded() is True, "the executor does not read the stored status again"


def test_run_that_did_not_stop_still_finishes_succeeded(memory_workflow_db):  # noqa: F811
    run = Run(_chain("step_1", "step_2"), needs_token=set())

    run.go(resume=False)

    assert run.status() == Status.SUCCEEDED


def _interrupt_before_step_3() -> WorkflowConfig:
    return _definition(
        [
            {"id": "step_1", "next": {"state_id": "step_2"}},
            {"id": "step_2", "next": {"state_id": "step_3"}},
            {"id": "step_3", "interrupt_before": True, "next": {"state_id": "end"}},
        ]
    )


@pytest.mark.parametrize("kind", ["token", "mcp"])
def test_resumed_run_that_pauses_for_confirmation_shows_no_stop_payload(memory_workflow_db, kind):  # noqa: F811
    """Thread 5: stop in step_2, resume, then step_3 waits for confirmation (INTERRUPTED)."""
    run = Run(_interrupt_before_step_3(), needs_token={"step_2"}, stop_kind=kind)
    _with_history(run)
    run.go(resume=False)
    assert run.status() == Status.AUTHENTICATION_REQUIRED
    run.needs_token.clear()

    run.go(resume=True)

    paused = load_execution(run.execution_id)
    assert paused.overall_status == Status.INTERRUPTED
    assert paused.output is None, "the sign-in JSON is not the output of a run that waits for confirmation"
    assert parse_stop_cause(paused.output) is None
    assert _materialized_message(run) == '"out-step_2"', "the readers show the output of step_2"


def test_resumed_run_that_stops_again_writes_the_payload_again(memory_workflow_db):  # noqa: F811
    run = Run(_interrupt_before_step_3(), needs_token={"step_2"}, stop_kind="token")
    run.go(resume=False)

    run.go(resume=True)  # step_2 still needs the token

    stopped = load_execution(run.execution_id)
    assert stopped.overall_status == Status.AUTHENTICATION_REQUIRED
    assert parse_stop_cause(stopped.output) == "user_token_required"


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Pre-existing on main, not S1: a child stopped by interrupt_before fails the parent with "
        "SubWorkflowExecutionError on the first pass, before any resume. Separate from the "
        "checkpoint_ns KeyError of EPMCDME-16781."
    ),
)
def test_sub_workflow_resume_goes_back_into_a_child_stopped_by_interrupt_before(memory_workflow_db):  # noqa: F811
    child = _definition(
        [
            {"id": "c_1", "next": {"state_id": "c_2"}},
            {"id": "c_2", "interrupt_before": True, "next": {"state_id": "c_3"}},
            {"id": "c_3", "next": {"state_id": "end"}},
        ]
    )
    child.id = "child"
    run = Run(_parent_with_sub_workflow(), needs_token=set(), children={"child": child})
    run.go(resume=False)
    first_pass = list(run.calls)
    run.calls.clear()

    run.go(resume=True)

    assert run.calls == ["c_2", "c_3", "after"], "before and c_1 are done and must not run again"
    assert (first_pass + run.calls).count("c_1") == 1
    assert run.status() == Status.SUCCEEDED
