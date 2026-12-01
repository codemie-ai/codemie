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

"""Runtime contract checks through a compiled LangGraph graph with the REAL retry policy (EPMCDME-16507).

The node classes are the production ones and the retry policy is what ``WorkflowConfigBase.get_effective_retry_policy``
builds (only the back-off timing is zeroed). Findings are written to a real PostgreSQL in a throwaway schema, so the
dedupe by retry-stable identity and the ``findings_total`` counter run for real. Skipped when PostgreSQL is unreachable.
"""

import json
from itertools import count
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from langgraph.graph import END, START, StateGraph
from langgraph.types import Send
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL
from sqlmodel import Session, select

from codemie.clients.postgres import PostgresClient
from codemie.configs import config
from codemie.core.workflow_models import WorkflowConfig
from codemie.core.workflow_models.workflow_execution import (
    WorkflowExecution,
    WorkflowExecutionState,
    WorkflowExecutionStateThought,
    WorkflowExecutionTransition,
)
from codemie.core.workflow_models.workflow_execution_findings import WorkflowExecutionStateFinding
from codemie.workflows.constants import (
    CONTEXT_STORE_VARIABLE,
    ITERATION_NODE_NUMBER_KEY,
    MESSAGES_VARIABLE,
    TASK_KEY,
    TOTAL_ITERATIONS_KEY,
)
from codemie.workflows.exceptions import ContractViolationError
from codemie.workflows.models import AgentMessages
from codemie.workflows.runtime_contracts import RuntimeContractChecker
from codemie.workflows.nodes.agent_node import AgentNode
from codemie.workflows.nodes.sub_workflow_node import SubWorkflowNode
from codemie.workflows.nodes.tool_node import ToolNode

FLAG = "codemie.workflows.nodes.base_node.runtime_checks_enabled"
EXECUTION_ID = "exec-graph"
STATE_ID = "c"
INPUT_SCHEMA = json.dumps({"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]})
OUTPUT_SCHEMA = json.dumps({"type": "object", "properties": {"b": {"type": "string"}}, "required": ["b"]})
BAD_OUTPUT = '{"b": 1}'
GOOD_OUTPUT = '{"b": "ok"}'

NODE_KINDS = {
    "agent": (AgentNode, "assistant_id: a"),
    "tool": (ToolNode, "tool_id: t"),
    "sub_workflow": (SubWorkflowNode, "workflow_id: sub"),
}


@pytest.fixture
def engine(monkeypatch):
    url = URL.create(
        "postgresql",
        username=config.POSTGRES_USER,
        password=config.POSTGRES_PASSWORD,
        host=config.POSTGRES_HOST,
        port=config.POSTGRES_PORT,
        database=config.POSTGRES_DB,
    )
    schema = f"t_graph_{uuid4().hex[:10]}"
    admin = create_engine(url)
    try:
        with admin.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"PostgreSQL not reachable: {exc}")
    eng = create_engine(url, connect_args={"options": f"-c search_path={schema}"}, pool_size=10)
    tables = [
        WorkflowExecution.__table__,
        WorkflowExecutionState.__table__,
        WorkflowExecutionStateThought.__table__,
        WorkflowExecutionTransition.__table__,
        WorkflowExecutionStateFinding.__table__,
    ]
    WorkflowExecution.metadata.create_all(eng, tables=tables)
    monkeypatch.setattr(PostgresClient, "get_engine", classmethod(lambda cls: eng))
    yield eng
    eng.dispose()
    with admin.begin() as conn:
        conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    admin.dispose()


@pytest.fixture
def execution(engine):
    WorkflowExecution(workflow_id="wf", execution_id=EXECUTION_ID, config_hash="hash-original").save()


def _config(
    mode="warn",
    kind="agent",
    producer_schema=None,
    input_schema=INPUT_SCHEMA,
    output_schema=OUTPUT_SCHEMA,
    save_mode=None,
    state_mode=None,
):
    """A parsed workflow config whose state "c" (of the given node kind) carries the contracts.

    `mode` is the workflow `runtime_validation`, `save_mode` the workflow `save_validation` and `state_mode` the state's
    own `runtime_validation`; None leaves the key out.
    """
    kind_line = NODE_KINDS[kind][1]
    workflow_keys = "".join(
        f"{key}: {value}\n"
        for key, value in (("runtime_validation", mode), ("save_validation", save_mode))
        if value is not None
    )
    state_key = f"\n    runtime_validation: {state_mode}" if state_mode is not None else ""
    producer = ""
    if producer_schema is not None:
        producer = f"""
  - id: p
    assistant_id: a
    task: produce
    output_schema: '{json.dumps(producer_schema)}'
    next:
      state_id: {STATE_ID}"""
    yaml_config = f"""
{workflow_keys}assistants:
  - id: a
    model: gpt-4.1
    system_prompt: hi
tools:
  - id: t
    tool: fake_write_tool
states:{producer}
  - id: {STATE_ID}
    {kind_line}
    task: do
    input_schema: '{input_schema}'
    output_schema: '{output_schema}'{state_key}
    next:
      state_id: end
"""
    workflow_config = WorkflowConfig(id="wf", name="wf", description="d", yaml_config=yaml_config)
    workflow_config.parse_execution_config()
    return workflow_config


class _Run:
    """One node under test plus the counters that tell what really happened."""

    def __init__(self, node, execute, state_ids):
        self.node = node
        self.execute = execute
        self.state_ids = state_ids


def _build_node(workflow_config, kind, outcomes, service=None):
    """A production node of `kind` whose `execute` plays `outcomes` in order (an Exception is raised, a str returned;
    the last outcome repeats). Each attempt gets its own execution state id, as `start_state` gives in production.

    By default the node gets a stub service carrying a hand-made checker; pass `service` to run the node against a
    service built elsewhere (its checker is then whatever that builder attached)."""
    node_cls = NODE_KINDS[kind][0]
    state = next(s for s in workflow_config.states if s.id == STATE_ID)
    hand_made = service is None
    service = MagicMock() if hand_made else service
    ids = count(1)
    state_ids: list[str] = []

    def start_state(**_):
        state_ids.append(f"es-{next(ids)}")
        return state_ids[-1]

    if hand_made:
        service.start_state.side_effect = start_state
        service.runtime_contract_checker = RuntimeContractChecker(workflow_config, EXECUTION_ID)
    else:
        service.start_state = MagicMock(side_effect=start_state)
        for method in ("finish_state", "on_node_end", "finalize_and_update_state"):
            setattr(service, method, MagicMock())
    node = node_cls.__new__(node_cls)
    node.node_name = STATE_ID
    node.callbacks = [MagicMock()]
    node.workflow_execution_service = service
    node.thought_queue = MagicMock()
    node.execution_id = EXECUTION_ID
    node.workflow_state = state
    node.workflow_config = workflow_config
    node.args = ()
    node.kwargs = {}
    node.current_task_key = TASK_KEY
    played = []

    def execute(*_args, **_kwargs):
        played.append(1)
        outcome = outcomes[min(len(played), len(outcomes)) - 1]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    node.execute = execute
    node._is_execution_aborted = lambda: False
    node.before_execution = lambda *a, **k: None
    node.generate_execution_context = lambda state_schema: {}
    node.post_process_output = lambda state_schema, task, output: output
    node.get_task = lambda *a, **k: "task"
    return _Run(node, played, state_ids)


def _compile(workflow_config, node, send_items=None):
    """The node in a graph with the production retry policy; `send_items` makes an iteration of `Send` packets."""
    state = next(s for s in workflow_config.states if s.id == STATE_ID)
    policy = workflow_config.get_effective_retry_policy(state=state)
    policy = policy._replace(initial_interval=0.0, max_interval=0.0, jitter=False)
    graph = StateGraph(AgentMessages)
    graph.add_node(STATE_ID, node, retry=policy)
    if send_items is None:
        graph.add_edge(START, STATE_ID)
    else:
        graph.add_node("fan", lambda s: {})
        graph.add_edge(START, "fan")
        graph.add_conditional_edges(
            "fan",
            lambda s: [
                Send(
                    STATE_ID,
                    {
                        TASK_KEY: item,
                        MESSAGES_VARIABLE: [],
                        CONTEXT_STORE_VARIABLE: {},
                        ITERATION_NODE_NUMBER_KEY: index + 1,
                        TOTAL_ITERATIONS_KEY: len(send_items),
                    },
                )
                for index, item in enumerate(send_items)
            ],
            [STATE_ID],
        )
    graph.add_edge(STATE_ID, END)
    return graph.compile(), policy


def _invoke(compiled):
    return compiled.invoke({CONTEXT_STORE_VARIABLE: {}, MESSAGES_VARIABLE: []})


def _findings():
    with Session(PostgresClient.get_engine()) as session:
        return list(session.exec(select(WorkflowExecutionStateFinding)).all())


def _findings_total():
    with Session(PostgresClient.get_engine()) as session:
        return (
            session.exec(select(WorkflowExecution).where(WorkflowExecution.execution_id == EXECUTION_ID))
            .one()
            .findings_total
        )


@pytest.mark.parametrize("kind", list(NODE_KINDS))
def test_strict_output_failure_executes_exactly_once(engine, execution, kind):
    workflow_config = _config(mode="strict", kind=kind, input_schema=json.dumps({"type": "object"}))
    run = _build_node(workflow_config, kind, [BAD_OUTPUT])
    compiled, policy = _compile(workflow_config, run.node)
    assert policy.max_attempts > 1  # the policy would retry if the error were retryable

    with patch(FLAG, return_value=True), pytest.raises(ContractViolationError):
        _invoke(compiled)

    assert len(run.execute) == 1
    assert len(run.state_ids) == 1
    rows = [row for row in _findings() if row.check == "output"]
    assert [(row.field, row.mode) for row in rows] == [("b", "strict")]


def test_strict_input_failure_never_executes_and_is_not_retried(engine, execution):
    workflow_config = _config(mode="strict")
    run = _build_node(workflow_config, "agent", [GOOD_OUTPUT])
    compiled, _ = _compile(workflow_config, run.node)

    with patch(FLAG, return_value=True), pytest.raises(ContractViolationError):
        _invoke(compiled)

    assert run.execute == []
    assert len(run.state_ids) == 1
    assert [row.check for row in _findings()] == ["input"]


def test_save_strict_without_runtime_mode_records_warn_and_continues(engine, execution):
    workflow_config = _config(mode=None, save_mode="strict")
    run = _build_node(workflow_config, "agent", [GOOD_OUTPUT])
    compiled, _ = _compile(workflow_config, run.node)

    with patch(FLAG, return_value=True):
        _invoke(compiled)

    assert len(run.execute) == 1
    assert [(row.check, row.field, row.mode) for row in _findings()] == [("input", "x", "warn")]


def test_runtime_strict_with_save_warn_fails_and_is_not_retried(engine, execution):
    workflow_config = _config(mode="strict", save_mode="warn")
    run = _build_node(workflow_config, "agent", [GOOD_OUTPUT])
    compiled, _ = _compile(workflow_config, run.node)

    with patch(FLAG, return_value=True), pytest.raises(ContractViolationError):
        _invoke(compiled)

    assert run.execute == []
    assert len(run.state_ids) == 1
    assert [(row.check, row.mode) for row in _findings()] == [("input", "strict")]


@pytest.mark.parametrize("workflow_mode, state_mode", [("strict", "warn"), ("warn", "strict"), (None, "strict")])
def test_state_runtime_mode_wins_over_the_workflow_mode(engine, execution, workflow_mode, state_mode):
    workflow_config = _config(mode=workflow_mode, state_mode=state_mode)
    assert next(s for s in workflow_config.states if s.id == STATE_ID).runtime_validation == state_mode
    run = _build_node(workflow_config, "agent", [GOOD_OUTPUT])
    compiled, _ = _compile(workflow_config, run.node)

    with patch(FLAG, return_value=True):
        if state_mode == "strict":
            with pytest.raises(ContractViolationError):
                _invoke(compiled)
        else:
            _invoke(compiled)

    assert [row.mode for row in _findings()] == [state_mode]


def test_transient_error_is_retried_and_its_output_check_is_skipped(engine, execution):
    workflow_config = _config(mode="warn", input_schema=json.dumps({"type": "object"}))
    run = _build_node(workflow_config, "agent", [ConnectionError("transient"), BAD_OUTPUT])
    compiled, _ = _compile(workflow_config, run.node)

    with patch(FLAG, return_value=True):
        _invoke(compiled)

    assert len(run.execute) == 2
    rows = _findings()
    # only the attempt that produced an output was checked
    assert [(row.check, row.field, row.execution_state_id) for row in rows] == [("output", "b", run.state_ids[1])]


def test_transient_error_on_every_attempt_records_nothing(engine, execution):
    workflow_config = _config(mode="warn", input_schema=json.dumps({"type": "object"}))
    run = _build_node(workflow_config, "agent", [ConnectionError("transient")])
    compiled, policy = _compile(workflow_config, run.node)

    with patch(FLAG, return_value=True), pytest.raises(ConnectionError):
        _invoke(compiled)

    assert len(run.execute) == policy.max_attempts
    assert _findings() == []
    assert _findings_total() == 0


def test_warn_finding_repeated_by_a_retry_leaves_one_row(engine, execution):
    workflow_config = _config(mode="warn")
    run = _build_node(workflow_config, "agent", [ConnectionError("transient"), GOOD_OUTPUT])
    compiled, _ = _compile(workflow_config, run.node)

    with patch(FLAG, return_value=True):
        _invoke(compiled)

    assert len(run.execute) == 2
    assert len(set(run.state_ids)) == 2  # the two attempts really have different execution state ids
    rows = _findings()
    assert [(row.check, row.field, row.mode) for row in rows] == [("input", "x", "warn")]
    assert rows[0].execution_state_id == run.state_ids[-1]  # the row follows the latest attempt
    assert _findings_total() == 1


def test_same_warn_failure_on_two_iteration_items_leaves_two_rows(engine, execution):
    workflow_config = _config(mode="warn", output_schema=json.dumps({"type": "object"}))
    run = _build_node(workflow_config, "agent", [GOOD_OUTPUT])
    seen: set = set()
    original = run.node.execute

    def flaky_once_per_item(state_schema, execution_context):
        item = state_schema[TASK_KEY]
        if item not in seen:
            seen.add(item)
            original(state_schema, execution_context)
            raise ConnectionError("transient")
        return original(state_schema, execution_context)

    run.node.execute = flaky_once_per_item
    compiled, _ = _compile(workflow_config, run.node, send_items=["first", "second"])

    with patch(FLAG, return_value=True):
        _invoke(compiled)

    assert len(run.state_ids) == 4  # two items, two attempts each
    rows = _findings()
    assert sorted(row.iteration_key for row in rows) == ["|0|1", "|0|2"]
    assert all((row.check, row.field) == ("input", "x") for row in rows)
    assert _findings_total() == 2


def test_resume_after_edit_keeps_config_hash_and_uses_current_config_for_provenance(engine, execution):
    producer_without_x = {"type": "object", "properties": {"y": {"type": "string"}}, "required": ["y"]}
    producer_with_x = {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]}

    def run_once(workflow_config):
        run = _build_node(workflow_config, "agent", [GOOD_OUTPUT])
        compiled, _ = _compile(workflow_config, run.node)
        with patch(FLAG, return_value=True):
            _invoke(compiled)

    run_once(_config(producer_schema=producer_without_x))
    before = _findings()
    assert [row.provenance["available"] for row in before] == [False]  # nobody produces x
    assert before[0].provenance["producers"] == []

    # the workflow was edited, then the execution resumed: a new node and checker are built from the saved config
    with Session(PostgresClient.get_engine()) as session:
        session.exec(text("DELETE FROM workflow_execution_state_findings"))
        session.commit()
    run_once(_config(producer_schema=producer_with_x))

    after = _findings()
    assert [row.provenance["producers"] for row in after] == [["p"]]
    assert after[0].provenance["available"] is True
    with Session(PostgresClient.get_engine()) as session:
        execution_row = session.exec(
            select(WorkflowExecution).where(WorkflowExecution.execution_id == EXECUTION_ID)
        ).one()
    assert execution_row.config_hash == "hash-original"


def test_create_executor_wires_the_checker_the_nodes_read(engine, execution):
    """The checker a node uses comes from `WorkflowExecutor.create_executor`, not from a hand-made stub: if that
    wiring were dropped, no finding would be recorded and this test would fail."""
    from codemie.core.workflow_models.workflow_config import WorkflowMode
    from codemie.rest_api.security.user import User
    from codemie.workflows.workflow import WorkflowExecutor

    workflow_config = _config(mode="warn", input_schema=json.dumps({"type": "object"}))
    workflow_config.mode = WorkflowMode.SEQUENTIAL
    executor = WorkflowExecutor.create_executor(
        workflow_config=workflow_config, user_input="hi", user=User(id="u-1"), execution_id=EXECUTION_ID
    )
    assert isinstance(executor.workflow_execution_service.runtime_contract_checker, RuntimeContractChecker)

    run = _build_node(workflow_config, "agent", [BAD_OUTPUT], service=executor.workflow_execution_service)
    compiled, _ = _compile(workflow_config, run.node)
    with patch(FLAG, return_value=True):
        _invoke(compiled)

    assert [(row.check, row.field, row.mode) for row in _findings()] == [("output", "b", "warn")]
    assert _findings_total() == 1
