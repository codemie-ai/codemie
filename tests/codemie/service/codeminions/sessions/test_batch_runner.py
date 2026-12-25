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

"""Tests for BoundedBatchRunner: concurrency cap, per-target timeout, and overall batch budget."""

from __future__ import annotations

import asyncio

import pytest

from codemie.configs import config
from codemie.service.codeminions.sessions.batch_runner import (
    BatchItemResult,
    BoundedBatchRunner,
    default_max_concurrency,
)


@pytest.fixture(autouse=True)
def _pin_dev_env(monkeypatch):
    monkeypatch.setattr(config, "ENV", "dev")


def test_default_max_concurrency_respects_pg_pool_size_and_cap_of_6(monkeypatch):
    monkeypatch.setattr(config, "PG_POOL_SIZE", 1)
    assert default_max_concurrency() == 1

    monkeypatch.setattr(config, "PG_POOL_SIZE", 4)
    assert default_max_concurrency() == 2

    monkeypatch.setattr(config, "PG_POOL_SIZE", 10)
    assert default_max_concurrency() == 5

    monkeypatch.setattr(config, "PG_POOL_SIZE", 50)
    assert default_max_concurrency() == 6


@pytest.mark.asyncio
async def test_batch_runner_bounds_concurrency(monkeypatch):
    monkeypatch.setattr(config, "PG_POOL_SIZE", 4)  # cap = 2
    runner = BoundedBatchRunner(max_concurrency=10, per_target_timeout_s=2.0, budget_s=5.0, headroom_s=0.1)

    active = 0
    peak = 0

    async def worker(item: int) -> int:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.03)
        active -= 1
        return item * 10

    results = await runner.run([1, 2, 3, 4, 5, 6], worker)

    assert peak <= 2
    assert [r.target for r in results] == [1, 2, 3, 4, 5, 6]
    assert all(r.status == "ok" for r in results)
    assert [r.value for r in results] == [10, 20, 30, 40, 50, 60]


@pytest.mark.asyncio
async def test_batch_runner_per_target_timeout_does_not_abort_others():
    runner = BoundedBatchRunner(max_concurrency=3, per_target_timeout_s=0.05, budget_s=2.0, headroom_s=0.1)

    async def worker(item: str) -> str:
        if item == "slow":
            await asyncio.sleep(0.5)
        return f"done:{item}"

    results = await runner.run(["fast-1", "slow", "fast-2"], worker)

    by_target = {r.target: r for r in results}
    assert by_target["fast-1"] == BatchItemResult(target="fast-1", status="ok", value="done:fast-1")
    assert by_target["slow"].status == "timeout"
    assert by_target["fast-2"] == BatchItemResult(target="fast-2", status="ok", value="done:fast-2")


@pytest.mark.asyncio
async def test_batch_runner_respects_overall_budget_and_reports_unreached():
    # Effective deadline = 0.15 - 0.05 = 0.10s; concurrency = 1; each item takes 0.06s
    runner = BoundedBatchRunner(max_concurrency=1, per_target_timeout_s=0.5, budget_s=0.15, headroom_s=0.05)

    started: list[int] = []

    async def worker(item: int) -> int:
        started.append(item)
        await asyncio.sleep(0.06)
        return item

    results = await runner.run([1, 2, 3, 4, 5], worker)

    assert len(results) == 5
    statuses = [r.status for r in results]
    assert statuses[0] == "ok"
    assert "unreached" in statuses
    # Items marked unreached must never have invoked worker
    unreached_targets = {r.target for r in results if r.status == "unreached"}
    assert unreached_targets.isdisjoint(set(started))


@pytest.mark.asyncio
async def test_batch_runner_captures_worker_exceptions_without_raising():
    runner = BoundedBatchRunner(max_concurrency=2, per_target_timeout_s=1.0, budget_s=3.0, headroom_s=0.1)

    async def worker(item: str) -> str:
        if item == "boom":
            raise RuntimeError("secret details")
        return item

    results = await runner.run(["ok", "boom"], worker)

    assert results[0].status == "ok"
    assert results[0].value == "ok"
    assert results[1].status == "error"
    assert isinstance(results[1].error, RuntimeError)


@pytest.mark.asyncio
async def test_batch_runner_holds_semaphore_until_timed_out_worker_finishes():
    runner = BoundedBatchRunner(max_concurrency=1, per_target_timeout_s=0.03, budget_s=2.0, headroom_s=0.1)
    active = 0
    peak = 0

    async def worker(item: str) -> str:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            if item == "slow":
                try:
                    await asyncio.sleep(0.5)
                except asyncio.CancelledError:
                    # Simulate non-instant cleanup (e.g., thread finishing)
                    await asyncio.sleep(0.05)
                    raise
            await asyncio.sleep(0.01)
            return item
        finally:
            active -= 1

    results = await runner.run(["slow", "next"], worker)
    assert results[0].status == "timeout"
    assert results[1].status == "ok"
    assert peak == 1
