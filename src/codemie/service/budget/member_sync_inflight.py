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

"""Project member budget syncs in flight on the main event loop, one per (project, category, user).

A caller for a member whose sync is still running awaits that sync instead of starting another. Code that changes
a member's budget state calls ``forget_member_syncs``, so later callers start a sync that reads the new state
instead of joining one that read the old state. Forgotten syncs are not cancelled; they run to completion.
"""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Callable, Coroutine
from typing import Any

MemberKey = tuple[str, str, str]


class MemberSyncWaitTimeoutError(RuntimeError):
    """A caller stopped waiting for a member's sync at its deadline; the sync itself keeps running."""

    def __init__(self, key: MemberKey, timeout: float) -> None:
        super().__init__(f"project member sync for {key} did not finish within {timeout} s")
        self.key = key
        self.timeout = timeout


# Keyed (project_name, budget_category value, user_id). Only the main event loop adds entries.
_inflight: dict[MemberKey, asyncio.Task[None]] = {}


def _forget(key: MemberKey, task: asyncio.Task[None]) -> None:
    if _inflight.get(key) is task:
        del _inflight[key]
    if not task.cancelled():
        # Mark a failure as retrieved: every waiter may have been cancelled before the sync failed.
        task.exception()


async def run_once_per_member(
    key: MemberKey, start: Callable[[], Coroutine[Any, Any, None]], *, timeout: float
) -> None:
    """Await the member's running sync, or start one with ``start()`` when none is running.

    Waits at most ``timeout`` seconds, then raises MemberSyncWaitTimeoutError. A caller that times out or is
    cancelled leaves the shared sync running. Call only from the main event loop.
    """
    task = _inflight.get(key)
    if task is None or task.done():
        task = asyncio.get_running_loop().create_task(start())
        _inflight[key] = task
        task.add_done_callback(functools.partial(_forget, key))
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout)
    except TimeoutError:
        if task.done():
            raise  # The sync's own TimeoutError (e.g. a DB connect timeout), not this caller's deadline.
        raise MemberSyncWaitTimeoutError(key, timeout) from None


def forget_member_syncs(project_name: str | None = None, budget_category: str | None = None) -> None:
    """Stop sharing the in-flight syncs of a project (and category), or of every member when called with no filter."""
    for key in list(_inflight):
        if (project_name is None or key[0] == project_name) and (budget_category is None or key[1] == budget_category):
            _inflight.pop(key, None)
