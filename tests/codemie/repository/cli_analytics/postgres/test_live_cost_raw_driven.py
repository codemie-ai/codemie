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

"""Live-Postgres proof of the stored cost on raw-driven data (EPMCDME-17196, Stage B): events through ingest and
`RollupRefresher.refresh()`, a Bedrock route whose day row carries the plain name, and an empty-catalog refresh.

Runs on a throwaway schema (the `schema_settings` fixture of `test_live_price_meta`), never on `codemie_analytics`.
Skipped when `TEST_LOCAL_PG_URL` is not set or the database is unreachable.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from codemie.repository.cli_analytics.ports import ModelRates
from codemie.repository.cli_analytics.postgres.rates_version import EMPTY_RATES_VERSION
from codemie.repository.cli_analytics.postgres.rollups import RollupRefresher
from tests.codemie.repository.cli_analytics.postgres.test_live_cost_frozen import (
    DAY_1,
    HAIKU,
    P0,
    SONNET,
    day_cost,
    day_rows,
    group_cost,
    group_rows,
    priced,
    recompute,
    refresh,
    seed_usage,
)
from tests.codemie.repository.cli_analytics.postgres.test_live_price_meta import (  # noqa: F401 - the fixture
    _LOCAL_PG_URL,
    _T0,
    _run,
    schema_settings,
)

pytestmark = pytest.mark.skipif(not _LOCAL_PG_URL, reason="TEST_LOCAL_PG_URL is not set: no database to run against")

INPUT_ONLY = "model-with-input-rate-only"
UNKNOWN = "model-without-a-catalog-entry"
PLAIN = "claude-opus-4-6"
ROUTE = "bedrock/eu.anthropic.claude-opus-4-6-v1"
RATES = {
    **P0,
    INPUT_ONLY: ModelRates(model=INPUT_ONLY, input=2e-06),
    PLAIN: ModelRates(model=PLAIN, input=5e-06, output=2.5e-05),
    ROUTE: ModelRates(model=ROUTE, input=5.5e-06, output=2.75e-05),
}

_USAGE_ROW = """INSERT INTO usage_requests
    (ts, session_id, request_id, model_raw, model, input_tokens, output_tokens, cache_read_tokens, stop_reason)
    VALUES ($1, $2, $3, $4, $5, 1000, 10, 0, 'end_turn')"""
_API_ROW = """INSERT INTO log_events
    (ts, session_id, event_kind, request_id, model, cost_usd, input_tokens, output_tokens, cache_read_tokens,
     cache_creation_tokens, severity, resource_id, attrs)
    VALUES ($1, $2, 1, $3, $4, 0.5, 1000, 10, 0, 0, 9, 1, '{}'::jsonb)"""


def _number(value: tuple[float | None, str | None]) -> tuple[object, str | None]:
    return (None if value[0] is None else pytest.approx(value[0]), value[1])


@pytest.mark.asyncio
async def test_ingested_events_store_priced_partial_and_unpriced_costs_on_day_and_group_rows(
    schema_settings,  # noqa: F811
) -> None:
    async with _run(schema_settings) as run:
        await run.ingest(
            run.summary(10), seed_usage(run, 5), seed_usage(run, 6, INPUT_ONLY), seed_usage(run, 7, UNKNOWN)
        )
        await refresh(run, "v0", RATES)
        days, groups = await day_rows(run), await group_rows(run)

        expected = {
            SONNET: (priced(RATES, SONNET, 1000, 100), "priced"),
            INPUT_ONLY: (1000 * 2e-06, "partial"),  # the output tokens have no rate: the cost covers the input
            UNKNOWN: (None, "unpriced"),  # no rate at all: NULL, never 0
        }
        for model, value in expected.items():
            assert day_cost(days, model, DAY_1) == _number(value), model
            assert group_cost(groups, model) == _number(value), model


@pytest.mark.asyncio
async def test_a_route_day_row_is_priced_at_its_plain_name_and_the_group_at_the_route(schema_settings) -> None:  # noqa: F811
    async with _run(schema_settings) as run:
        await run.ingest(run.summary(10))
        async with run.engine.acquire() as conn:
            # one request: the transcript names the plain model, the OTel record the LiteLLM route
            await conn.execute(_USAGE_ROW, _T0 + timedelta(minutes=5), run.sid, "route-req", PLAIN, PLAIN)
            await conn.execute(_API_ROW, _T0 + timedelta(minutes=5, seconds=1), run.sid, "route-req", ROUTE)
        await recompute(run, "v0", RATES, DAY_1)
        days, groups = await day_rows(run), await group_rows(run)

        day = day_cost(days, PLAIN, DAY_1)
        group = group_cost(groups, ROUTE)
        assert day[1] == "priced" and group[1] == "priced"  # the plain name has rates: not unpriced
        assert day[0] == pytest.approx(1000 * 5e-06 + 10 * 2.5e-05, abs=1e-9)
        assert group[0] == pytest.approx(1000 * 5.5e-06 + 10 * 2.75e-05, abs=1e-9)
        assert group[0] - day[0] == pytest.approx(1000 * (5.5e-06 - 5e-06) + 10 * (2.75e-05 - 2.5e-05), abs=1e-9)


@pytest.mark.asyncio
async def test_an_empty_catalog_refresh_leaves_a_changed_row_null_and_keeps_the_identical_rows(
    schema_settings,  # noqa: F811
) -> None:
    async with _run(schema_settings) as run:
        await run.ingest(run.summary(10), seed_usage(run, 5), seed_usage(run, 6, HAIKU))
        await refresh(run, "v0", RATES)
        before = await day_rows(run)

        await run.ingest(seed_usage(run, 7, input_tokens=500))  # SONNET changes, HAIKU does not
        refresher = RollupRefresher(run.engine, batch_size=100)
        refresher.set_rates(lambda: EMPTY_RATES_VERSION, lambda names: {})
        await refresher.refresh()  # no raise
        after = await day_rows(run)

        assert day_cost(after, SONNET, DAY_1) == (None, None)  # changed: NULL, priced live as before
        assert day_cost(after, HAIKU, DAY_1) == day_cost(before, HAIKU, DAY_1)  # identical: its cost is kept
        assert day_cost(after, HAIKU, DAY_1)[1] == "priced"


# --- AC7 (b) and (c) on stored rows, AC4 day-vs-group agreement ------------------------------------------------------

_TOKEN_COLUMNS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
    "cache_creation_5m_tokens",
    "cache_creation_1h_tokens",
)
_RATE_ORDER = (
    "rate_models",
    "rate_input",
    "rate_output",
    "rate_cache_read",
    "rate_cache_write",
    "rate_cache_write_1h",
    "price_meta_enabled",  # the price meta switch and bound of the effective rates (`session_rates.meta_params`)
    "meta_rate_ratio",
)
_CACHE_RATES = {
    "m": ModelRates(model="m", input=1e-06, output=5e-06, cache_read=1e-07, cache_write=1.25e-06, cache_write_1h=2e-06)
}


def _rates_for_table(table):
    return lambda names: {n: table[n] for n in names if n in table}


async def _seeded_and_changed(run, setup) -> tuple[list[tuple], list[tuple]]:
    """SONNET and HAIKU priced at v0; then SONNET gets more tokens and a refresh runs configured by `setup`."""
    await run.ingest(run.summary(10), seed_usage(run, 5), seed_usage(run, 6, HAIKU))
    await refresh(run, "v0", RATES)
    before = await day_rows(run)
    await run.ingest(seed_usage(run, 7, input_tokens=500))
    refresher = RollupRefresher(run.engine, batch_size=100)
    setup(refresher)
    await refresher.refresh()
    return before, await day_rows(run)


@pytest.mark.asyncio
async def test_no_rates_configured_keeps_the_identical_row_cost_and_leaves_the_changed_row_null(
    schema_settings,  # noqa: F811
) -> None:
    async with _run(schema_settings) as run:
        before, after = await _seeded_and_changed(run, lambda refresher: None)  # no set_rates: a backfill refresher

        assert day_cost(after, HAIKU, DAY_1) == day_cost(before, HAIKU, DAY_1)
        assert day_cost(after, HAIKU, DAY_1)[1] == "priced"
        assert day_cost(after, SONNET, DAY_1) == (None, None)


@pytest.mark.asyncio
async def test_a_raising_pricing_update_keeps_the_identical_row_cost_and_leaves_the_changed_row_null(
    schema_settings,  # noqa: F811
) -> None:
    from unittest.mock import patch

    from codemie.repository.cli_analytics.postgres import rollups

    async with _run(schema_settings) as run:
        failing = "SELECT 1 / 0 FROM (SELECT $1::text[], $2::float8[], $3::float8[], $4::float8[], $5::float8[], $6::float8[]) x"
        patcher = patch.object(rollups, "DAY_PRICING_SQL", failing)  # the day UPDATE raises in the database

        def setup(refresher) -> None:
            refresher.set_rates(lambda: "v1", _rates_for_table(RATES))
            patcher.start()  # after the seeding refresh, which prices normally

        try:
            before, after = await _seeded_and_changed(run, setup)
        finally:
            patcher.stop()

        assert day_cost(after, HAIKU, DAY_1) == day_cost(before, HAIKU, DAY_1)
        assert day_cost(after, HAIKU, DAY_1)[1] == "priced"
        assert day_cost(after, SONNET, DAY_1) == (None, None)
        assert group_cost(await group_rows(run), SONNET)[1] == "priced"  # the group pass is not undone


def _builder_select(form: str) -> str:
    """`SELECT k, cost, status` of the shared builder over `$9::jsonb` rows, as a group form or a day-row form."""
    from codemie.repository.cli_analytics.postgres.cost_row_sql import day_row_as_group, priced_row_exprs

    exprs = priced_row_exprs("g", "g.model_name")
    if form == "group":  # group sums: the base counts are never NULL
        columns = ", ".join(f"coalesce(x.{c}, 0) AS {c}" for c in _TOKEN_COLUMNS[:4])
        columns += ", x.cache_creation_5m_tokens, x.cache_creation_1h_tokens"
        source = f"SELECT x.k, NULL::text AS session_id, x.model AS model_name, {columns} FROM data x"
    else:
        source = f"SELECT x.k, NULL::text AS session_id, {day_row_as_group('x')} FROM data x"
    sql = (
        f"WITH data AS (SELECT * FROM jsonb_to_recordset($9::jsonb) AS t(k int, model text, "
        f"{', '.join(f'{c} bigint' for c in _TOKEN_COLUMNS)})) "
        f"SELECT g.k, {exprs.cost} AS cost, {exprs.status} AS status FROM ({source}) g {exprs.rates_join} ORDER BY g.k"
    )
    for number, name in sorted(enumerate(_RATE_ORDER, 1), key=lambda p: -len(p[1])):
        sql = sql.replace(f"${name}", f"${number}")
    return sql


async def _price(run, form: str, rows: list[dict]) -> list[tuple[float | None, str]]:
    import json

    from codemie.repository.cli_analytics.postgres.cost_key_sql import rates_params

    params = rates_params(list(_CACHE_RATES.values()))
    async with run.engine.acquire() as conn:
        out = await conn.fetch(_builder_select(form), *[params[n] for n in _RATE_ORDER], json.dumps(rows))
    return [(None if r["cost"] is None else float(r["cost"]), r["status"]) for r in out]


def _row(k: int, **tokens) -> dict:
    return {"k": k, "model": "m", **tokens}


_AGREEMENT_CASES = {
    "cache write with a 5m/1h split": _row(
        1, input_tokens=10, cache_creation_tokens=1000, cache_creation_5m_tokens=400, cache_creation_1h_tokens=600
    ),
    "cache write without a split": _row(2, input_tokens=10, cache_creation_tokens=1000),
    "subagent totals-only row": _row(3, input_tokens=5000, output_tokens=300, cache_read_tokens=70),
    "NULL token columns": _row(4),
    "NULL cache write with a cache read": _row(5, cache_read_tokens=900),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", list(_AGREEMENT_CASES))
async def test_day_and_group_forms_agree_on(case, schema_settings) -> None:  # noqa: F811
    async with _run(schema_settings) as run:
        row = _AGREEMENT_CASES[case]
        (group,), (day,) = await _price(run, "group", [row]), await _price(run, "day", [row])

        assert day[1] == group[1]
        assert (day[0] is None) == (group[0] is None)
        if group[0] is not None:
            assert day[0] == pytest.approx(group[0], abs=1e-9)


@pytest.mark.asyncio
async def test_a_cache_write_with_a_split_prices_each_kind_at_its_own_rate(schema_settings) -> None:  # noqa: F811
    async with _run(schema_settings) as run:
        (split,) = await _price(run, "day", [_AGREEMENT_CASES["cache write with a 5m/1h split"]])
        (whole,) = await _price(run, "day", [_AGREEMENT_CASES["cache write without a split"]])

        assert split[0] == pytest.approx(10 * 1e-06 + 400 * 1.25e-06 + 600 * 2e-06, abs=1e-9)
        assert whole[0] == pytest.approx(10 * 1e-06 + 1000 * 1.25e-06, abs=1e-9)  # unsplit: all at the cache_write rate


@pytest.mark.asyncio
async def test_known_difference_clamp_applies_per_row_so_summed_rows_can_price_differently(schema_settings) -> None:  # noqa: F811
    async with _run(schema_settings) as run:
        a = _row(1, cache_creation_tokens=100, cache_creation_1h_tokens=300)  # a split above its own write: clamped
        b = _row(2, cache_creation_tokens=500)
        day_a, day_b = await _price(run, "day", [a, b])
        (grouped,) = await _price(run, "group", [_row(1, cache_creation_tokens=600, cache_creation_1h_tokens=300)])

        assert day_a[0] == pytest.approx(100 * 2e-06, abs=1e-9)  # clamped to the write of that row
        assert day_a[0] + day_b[0] != pytest.approx(grouped[0], abs=1e-9)  # the group clamps the sum, not each row


@pytest.mark.asyncio
async def test_known_difference_rounding_each_day_row_is_rounded_so_the_sum_is_within_half_a_nano_per_row(
    schema_settings,  # noqa: F811
) -> None:
    async with _run(schema_settings) as run:
        rows = [_row(i, input_tokens=1, output_tokens=1) for i in range(1, 4)]
        day = await _price(run, "day", rows)
        (group,) = await _price(run, "group", [_row(1, input_tokens=3, output_tokens=3)])

        assert sum(c for c, _ in day) == pytest.approx(group[0], abs=len(rows) * 5e-10)


@pytest.mark.asyncio
async def test_known_difference_row_set_two_day_rows_of_one_model_sum_to_its_group(schema_settings) -> None:  # noqa: F811
    async with _run(schema_settings) as run:
        await run.ingest(run.summary(10), seed_usage(run, 5, speed="fast"), seed_usage(run, 6, speed="standard"))
        await refresh(run, "v0", RATES)
        days = [r for r in await day_rows(run) if r[1] == SONNET]

        assert len(days) == 2  # one per speed; the group is one row per model
        assert sum(float(r[9]) for r in days) == pytest.approx(group_cost(await group_rows(run), SONNET)[0], abs=2e-9)


@pytest.mark.asyncio
async def test_known_difference_retention_a_purged_day_row_leaves_the_group_cost(schema_settings) -> None:  # noqa: F811
    async with _run(schema_settings) as run:
        await run.ingest(run.summary(10), seed_usage(run, 5))
        await refresh(run, "v0", RATES)
        before = group_cost(await group_rows(run), SONNET)
        async with run.engine.acquire() as conn:
            await conn.execute("DELETE FROM session_usage WHERE session_id = $1", run.sid)

        assert await day_rows(run) == []
        assert group_cost(await group_rows(run), SONNET) == before
