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

"""The async helpers of the price meta work take no `timeout` parameter (Sonar S7483): the caller bounds them with
`asyncio.timeout`, and an expired limit ends the call with `TimeoutError`, as asyncpg's own client timeout did. Fake
connection: a statement that never answers is cut by the caller's (patched, short) limit."""

from __future__ import annotations

import asyncio
import inspect
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import pytest

from codemie.repository.cli_analytics.postgres import (
    dirty,
    meta_reprice,
    price_meta_switch,
    session_rates,
    session_sort_keys,
)
from codemie.repository.cli_analytics.postgres.session_sort_keys import SORT_KEYS_SQL

_SHORT_S = 0.05
_NEVER_S = 60


@pytest.mark.parametrize(
    "function",
    [
        dirty.touch_user_rollup_days,
        price_meta_switch.mark_partial_reprice,
        price_meta_switch.mark_recent_reprice,
        price_meta_switch.auto_enable_price_meta,
        price_meta_switch.disable_price_meta,
        price_meta_switch.count_pending_meta,
        price_meta_switch.select_meta_batch,
        price_meta_switch.stamp_priced_meta,
        price_meta_switch.fail_priced_meta,
        session_rates.price_meta_enabled,
        session_sort_keys.update_session_sort_keys,
        session_sort_keys._derive_pending,
        session_sort_keys.backfill_session_sort_keys,
        session_sort_keys.older_code_connected,
    ],
    ids=lambda function: function.__name__,
)
def test_the_async_function_takes_no_timeout_parameter_the_caller_bounds_it(function) -> None:
    assert inspect.iscoroutinefunction(function)
    assert "timeout" not in inspect.signature(function).parameters


class HangingConnection:
    """Every statement named in `hang_on` (all of them when None) never answers; a savepoint records how it ended."""

    def __init__(self, hang_on: str | None = None, answer: object = False) -> None:
        self.hang_on = hang_on
        self.answer = answer
        self.executed: list[str] = []
        self.savepoints: list[str] = []  # "commit" or "rollback", one per savepoint

    async def _run(self, sql: str, answer: object) -> object:
        self.executed.append(sql)
        if self.hang_on is None or sql == self.hang_on:
            await asyncio.sleep(_NEVER_S)
        return answer

    async def fetchval(self, sql, *args, timeout=None):
        return await self._run(sql, self.answer)

    async def fetch(self, sql, *args, timeout=None):
        return await self._run(sql, [])

    async def execute(self, sql, *args, timeout=None):
        return await self._run(sql, "UPDATE 0")

    def transaction(self):
        outcome = self.savepoints

        @asynccontextmanager
        async def _savepoint():
            try:
                yield
            except BaseException:
                outcome.append("rollback")
                raise
            outcome.append("commit")

        return _savepoint()


@pytest.mark.asyncio
async def test_a_timeout_of_the_automatic_enable_stops_the_sweep_before_its_budget_and_is_logged() -> None:
    conn = HangingConnection()  # the eligibility read never answers
    sweep = meta_reprice.MetaRepriceSweep()
    run = AsyncMock()

    with (
        patch.object(meta_reprice, "META_ENABLE_TIMEOUT_S", _SHORT_S),
        patch.object(sweep, "run", run),
        patch.object(meta_reprice.logger, "warning") as warning,
    ):
        await sweep.after_refresh(conn, lambda names: {}, "v1")  # type: ignore[arg-type]

    run.assert_not_awaited()  # the same outcome as an asyncpg client timeout: nothing after the enable runs
    assert conn.executed == [price_meta_switch._PRICE_META_AUTO_ELIGIBLE]
    (call,) = warning.call_args_list
    assert "price meta re-price sweep stopped: TimeoutError" in call.args[0]


@pytest.mark.asyncio
async def test_an_enable_that_answers_in_time_lets_the_sweep_run() -> None:
    conn = HangingConnection(hang_on="never", answer=False)  # not eligible: answers at once
    sweep = meta_reprice.MetaRepriceSweep()
    run = AsyncMock()

    with patch.object(meta_reprice, "META_ENABLE_TIMEOUT_S", _SHORT_S), patch.object(sweep, "run", run):
        await sweep.after_refresh(conn, lambda names: {}, "v1")  # type: ignore[arg-type]

    run.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_day_mark_that_times_out_rolls_back_its_savepoint_and_keeps_the_sessions_for_the_next_cycle() -> None:
    conn = HangingConnection()
    sweep = meta_reprice.MetaRepriceSweep()

    with patch.object(meta_reprice, "META_CLIENT_TIMEOUT_S", _SHORT_S), patch.object(meta_reprice.logger, "warning"):
        await sweep._touch_repriced(conn, ["s2", "s1"])  # type: ignore[arg-type]

    assert conn.savepoints == ["rollback"]  # never left half open
    assert sweep.untouched == {"s1", "s2"}


@pytest.mark.asyncio
async def test_a_sort_key_write_that_never_answers_is_cut_by_the_limit_of_its_caller() -> None:
    conn = HangingConnection(hang_on=SORT_KEYS_SQL)

    with pytest.raises(TimeoutError):
        await session_sort_keys.derive_session_sort_keys(
            conn,  # type: ignore[arg-type]
            ["s1"],
            {},
            lambda names: {},
            "v1",
            _SHORT_S,
            meta_enabled=False,
        )

    assert conn.executed[-1] == SORT_KEYS_SQL


@pytest.mark.asyncio
async def test_an_older_code_probe_that_never_answers_ends_the_automatic_enable_with_a_timeout() -> None:
    conn = HangingConnection()

    with pytest.raises(TimeoutError):
        await session_sort_keys.auto_enable_model_groups(conn, _SHORT_S)  # type: ignore[arg-type]

    assert conn.executed == [session_sort_keys._OLDER_CODE_CONNECTED]
