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

"""
Test Area: Iterator empty list handling (next.on_empty)

An iterator (next.iter_key) that resolves an empty list either continues to the first state after the
iteration chain (on_empty: continue, default) or fails the run explicitly (on_empty: fail).
"""

import json
import time
from dataclasses import dataclass, field
from unittest.mock import Mock, patch

import pytest
from langgraph.constants import END
from langgraph.graph import StateGraph
from langgraph.types import RetryPolicy, Send
from pydantic import ValidationError

from codemie.core.workflow_models import WorkflowConfig, WorkflowNextState, WorkflowState
from codemie.core.workflow_models.workflow_models import WorkflowRetryPolicy, WorkflowStateCondition
from codemie.workflows.constants import (
    CONTEXT_STORE_VARIABLE,
    ITER_SOURCE,
    ITERATION_NODE_NUMBER_KEY,
    MESSAGES_VARIABLE,
    RESULT_FINALIZER_NODE,
    TOTAL_ITERATIONS_KEY,
)
from codemie.workflows.models import AgentMessages
from codemie.workflows.workflow import WorkflowExecutor
from codemie.workflows.exceptions import EmptyIteratorError
from codemie.workflows.validation import validate_workflow_execution_config_yaml
from codemie.workflows.validation.schema import WorkflowExecutionConfigSchemaValidationError


def _config_yaml(on_empty_line: str) -> str:
    return f"""
assistants:
  - id: asst
    system_prompt: helper
states:
  - id: fetch
    assistant_id: asst
    task: produce list
    next:
      state_id: proc
      iter_key: items
{on_empty_line}
  - id: proc
    assistant_id: asst
    task: process
    next:
      state_id: end
"""


def test_tc_ioe_001_on_empty_model_field_and_default():
    """
    TC_IOE_001: WorkflowNextState accepts on_empty, default is "continue", invalid values are rejected.
    """
    assert WorkflowNextState(state_id="a", iter_key="k").on_empty == "continue"
    assert WorkflowNextState(state_id="a", iter_key="k", on_empty="fail").on_empty == "fail"
    assert WorkflowNextState(state_id="a", iter_key="k", on_empty="continue").on_empty == "continue"

    with pytest.raises(ValidationError):
        WorkflowNextState(state_id="a", iter_key="k", on_empty="bogus")


@pytest.mark.parametrize("value", ["fail", "continue"])
def test_tc_ioe_002_yaml_schema_accepts_valid_on_empty(value):
    """
    TC_IOE_002: execution_config_schema.yaml accepts on_empty: fail|continue.
    """
    validate_workflow_execution_config_yaml(_config_yaml(f"      on_empty: {value}"))


def test_tc_ioe_003_yaml_schema_rejects_invalid_on_empty():
    """
    TC_IOE_003: execution_config_schema.yaml rejects an unknown on_empty value.
    """
    with pytest.raises(WorkflowExecutionConfigSchemaValidationError):
        validate_workflow_execution_config_yaml(_config_yaml("      on_empty: bogus"))


def test_tc_ioe_003b_empty_iterator_error_is_exception():
    """
    TC_IOE_003b: EmptyIteratorError is a plain Exception subclass carrying its message.
    """
    err = EmptyIteratorError("boom")
    assert isinstance(err, Exception)
    assert "boom" in str(err)


def _state(state_id: str, next_state_id: str | None = None, iter_key: str | None = None, **next_kwargs):
    return WorkflowState(
        id=state_id,
        task="t",
        assistant_id="a1",
        next=WorkflowNextState(state_id=next_state_id, iter_key=iter_key, **next_kwargs),
    )


def _executor(states: list[WorkflowState], enable_summarization_node: bool = False) -> WorkflowExecutor:
    config = Mock(spec=WorkflowConfig)
    config.id = "wf_001"
    config.name = "Test Workflow"
    config.project = "test_project"
    config.states = states
    config.assistants = []
    config.tools = []
    config.enable_summarization_node = enable_summarization_node
    user = Mock()
    user.id = "user_123"
    user.username = "test_user"
    queue = Mock()
    queue.set_context = Mock()
    with patch('codemie.workflows.workflow.WorkflowExecutionService'):
        return WorkflowExecutor(
            workflow_config=config,
            user_input="test",
            user=user,
            thought_queue=queue,
            execution_id="exec_ioe",
        )


def _schema(iter_source: str) -> dict:
    return {CONTEXT_STORE_VARIABLE: {}, MESSAGES_VARIABLE: [], ITER_SOURCE: iter_source}


def _simple_chain(**fetch_next) -> list[WorkflowState]:
    return [
        _state("fetch", "proc", iter_key="items", **fetch_next),
        _state("proc", "summarize"),
        _state("summarize", "end"),
    ]


def test_tc_ioe_004_empty_list_routes_to_post_chain_target():
    """
    TC_IOE_004: A real empty list routes to the state after the iteration chain, not to [].
    """
    states = _simple_chain()
    executor = _executor(states)

    assert executor.continue_iteration(_schema("[]"), states[0]) == "summarize"


def test_tc_ioe_005_empty_dict_items_route_like_empty_list():
    """
    TC_IOE_005: {"items": []} behaves like an empty list. A missing key is out of scope (EPMCDME-11725).
    """
    states = _simple_chain()
    executor = _executor(states)

    assert executor.continue_iteration(_schema('{"items": []}'), states[0]) == "summarize"


def test_tc_ioe_006_multi_stage_chain_targets_state_after_last_stage():
    """
    TC_IOE_006: With two stages sharing iter_key, the target is the state after the LAST stage.
    """
    states = [
        _state("fetch", "stage1", iter_key="items"),
        _state("stage1", "stage2", iter_key="items"),
        _state("stage2", "summarize"),
        _state("summarize", "end"),
    ]
    executor = _executor(states)

    assert executor.continue_iteration(_schema("[]"), states[0]) == "summarize"


@pytest.mark.parametrize(
    "summarization, expected",
    [(False, END), (True, RESULT_FINALIZER_NODE)],
)
def test_tc_ioe_007_chain_end_routes_through_get_final_state(summarization, expected):
    """
    TC_IOE_007: When the chain ends at `end`, the target is END, or the result finalizer when
    summarization is enabled.
    """
    states = [_state("fetch", "proc", iter_key="items"), _state("proc", "end")]
    executor = _executor(states, enable_summarization_node=summarization)

    assert executor.continue_iteration(_schema("[]"), states[0]) == expected


def test_tc_ioe_008_on_empty_fail_raises_empty_iterator_error():
    """
    TC_IOE_008: on_empty=fail raises EmptyIteratorError naming the state and the iter_key.
    """
    states = _simple_chain(on_empty="fail")
    executor = _executor(states)

    with pytest.raises(EmptyIteratorError, match="fetch.*items|items.*fetch"):
        executor.continue_iteration(_schema("[]"), states[0])


def test_tc_ioe_009_unresolvable_target_raises_instead_of_silent_success():
    """
    TC_IOE_009: If the chain end routes by condition there is no static target; continue raises an
    explicit error rather than silently ending the run.
    """
    states = [
        _state("fetch", "proc", iter_key="items"),
        WorkflowState(
            id="proc",
            task="t",
            assistant_id="a1",
            next=WorkflowNextState(condition=WorkflowStateCondition(expression="x == 1", then="a", otherwise="end")),
        ),
        _state("a", "end"),
    ]
    executor = _executor(states)

    with pytest.raises(EmptyIteratorError, match="condition|switch|target"):
        executor.continue_iteration(_schema("[]"), states[0])


def test_tc_ioe_010_non_empty_list_still_returns_sends():
    """
    TC_IOE_010: A non-empty list is untouched: one Send per item.
    """
    states = _simple_chain()
    executor = _executor(states)

    result = executor.continue_iteration(_schema('{"items": ["a", "b"]}'), states[0])

    assert len(result) == 2
    assert all(isinstance(action, Send) for action in result)
    assert all(action.node == "proc" for action in result)


# --- Compiled-graph regression tests -------------------------------------------------------------
# These compile a real LangGraph StateGraph(AgentMessages) wired by WorkflowExecutor.init_workflow_edges with
# stub function nodes. Findings recorded while writing them: plain AgentMessages is enough (no extra state
# subclass or TransformNode needed), and LangGraph accepts the str returned by continue_iteration because the
# target is registered in the conditional-edge path map.

FETCH, PROC, SUMMARIZE = "fetch-items", "process-item", "summarize"


def _compile_graph(items_json: str, summarization: bool, on_empty: str = "continue", retry=None):
    visited: list[str] = []

    def stub(name: str, output: dict | None = None):
        def _node(state):
            visited.append(name)
            return output or {}

        return _node

    states = [
        _state(FETCH, PROC, iter_key="items", on_empty=on_empty),
        _state(PROC, SUMMARIZE),
        _state(SUMMARIZE, "end"),
    ]
    executor = _executor(states, enable_summarization_node=summarization)

    graph = StateGraph(AgentMessages)
    graph.add_node(FETCH, stub(FETCH, {ITER_SOURCE: items_json}), retry=retry)
    graph.add_node(PROC, stub(PROC))
    graph.add_node(SUMMARIZE, stub(SUMMARIZE))
    if summarization:
        graph.add_node(RESULT_FINALIZER_NODE, stub(RESULT_FINALIZER_NODE))
    graph.set_entry_point(FETCH)
    executor.init_workflow_edges(graph, executor.workflow_config)
    if not summarization:
        graph.add_edge(SUMMARIZE, END)

    return graph.compile(), visited


_INITIAL_STATE = {"messages": [], "context_store": {}, "next": [], "final_summary": []}


def test_tc_ioe_011_compiled_graph_empty_list_continues_without_summarization():
    """
    TC_IOE_011: Empty list, summarization off: the run continues from fetch-items to summarize and ends.
    """
    app, visited = _compile_graph('{"items": []}', summarization=False)

    app.invoke(dict(_INITIAL_STATE))

    assert visited == [FETCH, SUMMARIZE]


def test_tc_ioe_012_compiled_graph_empty_list_runs_finalizer_with_summarization():
    """
    TC_IOE_012: Empty list, summarization on: summarize and the result finalizer both run.
    """
    app, visited = _compile_graph('{"items": []}', summarization=True)

    app.invoke(dict(_INITIAL_STATE))

    assert visited == [FETCH, SUMMARIZE, RESULT_FINALIZER_NODE]


def test_tc_ioe_013_compiled_graph_empty_list_with_on_empty_fail_raises():
    """
    TC_IOE_013: on_empty=fail makes the compiled graph raise EmptyIteratorError, never ending silently.
    """
    app, visited = _compile_graph('{"items": []}', summarization=True, on_empty="fail")

    with pytest.raises(EmptyIteratorError):
        app.invoke(dict(_INITIAL_STATE))

    assert visited == [FETCH]


def test_tc_ioe_014_compiled_graph_control_non_empty_list_unchanged():
    """
    TC_IOE_014: Control, a non-empty list: process-item runs once per item, then summarize and the finalizer.
    """
    app, visited = _compile_graph('{"items": ["alpha", "beta"]}', summarization=True)

    app.invoke(dict(_INITIAL_STATE))

    assert visited == [FETCH, PROC, PROC, SUMMARIZE, RESULT_FINALIZER_NODE]


# --- Review fixes (EPMCDME-11724 code review) ----------------------------------------------------


def test_tc_ioe_015_nested_iterator_at_chain_end_has_no_post_chain_target():
    """
    TC_IOE_015: When the last chain state starts a nested iterator (different iter_key), its next.state_id is a
    per-item state, not a post-chain target; the empty outer list raises instead of routing to it.
    """
    states = [
        _state("fetch", "stage", iter_key="items"),
        _state("stage", "inner-item", iter_key="sub_items"),
        _state("inner-item", "end"),
    ]
    executor = _executor(states)

    with pytest.raises(EmptyIteratorError, match="no static target"):
        executor.continue_iteration(_schema("[]"), states[0])


@pytest.mark.parametrize("on_empty", ["continue", "fail"])
def test_tc_ioe_016_finish_iteration_branch_keeps_quiet_end_on_empty(on_empty):
    """
    TC_IOE_016: A terminal per-item branch (finish_iteration=True) that resolves an empty list keeps the
    pre-on_empty contract: an empty Send list that ends the branch quietly, never a reroute or an error.
    """
    states = [
        WorkflowState(
            id="terminal",
            task="t",
            assistant_id="a1",
            finish_iteration=True,
            next=WorkflowNextState(state_id="aggregate", iter_key="items", on_empty=on_empty),
        ),
        _state("aggregate", "end"),
    ]
    executor = _executor(states)

    assert executor.continue_iteration(_schema('{"items": []}'), states[0]) == []


def test_tc_ioe_017_nested_inner_iterator_with_fail_raises():
    """
    TC_IOE_017: An inner iterator (the next.state_id of an outer iterator, so it runs in a parallel branch) that
    resolves empty raises with on_empty: fail. What continue does for it is pinned on a compiled graph by
    TC_IOE_019 and TC_IOE_021 to TC_IOE_024, because it depends on the sibling branches.
    """
    nested_schema = {**_schema('{"sub_items": []}'), ITERATION_NODE_NUMBER_KEY: 1, TOTAL_ITERATIONS_KEY: 2}

    states = [
        _state("outer-fetch", "inner-fetch", iter_key="items"),
        _state("inner-fetch", "inner-proc", iter_key="sub_items"),
        _state("inner-proc", "per-item-after"),
        _state("per-item-after", "aggregate"),
    ]

    failing = [states[0], _state("inner-fetch", "inner-proc", iter_key="sub_items", on_empty="fail"), *states[2:]]
    with pytest.raises(EmptyIteratorError):
        _executor(failing).continue_iteration(nested_schema, failing[1])


# --- Review fixes (MR !4558 review) ---------------------------------------------------------------


def test_tc_ioe_018_empty_iterator_error_is_not_retried():
    """
    TC_IOE_018: EmptyIteratorError raised by the iterator router is not retried by the source node's
    WorkflowRetryPolicy, so the producing state runs once and the run fails at once.
    """
    retry = RetryPolicy(initial_interval=0, max_attempts=3, jitter=False, retry_on=WorkflowRetryPolicy.custom_retry_on)
    app, visited = _compile_graph('{"items": []}', summarization=False, on_empty="fail", retry=retry)

    with pytest.raises(EmptyIteratorError):
        app.invoke(dict(_INITIAL_STATE))

    assert visited == [FETCH]
    assert WorkflowRetryPolicy.custom_retry_on(EmptyIteratorError("x")) is False


OUTER, INNER, INNER_PROC, AFTER = "outer", "inner", "inner-proc", "after"


def _compile_nested_graph(inner_lists: dict[str, list[str]]):
    """outer (iter_key: outer) -> inner (iter_key: inner) -> inner-proc -> after -> end, with stub nodes.

    Iterator stubs write the iteration counters the way BaseNode._add_iteration_state does.
    """
    visited: list[str] = []
    states = [
        _state(OUTER, INNER, iter_key="outer"),
        _state(INNER, INNER_PROC, iter_key="inner"),
        _state(INNER_PROC, AFTER),
        _state(AFTER, "end"),
    ]
    executor = _executor(states)

    def iterator_stub(name: str, source):
        def _node(state):
            visited.append(f"{name}:{state['task']}" if name == INNER else name)
            return {
                ITER_SOURCE: json.dumps(source(state)),
                ITERATION_NODE_NUMBER_KEY: state.get(ITERATION_NODE_NUMBER_KEY, 0),
                TOTAL_ITERATIONS_KEY: state.get(TOTAL_ITERATIONS_KEY, 0),
            }

        return _node

    def stub(name: str):
        def _node(state):
            visited.append(f"{name}:{state['task']}" if name == INNER_PROC else name)
            return {}

        return _node

    graph = StateGraph(AgentMessages)
    graph.add_node(OUTER, iterator_stub(OUTER, lambda state: {"outer": list(inner_lists)}))
    graph.add_node(INNER, iterator_stub(INNER, lambda state: {"inner": inner_lists[state["task"]]}))
    graph.add_node(INNER_PROC, stub(INNER_PROC))
    graph.add_node(AFTER, stub(AFTER))
    graph.set_entry_point(OUTER)
    executor.init_workflow_edges(graph, executor.workflow_config)

    return graph.compile(), visited


@pytest.mark.parametrize(
    "inner_lists, expected_tail",
    [
        ({"o1": [], "o2": ["x"]}, ["inner-proc:x", AFTER]),
        ({"o1": ["y"], "o2": ["x"]}, ["inner-proc:y", "inner-proc:x", AFTER]),
        ({"o1": [], "o2": []}, [AFTER]),
    ],
)
def test_tc_ioe_019_compiled_nested_empty_inner_list_runs_post_chain_state_once(inner_lists, expected_tail):
    """
    TC_IOE_019: With on_empty: continue, the state after the inner chain runs exactly once whether the inner lists
    are mixed empty and non-empty or all empty. A run whose inner lists are all empty does not end silently.
    """
    app, visited = _compile_nested_graph(inner_lists)

    app.invoke(dict(_INITIAL_STATE))

    assert visited == [OUTER, "inner:o1", "inner:o2", *expected_tail]


F2, P2, LAST = "f2", "p2", "last"


def _compile_iterator_after_iteration_graph(prefix: str, f2_items: list[str]):
    """A first iteration, then a separate top-level iterator f2 (iter_key: b) -> p2 -> last -> end.

    prefix "nested": outer (iter_key: outer, 2 items) -> inner (iter_key: inner, ["x"]) -> inner-proc -> after -> f2.
    prefix "two-stage": outer (iter_key: outer, 2 items) -> stage (iter_key: outer) -> stage-proc -> after -> f2.
    Iterator stubs write the iteration counters the way BaseNode._add_iteration_state does, so a per-item
    iterator leaves its branch index in the shared state after its iteration has finished.
    """
    visited: list[str] = []
    if prefix == "nested":
        first = [
            _state(OUTER, INNER, iter_key="outer"),
            _state(INNER, INNER_PROC, iter_key="inner"),
            _state(INNER_PROC, AFTER),
        ]
        sources = {OUTER: {"outer": ["o1", "o2"]}, INNER: {"inner": ["x"]}}
    else:
        first = [
            _state(OUTER, "stage", iter_key="outer"),
            _state("stage", "stage-proc", iter_key="outer"),
            _state("stage-proc", AFTER),
        ]
        sources = {OUTER: {"outer": ["o1", "o2"]}, "stage": {"outer": ["s"]}}
    states = [
        *first,
        _state(AFTER, F2),
        _state(F2, P2, iter_key="b"),
        _state(P2, LAST),
        _state(LAST, "end"),
    ]
    sources[F2] = {"b": f2_items}
    executor = _executor(states)

    def iterator_stub(name: str):
        def _node(state):
            visited.append(name)
            return {
                ITER_SOURCE: json.dumps(sources[name]),
                ITERATION_NODE_NUMBER_KEY: state.get(ITERATION_NODE_NUMBER_KEY, 0),
                TOTAL_ITERATIONS_KEY: state.get(TOTAL_ITERATIONS_KEY, 0),
            }

        return _node

    def stub(name: str):
        def _node(state):
            visited.append(f"{name}:{state['task']}" if name == P2 else name)
            return {}

        return _node

    graph = StateGraph(AgentMessages)
    for state in states:
        graph.add_node(state.id, iterator_stub(state.id) if state.next.iter_key else stub(state.id))
    graph.set_entry_point(OUTER)
    executor.init_workflow_edges(graph, executor.workflow_config)
    graph.add_edge(LAST, END)

    return graph.compile(), visited


@pytest.mark.parametrize("prefix", ["nested", "two-stage"])
@pytest.mark.parametrize("f2_items, expected_tail", [([], [LAST]), (["z"], ["p2:z", LAST])])
def test_tc_ioe_020_top_level_iterator_after_an_iteration_continues_on_empty(prefix, f2_items, expected_tail):
    """
    TC_IOE_020: A top-level iterator that runs after an earlier iteration and resolves an empty list routes to the
    state after its chain. The iteration counter an earlier per-item iterator left in the shared state does not make
    it look nested, so the run does not end silently before `last`.
    """
    app, visited = _compile_iterator_after_iteration_graph(prefix, f2_items)

    app.invoke(dict(_INITIAL_STATE))

    assert visited[-(len(expected_tail) + 1) :] == [F2, *expected_tail]


# --- Nested loops: the state after the inner chain runs once, after every branch has finished -----
# Acceptance criteria (EPMCDME-11724): with on_empty: continue an empty inner list never ends the run silently and
# never runs the state after the inner chain twice or before the sibling branches have finished; with on_empty: fail
# the run fails. Every nested loop keeps its own bookkeeping, so one loop cannot leak into the next.

PER_ITEM_DELAY = 0.05  # a per-item state takes time, so a post-chain state started too early is seen in the snapshot


@dataclass
class _NestedRun:
    visited: list[str] = field(default_factory=list)
    finished: list[str] = field(default_factory=list)  # per-item states that completed, e.g. "proc1:x"
    after_snapshots: dict[str, list[list[str]]] = field(default_factory=dict)  # per run of an after-state


def _compile_nested_loops_graph(
    loops: list[dict[str, list[str]]], summarization: bool = False, on_empty="continue", extra_stages: int = 0
):
    """One or more nested loops in sequence, each `outerK -> innerK -> procK -> afterK`, the last one ending the run.

    `loops[K-1]` maps every outer item to the inner list that `innerK` resolves for it. `procK` is the per-item
    state: it takes PER_ITEM_DELAY and then records itself in `finished`. `afterK` is the state after the inner
    chain: it records which `procK` items had finished when it started. Iterator stubs write the iteration counters
    the way BaseNode._add_iteration_state does. `extra_stages` puts that many more per-item states
    (`stageK_J`, same iter_key as innerK) in front of procK, so the per-item chain is longer than one state.
    """
    run = _NestedRun()
    states: list[WorkflowState] = []
    stage_ids: dict[int, list[str]] = {}
    for k in range(1, len(loops) + 1):
        following = f"outer{k + 1}" if k < len(loops) else "end"
        stage_ids[k] = [f"stage{k}_{j}" for j in range(extra_stages)]
        chain = [*stage_ids[k], f"proc{k}"]
        states += [
            _state(f"outer{k}", f"inner{k}", iter_key=f"outer{k}"),
            _state(f"inner{k}", chain[0], iter_key=f"inner{k}", on_empty=on_empty),
            *[_state(stage, chain[i + 1], iter_key=f"inner{k}") for i, stage in enumerate(stage_ids[k])],
            _state(f"proc{k}", f"after{k}"),
            _state(f"after{k}", following),
        ]
    executor = _executor(states, enable_summarization_node=summarization)

    def iterator_stub(state_id: str, source):
        def _node(state):
            run.visited.append(f"{state_id}:{state['task']}" if state_id.startswith("inner") else state_id)
            return {
                ITER_SOURCE: json.dumps(source(state)),
                ITERATION_NODE_NUMBER_KEY: state.get(ITERATION_NODE_NUMBER_KEY, 0),
                TOTAL_ITERATIONS_KEY: state.get(TOTAL_ITERATIONS_KEY, 0),
            }

        return _node

    def proc_stub(state_id: str):
        def _node(state):
            item = f"{state_id}:{state['task']}"
            run.visited.append(item)
            time.sleep(PER_ITEM_DELAY)
            run.finished.append(item)
            return {}

        return _node

    def after_stub(state_id: str, proc_id: str):
        def _node(state):
            run.visited.append(state_id)
            done = sorted(item for item in run.finished if item.startswith(f"{proc_id}:"))
            run.after_snapshots.setdefault(state_id, []).append(done)
            return {}

        return _node

    graph = StateGraph(AgentMessages)
    for k, inner_lists in enumerate(loops, start=1):
        outer_key, inner_key = f"outer{k}", f"inner{k}"
        graph.add_node(
            outer_key, iterator_stub(outer_key, lambda state, key=outer_key, lists=inner_lists: {key: list(lists)})
        )
        graph.add_node(
            inner_key,
            iterator_stub(inner_key, lambda state, key=inner_key, lists=inner_lists: {key: lists[state["task"]]}),
        )
        for stage in stage_ids[k]:
            graph.add_node(stage, iterator_stub(stage, lambda state, key=inner_key: {key: [state["task"]]}))
        graph.add_node(f"proc{k}", proc_stub(f"proc{k}"))
        graph.add_node(f"after{k}", after_stub(f"after{k}", f"proc{k}"))
    if summarization:

        def _finalizer(state):
            run.visited.append(RESULT_FINALIZER_NODE)
            return {}

        graph.add_node(RESULT_FINALIZER_NODE, _finalizer)
    graph.set_entry_point("outer1")
    executor.init_workflow_edges(graph, executor.workflow_config)

    return graph.compile(), run


def _processed(loop_number: int, inner_lists: dict[str, list[str]]) -> list[str]:
    """The per-item states a loop must have run, each once: derived by hand from the inner lists."""
    return sorted(f"proc{loop_number}:{item}" for items in inner_lists.values() for item in items)


_NESTED_INNER_LISTS = {
    "empty-then-item": {"o1": [], "o2": ["x"]},
    "item-then-empty": {"o1": ["x"], "o2": []},
    "all-empty": {"o1": [], "o2": []},
    "no-empty-control": {"o1": ["y"], "o2": ["x"]},
    "unequal-lengths": {"o1": ["a", "b", "c"], "o2": [], "o3": ["d"]},
}


@pytest.mark.parametrize("summarization", [False, True], ids=["no-finalizer", "finalizer"])
@pytest.mark.parametrize("inner_lists", list(_NESTED_INNER_LISTS.values()), ids=list(_NESTED_INNER_LISTS))
def test_tc_ioe_021_nested_continue_runs_post_chain_state_once_after_every_branch(inner_lists, summarization):
    """
    TC_IOE_021: With on_empty: continue, the state after the inner chain runs exactly once, and only after every
    branch has finished its per-item states, whichever inner lists are empty. When summarization is on, the result
    finalizer runs once, after it. A run whose inner lists are all empty is not skipped.
    """
    app, run = _compile_nested_loops_graph([inner_lists], summarization=summarization)

    app.invoke(dict(_INITIAL_STATE))

    assert run.after_snapshots == {"after1": [_processed(1, inner_lists)]}
    assert sorted(item for item in run.visited if item.startswith("proc1:")) == _processed(1, inner_lists)
    tail = ["after1", RESULT_FINALIZER_NODE] if summarization else ["after1"]
    assert run.visited[-len(tail) :] == tail


@pytest.mark.parametrize(
    "inner_lists",
    [_NESTED_INNER_LISTS["empty-then-item"], _NESTED_INNER_LISTS["all-empty"]],
    ids=["some-empty", "all-empty"],
)
def test_tc_ioe_022_nested_fail_raises_when_an_inner_list_is_empty(inner_lists):
    """
    TC_IOE_022: With on_empty: fail on the inner iterator, an empty inner list fails the run with
    EmptyIteratorError, also when other branches have items, and the state after the inner chain never runs.
    """
    app, run = _compile_nested_loops_graph([inner_lists], summarization=True, on_empty="fail")

    with pytest.raises(EmptyIteratorError):
        app.invoke(dict(_INITIAL_STATE))

    assert "after1" not in run.visited
    assert RESULT_FINALIZER_NODE not in run.visited


_ALL_EMPTY, _MIXED, _FULL = _NESTED_INNER_LISTS["all-empty"], _NESTED_INNER_LISTS["empty-then-item"], {"p1": ["q"]}


@pytest.mark.parametrize(
    "first, second",
    [(_ALL_EMPTY, _MIXED), (_MIXED, _ALL_EMPTY), (_ALL_EMPTY, _ALL_EMPTY), (_MIXED, _FULL)],
    ids=["all-empty-then-mixed", "mixed-then-all-empty", "all-empty-twice", "mixed-then-full"],
)
def test_tc_ioe_023_sequential_nested_loops_do_not_affect_each_other(first, second):
    """
    TC_IOE_023: Two nested loops one after the other each get their own post-chain state run, once, after their own
    branches. An empty or half-empty first loop does not make the second loop skip or repeat its post-chain state,
    and the second loop starts only after the first loop's post-chain state.
    """
    app, run = _compile_nested_loops_graph([first, second])

    app.invoke(dict(_INITIAL_STATE))

    assert run.after_snapshots == {"after1": [_processed(1, first)], "after2": [_processed(2, second)]}
    assert run.visited.index("after1") < run.visited.index("outer2")
    assert run.visited[-1] == "after2"


def test_tc_ioe_024_many_parallel_branches_run_post_chain_state_once_every_time():
    """
    TC_IOE_024: Eight parallel branches, three with items and five empty, finishing in different supersteps: the
    post-chain state runs once after all of them. Repeated, because a race between branches would show only now
    and then.
    """
    inner_lists = {f"o{i}": ([f"i{i}a", f"i{i}b"] if i % 3 == 0 else []) for i in range(8)}

    for _ in range(10):
        app, run = _compile_nested_loops_graph([inner_lists])

        app.invoke(dict(_INITIAL_STATE))

        assert run.after_snapshots == {"after1": [_processed(1, inner_lists)]}
        assert run.visited[-1] == "after1"


@pytest.mark.parametrize(
    "inner_lists",
    [_NESTED_INNER_LISTS["empty-then-item"], _NESTED_INNER_LISTS["all-empty"]],
    ids=["some-empty", "all-empty"],
)
def test_tc_ioe_025_nested_continue_waits_for_a_per_item_chain_of_several_states(inner_lists):
    """
    TC_IOE_025: When the per-item chain has two states, an empty inner list must not reach the state after the chain
    ahead of the branches that are still working through both states. It runs once, after all of them.
    """
    app, run = _compile_nested_loops_graph([inner_lists], extra_stages=1)

    app.invoke(dict(_INITIAL_STATE))

    assert run.after_snapshots == {"after1": [_processed(1, inner_lists)]}
    assert run.visited[-1] == "after1"


def test_tc_ioe_026_nested_continue_without_static_target_raises():
    """
    TC_IOE_026: An inner iterator whose per-item chain ends in a condition has no static state to continue to, so an
    empty inner list raises the same explicit error as at the top level instead of ending the branch silently.
    """
    nested_schema = {**_schema('{"sub_items": []}'), ITERATION_NODE_NUMBER_KEY: 1, TOTAL_ITERATIONS_KEY: 2}
    states = [
        _state("outer-fetch", "inner-fetch", iter_key="items"),
        _state("inner-fetch", "inner-proc", iter_key="sub_items"),
        WorkflowState(
            id="inner-proc",
            task="t",
            assistant_id="a1",
            next=WorkflowNextState(condition=WorkflowStateCondition(expression="x == 1", then="a", otherwise="end")),
        ),
        _state("a", "end"),
    ]

    with pytest.raises(EmptyIteratorError, match="no static target"):
        _executor(states).continue_iteration(nested_schema, states[1])


def test_tc_ioe_027_workflow_diagram_does_not_show_the_empty_iteration_hops():
    """
    TC_IOE_027: The workflow diagram is drawn from the compiled graph. Whatever nodes the engine adds to carry an
    empty inner list to the state after the chain are not workflow states: they are left out of the diagram, and the
    inner iterator is drawn with a direct edge to the state after its chain.
    """
    from codemie.workflows.iteration_routing import hide_empty_iteration_hops

    app, _ = _compile_nested_loops_graph([_NESTED_INNER_LISTS["empty-then-item"]], extra_stages=1)
    graph = app.get_graph()
    state_ids = {"outer1", "inner1", "stage1_0", "proc1", "after1"}
    assert set(graph.nodes) - state_ids - {"__start__", "__end__"}, "the compiled graph has no extra hop nodes"

    hide_empty_iteration_hops(graph)

    assert set(graph.nodes) == state_ids | {"__start__", "__end__"}
    assert all(edge.source in graph.nodes and edge.target in graph.nodes for edge in graph.edges)
    assert any(edge.source == "inner1" and edge.target == "after1" for edge in graph.edges)


# --- Three levels of iterators -------------------------------------------------------------------


def _compile_three_level_graph(
    mids: dict[str, list[str]], inner_lists: dict[str, list[str]], summarization: bool = False, on_empty="continue"
):
    """outer (iter_key: outer) -> mid (iter_key: mid) -> inner (iter_key: inner) -> proc -> after -> end.

    `mids` maps every outer item to its mid items, `inner_lists` maps every mid item to the inner list `inner`
    resolves for it. Stubs behave as in _compile_nested_loops_graph.
    """
    run = _NestedRun()
    states = [
        _state("outer", "mid", iter_key="outer"),
        _state("mid", "inner", iter_key="mid"),
        _state("inner", "proc", iter_key="inner", on_empty=on_empty),
        _state("proc", "after"),
        _state("after", "end"),
    ]
    executor = _executor(states, enable_summarization_node=summarization)
    sources = {
        "outer": lambda state: {"outer": list(mids)},
        "mid": lambda state: {"mid": mids[state["task"]]},
        "inner": lambda state: {"inner": inner_lists[state["task"]]},
    }

    def iterator_stub(state_id: str):
        def _node(state):
            run.visited.append(state_id if state_id == "outer" else f"{state_id}:{state['task']}")
            return {
                ITER_SOURCE: json.dumps(sources[state_id](state)),
                ITERATION_NODE_NUMBER_KEY: state.get(ITERATION_NODE_NUMBER_KEY, 0),
                TOTAL_ITERATIONS_KEY: state.get(TOTAL_ITERATIONS_KEY, 0),
            }

        return _node

    def proc(state):
        item = f"proc:{state['task']}"
        run.visited.append(item)
        time.sleep(PER_ITEM_DELAY)
        run.finished.append(item)
        return {}

    def after(state):
        run.visited.append("after")
        run.after_snapshots.setdefault("after", []).append(sorted(run.finished))
        return {}

    graph = StateGraph(AgentMessages)
    for state_id in sources:
        graph.add_node(state_id, iterator_stub(state_id))
    graph.add_node("proc", proc)
    graph.add_node("after", after)
    if summarization:

        def _finalizer(state):
            run.visited.append(RESULT_FINALIZER_NODE)
            return {}

        graph.add_node(RESULT_FINALIZER_NODE, _finalizer)
    graph.set_entry_point("outer")
    executor.init_workflow_edges(graph, executor.workflow_config)

    return graph.compile(), run


_THREE_LEVEL_CASES = {
    "some-empty": (
        {"o1": ["o1m1", "o1m2"], "o2": ["o2m1"]},
        {"o1m1": [], "o1m2": ["a"], "o2m1": []},
    ),
    "all-empty": (
        {"o1": ["o1m1", "o1m2"], "o2": ["o2m1"]},
        {"o1m1": [], "o1m2": [], "o2m1": []},
    ),
    "none-empty-control": (
        {"o1": ["o1m1", "o1m2"], "o2": ["o2m1"]},
        {"o1m1": ["a"], "o1m2": ["b", "c"], "o2m1": ["d"]},
    ),
}


@pytest.mark.parametrize("summarization", [False, True], ids=["no-finalizer", "finalizer"])
@pytest.mark.parametrize("mids, inner_lists", list(_THREE_LEVEL_CASES.values()), ids=list(_THREE_LEVEL_CASES))
def test_tc_ioe_028_three_level_nesting_runs_post_chain_state_once_after_every_branch(mids, inner_lists, summarization):
    """
    TC_IOE_028: With three levels of iterators (outer, mid, inner), the state after the innermost chain runs exactly
    once, after every branch has finished, whichever innermost lists are empty; the result finalizer follows it once.
    """
    app, run = _compile_three_level_graph(mids, inner_lists, summarization=summarization)

    app.invoke(dict(_INITIAL_STATE))

    processed = sorted(f"proc:{item}" for items in inner_lists.values() for item in items)
    assert run.after_snapshots == {"after": [processed]}
    assert sorted(item for item in run.visited if item.startswith("proc:")) == processed
    tail = ["after", RESULT_FINALIZER_NODE] if summarization else ["after"]
    assert run.visited[-len(tail) :] == tail


def test_tc_ioe_029_three_level_nesting_with_fail_raises_on_an_empty_innermost_list():
    """
    TC_IOE_029: With on_empty: fail on the innermost iterator, an empty innermost list fails a three-level run.
    """
    mids, inner_lists = _THREE_LEVEL_CASES["some-empty"]
    app, run = _compile_three_level_graph(mids, inner_lists, on_empty="fail")

    with pytest.raises(EmptyIteratorError):
        app.invoke(dict(_INITIAL_STATE))

    assert "after" not in run.visited
