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

"""Live-Postgres proof that the stored cost is priced once and then frozen (EPMCDME-17196, Stage B).

Runs on a throwaway schema built by the real migration chain and dropped at the end (the `schema_settings` fixture of
`test_live_price_meta`), never on `codemie_analytics`. Skipped when `TEST_LOCAL_PG_URL` is not set or the database is
unreachable.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from codemie.repository.cli_analytics.ports import ModelRates
from codemie.repository.cli_analytics.postgres.rollups import RollupRefresher
from codemie.repository.cli_analytics.postgres.session_sort_keys import (
    backfill_model_groups,
    backfill_session_sort_keys,
    reprice_cost_keys,
)
from tests.codemie.repository.cli_analytics.postgres.test_live_price_meta import (  # noqa: F401 - the fixture
    _LOCAL_PG_URL,
    _T0,
    _Run,
    _run,
    schema_settings,
)

pytestmark = pytest.mark.skipif(not _LOCAL_PG_URL, reason="TEST_LOCAL_PG_URL is not set: no database to run against")

SONNET = "claude-sonnet-4-5"
HAIKU = "claude-haiku-4-5"
DAY_1 = _T0.date()
DAY_2 = DAY_1 + timedelta(days=1)
_NEXT_DAY_MINUTES = 24 * 60

# input, output per token; no cache rates, the seeded requests carry no cache tokens
P0 = {
    SONNET: ModelRates(model=SONNET, input=3e-06, output=1.5e-05),
    HAIKU: ModelRates(model=HAIKU, input=1e-06, output=5e-06),
}
P1 = {
    SONNET: ModelRates(model=SONNET, input=6e-06, output=3e-05),
    HAIKU: ModelRates(model=HAIKU, input=2e-06, output=1e-05),
}

_TOKENS = {
    "input_tokens": 1000,
    "output_tokens": 100,
    "thinking_tokens": 0,
    "cache_read_tokens": 0,
    "cache_creation_5m_tokens": 0,
    "cache_creation_1h_tokens": 0,
}


def priced(rates: dict[str, ModelRates], model: str, input_tokens: int, output_tokens: int) -> float:
    r = rates[model]
    return input_tokens * r.input + output_tokens * r.output


def _rates_for(table: dict[str, ModelRates]):
    return lambda names: {n: table[n] for n in names if n in table}


async def refresh(run: _Run, version: str, table: dict[str, ModelRates]) -> None:
    refresher = RollupRefresher(run.engine, batch_size=100)
    refresher.set_rates(lambda: version, _rates_for(table))
    await refresher.refresh()


async def recompute(run: _Run, version: str, table: dict[str, ModelRates], day: date) -> None:
    """The day's rows are rebuilt from the same raw rows: a recompute with no token change."""
    async with run.engine.acquire() as conn:
        await RollupRefresher(run.engine, batch_size=100).mark_dirty(day, day, conn)
    await refresh(run, version, table)


def seed_usage(run: _Run, minutes: float, model: str = SONNET, **over):
    return run.usage(minutes, model_raw=model, model=model, **{**_TOKENS, **over})


async def day_rows(run: _Run) -> list[tuple]:
    async with run.engine.acquire() as conn:
        rows = await conn.fetch(
            "SELECT day, model, speed, inference_geo, scope_kind, scope_name, agent_id, input_tokens, api_calls, "
            "priced_cost_usd, price_status FROM session_usage WHERE session_id = $1 ORDER BY day, model",
            run.sid,
        )
    return [tuple(r.values()) for r in rows]


async def group_rows(run: _Run) -> list[tuple]:
    async with run.engine.acquire() as conn:
        rows = await conn.fetch(
            "SELECT model_name, input_tokens, priced_cost_usd, price_status, xmin::text FROM session_model_groups "
            "WHERE session_id = $1 ORDER BY model_name",
            run.sid,
        )
    return [tuple(r.values()) for r in rows]


def day_cost(rows: list[tuple], model: str, day: date) -> tuple[float | None, str | None]:
    found = [r for r in rows if r[1] == model and r[0] == day]
    assert len(found) == 1, found
    cost = found[0][9]
    return (None if cost is None else float(cost), found[0][10])


def group_cost(rows: list[tuple], model: str) -> tuple[float | None, str | None]:
    found = [r for r in rows if r[0] == model]
    assert len(found) == 1, found
    cost = found[0][2]
    return (None if cost is None else float(cost), found[0][3])


async def pending(run: _Run) -> None:
    """Un-stamp the session, as a rates change or a deploy would, so the maintenance writers pick it up."""
    async with run.engine.acquire() as conn:
        await conn.execute("UPDATE session_dims SET rates_version = NULL WHERE session_id = $1", run.sid)


@pytest.mark.asyncio
async def test_a_stored_cost_does_not_move_with_the_catalog_the_repricing_the_backfills_or_a_plain_recompute(
    schema_settings,  # noqa: F811
) -> None:
    async with _run(schema_settings) as run:
        await run.ingest(run.summary(10), seed_usage(run, 5), seed_usage(run, 6, HAIKU))
        await refresh(run, "v0", P0)
        days_before, groups_before = await day_rows(run), await group_rows(run)
        assert day_cost(days_before, SONNET, DAY_1) == (pytest.approx(priced(P0, SONNET, 1000, 100)), "priced")
        assert group_cost(groups_before, HAIKU) == (pytest.approx(priced(P0, HAIKU, 1000, 100)), "priced")

        async with run.engine.acquire() as conn:
            await reprice_cost_keys(conn, _rates_for(P1), "v1", 100)
            await pending(run)
            await backfill_session_sort_keys(conn, _rates_for(P1), "v1", 100)
            await pending(run)
            await backfill_model_groups(conn, _rates_for(P1), "v1", 100)
        await recompute(run, "v1", P1, DAY_1)

        assert await day_rows(run) == days_before  # values and statuses
        assert await group_rows(run) == groups_before  # values, statuses and xmin: the rows were never rewritten


@pytest.mark.asyncio
async def test_a_rebuilt_day_row_keeps_its_cost_unless_a_price_token_changed(schema_settings) -> None:  # noqa: F811
    async with _run(schema_settings) as run:
        # unknown speed, geo, scope and agent are stored as '' and join to the old row by plain equality
        blank = {"speed": "", "inference_geo": "", "scope_kind": "", "scope_name": ""}
        await run.ingest(run.summary(10), seed_usage(run, 5, **blank), seed_usage(run, 6, HAIKU, **blank))
        await refresh(run, "v0", P0)
        before = await day_rows(run)
        assert {r[2:7] for r in before} == {("", "", "", "", "")}
        assert day_cost(before, SONNET, DAY_1) == (pytest.approx(priced(P0, SONNET, 1000, 100)), "priced")

        # SONNET: more input tokens, so its price tokens change; HAIKU: only a web-search count changes
        await run.ingest(seed_usage(run, 7, input_tokens=500, **blank))
        async with run.engine.acquire() as conn:
            await conn.execute(
                "UPDATE usage_requests SET web_search_requests = 3 WHERE session_id = $1 AND model = $2",
                run.sid,
                HAIKU,
            )
        await recompute(run, "v1", P1, DAY_1)
        after = await day_rows(run)

        assert day_cost(after, SONNET, DAY_1) == (pytest.approx(priced(P1, SONNET, 1500, 200)), "priced")
        assert day_cost(after, HAIKU, DAY_1) == day_cost(before, HAIKU, DAY_1)  # kept: priced at P0
        assert day_cost(after, HAIKU, DAY_1)[0] == pytest.approx(priced(P0, HAIKU, 1000, 100))


@pytest.mark.asyncio
async def test_the_maintenance_writers_leave_new_groups_null_and_unset_a_changed_one(schema_settings) -> None:  # noqa: F811
    async with _run(schema_settings) as run:
        await run.ingest(run.summary(10), seed_usage(run, 5), seed_usage(run, 6, HAIKU))
        await refresh(run, "v0", P0)
        async with run.engine.acquire() as conn:
            # an existing NULL group: priced groups of HAIKU are cleared, then re-derived unchanged
            await conn.execute(
                "UPDATE session_model_groups SET priced_cost_usd = NULL, price_status = NULL "
                "WHERE session_id = $1 AND model_name = $2",
                run.sid,
                HAIKU,
            )
            # a group created by the backfill: SONNET's row is gone and derived again
            await conn.execute(
                "DELETE FROM session_model_groups WHERE session_id = $1 AND model_name = $2", run.sid, SONNET
            )
            await pending(run)
            await backfill_session_sort_keys(conn, _rates_for(P1), "v1", 100)
        groups = await group_rows(run)
        assert group_cost(groups, SONNET) == (None, None)  # created by a non-flag writer
        assert group_cost(groups, HAIKU) == (None, None)  # unchanged tokens keep the NULL

        # a priced group whose tokens change under a non-flag writer is NULL, not stale and not repriced
        await run.ingest(seed_usage(run, 7, input_tokens=500))
        refresher = RollupRefresher(run.engine, batch_size=100)  # no rates: the rollups change, the groups do not
        await refresher.refresh()
        async with run.engine.acquire() as conn:
            await conn.execute(
                "UPDATE session_model_groups SET priced_cost_usd = 1, price_status = 'priced' "
                "WHERE session_id = $1 AND model_name = $2",
                run.sid,
                SONNET,
            )
            await pending(run)
            await backfill_session_sort_keys(conn, _rates_for(P1), "v1", 100)
        groups = await group_rows(run)
        assert [g[1] for g in groups if g[0] == SONNET] == [1500]  # the tokens moved
        assert group_cost(groups, SONNET) == (None, None)


@pytest.mark.asyncio
async def test_a_day_priced_before_a_catalog_change_and_the_group_priced_after_it_differ(schema_settings) -> None:  # noqa: F811
    async with _run(schema_settings) as run:
        await run.ingest(run.summary(10), seed_usage(run, 5), seed_usage(run, _NEXT_DAY_MINUTES + 5))
        await refresh(run, "v0", P0)
        before = await day_rows(run)
        assert day_cost(before, SONNET, DAY_1)[0] == pytest.approx(priced(P0, SONNET, 1000, 100))
        assert day_cost(before, SONNET, DAY_2)[0] == pytest.approx(priced(P0, SONNET, 1000, 100))

        await run.ingest(seed_usage(run, _NEXT_DAY_MINUTES + 6))  # one more event on the second day, after P0 -> P1
        await refresh(run, "v1", P1)
        days, groups = await day_rows(run), await group_rows(run)

        assert day_cost(days, SONNET, DAY_1) == day_cost(before, SONNET, DAY_1)  # still P0
        assert day_cost(days, SONNET, DAY_2) == (pytest.approx(priced(P1, SONNET, 2000, 200)), "priced")
        assert group_cost(groups, SONNET) == (pytest.approx(priced(P1, SONNET, 3000, 300)), "priced")
