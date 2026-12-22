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

from dataclasses import replace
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

# with a cache-read rate, for the stored cache-read cost (EPMCDME-18941)
C0 = {SONNET: ModelRates(model=SONNET, input=3e-06, output=1.5e-05, cache_read=3e-07)}
C1 = {SONNET: ModelRates(model=SONNET, input=6e-06, output=3e-05, cache_read=6e-07)}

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
            "priced_cost_usd, price_status, priced_cache_read_cost_usd FROM session_usage WHERE session_id = $1 ORDER BY day, model",
            run.sid,
        )
    return [tuple(r.values()) for r in rows]


async def group_rows(run: _Run) -> list[tuple]:
    async with run.engine.acquire() as conn:
        rows = await conn.fetch(
            "SELECT model_name, input_tokens, priced_cost_usd, price_status, xmin::text, priced_cache_read_cost_usd "
            "FROM session_model_groups "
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


def _money(value) -> float | None:
    return None if value is None else float(value)


@pytest.mark.asyncio
async def test_the_refresher_stores_the_cache_read_cost_of_a_day_row_and_a_group_at_the_cost_rates(
    schema_settings,  # noqa: F811
) -> None:
    async with _run(schema_settings) as run:
        await run.ingest(
            run.summary(10),
            seed_usage(run, 5, cache_read_tokens=2000),
            seed_usage(run, 6, HAIKU, cache_read_tokens=500),  # no rates for HAIKU: unpriced
        )
        await refresh(run, "v0", C0)
        days, groups = await day_rows(run), await group_rows(run)

        read = 2000 * C0[SONNET].cache_read
        (day,) = [r for r in days if r[1] == SONNET]
        assert _money(day[11]) == pytest.approx(read)
        assert _money(day[9]) == pytest.approx(priced(C0, SONNET, 1000, 100) + read)  # same rates as the cost
        (group,) = [g for g in groups if g[0] == SONNET]
        assert _money(group[5]) == pytest.approx(read) and group[3] == "priced"
        assert _money(group[2]) == pytest.approx(priced(C0, SONNET, 1000, 100) + read)

        (unpriced_day,) = [r for r in days if r[1] == HAIKU]
        (unpriced_group,) = [g for g in groups if g[0] == HAIKU]
        assert (unpriced_day[9], unpriced_day[10], unpriced_day[11]) == (None, "unpriced", None)
        assert (unpriced_group[2], unpriced_group[3], unpriced_group[5]) == (None, "unpriced", None)

        # frozen like the cost: a catalog change and a recompute with unchanged tokens keep it
        await recompute(run, "v1", C1, DAY_1)
        assert await day_rows(run) == days and await group_rows(run) == groups


@pytest.mark.asyncio
async def test_a_legacy_row_without_a_stored_cache_read_cost_keeps_it_null_while_its_tokens_are_unchanged(
    schema_settings,  # noqa: F811
) -> None:
    async with _run(schema_settings) as run:
        await run.ingest(run.summary(10), seed_usage(run, 5, cache_read_tokens=2000))
        await refresh(run, "v0", C0)
        async with run.engine.acquire() as conn:  # a row stored before the column existed: status set, read NULL
            await conn.execute(
                "UPDATE session_usage SET priced_cache_read_cost_usd = NULL WHERE session_id = $1", run.sid
            )
            await conn.execute(
                "UPDATE session_model_groups SET priced_cache_read_cost_usd = NULL WHERE session_id = $1", run.sid
            )
        days_before, groups_before = await day_rows(run), await group_rows(run)
        assert day_cost(days_before, SONNET, DAY_1)[1] == "priced" and group_cost(groups_before, SONNET)[1] == "priced"

        await recompute(run, "v1", C1, DAY_1)
        async with run.engine.acquire() as conn:
            await pending(run)
            await backfill_model_groups(conn, _rates_for(C1), "v1", 100)

        days, groups = await day_rows(run), await group_rows(run)
        assert [r[11] for r in days] == [None] and [g[5] for g in groups] == [None]
        assert days == days_before  # cost and status kept too
        assert [g[:4] for g in groups] == [g[:4] for g in groups_before]


@pytest.mark.asyncio
async def test_a_model_the_refresher_catalog_does_not_know_is_stored_unpriced_without_a_catch_up(
    schema_settings,  # noqa: F811
) -> None:
    """The QA case on Preview (EPMCDME-18941), without the catch-up: a model added to LiteLLM after the refresher's pod
    loaded its catalog is stored unpriced, which a request prices live, so its cost drops to 0 when the model goes."""
    async with _run(schema_settings) as run:
        await run.ingest(run.summary(10), seed_usage(run, 5))
        await refresh(run, "v0", {})

        assert group_cost(await group_rows(run), SONNET) == (None, "unpriced")
        assert day_cost(await day_rows(run), SONNET, DAY_1) == (None, "unpriced")


@pytest.mark.asyncio
async def test_a_model_the_catalog_learns_on_the_catch_up_is_stored_priced_and_stays_when_the_model_goes(
    schema_settings,  # noqa: F811
) -> None:
    """EPMCDME-18941: after the batch, in the same refresh, the repair hands the catch-up the names the batch priced
    nothing for; the catch-up fetches rates for them, outside any transaction, and the repair prices the rows, so a
    model added to LiteLLM after the pod started is priced and frozen like any other."""
    async with _run(schema_settings) as run:
        await run.ingest(run.summary(10), seed_usage(run, 5))
        table: dict[str, ModelRates] = {}  # the refresher's catalog does not know SONNET yet
        asked: list[list[str]] = []

        async def catch_up(names) -> list[str]:
            asked.append(list(names))
            table.update(C0)  # the fetch prices the model
            return [SONNET]

        refresher = RollupRefresher(run.engine, batch_size=100)
        refresher.set_rates(lambda: "v0", _rates_for(table), catch_up=catch_up)
        await refresher.refresh()

        assert any(SONNET in names for names in asked)
        stored = priced(C0, SONNET, 1000, 100)
        assert group_cost(await group_rows(run), SONNET) == (pytest.approx(stored), "priced")
        assert day_cost(await day_rows(run), SONNET, DAY_1) == (pytest.approx(stored), "priced")

        table.clear()  # the model is removed from the catalog
        await recompute(run, "v1", table, DAY_1)

        assert group_cost(await group_rows(run), SONNET) == (pytest.approx(stored), "priced")
        assert day_cost(await day_rows(run), SONNET, DAY_1) == (pytest.approx(stored), "priced")


@pytest.mark.asyncio
async def test_a_stored_unpriced_group_is_repaired_once_its_model_resolves_and_a_priced_one_stays_frozen(
    schema_settings,  # noqa: F811
) -> None:
    """EPMCDME-18941: a session stored `unpriced` before its model was known (a skipped or failed catch-up, or data
    written before the catch-up) is priced by the repair once the model resolves, and stays when the model goes; the
    `priced` group next to it keeps its frozen cost, though its rate changed meanwhile."""
    async with _run(schema_settings) as run:
        await run.ingest(run.summary(10), seed_usage(run, 5), seed_usage(run, 6, model=HAIKU))
        await refresh(run, "v0", {HAIKU: P0[HAIKU]})  # SONNET unknown, nothing to catch it up
        assert group_cost(await group_rows(run), SONNET) == (None, "unpriced")
        haiku = group_cost(await group_rows(run), HAIKU)
        assert haiku == (pytest.approx(priced(P0, HAIKU, 1000, 100)), "priced")

        table = {HAIKU: P1[HAIKU]}  # HAIKU's rate changed; SONNET is still unknown until the catch-up
        asked: list[list[str]] = []

        async def catch_up(names) -> list[str]:
            asked.append(list(names))
            table[SONNET] = P0[SONNET]
            return [SONNET]

        refresher = RollupRefresher(run.engine, batch_size=100)  # a new process: it reads the stored unpriced names
        refresher.set_rates(lambda: "v0", _rates_for(table), catch_up=catch_up)
        await refresher.refresh()  # nothing queued: only the repair runs

        assert [SONNET] in asked
        stored = priced(P0, SONNET, 1000, 100)
        assert group_cost(await group_rows(run), SONNET) == (pytest.approx(stored), "priced")
        assert day_cost(await day_rows(run), SONNET, DAY_1) == (pytest.approx(stored), "priced")
        assert group_cost(await group_rows(run), HAIKU) == haiku  # frozen at P0
        assert refresher.unpriced_repair.pending == {}

        table.clear()  # both models are removed from the catalog
        await recompute(run, "v1", table, DAY_1)

        assert group_cost(await group_rows(run), SONNET) == (pytest.approx(stored), "priced")
        assert group_cost(await group_rows(run), HAIKU) == haiku


@pytest.mark.asyncio
async def test_an_earlier_unpriced_day_is_priced_with_its_group_and_a_priced_day_stays_frozen(
    schema_settings,  # noqa: F811
) -> None:
    """EPMCDME-18941: day 1 is stored unpriced, then the pod restarts with a catalog that knows the model and the
    session gets tokens on day 2. The batch prices the whole group, so the repair finds nothing: the batch itself
    prices day 1 too. Day 2 keeps its price when the rate changes later."""
    async with _run(schema_settings) as run:
        await run.ingest(run.summary(10), seed_usage(run, 5, cache_read_tokens=2000))
        await refresh(run, "v0", {})
        assert day_cost(await day_rows(run), SONNET, DAY_1) == (None, "unpriced")

        await run.ingest(seed_usage(run, _NEXT_DAY_MINUTES + 5))
        await refresh(run, "v1", C0)

        rows = await day_rows(run)
        day_1, day_2 = priced(C0, SONNET, 1000, 100) + 2000 * 3e-07, priced(C0, SONNET, 1000, 100)
        assert day_cost(rows, SONNET, DAY_1) == (pytest.approx(day_1), "priced")
        assert day_cost(rows, SONNET, DAY_2) == (pytest.approx(day_2), "priced")
        assert [float(r[11]) for r in rows] == [pytest.approx(2000 * 3e-07), 0.0]  # the cache-read part
        assert group_cost(await group_rows(run), SONNET) == (pytest.approx(day_1 + day_2), "priced")


@pytest.mark.asyncio
async def test_the_repair_leaves_a_priced_day_of_the_same_model_frozen_and_moves_updated_at(
    schema_settings,  # noqa: F811
) -> None:
    async with _run(schema_settings) as run:
        await run.ingest(
            run.summary(10),
            seed_usage(run, 5, cache_read_tokens=2000),
            seed_usage(run, _NEXT_DAY_MINUTES + 5, cache_read_tokens=2000),
        )
        await refresh(run, "v0", C0)
        async with run.engine.acquire() as conn:  # day 1 and the group as a pod that did not know the model left them
            unset = "SET priced_cost_usd = NULL, price_status = 'unpriced', priced_cache_read_cost_usd = NULL"
            await conn.execute(f"UPDATE session_usage {unset} WHERE session_id = $1 AND day = $2", run.sid, DAY_1)
            await conn.execute(f"UPDATE session_model_groups {unset} WHERE session_id = $1", run.sid)
            await conn.execute(
                "UPDATE session_dims SET updated_at = now() - interval '1 day' WHERE session_id = $1", run.sid
            )

        await refresh(run, "v0", C1)  # nothing queued: only the repair runs, at a doubled rate

        rows = await day_rows(run)
        cost_0 = priced(C0, SONNET, 1000, 100) + 2000 * 3e-07
        assert day_cost(rows, SONNET, DAY_1) == (pytest.approx(2 * cost_0), "priced")
        assert day_cost(rows, SONNET, DAY_2) == (pytest.approx(cost_0), "priced")  # frozen
        assert [float(r[11]) for r in rows] == [pytest.approx(2000 * 6e-07), pytest.approx(2000 * 3e-07)]
        assert group_cost(await group_rows(run), SONNET) == (pytest.approx(4 * cost_0), "priced")
        async with run.engine.acquire() as conn:
            assert await conn.fetchval(
                "SELECT updated_at > now() - interval '1 hour' FROM session_dims WHERE session_id = $1", run.sid
            )


@pytest.mark.asyncio
async def test_a_fetched_rate_prices_the_stored_costs_but_not_the_cost_key(schema_settings) -> None:  # noqa: F811
    """EPMCDME-18941: the key carries the catalog's version, so it must equal the key a reader computes with the
    catalog alone: SONNET, known to the fetch only, counts 0 in it, HAIKU its catalog cost."""
    async with _run(schema_settings) as run:
        await run.ingest(run.summary(10), seed_usage(run, 5), seed_usage(run, 6, HAIKU))
        table = {HAIKU: P0[HAIKU], SONNET: replace(P0[SONNET], fetched=True)}
        await refresh(run, "v0", table)

        assert group_cost(await group_rows(run), SONNET) == (pytest.approx(priced(P0, SONNET, 1000, 100)), "priced")
        assert day_cost(await day_rows(run), SONNET, DAY_1)[1] == "priced"
        async with run.engine.acquire() as conn:
            key = await conn.fetchval("SELECT cost_key FROM session_dims WHERE session_id = $1", run.sid)
        assert float(key) == pytest.approx(priced(P0, HAIKU, 1000, 100))
