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

"""The refresher prices the day rows it rewrote, in a savepoint of its own (EPMCDME-17196, Stage B). Fake connection:
the statements themselves run in the live files."""

from __future__ import annotations

import asyncio
import inspect
from datetime import date
from unittest.mock import patch

import pytest

from codemie.repository.cli_analytics.ports import ModelRates
from codemie.repository.cli_analytics.postgres import (
    cost_row_sql,
    maintenance,
    rollups,
    session_rates,
    session_sort_keys,
    sort_keys_cli,
)
from codemie.repository.cli_analytics.postgres.cost_row_sql import DAY_MODEL_NAMES_SQL, DAY_PRICING_SQL
from codemie.repository.cli_analytics.postgres.rates_version import EMPTY_RATES_VERSION
from codemie.repository.cli_analytics.postgres.session_sort_keys import MODEL_NAMES_SQL, SORT_KEYS_SQL
from tests.codemie.repository.cli_analytics.postgres.test_rollups import Engine, QueueConnection

ROUTE = "bedrock/eu.anthropic.claude-opus-4-6-v1"
PLAIN = "claude-opus-4-6"


class UsageConnection(QueueConnection):
    """Keys that carry the usage bit; the group names and the day names come from two fixed answers."""

    def __init__(
        self,
        fail_on: str | None = None,
        kinds: int = 16,
        fail_names: bool = False,
        hang_on: str | None = None,
        meta_enabled: bool = False,
        bounded: tuple = (0, 0),
    ) -> None:
        super().__init__(queued=2, batch_size=100)
        self.fail_on = fail_on
        self.kinds = kinds
        self.fail_names = fail_names
        self.hang_on = hang_on  # a statement that never answers: only the caller's timeout ends it
        self.meta_enabled = meta_enabled
        self.bounded = bounded

    async def fetch(self, sql, limit, timeout=None):
        if sql == MODEL_NAMES_SQL:
            return [{"model_name": ROUTE}]
        if sql == DAY_MODEL_NAMES_SQL:
            if self.hang_on == sql:
                await asyncio.sleep(60)
            if self.fail_names:
                raise RuntimeError("day names failed")
            return [{"model_name": PLAIN}, {"model_name": ROUTE}]
        if sql != rollups._READ_KEYS:
            return []
        n = min(self.queued, limit)
        self.queued -= n
        return [{"day": date(2026, 9, 1), "session_id": f"s{i}", "kinds": self.kinds, "version": 1} for i in range(n)]

    async def execute(self, sql, *args, timeout=None):
        if sql == self.hang_on:
            await asyncio.sleep(60)
        if sql == self.fail_on:
            self.executed.append(sql)
            self.executed_args.append(args)
            raise RuntimeError("day pass failed")
        return await super().execute(sql, *args, timeout=timeout)

    async def fetchval(self, sql, timeout=None):
        assert "price_meta_enabled" in sql  # the price meta switch, read once per batch
        self.switch_reads = getattr(self, "switch_reads", 0) + 1
        return self.meta_enabled

    async def fetchrow(self, sql, *args, timeout=None):
        if sql != DAY_PRICING_SQL:
            return await super().fetchrow(sql)
        await self.execute(sql, *args, timeout=timeout)  # recorded like a statement; raises when it is `fail_on`
        return {"bounded_rows": self.bounded[0], "bounded_sessions": self.bounded[1]}


def _refresher(conn: UsageConnection, *, version: str = "v-now", known: tuple[str, ...] = (ROUTE, PLAIN)):
    refresher = rollups.RollupRefresher(Engine(conn), batch_size=100)  # type: ignore[arg-type]
    asked: list[list[str]] = []

    def rates(names):
        asked.append(list(names))
        return {n: ModelRates(model=n, input=1.0) for n in names if n in known}

    refresher.set_rates(lambda: version, rates)
    return refresher, asked


def _index(conn: UsageConnection, sql: str) -> list[int]:
    return [i for i, s in enumerate(conn.executed) if s == sql]


@pytest.mark.asyncio
async def test_the_group_write_carries_the_flag_and_the_day_pass_follows_it() -> None:
    conn = UsageConnection()
    refresher, _ = _refresher(conn)

    assert await refresher.refresh_batch(conn) == 2  # type: ignore[arg-type]

    group, day = _index(conn, SORT_KEYS_SQL), _index(conn, DAY_PRICING_SQL)
    assert len(group) == 1 and len(day) == 1 and group[0] < day[0]
    assert conn.executed_args[group[0]][3] == "v-now"
    assert conn.executed_args[group[0]][10] is True
    assert len(conn.executed_args[group[0]]) == 14


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_the_switch_is_read_once_and_bound_on_both_the_group_write_and_the_day_pass(enabled) -> None:
    conn = UsageConnection(meta_enabled=enabled)
    refresher, _ = _refresher(conn)

    await refresher.refresh_batch(conn)  # type: ignore[arg-type]

    (group,), (day,) = _index(conn, SORT_KEYS_SQL), _index(conn, DAY_PRICING_SQL)
    assert conn.switch_reads == 1
    assert conn.executed_args[group][11:13] == (enabled, 10.0)
    assert conn.executed_args[day][6:] == (enabled, 10.0) and len(conn.executed_args[day]) == 8


@pytest.mark.asyncio
async def test_meta_entries_outside_the_bound_are_logged_once_per_batch_as_counts() -> None:
    conn = UsageConnection(meta_enabled=True, bounded=(3, 2))
    refresher, _ = _refresher(conn)

    with patch.object(session_rates.logger, "warning") as warning:
        await refresher.refresh_batch(conn)  # type: ignore[arg-type]

    (call,) = warning.call_args_list
    assert "rows=3 sessions=2" in call.args[0]


def test_the_other_writers_of_the_sort_keys_do_not_price_now() -> None:
    assert inspect.signature(session_sort_keys.derive_session_sort_keys).parameters["price_now"].default is False
    assert inspect.signature(session_sort_keys.update_session_sort_keys).parameters["price_now"].default is False
    for module in (maintenance, sort_keys_cli, session_sort_keys):
        assert "price_now=True" not in inspect.getsource(module)


@pytest.mark.asyncio
async def test_the_names_are_the_group_names_plus_the_day_only_plain_name() -> None:
    conn = UsageConnection()
    refresher, asked = _refresher(conn)

    await refresher.refresh_batch(conn)  # type: ignore[arg-type]

    assert asked == [[ROUTE, PLAIN]]
    models = conn.executed_args[_index(conn, DAY_PRICING_SQL)[0]][0]
    assert set(models) == {ROUTE, PLAIN}  # the plain name has rates: its day row is not unpriced


@pytest.mark.asyncio
async def test_a_name_missing_from_the_rates_counts_as_no_rates_and_raises_nothing() -> None:
    conn = UsageConnection()
    refresher, _ = _refresher(conn, known=(ROUTE,))

    await refresher.refresh_batch(conn)  # type: ignore[arg-type]

    models = conn.executed_args[_index(conn, DAY_PRICING_SQL)[0]][0]
    assert models == [ROUTE]  # PLAIN joins to no row of the LEFT JOIN: all-None rates
    assert "LEFT JOIN unnest($1::text[]" in DAY_PRICING_SQL
    assert "$7::boolean" in DAY_PRICING_SQL and "$8::float8" in DAY_PRICING_SQL  # the meta switch and bound


def test_the_pricing_update_touches_only_the_rows_without_a_status_of_the_usage_keys() -> None:
    assert "d.price_status IS NULL" in DAY_PRICING_SQL
    assert f"k.kinds & {rollups._USAGE} <> 0" in DAY_PRICING_SQL
    # an empty session_id is dropped from the refresh session list, so its rates were never resolved
    assert "k.session_id <> ''" in DAY_PRICING_SQL
    assert cost_row_sql._KEYS_TABLE == rollups._KEYS and cost_row_sql._USAGE_BIT == rollups._USAGE
    assert DAY_PRICING_SQL.startswith("WITH priced AS (UPDATE session_usage u SET priced_cost_usd = ")
    # the cache-read cost is stored next to the cost (EPMCDME-18941)
    exprs = cost_row_sql.priced_row_exprs("g", "g.model_name")
    assert (
        cost_row_sql._numbered(
            f"SET priced_cost_usd = {exprs.cost}, price_status = {exprs.status}, "
            f"priced_cache_read_cost_usd = {exprs.cache_read} FROM (",
            cost_row_sql.DAY_PRICING_PARAMS,
        )
        in DAY_PRICING_SQL
    )
    assert "$rate_" not in DAY_PRICING_SQL and "$price_meta" not in DAY_PRICING_SQL
    assert "$8" in DAY_PRICING_SQL and "$9" not in DAY_PRICING_SQL
    assert cost_row_sql.DAY_PRICING_PARAMS[-2:] == ("price_meta_enabled", "meta_rate_ratio")


@pytest.mark.asyncio
async def test_an_empty_catalog_prices_nothing_and_keeps_the_rebuild_statements() -> None:
    conn = UsageConnection()
    refresher, asked = _refresher(conn, version=EMPTY_RATES_VERSION)

    assert await refresher.refresh_batch(conn) == 2  # type: ignore[arg-type]

    assert asked == [] and _index(conn, SORT_KEYS_SQL) == [] and _index(conn, DAY_PRICING_SQL) == []
    for statement in rollups._SESSION_USAGE:
        assert len(_index(conn, statement)) == 1


@pytest.mark.asyncio
async def test_no_rates_configured_prices_nothing() -> None:
    conn = UsageConnection()
    refresher = rollups.RollupRefresher(Engine(conn), batch_size=100)  # type: ignore[arg-type]

    assert await refresher.refresh_batch(conn) == 2  # type: ignore[arg-type]

    assert _index(conn, SORT_KEYS_SQL) == [] and _index(conn, DAY_PRICING_SQL) == []
    for statement in rollups._SESSION_USAGE:
        assert len(_index(conn, statement)) == 1


@pytest.mark.asyncio
async def test_a_failing_day_pass_is_logged_and_neither_rolls_back_nor_unstamps_the_groups() -> None:
    conn = UsageConnection(fail_on=DAY_PRICING_SQL)
    refresher, _ = _refresher(conn)

    with patch.object(rollups.logger, "warning") as warning:
        assert await refresher.refresh_batch(conn) == 2  # type: ignore[arg-type]

    assert len(_index(conn, SORT_KEYS_SQL)) == 1  # the group write was issued and nothing undid it
    assert not [s for s in conn.executed if "rates_version = NULL" in s]  # no unstamp
    for statement in rollups._SESSION_USAGE:
        assert len(_index(conn, statement)) == 1  # the restore is untouched
    assert any("day rows was not stored" in call.args[0] for call in warning.call_args_list)
    assert conn.executed[-3:] == [rollups._LOCK_CLAIMED_KEYS, rollups._RELEASE_KEYS, rollups._RESTAMP_KEYS]


@pytest.mark.asyncio
async def test_unreadable_day_model_names_skip_the_day_pass_and_keep_the_group_write() -> None:
    conn = UsageConnection(fail_names=True)
    refresher, _ = _refresher(conn)

    with patch.object(rollups.logger, "warning") as warning:
        assert await refresher.refresh_batch(conn) == 2  # type: ignore[arg-type]

    assert _index(conn, DAY_PRICING_SQL) == []  # no pricing UPDATE with names missing from the rates
    assert len(_index(conn, SORT_KEYS_SQL)) == 1  # the group write is untouched
    assert any("model names could not be read" in call.args[0] for call in warning.call_args_list)


@pytest.mark.asyncio
async def test_keys_without_the_usage_bit_read_no_day_names_and_run_no_pricing_update() -> None:
    conn = UsageConnection(kinds=1)
    refresher, _ = _refresher(conn)

    assert await refresher.refresh_batch(conn) == 2  # type: ignore[arg-type]

    assert _index(conn, DAY_PRICING_SQL) == []
    assert DAY_MODEL_NAMES_SQL not in conn.executed


@pytest.mark.asyncio
async def test_a_day_names_read_that_never_answers_is_cut_by_the_refresh_timeout_and_skips_the_day_pass() -> None:
    conn = UsageConnection(hang_on=DAY_MODEL_NAMES_SQL)
    refresher, _ = _refresher(conn)

    with patch.object(rollups, "_REFRESH_CLIENT_TIMEOUT_S", 0.05), patch.object(rollups.logger, "warning") as warning:
        assert await asyncio.wait_for(refresher.refresh_batch(conn), 10) == 2  # type: ignore[arg-type]

    assert _index(conn, DAY_PRICING_SQL) == [] and len(_index(conn, SORT_KEYS_SQL)) == 1
    assert any("model names could not be read" in call.args[0] for call in warning.call_args_list)


@pytest.mark.asyncio
async def test_a_day_pricing_update_that_never_answers_is_cut_by_the_refresh_timeout_and_unstamps_nothing() -> None:
    conn = UsageConnection(hang_on=DAY_PRICING_SQL)
    refresher, _ = _refresher(conn)

    with patch.object(rollups, "_REFRESH_CLIENT_TIMEOUT_S", 0.05), patch.object(rollups.logger, "warning") as warning:
        assert await asyncio.wait_for(refresher.refresh_batch(conn), 10) == 2  # type: ignore[arg-type]

    assert len(_index(conn, SORT_KEYS_SQL)) == 1  # the group write stays
    assert not [s for s in conn.executed if "rates_version = NULL" in s]  # and stays stamped
    assert any("day rows was not stored" in call.args[0] for call in warning.call_args_list)
    assert conn.executed[-3:] == [rollups._LOCK_CLAIMED_KEYS, rollups._RELEASE_KEYS, rollups._RESTAMP_KEYS]


def test_the_new_async_functions_take_no_timeout_parameter_the_caller_bounds_them() -> None:
    for function in (
        rollups._day_model_names,
        rollups._price_day_rows,
        session_sort_keys.reprice_cost_keys,
        session_sort_keys.backfill_model_groups,
    ):
        assert "timeout" not in inspect.signature(function).parameters, function.__name__


def _restore(conn: UsageConnection) -> int:
    """Index of the rebuild INSERT, which copies the old cost and status of identical-token rows back."""
    (index,) = _index(conn, rollups._SESSION_USAGE[-1])
    return index


def _cost_writers(conn: UsageConnection) -> list[int]:
    return [i for i, s in enumerate(conn.executed) if "priced_cost_usd" in s and "UPDATE session_usage" in s]


@pytest.mark.asyncio
async def test_no_rates_configured_keeps_the_old_cost_through_the_restore_and_issues_no_cost_write() -> None:
    conn = UsageConnection()
    refresher = rollups.RollupRefresher(Engine(conn), batch_size=100)  # type: ignore[arg-type]

    await refresher.refresh_batch(conn)  # type: ignore[arg-type]

    # identical tokens: the rebuild INSERT joins the old row and copies its cost and status
    insert = " ".join(rollups._SESSION_USAGE[-1].split())
    assert "o.priced_cost_usd, o.price_status" in insert and "IS NOT DISTINCT FROM a.input_tokens" in insert
    assert _restore(conn) >= 0
    # changed row: nothing prices it, so it stays NULL; nothing clears or rewrites a cost either
    assert _cost_writers(conn) == []
    assert not [s for s in conn.executed if "priced_cost_usd = NULL" in s]


@pytest.mark.asyncio
async def test_a_raising_day_pass_leaves_the_restored_cost_alone_and_writes_nothing_after_it() -> None:
    conn = UsageConnection(fail_on=DAY_PRICING_SQL)
    refresher, _ = _refresher(conn)

    with patch.object(rollups.logger, "warning"):
        await refresher.refresh_batch(conn)  # type: ignore[arg-type]

    day = _index(conn, DAY_PRICING_SQL)
    assert len(day) == 1 and _restore(conn) < day[0]  # the restore ran first, in the main transaction
    assert _cost_writers(conn) == day  # the failed pass is the only cost writer: no repair, no retry, no NULLing
    assert not [s for s in conn.executed[day[0] + 1 :] if "priced_cost_usd" in s and "session_usage" in s]


@pytest.mark.asyncio
async def test_an_empty_catalog_also_leaves_the_restore_as_the_only_cost_source() -> None:
    conn = UsageConnection()
    refresher, _ = _refresher(conn, version=EMPTY_RATES_VERSION)

    await refresher.refresh_batch(conn)  # type: ignore[arg-type]

    assert _cost_writers(conn) == [] and _restore(conn) >= 0


def test_the_sweep_day_pass_stores_the_cache_read_cost_and_rewrites_a_row_when_it_changes() -> None:
    # the cache-read cost is stored next to the cost (EPMCDME-18941)
    sql = " ".join(cost_row_sql.SESSION_DAY_PRICING_SQL.split())
    exprs = cost_row_sql.priced_row_exprs("g", "g.model_name")
    picked = cost_row_sql._numbered(
        " ".join(f"{exprs.cost} AS cost, {exprs.status} AS status, {exprs.cache_read} AS cache_read,".split()),
        cost_row_sql.SESSION_DAY_PRICING_PARAMS,
    )
    assert picked in sql
    assert (
        "SET priced_cost_usd = p.cost, price_status = p.status, priced_cache_read_cost_usd = p.cache_read FROM p" in sql
    )
    assert (
        "AND (u.priced_cost_usd IS DISTINCT FROM p.cost OR u.price_status IS DISTINCT FROM p.status "
        "OR u.priced_cache_read_cost_usd IS DISTINCT FROM p.cache_read))" in sql
    )
