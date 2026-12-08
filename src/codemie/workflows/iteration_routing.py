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

"""Routing of an iterator (next.iter_key) that resolves an empty list.

Pure functions over the workflow's states, used by WorkflowExecutor.
"""

from codemie.configs import logger
from codemie.core.workflow_models import WorkflowState
from codemie.workflows.constants import END_NODE
from codemie.workflows.exceptions import EmptyIteratorError
from codemie.workflows.utils import get_final_state


EMPTY_HOP_MARKER = "__empty_hop_"


def empty_hop_ids(state_id: str, count: int) -> list[str]:
    """Names of the pass-through nodes that carry an empty inner list past `count` per-item states."""
    return [f"{state_id}{EMPTY_HOP_MARKER}{index}" for index in range(1, count + 1)]


def _resolve_chain(
    states: list[WorkflowState], transition: WorkflowState, enable_summarization_node: bool
) -> tuple[str, int] | None:
    """Return (post-chain target, number of per-item states in the chain) for `transition`, or None.

    The chain is the run of states sharing `transition.next.iter_key`, starting at
    `transition.next.state_id`; the last of them is the first whose own `next` has another iter_key. The target is
    that state's static `next.state_id`, passed through get_final_state so `end` maps to END or the result
    finalizer. None means no static target exists (missing state, loop, the last state starts a nested iterator,
    or it routes by condition/switch/state_ids).
    """
    states_by_id = {state.id: state for state in states}
    iter_key = transition.next.iter_key
    current_id = transition.next.state_id
    visited: set[str] = set()

    while current_id and current_id != END_NODE:
        state = states_by_id.get(current_id)
        if state is None or current_id in visited:
            return None
        visited.add(current_id)

        next_config = state.next
        if next_config.iter_key == iter_key:
            current_id = next_config.state_id
            continue

        if next_config.iter_key:
            # A nested iterator: its next.state_id is a per-item state, not a post-chain target.
            return None
        if next_config.condition or next_config.switch or next_config.state_ids or not next_config.state_id:
            return None
        return get_final_state(next_config.state_id, enable_summarization_node), len(visited)

    if current_id == END_NODE:
        return get_final_state(END_NODE, enable_summarization_node), len(visited)
    return None


def resolve_post_chain_target(
    states: list[WorkflowState], transition: WorkflowState, enable_summarization_node: bool
) -> str | None:
    """Return the node that follows the iteration chain started by `transition`, or None (see _resolve_chain)."""
    resolved = _resolve_chain(states, transition, enable_summarization_node)
    return resolved[0] if resolved else None


def resolve_empty_hops(
    states: list[WorkflowState], transition: WorkflowState, enable_summarization_node: bool
) -> tuple[list[str], str] | None:
    """Return (pass-through node names, post-chain target) for an inner iterator, or None without a static target.

    An inner iterator runs in one of several parallel branches that start in the same LangGraph step. A non-empty
    branch reaches the state after the chain after one step per per-item state; an empty branch has no per-item
    states to run. To arrive in the same step as its siblings, so that the state after the chain runs once and after
    all of them, it passes through one no-op node per per-item state. No counter is shared between branches.
    """
    resolved = _resolve_chain(states, transition, enable_summarization_node)
    if resolved is None:
        return None
    target, per_item_states = resolved
    return empty_hop_ids(transition.id, per_item_states), target


def is_per_item_state(states: list[WorkflowState], state_id: str) -> bool:
    """Return True if `state_id` is the next.state_id of an iterator, so it runs once per item in a parallel branch.

    Decided from the workflow config, not from the iteration counter in the graph state: that counter stays set
    after an iteration has finished, so it cannot tell a per-item state from a later top-level one.
    """
    return any(state.next.iter_key and state.next.state_id == state_id for state in states)


def safe_resolve_post_chain_target(
    states: list[WorkflowState], transition: WorkflowState, enable_summarization_node: bool
) -> str | None:
    """Build-time variant of resolve_post_chain_target: never raises, so existing workflows keep compiling."""
    try:
        return resolve_post_chain_target(states, transition, enable_summarization_node)
    except Exception as e:
        logger.warning(f"Could not resolve post-iteration target for state '{transition.id}': {e}")
        return None


def route_empty_iteration(
    states: list[WorkflowState],
    workflow_state: WorkflowState,
    enable_summarization_node: bool,
    inner_iterator: bool = False,
) -> str:
    """Route an empty iterator to the post-chain target, or raise EmptyIteratorError.

    An inner iterator (one that runs in a parallel branch) is routed to its first pass-through node, see
    resolve_empty_hops, so that it reaches the post-chain target together with its sibling branches.
    """
    iter_key = workflow_state.next.iter_key
    state_id = workflow_state.id

    if workflow_state.next.on_empty == "fail":
        message = f"Iterator in state '{state_id}' resolved an empty list for iter_key '{iter_key}' (on_empty: fail)"
        logger.error(message)
        raise EmptyIteratorError(message)

    resolved = resolve_empty_hops(states, workflow_state, enable_summarization_node)
    if resolved is None:
        message = (
            f"Iterator in state '{state_id}' resolved an empty list for iter_key '{iter_key}', but no static "
            "target state follows the iteration chain (the last chain state uses condition, switch or "
            "state_ids, starts a nested iterator, or a state is missing). Set a plain next.state_id on the "
            "last chain state."
        )
        logger.error(message)
        raise EmptyIteratorError(message)

    hops, target = resolved
    destination = hops[0] if inner_iterator else target
    logger.info(
        f"Iterator in state '{state_id}' resolved an empty list for iter_key '{iter_key}'. "
        f"Continuing to '{target}' via '{destination}'"
    )
    return destination


def hide_empty_iteration_hops(graph) -> None:
    """Remove the pass-through nodes from a drawn graph and join their incoming edges to the state they lead to.

    They are plumbing, not workflow states, so they have no place in the workflow diagram.
    """
    hops = {node_id for node_id in graph.nodes if EMPTY_HOP_MARKER in node_id}
    if not hops:
        return
    successor = {edge.source: edge.target for edge in graph.edges if edge.source in hops}

    def _beyond_hops(node_id: str) -> str:
        while node_id in hops:
            node_id = successor[node_id]
        return node_id

    graph.edges = [
        edge._replace(target=_beyond_hops(edge.target)) if edge.target in hops else edge
        for edge in graph.edges
        if edge.source not in hops
    ]
    for hop in hops:
        del graph.nodes[hop]
