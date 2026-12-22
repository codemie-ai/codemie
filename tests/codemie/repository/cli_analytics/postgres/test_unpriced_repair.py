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

"""The repair of stored `unpriced` rows, without a database (EPMCDME-18941): the refresher notes the names a batch
priced nothing for, and after the refresh the repair asks the catch-up for them, outside any transaction, and prices
their rows once they resolve. The SQL itself is covered by `test_live_cost_frozen.py`."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import asyncpg
import pytest

from codemie.repository.cli_analytics.ports import ModelRates
from codemie.repository.cli_analytics.postgres import rollups, unpriced_repair
from codemie.repository.cli_analytics.postgres.cost_row_sql import (
    UNPRICED_DAY_REPAIR_SQL,
    UNPRICED_GROUP_REPAIR_SQL,
    UNPRICED_REPAIR_PARAMS,
)
from codemie.repository.cli_analytics.postgres.rates_version import EMPTY_RATES_VERSION
from codemie.repository.cli_analytics.postgres.unpriced_repair import UnpricedRepair, unpriced_names


def _rates(priced: set[str]):
    return lambda names: {n: ModelRates(n, input=1e-06) if n in priced else ModelRates(n) for n in names}


class _Conn:
    """The sessions with `unpriced` groups per model name, and the statements the repair ran."""

    def __init__(self, unpriced: dict[str, list[str]], seed: list[str] = (), failing=(), error=None) -> None:
        self.failing, self.error = set(failing), error  # a unit with one of these sessions raises
        self.unpriced = unpriced
        self.seed = list(seed)
        self.executed: list[str] = []
        self.seed_reads = 0

    def transaction(self):
        return AsyncMock()

    async def execute(self, sql, *args, timeout=None):
        self.executed.append(sql)

    async def fetch(self, sql, *args, timeout=None):
        if sql == unpriced_repair._SEED_SQL:
            self.seed_reads += 1
            return [{"model_name": n} for n in self.seed]
        if sql in (UNPRICED_DAY_REPAIR_SQL, UNPRICED_GROUP_REPAIR_SQL):
            self.executed.append(sql)
            ids = args[UNPRICED_REPAIR_PARAMS.index("session_ids")]
            if self.failing & set(ids):
                raise self.error
            if sql == UNPRICED_GROUP_REPAIR_SQL:  # the unit's last repair statement: its rows are priced now
                for name in args[UNPRICED_REPAIR_PARAMS.index("repair_models")]:
                    self.unpriced[name] = [s for s in self.unpriced.get(name, []) if s not in ids]
            return [{"session_id": s} for s in ids]
        names, cursor, limit = args
        ids = sorted({s for n in names for s in self.unpriced.get(n, []) if s > cursor})
        return [{"session_id": s} for s in ids[:limit]]


def _patched():
    return (
        patch.object(unpriced_repair, "price_meta_enabled", AsyncMock(return_value=False)),
        patch.object(unpriced_repair, "read_classifier_names", AsyncMock(return_value={})),
        patch.object(unpriced_repair, "derive_session_sort_keys", AsyncMock()),
        patch.object(unpriced_repair, "touch_user_rollup_days", AsyncMock()),
    )


async def _cycle(repair: UnpricedRepair, conn: _Conn, priced: set[str], catch_up=None):
    p_enabled, p_names, p_derive, p_touch = _patched()
    with p_enabled, p_names, p_derive as derive, p_touch as touch:
        repaired = await repair.after_refresh(conn, _rates(priced), "v1", catch_up)
    return repaired, derive, touch


def test_the_names_a_batch_could_not_price_are_noted():
    assert unpriced_names({"a": ModelRates("a"), "b": ModelRates("b", input=1.0), "": ModelRates("")}) == ["a"]


def test_pending_names_are_capped_and_given_up_after_a_day():
    now = 0.0
    repair = UnpricedRepair(clock=lambda: now)
    repair.note(f"m{i:04d}" for i in range(unpriced_repair.MAX_PENDING + 5))
    assert len(repair.pending) == unpriced_repair.MAX_PENDING

    now = unpriced_repair.PENDING_TTL_S
    assert repair._due_names() == []


@pytest.mark.asyncio
async def test_the_repair_asks_the_catch_up_and_prices_only_the_names_that_now_resolve():
    conn = _Conn({"new-model": ["s1", "s2"], "typo": ["s3"]})
    repair = UnpricedRepair()
    repair.note(["new-model", "typo"])
    asked: list[list[str]] = []
    priced: set[str] = set()

    async def catch_up(names):
        asked.append(list(names))
        priced.add("new-model")  # LiteLLM lists it now; the typo stays unknown

    repaired, derive, touch = await _cycle(repair, conn, priced, catch_up)

    assert asked == [["new-model", "typo"]]
    assert repaired == 2
    assert conn.executed.count(UNPRICED_DAY_REPAIR_SQL) == 1 and conn.executed.count(UNPRICED_GROUP_REPAIR_SQL) == 1
    assert derive.await_args.args[1] == ["s1", "s2"] and derive.await_args.kwargs["price_now"] is True
    assert touch.await_args.args[1] == ["s1", "s2"]
    assert set(repair.pending) == {"typo"}  # the pass is done: the repaired name is dropped, the typo waits


@pytest.mark.asyncio
async def test_a_pass_runs_in_units_and_resumes_from_its_cursor_when_the_budget_is_spent():
    now = 0.0
    conn = _Conn({"new-model": ["s1", "s2", "s3"]})
    read = conn.fetch

    async def slow_fetch(sql, *args, timeout=None):
        nonlocal now
        now += 60.0  # every unit spends the budget
        return await read(sql, *args, timeout=timeout)

    conn.fetch = slow_fetch
    repair = UnpricedRepair(batch_size=2, clock=lambda: now)
    repair.note(["new-model"])

    repaired, _, _ = await _cycle(repair, conn, {"new-model"})
    assert repaired == 2 and repair.cursor == "s2" and "new-model" in repair.pending

    conn.fetch = read  # the next cycle has the time
    repaired, derive, _ = await _cycle(repair, conn, {"new-model"})
    assert repaired == 1 and derive.await_args.args[1] == ["s3"]
    assert repair.pending == {} and repair.cursor == ""


@pytest.mark.asyncio
async def test_the_stored_unpriced_names_are_read_once_per_process():
    conn = _Conn({"old-model": ["s1"]}, seed=["old-model"])
    repair = UnpricedRepair()

    repaired, _, _ = await _cycle(repair, conn, {"old-model"})
    await _cycle(repair, conn, {"old-model"})

    assert repaired == 1 and conn.seed_reads == 1


@pytest.mark.asyncio
async def test_nothing_is_repaired_under_an_empty_catalog_and_a_failure_never_raises():
    conn = _Conn({"new-model": ["s1"]})
    repair = UnpricedRepair()
    repair.note(["new-model"])
    assert await repair.after_refresh(conn, _rates({"new-model"}), EMPTY_RATES_VERSION, None) == 0
    assert conn.executed == []

    conn.fetch = AsyncMock(side_effect=RuntimeError("connection lost"))
    assert await repair.after_refresh(conn, _rates({"new-model"}), "v1", None) == 0
    assert "new-model" in repair.pending  # retried next cycle


# The refresher's side: the names a batch priced nothing for are noted, the repair runs after the refresh.


def _refresher(catch_up) -> rollups.RollupRefresher:
    refresher = rollups.RollupRefresher(MagicMock(), batch_size=10)
    refresher.set_rates(lambda: "v1", _rates(set()), catch_up=catch_up)
    return refresher


@pytest.mark.asyncio
async def test_the_refresh_runs_the_repair_with_the_catch_up_before_the_meta_sweep():
    order: list[str] = []
    catch_up = AsyncMock()
    refresher = _refresher(catch_up)
    refresher._drop_expired_keys = AsyncMock()

    async def drained_batch(conn):
        refresher._drained = True  # as a short batch does; `refresh` clears it before each step
        return 0

    refresher.refresh_batch = drained_batch

    async def repair(conn, rates, version, given):
        order.append("repair")
        assert rates is refresher._rates and version == "v1" and given is catch_up

    async def sweep(conn, rates, version):
        order.append("sweep")

    with (
        patch.object(refresher.unpriced_repair, "after_refresh", repair),
        patch.object(refresher.meta_sweep, "after_refresh", sweep),
    ):
        await refresher.refresh(MagicMock())

    assert order == ["repair", "sweep"]


@pytest.mark.asyncio
async def test_the_names_a_batch_priced_nothing_for_are_handed_to_the_repair():
    me = SimpleNamespace(_rates=_rates({"known"}), _rates_version=lambda: "v1", unpriced_repair=UnpricedRepair())

    async def derive(conn, sessions, names, rates_of, version, timeout, **kwargs):
        rates_of(["known", "new-model", *kwargs["extra_names"]])

    conn = SimpleNamespace(fetchval=AsyncMock(return_value=False), transaction=lambda: AsyncMock())
    with (
        patch.object(rollups, "derive_session_sort_keys", derive),
        patch.object(rollups, "read_classifier_names", AsyncMock(return_value={})),
        patch.object(rollups, "_day_model_names", AsyncMock(return_value=["day-model"])),
        patch.object(rollups, "_price_day_rows", AsyncMock()),
    ):
        assert await rollups.RollupRefresher._derive_sort_keys(me, conn, [], ["s1"], {}, 1.0)

    assert set(me.unpriced_repair.pending) == {"new-model", "day-model"}


# One failing session never holds the others back (EPMCDME-18941).

_TIMEOUT = asyncpg.exceptions.QueryCanceledError("statement timeout")


@pytest.mark.asyncio
async def test_failing_sessions_are_isolated_and_the_others_repaired_now_and_for_a_later_name():
    ids = [f"s{i:03d}" for i in range(120)]
    conn = _Conn({"m": ids, "late": ["z1"]}, failing=["s000", "s037", "s119"], error=_TIMEOUT)
    repair = UnpricedRepair()
    repair.note(["m"])

    repaired, _, touch = await _cycle(repair, conn, {"m"})
    assert repaired == 117 and conn.unpriced["m"] == ["s000", "s037", "s119"]
    assert set(touch.await_args.args[1]) == set(ids) - {"s000", "s037", "s119"}
    assert "m" in repair.pending and repair.cursor == ""  # another pass takes the skipped ones

    repair.note(["late"])
    repaired, _, _ = await _cycle(repair, conn, {"m", "late"})
    assert repaired == 1 and conn.unpriced["late"] == []

    conn.failing = set()
    repaired, _, _ = await _cycle(repair, conn, {"m", "late"})
    assert repaired == 3 and repair.pending == {}


@pytest.mark.asyncio
async def test_a_cycle_stops_after_a_number_of_failed_sessions():
    ids = [f"s{i:03d}" for i in range(120)]
    conn = _Conn({"m": ids}, failing=ids, error=_TIMEOUT)
    repair = UnpricedRepair()
    repair.note(["m"])

    await _cycle(repair, conn, {"m"})

    assert repair.cursor == ids[unpriced_repair.MAX_FAILED_SESSIONS - 1]
    assert "m" in repair.pending


@pytest.mark.asyncio
async def test_a_lost_connection_skips_no_session():
    error = asyncpg.exceptions.ConnectionDoesNotExistError("gone")
    conn = _Conn({"m": ["s1", "s2"]}, failing=["s1"], error=error)
    repair = UnpricedRepair()
    repair.note(["m"])

    assert (await _cycle(repair, conn, {"m"}))[0] == 0

    assert conn.executed.count(UNPRICED_DAY_REPAIR_SQL) == 1  # not retried on the lost connection
    assert repair.cursor == "" and "m" in repair.pending


@pytest.mark.asyncio
async def test_a_pass_whose_rate_expired_keeps_its_names_pending():
    now = 0.0
    conn = _Conn({"m": ["s1", "s2", "s3"]})
    read = conn.fetch

    async def slow(sql, *args, timeout=None):
        nonlocal now
        now += 60.0  # one unit spends the budget
        return await read(sql, *args, timeout=timeout)

    conn.fetch = slow
    repair = UnpricedRepair(batch_size=1, clock=lambda: now)
    repair.note(["m"])
    await _cycle(repair, conn, {"m"})
    assert repair.cursor == "s1"
    conn.fetch = read

    assert (await _cycle(repair, conn, set()))[0] == 0  # the fetched rate is gone meanwhile
    assert "m" in repair.pending

    assert (await _cycle(repair, conn, {"m"}))[0] == 2 and repair.pending == {}


@pytest.mark.asyncio
async def test_days_a_failed_mark_left_out_are_marked_in_a_cycle_with_nothing_to_repair():
    repair = UnpricedRepair()
    repair.untouched = {"s1"}

    _, _, touch = await _cycle(repair, _Conn({}), set())

    assert touch.await_args.args[1] == ["s1"] and repair.untouched == set()


@pytest.mark.asyncio
async def test_a_repaired_session_moves_updated_at_so_control_plane_reads_its_days_again():
    conn = _Conn({"m": ["s1"]})
    repair = UnpricedRepair()
    repair.note(["m"])

    await _cycle(repair, conn, {"m"})

    assert conn.executed.count(unpriced_repair._MOVED_SQL) == 1
    assert "SET updated_at = now()" in unpriced_repair._MOVED_SQL


def test_the_repair_statements_read_and_rewrite_unpriced_rows_only():
    """The guards that keep a stored price frozen, pinned without a database."""
    for sql, read, written in ((UNPRICED_GROUP_REPAIR_SQL, "g", "m"), (UNPRICED_DAY_REPAIR_SQL, "d", "u")):
        source, update = sql.split(" UPDATE ", 1)
        assert f"{read}.session_id = ANY($9::text[]) AND {read}.price_status = 'unpriced'" in source
        assert "= ANY($10::text[])" in source
        assert f"{written}.price_status = 'unpriced' AND p.status <> 'unpriced'" in update
        assert "priced_cost_usd = p.cost, price_status = p.status, priced_cache_read_cost_usd = p.cache_read" in update
        assert update.endswith(f"RETURNING {written}.session_id")


def test_the_meta_sweep_hands_the_names_it_left_unpriced_to_the_repair():
    refresher = _refresher(AsyncMock())
    assert set(refresher._noting_rates(["expired"])) == {"expired"}
    assert set(refresher.unpriced_repair.pending) == {"expired"}
