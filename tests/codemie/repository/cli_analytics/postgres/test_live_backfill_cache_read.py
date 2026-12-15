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

"""Live-Postgres proof of `sort_keys_cli backfill-cache-read` (EPMCDME-18941): a legacy stored row (a stored cost and
no stored cache-read) is filled once at the current effective rates, capped at its stored cost, and then stays put
under any catalog; nothing else of the row or its session changes.

Runs on a throwaway schema built by the real migration chain (the `schema_settings` fixture of `test_live_price_meta`).
Skipped when `TEST_LOCAL_PG_URL` is not set or the database is unreachable."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from codemie.repository.cli_analytics.ports import ModelRates
from codemie.repository.cli_analytics.postgres import sort_keys_cli
from codemie.repository.cli_analytics.postgres.cache_read_backfill import CacheReadBackfillRun, backfill_cache_read
from codemie.repository.cli_analytics.postgres.reader import PostgresCliAnalyticsReader
from tests.codemie.repository.cli_analytics.postgres.test_live_price_meta import (  # noqa: F401 - the fixture
    _LOCAL_PG_URL,
    _T0,
    _Run,
    _run,
    schema_settings,
)
from tests.codemie.repository.cli_analytics.postgres.test_live_stored_cache_read import (
    _DOUBLED,
    _RATES,
    _STORED_READ,
    _STORED_TOTAL,
    _TOL,
    SONNET,
    _read,
    _stored_session,
)

pytestmark = [
    pytest.mark.skipif(not _LOCAL_PG_URL, reason="TEST_LOCAL_PG_URL is not set: no database to run against"),
    pytest.mark.asyncio,
]


def _rates_for(rates: tuple[float, ...] | None):
    table = {} if rates is None else {SONNET: ModelRates(SONNET, *rates)}
    return lambda names: {n: table[n] for n in names if n in table}


async def _legacy(run: _Run) -> None:
    """Forget the stored cache-read of the session, as a row stored before the column existed."""
    async with run.engine.acquire() as conn:
        for table in ("session_model_groups", "session_usage"):
            await conn.execute(
                f"UPDATE {table} SET priced_cache_read_cost_usd = NULL WHERE session_id = $1",  # noqa: S608 - a constant
                run.sid,
            )


async def _state(run: _Run) -> dict[str, Any]:
    async with run.engine.acquire() as conn:
        groups = await conn.fetch(
            "SELECT model_name, priced_cost_usd, price_status, priced_cache_read_cost_usd "
            "FROM session_model_groups WHERE session_id = $1 ORDER BY model_name",
            run.sid,
        )
        days = await conn.fetch(
            "SELECT day, model, priced_cost_usd, price_status, priced_cache_read_cost_usd "
            "FROM session_usage WHERE session_id = $1 ORDER BY day, model",
            run.sid,
        )
        dims = await conn.fetchrow(
            "SELECT priced_meta_key, price_meta_failed_key, rates_version FROM session_dims WHERE session_id = $1",
            run.sid,
        )
        touched = await conn.fetchval("SELECT touched FROM user_rollup_day_state WHERE start_day = $1", _T0.date())
    return {
        "groups": [tuple(r.values()) for r in groups],
        "days": [tuple(r.values()) for r in days],
        "dims": tuple(dims.values()),
        "touched": touched or 0,
    }


def _reads(state: dict[str, Any]) -> list[float | None]:
    return [None if r[-1] is None else float(r[-1]) for r in (*state["groups"], *state["days"])]


async def test_the_backfill_fills_a_legacy_row_once_and_the_catalog_never_moves_it(schema_settings) -> None:  # noqa: F811
    async with _run(schema_settings) as run:
        await _stored_session(run)
        await _legacy(run)
        before = await _state(run)
        assert _reads(before) == [None, None]

        async with run.engine.acquire() as conn:
            done = await backfill_cache_read(conn, _rates_for(_RATES), CacheReadBackfillRun(batch=10))
        filled = await _state(run)
        assert (done.filled, done.batches) == (2, 1)  # the group and its day row
        assert _reads(filled) == [pytest.approx(_STORED_READ, abs=_TOL)] * 2
        # nothing else of the rows or the session moved; the start day of the session is rebuilt
        assert [r[:-1] for r in filled["groups"]] == [r[:-1] for r in before["groups"]]
        assert [r[:-1] for r in filled["days"]] == [r[:-1] for r in before["days"]]
        assert filled["dims"] == before["dims"] and filled["dims"][0] != "!reprice"
        assert filled["touched"] == before["touched"] + 1

        for rates in (_DOUBLED, None):
            async with run.engine.acquire() as conn:
                again = await backfill_cache_read(conn, _rates_for(rates), CacheReadBackfillRun(batch=10))
            assert again.filled == 0
            assert await _state(run) == filled
            got = await _read(PostgresCliAnalyticsReader(run.engine), run.sid, rates)
            assert got["grouped_read"] == pytest.approx(_STORED_READ, abs=_TOL)
            assert got["python_read"] == pytest.approx(_STORED_READ, abs=_TOL)
            assert got["grouped_total"] == pytest.approx(_STORED_TOTAL, abs=_TOL)


async def test_the_fill_is_capped_at_the_stored_cost(schema_settings) -> None:  # noqa: F811
    async with _run(schema_settings) as run:
        await _stored_session(run)
        await _legacy(run)
        async with run.engine.acquire() as conn:
            for table in ("session_model_groups", "session_usage"):
                await conn.execute(
                    f"UPDATE {table} SET priced_cost_usd = 0.01 WHERE session_id = $1",  # noqa: S608 - a constant
                    run.sid,
                )
            await backfill_cache_read(conn, _rates_for(_DOUBLED), CacheReadBackfillRun(batch=10))
        assert _reads(await _state(run)) == [pytest.approx(0.01, abs=_TOL)] * 2


async def test_a_row_the_current_catalog_cannot_price_and_an_unpriced_row_stay_null(schema_settings) -> None:  # noqa: F811
    async with _run(schema_settings) as run:
        await _stored_session(run)
        await _legacy(run)
        async with run.engine.acquire() as conn:
            done = await backfill_cache_read(conn, _rates_for(None), CacheReadBackfillRun(batch=10))
            assert done.filled == 0  # no rate today: left to the live, capped read rather than filled at the cost
            await conn.execute(
                "UPDATE session_model_groups SET priced_cost_usd = NULL, price_status = 'unpriced' "
                "WHERE session_id = $1",
                run.sid,
            )
            done = await backfill_cache_read(conn, _rates_for(_RATES), CacheReadBackfillRun(batch=10))
        assert done.filled == 1  # the day row; the unpriced group is no stored row
        state = await _state(run)
        assert state["groups"][0][1:] == (None, "unpriced", None)
        assert _reads(state)[1] == pytest.approx(_STORED_READ, abs=_TOL)


async def test_a_run_reports_its_last_session_and_the_next_run_starts_after_it(schema_settings) -> None:  # noqa: F811
    # A row the current rates cannot price stays NULL, so every run that starts from the first session walks it again;
    # a run stopped by `max_batches` reports where it stopped and the next one passes that on as `after`.
    async with _run(schema_settings) as run:
        await _stored_session(run)
        await _legacy(run)
        async with run.engine.acquire() as conn:
            first = await backfill_cache_read(conn, _rates_for(None), CacheReadBackfillRun(batch=10, max_batches=1))
            assert (first.filled, first.batches, first.last) == (0, 1, run.sid)
            again = await backfill_cache_read(conn, _rates_for(None), CacheReadBackfillRun(batch=10, max_batches=1))
            assert (again.batches, again.last) == (1, run.sid)  # from the start: the same session again
            resumed = await backfill_cache_read(
                conn, _rates_for(_RATES), CacheReadBackfillRun(batch=10, after=first.last)
            )
            assert (resumed.filled, resumed.batches, resumed.last) == (0, 0, None)  # nothing after it
        assert _reads(await _state(run)) == [None, None]


async def test_a_value_a_writer_stores_while_the_fill_waits_for_the_row_is_kept(schema_settings) -> None:  # noqa: F811
    # The fill picks the legacy rows, then updates them; a writer that stores the row in between (holding its lock)
    # wins: the fill re-tests the legacy rule on the row it updates and leaves the writer's value.
    async with _run(schema_settings) as run:
        await _stored_session(run)
        await _legacy(run)
        async with run.engine.acquire() as writer, run.engine.acquire() as watcher:
            stored = writer.transaction()
            await stored.start()
            await writer.execute(
                "UPDATE session_model_groups SET priced_cache_read_cost_usd = 0.005 WHERE session_id = $1", run.sid
            )

            async def fill() -> Any:
                async with run.engine.acquire() as conn:
                    return await backfill_cache_read(conn, _rates_for(_RATES), CacheReadBackfillRun(batch=10))

            task = asyncio.create_task(fill())
            for _ in range(100):  # until the fill waits for the writer's row lock
                if await watcher.fetchval("SELECT count(*) FROM pg_locks WHERE NOT granted"):
                    break
                await asyncio.sleep(0.05)
            else:
                pytest.fail("the fill never waited for the writer's row lock")
            await stored.commit()
            done = await task

        assert done.filled == 1  # the day row only
        assert _reads(await _state(run)) == [pytest.approx(0.005, abs=_TOL), pytest.approx(_STORED_READ, abs=_TOL)]


async def test_the_command_fills_under_the_maintenance_lock_and_reports(schema_settings) -> None:  # noqa: F811
    async with _run(schema_settings) as run:
        await _stored_session(run)
        await _legacy(run)
        args = sort_keys_cli._parser().parse_args(["backfill-cache-read", "--batch", "1", "--pause-ms", "0"])

        text = await sort_keys_cli.run(run.engine, args, _rates_for(_RATES), lambda: "v1")

        assert text is not None and text.startswith("backfill-cache-read: 2 filled in 1 batches, ")
        assert _reads(await _state(run)) == [pytest.approx(_STORED_READ, abs=_TOL)] * 2
