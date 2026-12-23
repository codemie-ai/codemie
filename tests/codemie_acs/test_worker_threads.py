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

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import Token

import pytest
from sqlalchemy import text

from codemie.clients import postgres
from codemie.clients.postgres import transactional_session
from codemie.configs.logger import logger
from codemie.core.thread_context import ContextExecutor, ContextThread, ContextTimer
from codemie.rest_api.routers.utils import (
    run_assistant_in_thread_pool,
    run_consumer_in_thread_pool,
    run_in_assistant_chat_executor,
    run_in_thread_pool,
    run_producer_in_thread_pool,
)
from codemie.rest_api.security.user import User
from codemie_acs.api import authorize
from codemie_acs.rest_api.security import acs_error_handler
from codemie_acs.service.context import (
    AcsContext,
    get_request_context,
    make_context,
    reset_request_context,
    set_request_context,
)
from codemie_acs.service.errors import AcsError
from tests.codemie_acs.capture import NO_OP_WRITE, Logged, check_failure_records, mode_reads, statements

UseContext = Callable[[AcsContext], AcsContext]

CALLER = User(id="caller", username="caller", name="Caller")
OTHER = User(id="other", username="other", name="Other")
CORRELATION_ID = "corr-1"
OPERATION = "data-source.import"
CHECK_FAILED = {"error": {"message": "Access check failed", "details": None, "help": None}}
WAIT_SECONDS = 5
HELPERS = {
    "run_in_thread_pool": run_in_thread_pool,
    "run_producer_in_thread_pool": run_producer_in_thread_pool,
    "run_assistant_in_thread_pool": run_assistant_in_thread_pool,
    "run_consumer_in_thread_pool": run_consumer_in_thread_pool,
}


@pytest.fixture
def use_context() -> Iterator[UseContext]:
    tokens: list[Token[AcsContext | None]] = []

    def use(context: AcsContext) -> AcsContext:
        tokens.append(set_request_context(context))
        return context

    yield use
    for token in reversed(tokens):
        reset_request_context(token)


@pytest.fixture
def debug_level() -> Iterator[None]:
    previous = logger.level
    logger.setLevel(logging.DEBUG)
    yield
    logger.setLevel(previous)


@pytest.fixture
def executor() -> Iterator[ContextExecutor]:
    with ContextExecutor(max_workers=1, keep_time=False) as pool:
        yield pool


def _worker_lines(records: list[Logged]) -> list[Logged]:
    return [record for record in records if record.message.startswith("acs_worker_context")]


def _start_on_a_pool(task: Callable[[], None], *, keep_time: bool) -> Iterator[None]:
    with ContextExecutor(max_workers=1, keep_time=keep_time) as pool:
        pool.submit(task)
        yield


def _start_a_thread(task: Callable[[], None], *, keep_time: bool) -> Iterator[None]:
    worker = ContextThread(target=task, keep_time=keep_time)
    worker.start()
    yield
    worker.join(WAIT_SECONDS)


def _start_a_timer(task: Callable[[], None], *, keep_time: bool) -> Iterator[None]:
    timer = ContextTimer(0, task, keep_time=keep_time)
    timer.start()
    yield
    timer.join(WAIT_SECONDS)


STARTS = {"pool": _start_on_a_pool, "thread": _start_a_thread, "timer": _start_a_timer}


@pytest.mark.parametrize("keep_time", [True, False], ids=["time kept", "time dropped"])
@pytest.mark.parametrize("start", sorted(STARTS))
def test_a_worker_has_the_caller_context_as_it_was_at_the_start_call_and_no_session(
    use_context: UseContext, start: str, keep_time: bool
) -> None:
    caller = use_context(make_context(CALLER, CORRELATION_ID))
    gate = threading.Event()
    seen: list[tuple[object, AcsContext | None]] = []

    def read() -> None:
        gate.wait(WAIT_SECONDS)
        seen.append(_ambient_state())

    with transactional_session(), contextmanager(STARTS[start])(read, keep_time=keep_time):
        use_context(make_context(OTHER, "corr-2"))
        gate.set()

    [(session, worker)] = seen
    assert session is None
    assert worker.effective_subject.id == CALLER.id
    assert worker.caller == caller.caller
    assert worker.correlation_id == CORRELATION_ID
    assert worker.channel is caller.channel
    assert (worker.time is caller.time) if keep_time else (worker.time is None)


def test_map_workers_run_in_parallel_in_the_caller_context_as_it_was_at_the_map_call(use_context: UseContext) -> None:
    caller = use_context(make_context(CALLER, CORRELATION_ID))
    both_running = threading.Barrier(2)
    gate = threading.Event()

    def read(item: int) -> tuple[int, int, AcsContext | None]:
        if item < 2:
            both_running.wait(WAIT_SECONDS)
        gate.wait(WAIT_SECONDS)
        return item, threading.get_ident(), get_request_context()

    with ContextExecutor(max_workers=2, keep_time=True) as pool:
        results = pool.map(read, range(5))
        use_context(make_context(OTHER, "corr-2"))
        gate.set()
        seen = list(results)

    assert [item for item, _, _ in seen] == [0, 1, 2, 3, 4]
    assert len({thread for _, thread, _ in seen}) == 2
    assert all(context is caller for _, _, context in seen)


def _ambient_state() -> tuple[object, AcsContext | None]:
    return postgres._current_session.get(), get_request_context()


def _leaky_task() -> tuple[object, AcsContext | None]:
    seen = _ambient_state()
    set_request_context(make_context(OTHER, "corr-leak"))
    postgres._current_session.set(object())
    return seen


def test_on_a_reused_pool_thread_the_next_task_has_no_session_and_no_context_of_the_previous_one(
    executor: ContextExecutor,
) -> None:
    token = set_request_context(make_context(CALLER, CORRELATION_ID))
    try:
        with transactional_session() as session:
            first_session, first_context = executor.submit(_leaky_task).result()
            assert postgres._current_session.get() is session
    finally:
        reset_request_context(token)

    second = executor.submit(_ambient_state).result()

    assert first_session is None
    assert first_context.effective_subject.id == CALLER.id
    assert second == (None, None)


def _authorize_in_worker() -> object:
    return authorize(get_request_context(), OPERATION, None)


def test_a_worker_of_a_caller_with_no_context_fails_closed_at_its_first_form_call(
    executor: ContextExecutor, captured_logs: list[Logged]
) -> None:
    with statements() as executed, pytest.raises(AcsError) as caught:
        executor.submit(_authorize_in_worker).result()

    response = acs_error_handler(None, caught.value)
    failures = check_failure_records(captured_logs)
    assert response.status_code == 500
    assert json.loads(response.body) == CHECK_FAILED
    assert len(failures) == 1
    assert failures[0].level == logging.ERROR
    assert f"site=authorize {OPERATION} at {__name__}:" in failures[0].message
    assert "in _authorize_in_worker," in failures[0].message
    assert mode_reads(executed) == []


def _noop(*_args: object) -> None:
    return None


ONE_START: dict[str, Callable[[ContextExecutor], object]] = {
    "submit": lambda pool: pool.submit(_noop).result(),
    "map": lambda pool: list(pool.map(_noop, [1])),
}


@pytest.mark.parametrize("start", sorted(ONE_START))
def test_one_worker_start_writes_exactly_one_debug_line(
    executor: ContextExecutor, use_context: UseContext, debug_level: None, captured_logs: list[Logged], start: str
) -> None:
    use_context(make_context(CALLER, CORRELATION_ID))

    ONE_START[start](executor)

    lines = _worker_lines(captured_logs)
    assert len(lines) == 1
    assert lines[0].level == logging.DEBUG
    assert lines[0].message.startswith(
        f"acs_worker_context: subject={CALLER.id}, channel=user_token, correlation_id={CORRELATION_ID}, "
    )


def _run_a_writing_transaction() -> None:
    with transactional_session() as session:
        session.execute(NO_OP_WRITE)


def _run_transactions(count: int) -> AcsContext | None:
    for _ in range(count):
        _run_a_writing_transaction()
    return get_request_context()


def test_each_helper_worker_has_the_identity_part_and_reads_the_mode_in_each_of_its_transactions(
    use_context: UseContext,
) -> None:
    caller = use_context(make_context(CALLER, CORRELATION_ID))
    _run_a_writing_transaction()
    assert caller.time.value is not None

    for name, helper in HELPERS.items():
        with statements() as executed:
            worker = helper(_run_transactions, 2).result(WAIT_SECONDS)

        assert worker.effective_subject.id == CALLER.id, name
        assert worker.caller == caller.caller, name
        assert worker.correlation_id == CORRELATION_ID, name
        assert worker.time is None, name
        assert len(mode_reads(executed)) == 2, name


def test_the_chat_executor_worker_keeps_the_time_part_and_reads_no_mode(use_context: UseContext) -> None:
    caller = use_context(make_context(CALLER, CORRELATION_ID))
    _run_a_writing_transaction()

    def read_and_run_a_transaction() -> tuple[object, AcsContext | None]:
        seen = _ambient_state()
        _run_a_writing_transaction()
        return seen

    async def start() -> tuple[object, AcsContext | None]:
        return await run_in_assistant_chat_executor(read_and_run_a_transaction)

    with transactional_session() as caller_session:
        caller_session.execute(text("SELECT 1"))
        with statements() as executed:
            session, worker = asyncio.run(start())

    assert session is None
    assert worker.effective_subject.id == CALLER.id
    assert worker.time is caller.time
    assert NO_OP_WRITE.text in executed
    assert mode_reads(executed) == []
