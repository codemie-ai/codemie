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

"""Architecture guard: a worker of a context pool or thread never misses the caller's context or shares its session.

Ruff's banned-api rule stops raw pools and threads; this test covers the calls that rule cannot see.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "codemie"
OTHER_MODULE = "service/other.py"
THREAD_CONTEXT_MODULE = "core/thread_context.py"

HELPERS = frozenset(
    {
        "run_in_thread_pool",
        "run_producer_in_thread_pool",
        "run_assistant_in_thread_pool",
        "run_consumer_in_thread_pool",
        "run_in_assistant_chat_executor",
    }
)
OFFLOADS = frozenset({"to_thread", "run_in_threadpool", "add_task"})
TRANSACTION_OPENER = "transactional_session"
WORKER_CONTEXT_ENTRY = "enter_worker_context"

DEFAULT_POOL = "the event loop's default pool drops the caller's context: use run_in_thread_pool or a ContextExecutor"
HIDDEN_TASK = "give the helper the function and its arguments, not a lambda or <context>.run"
OPEN_SESSION = "move the call after the transaction block, or the other thread uses the open database session"
OWN_WORKER = "start the worker with ContextExecutor, ContextThread or ContextTimer from codemie.core.thread_context"

FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef


def _call_name(node: ast.AST) -> str | None:
    if not isinstance(node, ast.Call):
        return None
    func = node.func
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None


def _own_nodes(body: list[ast.stmt]) -> list[ast.AST]:
    found: list[ast.AST] = []
    stack: list[ast.AST] = list(reversed(body))
    while stack:
        node = stack.pop()
        found.append(node)
        if not isinstance(node, FunctionNode):
            stack.extend(reversed(list(ast.iter_child_nodes(node))))
    return found


def _is_hidden_task(node: ast.expr) -> bool:
    if _call_name(node) == "partial" and node.args:
        node = node.args[0]
    return isinstance(node, ast.Lambda) or (isinstance(node, ast.Attribute) and node.attr == "run")


def _is_none(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _call_problem(rel_path: str, node: ast.Call) -> str | None:
    name = _call_name(node)
    if name == WORKER_CONTEXT_ENTRY and rel_path != THREAD_CONTEXT_MODULE:
        return OWN_WORKER
    if name == "run_in_executor" and node.args and _is_none(node.args[0]):
        return DEFAULT_POOL
    if name in HELPERS and node.args and _is_hidden_task(node.args[0]):
        return HIDDEN_TASK
    return None


def _offloads_in_transactions(nodes: list[ast.AST]) -> list[ast.Call]:
    transactions = {
        target.id
        for node in nodes
        if isinstance(node, ast.Assign) and any(_call_name(part) == TRANSACTION_OPENER for part in ast.walk(node.value))
        for target in node.targets
        if isinstance(target, ast.Name)
    }

    def opens(node: ast.expr) -> bool:
        return _call_name(node) == TRANSACTION_OPENER or (isinstance(node, ast.Name) and node.id in transactions)

    return [
        inner
        for node in nodes
        if isinstance(node, ast.With | ast.AsyncWith) and any(opens(item.context_expr) for item in node.items)
        for inner in _own_nodes(node.body)
        if _call_name(inner) in OFFLOADS
    ]


def check_module(rel_path: str, source: str) -> list[tuple[int, str, str]]:
    tree = ast.parse(source, filename=rel_path)
    problems = [
        (node.lineno, _call_name(node), problem)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and (problem := _call_problem(rel_path, node)) is not None
    ]
    for scope in (tree, *(node for node in ast.walk(tree) if isinstance(node, FunctionNode))):
        offloads = _offloads_in_transactions(_own_nodes(scope.body))
        problems.extend((node.lineno, _call_name(node), OPEN_SESSION) for node in offloads)
    return problems


@pytest.mark.parametrize(
    "source",
    [
        "with transactional_session() as session:\n    save(session)\nadd_task(fn)",
        "with transactional_session():\n    def later():\n        add_task(fn)",
        "run_in_thread_pool(fn, 1)\nloop.run_in_executor(pool, fn)",
    ],
    ids=["offload after the transaction", "function defined in the transaction", "context pools"],
)
def test_allowed(source: str) -> None:
    assert check_module(OTHER_MODULE, source) == []


@pytest.mark.parametrize(
    "source,problem",
    [
        ("loop.run_in_executor(None, fn, 1)", DEFAULT_POOL),
        ("run_in_thread_pool(partial(ctx.run, fn), 1)", HIDDEN_TASK),
        ("run_in_thread_pool(ctx.run, fn, 1)", HIDDEN_TASK),
        ("run_consumer_in_thread_pool(lambda: fn(1))", HIDDEN_TASK),
        ("enter_worker_context(keep_time=False)", OWN_WORKER),
    ],
)
def test_forbidden(source: str, problem: str) -> None:
    assert [found for _, _, found in check_module(OTHER_MODULE, source)] == [problem]


def test_each_offload_inside_a_transaction_is_reported() -> None:
    source = (
        "with transactional_session() as session:\n"
        "    asyncio.to_thread(fn)\n"
        "    run_in_threadpool(fn, session)\n"
        "    background_tasks.add_task(fn)\n"
        "transaction = transactional_session() if changed else nullcontext()\n"
        "with transaction:\n"
        "    background_tasks.add_task(fn)"
    )

    assert [(line, call) for line, call, _ in check_module(OTHER_MODULE, source)] == [
        (2, "to_thread"),
        (3, "run_in_threadpool"),
        (4, "add_task"),
        (7, "add_task"),
    ]


def test_no_worker_in_src_misses_the_caller_context_or_shares_its_session() -> None:
    problems = [
        f"{rel_path}:{line}: {call}: {problem}"
        for path in sorted(SRC_ROOT.rglob("*.py"))
        for rel_path in [path.relative_to(SRC_ROOT).as_posix()]
        for line, call, problem in check_module(rel_path, path.read_text(encoding="utf-8"))
    ]

    assert not problems, "\n".join(problems)
