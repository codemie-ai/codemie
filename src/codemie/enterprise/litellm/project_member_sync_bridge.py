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

"""Runs a project member sync coroutine from synchronous code and waits for it at most a deadline.

A sync that outlives the deadline is not cancelled. It keeps running (adopted as background work on the main loop,
or on its own thread in the fallback), and both the abandonment and its later outcome are logged.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
from collections.abc import Coroutine
from typing import Any

from codemie.configs import logger
from codemie.core.event_loop import adopt_background, get_main_event_loop
from codemie.core.thread_context import ContextThread


def _log_abandoned(member_key: str, timeout: float) -> None:
    logger.warning(
        f"budget_event=runtime_member_sync_abandoned component=project_member_runtime_sync "
        f"{member_key} timeout_seconds={timeout}"
    )


def _log_abandoned_sync_completed(member_key: str, *, cancelled: bool, error: BaseException | None) -> None:
    logger.info(
        f"budget_event=runtime_member_sync_abandoned_completed component=project_member_runtime_sync "
        f"{member_key} cancelled={cancelled} error={error}"
    )


def _log_abandoned_future_completed(future: concurrent.futures.Future[None], member_key: str) -> None:
    cancelled = future.cancelled()
    _log_abandoned_sync_completed(member_key, cancelled=cancelled, error=None if cancelled else future.exception())


def _timeout_error(member_key: str, timeout: float) -> RuntimeError:
    return RuntimeError(f"ensure_project_member_runtime_ready timed out after {timeout} s for {member_key}")


def _run_on_main_loop(
    coro: Coroutine[Any, Any, None], loop: asyncio.AbstractEventLoop, member_key: str, timeout: float
) -> None:
    future = asyncio.run_coroutine_threadsafe(coro, loop)
    try:
        future.result(timeout=timeout)
    except TimeoutError:
        if future.done():
            raise  # The sync's own TimeoutError (e.g. a DB connect timeout), not the bridge deadline.
        # Do not cancel: the sync finishes in the background, so the next chat start finds current metadata.
        adopt_background(future)
        _log_abandoned(member_key, timeout)
        future.add_done_callback(lambda done: _log_abandoned_future_completed(done, member_key))
        raise _timeout_error(member_key, timeout) from None


def _run_on_fallback_thread(coro: Coroutine[Any, Any, None], member_key: str, timeout: float) -> None:
    # The lock orders "worker finished" against "caller gave up", so exactly one side reports the outcome.
    state_lock = threading.Lock()
    finished = False
    abandoned = False
    thread_error: list[Exception] = []

    def _run_in_thread() -> None:
        nonlocal finished
        error = None
        try:
            asyncio.run(coro)
        except Exception as exc:
            error = exc
        with state_lock:
            finished = True
            if error is not None:
                thread_error.append(error)
            report_late_outcome = abandoned
        if report_late_outcome:
            _log_abandoned_sync_completed(member_key, cancelled=False, error=error)

    worker = ContextThread(target=_run_in_thread, name="project-member-runtime-sync", daemon=False, keep_time=False)
    worker.start()
    worker.join(timeout=timeout)

    with state_lock:
        abandoned = not finished
    if abandoned:
        _log_abandoned(member_key, timeout)
        raise _timeout_error(member_key, timeout)
    if thread_error:
        raise thread_error[0]


def run_member_sync_bridged(coro: Coroutine[Any, Any, None], *, member_key: str, timeout: float) -> None:
    """Run ``coro`` to completion and return, or raise RuntimeError after ``timeout`` seconds.

    Preferred path: dispatch to the main FastAPI event loop so that async DB operations reuse the pool connections
    bound to that loop; asyncio.run() on a new loop could not reuse the pool's asyncpg connections. The path is
    skipped when the caller is already on the main loop thread (e.g. a sync function called from a lifespan
    coroutine): waiting there would deadlock, because the blocked loop could never schedule the coroutine.
    Fallback (unit tests, or main loop not yet registered): a fresh thread runs asyncio.run() on a clean loop.
    """
    loop = get_main_event_loop()
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    if loop is not None and loop.is_running() and current_loop is not loop:
        _run_on_main_loop(coro, loop, member_key, timeout)
    else:
        _run_on_fallback_thread(coro, member_key, timeout)
