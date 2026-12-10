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

"""Live-Postgres proof of the price meta re-price sweep (EPMCDME-17196, Step 3, B4): the refresher re-prices the stored
cost of the sessions whose meta version is not the priced one and stamps `priced_meta_key` compare-and-set; failures
are isolated by class; the switch, its generation fence and the operator's `disable-price-meta` revert.

Runs on a throwaway schema built by the real migration chain and dropped at the end, never on `codemie_analytics`.
Skipped when `TEST_LOCAL_PG_URL` is not set or the database is unreachable. Failures and timeouts are injected through
the sweep's probe (`meta_reprice._REPRICE_PROBE`), with a short statement timeout, not real 4 s waits.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone

import asyncpg
import pytest

from codemie.repository.cli_analytics.ports import ModelRates
from codemie.repository.cli_analytics.postgres import (
    meta_reprice,
    price_meta_switch as switch,
    session_sort_keys as keys,
)
from codemie.repository.cli_analytics.postgres import sort_keys_cli
from codemie.repository.cli_analytics.postgres.engine import AnalyticsPgEngine
from codemie.repository.cli_analytics.postgres.rollups import RollupRefresher
from codemie.repository.cli_analytics.postgres.settings import APPLICATION_NAME, LEGACY_APPLICATION_NAME
from tests.codemie.repository.cli_analytics.postgres.test_live_price_meta import _Run
from tests.codemie.repository.cli_analytics.postgres.test_live_price_meta import (  # noqa: F401 - the fixture
    schema_settings,
)

_LOCAL_PG_URL = os.environ.get("TEST_LOCAL_PG_URL", "")
pytestmark = [
    pytest.mark.skipif(not _LOCAL_PG_URL, reason="TEST_LOCAL_PG_URL is not set: no database to run against"),
    pytest.mark.asyncio,
]

_TOL = 1e-9
_VERSION = "b4-rates"
_DAY = date(2026, 12, 1)
_OLD = datetime(2026, 1, 1, tzinfo=timezone.utc)
_START = datetime(2026, 12, 1, 10, tzinfo=timezone.utc)  # the usage events' day (`_Run`)
_META_MODEL, _CAT_MODEL, _NO_1H_MODEL = "m-meta", "m-cat", "m-no-1h"
_CAT_RATES = {"input": 3e-6, "output": 1.5e-5, "cache_read": 3e-7, "cache_write": 3.75e-6, "cache_write_1h": 6e-6}
_META_RATES = {**_CAT_RATES, "input": 1e-6}
_META2_RATES = {**_CAT_RATES, "input": 2e-6}
# The token counts of the default `usage_request` event (`hook_event_builders`), as test_live_money_stored_cost has them.
_TOKENS = {"input": 12, "output": 295, "cache_read": 48_000, "cache_write_1h": 2_500}
# A seeded day row: 1,000 input and 100 output tokens.
_SEED_IN, _SEED_OUT = 1_000, 100


def _catalog(names: list[str]) -> dict[str, ModelRates]:
    out = {n: ModelRates(model=n, **_CAT_RATES) for n in names if n in (_META_MODEL, _CAT_MODEL)}
    if _NO_1H_MODEL in names:
        out[_NO_1H_MODEL] = ModelRates(model=_NO_1H_MODEL, **{**_CAT_RATES, "cache_write_1h": None})
    return out


def _usd(rates: dict[str, float]) -> float:
    return sum(n * rates[kind] for kind, n in _TOKENS.items())


def _seed_usd(rates: dict[str, float]) -> float:
    return _SEED_IN * rates["input"] + _SEED_OUT * rates["output"]


def _meta(models: dict[str, dict[str, float]], source_date: str = "2026-12-01") -> dict[str, object]:
    return {"version": 1, "source": "litellm", "source_date": source_date, "models": models}


def _refresher(engine: AnalyticsPgEngine, **over) -> RollupRefresher:
    refresher = RollupRefresher(engine, batch_size=100, **over)
    refresher.set_rates(lambda: _VERSION, _catalog)
    return refresher


@asynccontextmanager
async def _engine(settings) -> AsyncIterator[AnalyticsPgEngine]:
    engine = AnalyticsPgEngine(settings)
    try:
        yield engine
    finally:
        await engine.close()


@pytest.fixture
def pm_settings(schema_settings):  # noqa: F811 - the fixture of test_live_price_meta, imported above
    """The throwaway schema of test_live_price_meta (real migration chain, default partitions)."""
    return schema_settings


@pytest.fixture
def probe(monkeypatch):
    """Install `fn(conn, stage, ids)` as the sweep's probe for the test."""

    def install(fn) -> None:
        monkeypatch.setattr(meta_reprice, "_REPRICE_PROBE", fn)

    return install


async def _switch(engine: AnalyticsPgEngine, on: bool) -> None:
    async with engine.acquire() as conn:
        await conn.execute(
            "UPDATE session_sort_keys_control SET price_meta_enabled = $1, price_meta_operator_disabled = false", on
        )


_SEED_DIMS = """INSERT INTO session_dims (session_id, updated_at, price_meta, price_meta_key, priced_meta_key,
                                          price_meta_failed_key)
VALUES ($1, $2, $3::jsonb, left(md5(($3::jsonb -> 'models')::text), 16), $4, $5)"""
_SEED_USAGE = """INSERT INTO session_usage (session_id, day, model, speed, inference_geo, scope_kind, scope_name, agent_id,
                                            input_tokens, output_tokens, cache_creation_tokens,
                                            cache_creation_1h_tokens, priced_cost_usd, price_status)
VALUES ($1, $2, $3, '', '', '', '', '', $4, $5, $6, $6, $7, $8)"""


async def _seed(  # noqa: PLR0913 - one seeded session, every column a test varies
    engine: AnalyticsPgEngine,
    sid: str,
    meta_models: dict[str, dict[str, float]] | None,
    models: tuple[str, ...] = (_META_MODEL,),
    cost: float | None = None,
    priced_key: str | None = None,
    failed_key: str | None = None,
    cache_1h: int = 0,
    status: str = "priced",
) -> None:
    """A session row (meta and its key, as the recompute writes them) with one stored day row per model, priced at
    `cost` (default: the catalog)."""
    meta = None if meta_models is None else json.dumps(_meta(meta_models))
    async with engine.acquire() as conn:
        await conn.execute(_SEED_DIMS, sid, _OLD, meta, priced_key, failed_key)
        for model in models:
            stored = _seed_usd(_CAT_RATES) if cost is None else cost
            await conn.execute(
                _SEED_USAGE,
                sid,
                _DAY,
                model,
                _SEED_IN if not cache_1h else 0,
                _SEED_OUT if not cache_1h else 0,
                cache_1h,
                stored,
                status,
            )


async def _set_meta(conn: asyncpg.Connection, sid: str, models: dict[str, dict[str, float]]) -> None:
    await conn.execute(
        "UPDATE session_dims SET price_meta = $2::jsonb, price_meta_key = left(md5(($2::jsonb -> 'models')::text), 16) "
        "WHERE session_id = $1",
        sid,
        json.dumps(_meta(models)),
    )


async def _row(engine: AnalyticsPgEngine, sid: str) -> asyncpg.Record:
    async with engine.acquire() as conn:
        return await conn.fetchrow(
            "SELECT price_meta_key, priced_meta_key, price_meta_failed_key, updated_at, cost_key "
            "FROM session_dims WHERE session_id = $1",
            sid,
        )


async def _day(engine: AnalyticsPgEngine, sid: str) -> dict[str, tuple[float | None, str | None]]:
    async with engine.acquire() as conn:
        rows = await conn.fetch(
            "SELECT model, priced_cost_usd, price_status FROM session_usage WHERE session_id = $1", sid
        )
    return {
        r["model"]: (None if r["priced_cost_usd"] is None else float(r["priced_cost_usd"]), r["price_status"])
        for r in rows
    }


async def _groups(engine: AnalyticsPgEngine, sid: str) -> dict[str, float]:
    async with engine.acquire() as conn:
        rows = await conn.fetch(
            "SELECT model_name, priced_cost_usd FROM session_model_groups WHERE session_id = $1", sid
        )
    return {r["model_name"]: float(r["priced_cost_usd"]) for r in rows}


async def _pending(engine: AnalyticsPgEngine, off: bool = False) -> set[str]:
    queue = switch.PENDING_META_OFF if off else switch.PENDING_META_ON
    async with engine.acquire() as conn:
        rows = await conn.fetch(f"SELECT session_id FROM session_dims WHERE {queue}")  # noqa: S608 - a code constant
    return {r["session_id"] for r in rows}


async def _sweep(refresher: RollupRefresher, budget_s: float = 30.0, batch_size: int = 50):
    async with refresher._engine.acquire() as conn:
        return await refresher._reprice_meta_sessions(conn, budget_s=budget_s, batch_size=batch_size)


# (1) + (10)
async def test_a_later_summary_meta_reprices_the_stored_cost_of_catalog_priced_usage(pm_settings) -> None:
    from codemie.repository.cli_analytics.postgres import user_rollup as ur
    from codemie.repository.cli_analytics.postgres.reader import PostgresCliAnalyticsReader

    async with _engine(pm_settings) as engine:
        await _switch(engine, True)
        run = _Run(engine)
        quiet = _refresher(engine, meta_reprice_budget_s=0)  # the refresh without the sweep
        await run.ingest(
            run.usage(1, model_raw=_META_MODEL, model=_META_MODEL), run.usage(2, model_raw=_CAT_MODEL, model=_CAT_MODEL)
        )
        await quiet.refresh()
        await run.ingest(run.summary(10, price_meta=_meta({_META_MODEL: _META_RATES})))
        await quiet.refresh()
        await quiet.refresh()
        before = await _row(engine, run.sid)
        assert before["price_meta_key"] is not None
        assert before["priced_meta_key"] is None  # (10) the refresh's day pass never stamps
        cat_usd, meta_usd = _usd(_CAT_RATES), _usd(_META_RATES)
        assert (await _day(engine, run.sid))[_META_MODEL][0] == pytest.approx(cat_usd, abs=_TOL)  # frozen
        async with engine.acquire() as conn:
            # the user rollup counts a session on its start day: usage events alone leave no start
            await conn.execute("UPDATE session_dims SET started_at = $1 WHERE started_at IS NULL", _START)
            touched = await conn.fetchval("SELECT coalesce(sum(touched), 0) FROM user_rollup_day_state")

        done = await _sweep(quiet)

        assert done.stamped == 1
        after = await _row(engine, run.sid)
        assert after["priced_meta_key"] == after["price_meta_key"] == before["price_meta_key"]
        assert after["updated_at"] > before["updated_at"]
        day = await _day(engine, run.sid)
        assert day[_META_MODEL][0] == pytest.approx(meta_usd, abs=_TOL)
        assert day[_CAT_MODEL][0] == pytest.approx(cat_usd, abs=_TOL)
        groups = await _groups(engine, run.sid)
        assert groups[_META_MODEL] == pytest.approx(meta_usd, abs=_TOL)
        assert float(after["cost_key"]) == pytest.approx(meta_usd + cat_usd, abs=_TOL)
        assert await _pending(engine) == set()

        reader = PostgresCliAnalyticsReader(engine)
        reader.set_rates(lambda: _VERSION)
        async with engine.acquire() as conn:
            assert await conn.fetchval("SELECT coalesce(sum(touched), 0) FROM user_rollup_day_state") > touched
            start = await conn.fetchval("SELECT started_at FROM session_dims WHERE session_id = $1", run.sid)
            start_day = start.astimezone(timezone.utc).date()
            signatures = await ur.day_signatures(conn, start_day, start_day)

            def rate_of(name: str) -> ModelRates:
                return _catalog([name]).get(name) or ModelRates(model=name)

            await ur.build_day(reader, conn, start_day, rate_of, _VERSION, signatures.get(start_day, ur._NO_SESSIONS))
            rollup = {
                r["model"]: float(r["cost"])
                for r in await conn.fetch(
                    "SELECT model, cost FROM user_day_model_rollup WHERE start_day = $1", start_day
                )
            }
        assert rollup[_META_MODEL] == pytest.approx(meta_usd, abs=_TOL)


# (2)
async def test_a_meta_equal_to_the_stored_prices_is_still_stamped_and_bumps_updated_at(pm_settings) -> None:
    async with _engine(pm_settings) as engine:
        await _switch(engine, True)
        await _seed(engine, "same", {_META_MODEL: _META_RATES}, cost=_seed_usd(_META_RATES))

        done = await _sweep(_refresher(engine))

        row = await _row(engine, "same")
        assert done.stamped == 1 and row["priced_meta_key"] == row["price_meta_key"]
        assert row["updated_at"] > _OLD
        assert (await _day(engine, "same"))[_META_MODEL][0] == pytest.approx(_seed_usd(_META_RATES), abs=_TOL)


# (3)
async def test_the_same_prices_under_another_source_date_leave_nothing_pending(pm_settings) -> None:
    async with _engine(pm_settings) as engine:
        await _switch(engine, True)
        run = _Run(engine)
        quiet = _refresher(engine, meta_reprice_budget_s=0)
        await run.ingest(run.usage(1, model_raw=_META_MODEL, model=_META_MODEL))
        await run.ingest(run.summary(10, price_meta=_meta({_META_MODEL: _META_RATES})))
        await quiet.refresh()
        await _sweep(quiet)
        await run.ingest(run.summary(20, price_meta=_meta({_META_MODEL: _META_RATES}, source_date="2026-12-05")))
        await quiet.refresh()
        assert await _pending(engine) == set()
        before = await _row(engine, run.sid)

        done = await _sweep(quiet)

        assert done.stamped == 0
        assert (await _row(engine, run.sid))["updated_at"] == before["updated_at"]


# (4)
async def test_a_meta_that_drops_a_model_prices_it_from_the_catalog_again(pm_settings) -> None:
    async with _engine(pm_settings) as engine:
        await _switch(engine, True)
        both = {_META_MODEL: _META_RATES, _CAT_MODEL: _META_RATES}
        await _seed(engine, "drop", both, models=(_META_MODEL, _CAT_MODEL), cost=_seed_usd(_META_RATES))
        async with engine.acquire() as conn:
            await conn.execute("UPDATE session_dims SET priced_meta_key = price_meta_key WHERE session_id = 'drop'")
            await _set_meta(conn, "drop", {_META_MODEL: _META_RATES})

        await _sweep(_refresher(engine))

        day = await _day(engine, "drop")
        assert day[_META_MODEL][0] == pytest.approx(_seed_usd(_META_RATES), abs=_TOL)
        assert day[_CAT_MODEL][0] == pytest.approx(_seed_usd(_CAT_RATES), abs=_TOL)
        row = await _row(engine, "drop")
        assert row["priced_meta_key"] == row["price_meta_key"]


# (5)
async def test_a_meta_written_while_the_sweep_runs_keeps_the_session_pending(pm_settings, probe) -> None:
    async with _engine(pm_settings) as engine:
        await _switch(engine, True)
        await _seed(engine, "race", {_META_MODEL: _META_RATES})
        writers: list[asyncio.Task] = []

        async def write_k2() -> None:
            other = await asyncpg.connect(_LOCAL_PG_URL, server_settings={"search_path": pm_settings.schema})
            try:
                await _set_meta(other, "race", {_META_MODEL: _META2_RATES})
            finally:
                await other.close()

        async def before_stamp(conn, stage, ids) -> None:
            if stage == "stamp" and not writers:
                writers.append(asyncio.create_task(write_k2()))
                await asyncio.sleep(0.3)  # it commits now, or waits for the sweep's row lock

        probe(before_stamp)
        await _sweep(_refresher(engine))
        await writers[0]
        assert await _pending(engine) == {"race"}

        probe(None)
        done = await _sweep(_refresher(engine))

        row = await _row(engine, "race")
        assert done.stamped == 1 and row["priced_meta_key"] == row["price_meta_key"]
        assert (await _day(engine, "race"))[_META_MODEL][0] == pytest.approx(_seed_usd(_META2_RATES), abs=_TOL)


# (8d)
async def test_a_meta_written_between_the_read_and_the_stamp_misses_the_compare_and_set(pm_settings, probe) -> None:
    async with _engine(pm_settings) as engine:
        await _switch(engine, True)
        await _seed(engine, "cas", {_META_MODEL: _META_RATES})
        k1 = (await _row(engine, "cas"))["price_meta_key"]

        async def after_read(conn, stage, ids) -> None:
            if stage == "read":
                other = await asyncpg.connect(_LOCAL_PG_URL, server_settings={"search_path": pm_settings.schema})
                try:
                    await _set_meta(other, "cas", {_META_MODEL: _META2_RATES})
                finally:
                    await other.close()

        probe(after_read)
        done = await _sweep(_refresher(engine))

        row = await _row(engine, "cas")
        assert done.stamped == 0
        assert row["priced_meta_key"] is None and row["price_meta_key"] != k1
        assert await _pending(engine) == {"cas"}
        probe(None)
        assert (await _sweep(_refresher(engine))).stamped == 1
        assert (await _row(engine, "cas"))["priced_meta_key"] == row["price_meta_key"]


# (6)
async def test_one_poisoned_session_is_isolated_and_a_new_meta_puts_it_back(pm_settings, probe) -> None:
    async with _engine(pm_settings) as engine:
        await _switch(engine, True)
        sids = [f"iso-{i:02d}" for i in range(10)]
        for sid in sids:
            await _seed(engine, sid, {_META_MODEL: _META_RATES})

        async def poison(conn, stage, ids) -> None:
            if stage == "read" and "iso-04" in ids:
                await conn.execute("SELECT 1 / 0")

        probe(poison)
        done = await _sweep(_refresher(engine))

        assert done.stamped == 9 and done.failed == {"error": 1}
        bad = await _row(engine, "iso-04")
        assert bad["priced_meta_key"] is None and bad["price_meta_failed_key"] == bad["price_meta_key"]
        for sid in sids:
            if sid != "iso-04":
                row = await _row(engine, sid)
                assert row["priced_meta_key"] == row["price_meta_key"], sid
        assert await _pending(engine) == set()
        async with engine.acquire() as conn:
            await _set_meta(conn, "iso-04", {_META_MODEL: _META2_RATES})
        assert await _pending(engine) == {"iso-04"}


# (7)
async def test_a_lock_timeout_leaves_the_unit_pending_and_marks_nobody(pm_settings) -> None:
    async with _engine(pm_settings) as engine:
        await _switch(engine, True)
        for sid in ("lk-1", "lk-2", "lk-3"):
            await _seed(engine, sid, {_META_MODEL: _META_RATES})
        holder = await asyncpg.connect(_LOCAL_PG_URL, server_settings={"search_path": pm_settings.schema})
        try:
            tx = holder.transaction()
            await tx.start()
            await holder.execute("SELECT 1 FROM session_dims WHERE session_id = 'lk-2' FOR UPDATE")
            done = await _sweep(_refresher(engine, meta_lock_timeout_ms=200))
            await tx.rollback()
        finally:
            await holder.close()

        assert done.stamped == 0 and done.failed == {} and done.transient == 1
        for sid in ("lk-1", "lk-2", "lk-3"):
            row = await _row(engine, sid)
            assert row["priced_meta_key"] is None and row["price_meta_failed_key"] is None, sid
        assert await _pending(engine) == {"lk-1", "lk-2", "lk-3"}


# (8)
async def test_the_switch_is_off_by_default_and_nothing_is_stamped(pm_settings) -> None:
    async with _engine(pm_settings) as engine:
        await _seed(engine, "off", {_META_MODEL: _META_RATES})

        done = await _sweep(_refresher(engine))

        assert done.stamped == 0
        assert (await _row(engine, "off"))["priced_meta_key"] is None
        assert (await _day(engine, "off"))[_META_MODEL][0] == pytest.approx(_seed_usd(_CAT_RATES), abs=_TOL)


async def _until_gone(conn: asyncpg.Connection, name: str) -> None:
    for _ in range(50):  # the server drops a closed connection from its activity view a moment later
        if not await conn.fetchval("SELECT count(*) FROM pg_stat_activity WHERE application_name = $1", name):
            return
        await asyncio.sleep(0.1)


async def test_the_auto_enable_waits_for_every_older_code_generation(pm_settings) -> None:
    assert f"{LEGACY_APPLICATION_NAME}/g3" == APPLICATION_NAME
    previous = f"{LEGACY_APPLICATION_NAME}/sort-keys"
    async with _engine(pm_settings) as engine, engine.acquire() as conn:
        assert await conn.fetchval("SHOW application_name") == APPLICATION_NAME
        old_pod = await asyncpg.connect(_LOCAL_PG_URL, server_settings={"application_name": previous})
        try:
            assert await keys.older_code_connected(conn)
            assert not await switch.auto_enable_price_meta(conn)
            assert not await conn.fetchval("SELECT price_meta_enabled FROM session_sort_keys_control")
        finally:
            await old_pod.close()
        await _until_gone(conn, previous)
        await _until_gone(conn, LEGACY_APPLICATION_NAME)
        assert await switch.auto_enable_price_meta(conn)
        assert await conn.fetchval("SELECT price_meta_enabled FROM session_sort_keys_control")


async def test_disable_price_meta_reprices_stamped_pending_and_failed_sessions_from_the_catalog(
    pm_settings,
) -> None:
    async with _engine(pm_settings) as engine:
        await _switch(engine, True)
        meta = {_META_MODEL: _META_RATES}
        await _seed(engine, "d-stamped", meta, cost=_seed_usd(_META_RATES))
        await _seed(engine, "d-pending", meta, cost=_seed_usd(_META_RATES))
        await _seed(engine, "d-plain", None)
        refresher = _refresher(engine)
        assert (await _sweep(refresher)).stamped == 2  # d-plain had nothing pending: it stays out
        async with engine.acquire() as conn:
            await conn.execute("UPDATE session_dims SET priced_meta_key = NULL WHERE session_id = 'd-pending'")
        await _seed(engine, "d-failed", meta, cost=_seed_usd(_META_RATES))
        async with engine.acquire() as conn:
            await conn.execute(
                "UPDATE session_dims SET price_meta_failed_key = price_meta_key WHERE session_id = 'd-failed'"
            )

        args = sort_keys_cli._parser().parse_args(["disable-price-meta", "--batch", "2"])
        outcome = await sort_keys_cli.run(engine, args)

        assert outcome.startswith("disable-price-meta: 3 sessions marked"), outcome
        assert "3 pending" in outcome, outcome
        async with engine.acquire() as conn:
            control = await conn.fetchrow("SELECT * FROM session_sort_keys_control")
        assert control["price_meta_operator_disabled"] and not control["price_meta_enabled"]
        done = await _sweep(refresher)

        assert done.stamped == 3
        for sid in ("d-stamped", "d-pending", "d-failed"):
            row = await _row(engine, sid)
            assert row["priced_meta_key"] is None and row["price_meta_failed_key"] is None, sid
            assert (await _day(engine, sid))[_META_MODEL][0] == pytest.approx(_seed_usd(_CAT_RATES), abs=_TOL), sid
        assert await _pending(engine, off=True) == set()
        assert (await _sweep(refresher)).stamped == 0
        async with engine.acquire() as conn:
            assert not await switch.auto_enable_price_meta(conn)  # the operator's disable wins
        enabled = await sort_keys_cli.run(engine, sort_keys_cli._parser().parse_args(["enable-price-meta"]))
        assert enabled.startswith("enable-price-meta: 0 sessions marked"), enabled


# (8b) + the B2 deferral
async def test_a_session_without_a_meta_marked_for_reprice_is_priced_by_the_chain_and_stamped_null(
    pm_settings, probe
) -> None:
    async with _engine(pm_settings) as engine:
        await _seed(engine, "chain", None, models=(_NO_1H_MODEL,), cost=0.0, cache_1h=1_000, status="partial")
        await _seed(engine, "chain-bad", None, models=(_NO_1H_MODEL,), cost=0.0, cache_1h=1_000, status="partial")
        async with engine.acquire() as conn:
            assert (await switch.mark_partial_reprice(conn)).marked == 2
        assert await _pending(engine, off=True) == {"chain", "chain-bad"}

        async def poison(conn, stage, ids) -> None:
            if stage == "read" and "chain-bad" in ids:
                await conn.execute("SELECT 1 / 0")

        probe(poison)
        done = await _sweep(_refresher(engine))  # the switch is off: the '!reprice' part of the queue

        assert done.stamped == 1 and done.failed == {"error": 1}
        cost, status = (await _day(engine, "chain"))[_NO_1H_MODEL]
        assert cost == pytest.approx(1_000 * _CAT_RATES["cache_write"], abs=_TOL)
        assert status == "partial"
        good, bad = await _row(engine, "chain"), await _row(engine, "chain-bad")
        assert good["priced_meta_key"] is None and good["price_meta_failed_key"] is None
        # failed in the catalog-only mode: out of the switch-off queue, but not out of the switch-on one (CR-007)
        assert bad["price_meta_failed_key"] == switch.OFF_FAILED_PREFIX
        assert await _pending(engine, off=True) == set() and await _pending(engine) == {"chain-bad"}
        probe(None)
        assert (await _sweep(_refresher(engine))).stamped == 0


async def test_a_switch_off_failure_does_not_keep_a_meta_session_from_its_meta_once_the_switch_turns_on(
    pm_settings, probe
) -> None:
    async with _engine(pm_settings) as engine:
        await _seed(engine, "off-bad", {_META_MODEL: _META_RATES}, priced_key=switch.REPRICE_MARK)

        async def poison(conn, stage, ids) -> None:
            if stage == "read" and "off-bad" in ids:
                await conn.execute("SELECT 1 / 0")

        probe(poison)
        assert (await _sweep(_refresher(engine))).failed == {"error": 1}  # the switch is off: the catalog re-price
        assert await _pending(engine, off=True) == set()
        probe(None)

        await _switch(engine, True)
        assert await _pending(engine) == {"off-bad"}
        assert (await _sweep(_refresher(engine))).stamped == 1
        row = await _row(engine, "off-bad")
        assert row["priced_meta_key"] == row["price_meta_key"] and row["price_meta_failed_key"] is None
        assert (await _day(engine, "off-bad"))[_META_MODEL][0] == pytest.approx(_seed_usd(_META_RATES), abs=_TOL)


async def test_a_switch_turned_off_between_the_read_and_the_stamp_misses_the_compare_and_set(
    pm_settings, probe
) -> None:
    async with _engine(pm_settings) as engine:
        await _switch(engine, True)
        await _seed(engine, "flip", {_META_MODEL: _META_RATES})

        async def turn_off(conn, stage, ids) -> None:
            if stage == "stamp":
                async with engine.acquire() as other:  # the operator's revert commits meanwhile
                    await other.execute(
                        "UPDATE session_sort_keys_control SET price_meta_enabled = false, "
                        "price_meta_operator_disabled = true"
                    )

        probe(turn_off)
        done = await _sweep(_refresher(engine))

        assert done.stamped == 0
        assert (await _row(engine, "flip"))["priced_meta_key"] is None  # no meta cost stamped past the revert


# (8c)
async def test_a_meta_far_below_the_catalog_is_failed_as_bounded_not_stamped(pm_settings) -> None:
    async with _engine(pm_settings) as engine:
        await _switch(engine, True)
        await _seed(engine, "bound", {_META_MODEL: {**_CAT_RATES, "input": _CAT_RATES["input"] / 100}})

        done = await _sweep(_refresher(engine))

        row = await _row(engine, "bound")
        assert done.stamped == 0 and done.failed == {"bounded": 1}
        assert row["priced_meta_key"] is None and row["price_meta_failed_key"] == row["price_meta_key"]
        assert (await _day(engine, "bound"))[_META_MODEL][0] == pytest.approx(_seed_usd(_CAT_RATES), abs=_TOL)


# (8e)
async def test_a_unit_over_the_statement_timeout_is_halved_and_only_the_slow_session_fails(pm_settings, probe) -> None:
    async with _engine(pm_settings) as engine:
        await _switch(engine, True)
        sids = ["to-1", "to-2", "to-3", "to-4"]
        for sid in sids:
            await _seed(engine, sid, {_META_MODEL: _META_RATES})

        async def slow(conn, stage, ids) -> None:
            if stage == "read" and (len(ids) > 2 or "to-3" in ids):
                await conn.execute("SELECT pg_sleep(1)")

        probe(slow)
        done = await _sweep(_refresher(engine, meta_statement_timeout_ms=200))

        assert done.stamped == 3 and done.failed == {"timeout": 1}
        assert (await _row(engine, "to-3"))["price_meta_failed_key"] is not None
        for sid in ("to-1", "to-2", "to-4"):
            row = await _row(engine, sid)
            assert row["priced_meta_key"] == row["price_meta_key"], sid


# (9)
async def test_a_backlog_larger_than_one_budget_is_worked_over_several_cycles(pm_settings, probe) -> None:
    async with _engine(pm_settings) as engine:
        await _switch(engine, True)
        sids = [f"bl-{i}" for i in range(6)]
        for sid in sids:
            await _seed(engine, sid, {_META_MODEL: _META_RATES})

        async def slow(conn, stage, ids) -> None:
            if stage == "read":
                await asyncio.sleep(0.15)

        probe(slow)
        refresher = _refresher(engine)
        first = await _sweep(refresher, budget_s=0.2, batch_size=1)
        assert 0 < first.stamped < len(sids)
        cycles = 1
        while await _pending(engine) and cycles < 20:
            await _sweep(refresher, budget_s=0.2, batch_size=1)
            cycles += 1
        assert await _pending(engine) == set()
        assert cycles > 1


async def test_the_refresh_runs_the_sweep_after_its_own_transaction(pm_settings) -> None:
    async with _engine(pm_settings) as engine:
        await _switch(engine, True)
        await _seed(engine, "wired", {_META_MODEL: _META_RATES})

        await _refresher(engine).refresh()

        row = await _row(engine, "wired")
        assert row["priced_meta_key"] == row["price_meta_key"]
