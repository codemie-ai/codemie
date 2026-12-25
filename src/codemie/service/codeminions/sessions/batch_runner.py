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

"""Generic bounded async batch runner with fixed worker pool, process-wide semaphore, per-target timeout, and budget."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Literal
from weakref import WeakKeyDictionary

from codemie.configs import config

BatchStatus = Literal["ok", "timeout", "unreached", "error"]

_MAX_CONCURRENCY_CAP = 6
_DEFAULT_PG_POOL_SIZE = 10
_PROCESS_SEMAPHORES: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[int, asyncio.Semaphore]] = WeakKeyDictionary()


def default_max_concurrency() -> int:
    """Process-wide concurrency cap: ``min(6, max(1, PG_POOL_SIZE // 2))``."""
    pool_size = int(getattr(config, "PG_POOL_SIZE", _DEFAULT_PG_POOL_SIZE) or _DEFAULT_PG_POOL_SIZE)
    return min(_MAX_CONCURRENCY_CAP, max(1, pool_size // 2))


def _process_semaphore(limit: int) -> asyncio.Semaphore:
    """Return the process-wide semaphore for ``limit`` bound to the current running event loop."""
    loop = asyncio.get_running_loop()
    per_loop = _PROCESS_SEMAPHORES.setdefault(loop, {})
    sem = per_loop.get(limit)
    if sem is None:
        sem = asyncio.Semaphore(limit)
        per_loop[limit] = sem
    return sem


@dataclass(frozen=True)
class BatchItemResult[T, R]:
    """Outcome of one target executed by ``BoundedBatchRunner``."""

    target: T
    status: BatchStatus
    value: R | None = None
    error: Exception | None = None


class BoundedBatchRunner:
    """Runs async per-target work using a fixed pool of ``min(concurrency, len(targets))`` workers.

    Never raises worker exceptions or timeouts out of ``run``; every input target yields a ``BatchItemResult`` in the
    original order. A semaphore slot is released only once the underlying worker coroutine actually finishes, even
    after a per-target timeout, so timed-out threads cannot exceed the process-wide concurrency cap.
    """

    def __init__(
        self,
        *,
        max_concurrency: int | None = None,
        per_target_timeout_s: float = 5.0,
        budget_s: float = 25.0,
        headroom_s: float = 2.0,
    ) -> None:
        self._max_concurrency = max_concurrency
        self._per_target_timeout_s = per_target_timeout_s
        self._budget_s = budget_s
        self._headroom_s = headroom_s

    def effective_concurrency(self) -> int:
        cap = default_max_concurrency()
        if self._max_concurrency is None:
            return cap
        return min(cap, max(1, self._max_concurrency))

    async def run[T, R](
        self,
        targets: Sequence[T],
        worker: Callable[[T], Awaitable[R]],
        *,
        per_target_timeout_s: float | None = None,
        budget_s: float | None = None,
        headroom_s: float | None = None,
    ) -> list[BatchItemResult[T, R]]:
        """Execute ``worker`` over ``targets`` using a fixed worker pool within the effective deadline."""
        if not targets:
            return []

        eff_target_timeout = self._per_target_timeout_s if per_target_timeout_s is None else per_target_timeout_s
        eff_budget = self._budget_s if budget_s is None else budget_s
        eff_headroom = self._headroom_s if headroom_s is None else headroom_s

        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, eff_budget - eff_headroom)
        concurrency = self.effective_concurrency()
        sem = _process_semaphore(concurrency)

        results: list[BatchItemResult[T, R]] = [BatchItemResult(target=t, status="unreached") for t in targets]
        next_idx = 0
        total = len(targets)

        async def _worker_loop() -> None:
            nonlocal next_idx
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0 or next_idx >= total:
                    return
                idx = next_idx
                next_idx += 1
                results[idx] = await self._run_one(
                    targets[idx],
                    worker,
                    sem=sem,
                    loop=loop,
                    deadline=deadline,
                    eff_target_timeout=eff_target_timeout,
                )

        pool_size = min(concurrency, total)
        await asyncio.gather(*(_worker_loop() for _ in range(pool_size)))
        return results

    @staticmethod
    async def _run_one[T, R](  # noqa: PLR0913
        target: T,
        worker: Callable[[T], Awaitable[R]],
        *,
        sem: asyncio.Semaphore,
        loop: asyncio.AbstractEventLoop,
        deadline: float,
        eff_target_timeout: float,
    ) -> BatchItemResult[T, R]:
        remaining = deadline - loop.time()
        if remaining <= 0:
            return BatchItemResult(target=target, status="unreached")

        try:
            await asyncio.wait_for(sem.acquire(), timeout=remaining)
        except TimeoutError:
            return BatchItemResult(target=target, status="unreached")

        remaining_after = deadline - loop.time()
        if remaining_after <= 0:
            sem.release()
            return BatchItemResult(target=target, status="unreached")

        target_timeout = min(eff_target_timeout, remaining_after)
        inner: asyncio.Task[R] = asyncio.create_task(worker(target))

        def _release_on_done(_task: asyncio.Task[R]) -> None:
            sem.release()
            with contextlib.suppress(BaseException):
                _task.exception()

        inner.add_done_callback(_release_on_done)
        try:
            value = await asyncio.wait_for(asyncio.shield(inner), timeout=target_timeout)
        except TimeoutError:
            inner.cancel()
            return BatchItemResult(target=target, status="timeout")
        except Exception as exc:  # noqa: BLE001  # never raise out of a batch
            return BatchItemResult(target=target, status="error", error=exc)
        return BatchItemResult(target=target, status="ok", value=value)
