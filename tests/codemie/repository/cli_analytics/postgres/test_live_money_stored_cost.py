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

"""Live-Postgres proof that the money statements read the stored cost of `session_model_groups` row by row
(`price_status` priced/partial with a cost) and price every other row live (read-stored-cost-on-pages, Stage D).
Runs in a private schema, so the state of the shared database does not matter. Skipped when `TEST_LOCAL_PG_URL` is not
set or unreachable."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import asyncpg
import pytest
import pytest_asyncio

from codemie.configs.config import Config
from codemie.repository.cli_analytics.ports import G_MODEL, G_TOTAL, CostGroup, GroupedMoney, ModelRates
from codemie.repository.cli_analytics.postgres import migrations, session_sort_keys as keys
from codemie.repository.cli_analytics.postgres.engine import AnalyticsPgEngine
from codemie.repository.cli_analytics.postgres.maintenance import (
    MaintenanceReport,
    PartitionMaintainer,
    RetentionPolicy,
)
from codemie.repository.cli_analytics.postgres.reader import PostgresCliAnalyticsReader
from codemie.repository.cli_analytics.postgres.settings import AnalyticsPgSettings
from codemie.service.analytics.handlers.coding_agent_pricing import model_rates_for
from tests.codemie.repository.cli_analytics.postgres.live_helpers import _MODULE, _Seed, _row
from tests.codemie.repository.cli_analytics.postgres.test_live_price_meta import (  # noqa: F401 - the fixture
    _run as _price_meta_run,
    _Run as _PriceMetaRun,
    schema_settings,
)
from tests.codemie.repository.cli_analytics.support.scopes import DETAIL_SCOPE
from tests.codemie.service.analytics.handlers.test_coding_agent_pricing import _HAIKU, _NO_1H, _PARTIAL

_LOCAL_PG_URL = os.environ.get("TEST_LOCAL_PG_URL", "")
pytestmark = [
    pytest.mark.skipif(not _LOCAL_PG_URL, reason="TEST_LOCAL_PG_URL is not set: no database to run against"),
    pytest.mark.asyncio,
]

_SCHEMA = "mg_stored_cost_test"
_TODAY = datetime.now(timezone.utc).date()
_POLICY = RetentionPolicy(raw_days=90, rollup_days=365, dedup_days=14, premake_weeks=4, session_days=180)
_TOL = 1e-9

# name -> (model, tokens, stored cost, stored status)
_SESSIONS = {
    "priced": ("claude-haiku-4-5", {"input": 1_000, "cache_read": 1_000}, Decimal("0.123"), "priced"),
    "partial": ("partial-model", {"input": 500, "cache_read": 100}, Decimal("0.05"), "partial"),
    "unpriced": ("unknown-model", {"input": 100}, None, "unpriced"),
    "null_status": ("no-1h-model", {"input": 2_000, "output": 100}, None, None),
    "gone": ("gone-model", {"input": 100}, Decimal("0.2"), "priced"),
    "zero": ("claude-haiku-4-5", {"input": 100}, Decimal("0"), "priced"),
}
_LIVE_NULL_STATUS = 2_000 * 1.0e-6 + 100 * 5.0e-6
_STORED_TOTAL = 0.123 + 0.05 + 0.2


@pytest_asyncio.fixture
async def env():
    """A private schema with one session per case, stamped (groups switch on), the stored cost written by hand."""
    settings = AnalyticsPgSettings.from_config(Config(PG_URL=_LOCAL_PG_URL, CLI_ANALYTICS_PG_SCHEMA=_SCHEMA))
    try:
        admin = await asyncpg.connect(_LOCAL_PG_URL)
    except (OSError, asyncpg.PostgresError) as exc:
        pytest.skip(f"local analytics Postgres is not reachable: {exc!r}")
    await admin.execute(f"DROP SCHEMA IF EXISTS {_SCHEMA} CASCADE")
    migrations.run_migrations(settings)
    engine = AnalyticsPgEngine(settings)
    async with engine.acquire() as conn:
        await PartitionMaintainer(engine, _POLICY, clock=lambda: _TODAY)._ensure_partitions(
            conn, _TODAY, MaintenanceReport()
        )
    seed = _Seed()
    try:
        sids = {}
        for name, (model, counts, _, _) in _SESSIONS.items():
            sids[name] = await seed.session(engine, name, [_row(model, counts)])
        async with engine.acquire() as conn:
            await conn.execute(
                "UPDATE session_dims SET repository = 'repo-x', branch = 'main', project_name = 'proj-x' "
                "WHERE session_id = ANY($1::text[])",
                list(sids.values()),
            )
            await keys.update_session_sort_keys(conn, list(sids.values()), {}, {}, "stored-cost-v1")
            await keys.enable_model_groups(conn)
            for name, (_, _, cost, status) in _SESSIONS.items():
                await conn.execute(
                    "UPDATE session_model_groups SET priced_cost_usd = $2, price_status = $3 WHERE session_id = $1",
                    sids[name],
                    cost,
                    status,
                )
        with patch(f"{_MODULE}.llm_service.get_all_llm_model_info", return_value=[_HAIKU, _NO_1H, _PARTIAL]):
            rates = [model_rates_for(model) for model in sorted({v[0] for v in _SESSIONS.values()})]
        yield engine, seed, rates, sids
    finally:
        await engine.close()
        await admin.execute(f"DROP SCHEMA IF EXISTS {_SCHEMA} CASCADE")
        await admin.close()


def _by_model(money: GroupedMoney) -> dict[str, CostGroup]:
    return {g.keys["model"]: g for g in money.groups[G_MODEL]}


async def test_cost_money_reads_the_stored_cost_row_by_row(env) -> None:
    engine, seed, rates, _ = env
    reader = PostgresCliAnalyticsReader(engine)

    money = await reader.get_cost_money(seed.filter(), rates, buckets=False)

    (total,) = money.groups[G_TOTAL]
    assert total.cost_usd == pytest.approx(_STORED_TOTAL + _LIVE_NULL_STATUS, abs=_TOL)
    assert total.cost_incomplete and total.has_priced
    assert total.unpriced_models == ("partial-model", "unknown-model")
    models = _by_model(money)
    assert not models["claude-haiku-4-5"].cost_incomplete and not models["gone-model"].cost_incomplete
    assert not models["no-1h-model"].cost_incomplete
    assert models["partial-model"].cost_incomplete and models["partial-model"].cost_usd == pytest.approx(0.05)
    assert models["unknown-model"].cost_incomplete and not models["unknown-model"].has_priced
    assert models["unknown-model"].cost_usd == 0
    assert models["no-1h-model"].cost_usd == pytest.approx(_LIVE_NULL_STATUS, abs=_TOL)
    assert models["claude-haiku-4-5"].cost_usd == pytest.approx(0.123)
    assert models["claude-haiku-4-5"].cache_read_cost_usd == pytest.approx(1_000 * 0.10e-6, abs=_TOL)  # live catalog

    # the catalog later loses every model: the frozen amounts and their flags stay, the live rows fall to 0
    frozen = await reader.get_cost_money(seed.filter(), [], buckets=False)
    (total,) = frozen.groups[G_TOTAL]
    assert total.cost_usd == pytest.approx(_STORED_TOTAL, abs=_TOL)
    frozen_models = _by_model(frozen)
    assert (
        frozen_models["gone-model"].cost_usd == pytest.approx(0.2) and not frozen_models["gone-model"].cost_incomplete
    )
    assert not frozen_models["claude-haiku-4-5"].cost_incomplete
    assert frozen_models["claude-haiku-4-5"].cache_read_cost_usd == 0
    assert frozen_models["no-1h-model"].cost_incomplete and frozen_models["no-1h-model"].cost_usd == 0


async def test_dead_sessions_follow_the_stored_cost(env) -> None:
    engine, seed, rates, sids = env
    reader = PostgresCliAnalyticsReader(engine)

    rows = await reader.get_overview_money(seed.filter(), rates)

    (dead,) = [r for r in rows if r["part"] == "dead"]
    # priced 0.123, partial 0.05, gone 0.2 and the live-priced null_status are dead; "zero" (stored 0.0) and the
    # unpriced one cost nothing, so they are not
    assert dead["n"] == 4
    assert float(dead["cost_usd"]) == pytest.approx(_STORED_TOTAL + _LIVE_NULL_STATUS, abs=_TOL)
    # CR-007: the two free sessions, selected alone, leave no dead session; the costly ones are all of them
    free = seed.filter()
    free.session_ids = [sids["zero"], sids["unpriced"]]
    (no_dead,) = [r for r in await reader.get_overview_money(free, rates) if r["part"] == "dead"]
    assert no_dead["n"] == 0
    costly = seed.filter()
    costly.session_ids = [sids[n] for n in ("priced", "partial", "gone", "null_status")]
    (dead_costly,) = [r for r in await reader.get_overview_money(costly, rates) if r["part"] == "dead"]
    assert dead_costly["n"] == 4


async def test_an_empty_catalog_reads_unpriced_rows_as_the_all_live_form(env) -> None:
    engine, seed, _, _ = env
    async with engine.acquire() as conn:
        await conn.execute("UPDATE session_model_groups SET priced_cost_usd = NULL, price_status = 'unpriced'")
    reader = PostgresCliAnalyticsReader(engine)

    stored = await reader.get_cost_money(seed.filter(), [], buckets=False)
    async with engine.acquire() as conn:
        await keys.disable_model_groups(conn)
    live = await reader.get_cost_money(seed.filter(), [], buckets=False)

    assert stored == live
    (total,) = stored.groups[G_TOTAL]
    assert total.cost_usd == 0 and total.cost_incomplete


def _spend(rows) -> float:
    """The window spend of a ranking-shaped statement (`total` rows) or a dashboard one (`money` rows)."""
    (spend,) = [r for r in rows if r["part"] in ("total", "money") and r.get("key") == "spend"]
    return float(spend["cost_usd"])


async def test_the_users_page_and_efficiency_read_the_stored_cost(env) -> None:
    """CR-001: the stored per-row CASE of the Users page and the Efficiency statements."""
    engine, seed, rates, _ = env
    reader = PostgresCliAnalyticsReader(engine)
    expected = _STORED_TOTAL + _LIVE_NULL_STATUS

    page = await reader.get_users_money_page(seed.filter(), rates, 10, 0)
    (total,) = page.money.groups[G_TOTAL]
    assert total.cost_usd == pytest.approx(expected, abs=_TOL)
    assert total.cost_incomplete and page.developers == [seed.email]
    assert _spend(await reader.get_efficiency_money(seed.filter(), rates)) == pytest.approx(expected, abs=_TOL)
    # the catalog later empties: the stored amounts survive on both pages
    frozen = await reader.get_users_money_page(seed.filter(), [], 10, 0)
    assert frozen.money.groups[G_TOTAL][0].cost_usd == pytest.approx(_STORED_TOTAL, abs=_TOL)
    assert _spend(await reader.get_efficiency_money(seed.filter(), [])) == pytest.approx(_STORED_TOTAL, abs=_TOL)


async def test_the_repository_branch_and_funding_rankings_read_the_stored_cost(env) -> None:
    """CR-001: the stored CASE under the repository, branch and funding-bucket statements."""
    engine, seed, rates, _ = env
    reader = PostgresCliAnalyticsReader(engine)
    expected = _STORED_TOTAL + _LIVE_NULL_STATUS

    repos = await reader.get_repository_ranking(seed.filter(), False, None, rates, 0, 5)
    assert _spend(repos) == pytest.approx(expected, abs=_TOL)
    (group,) = [r for r in repos if r["part"] == "group"]
    assert float(group["cost_usd"]) == pytest.approx(expected, abs=_TOL)
    with_branches = await reader.get_repository_ranking(seed.filter(), True, None, rates)
    assert _spend(with_branches) == pytest.approx(expected, abs=_TOL)
    branches = await reader.get_branch_ranking(seed.filter(), rates)
    assert _spend(branches) == pytest.approx(expected, abs=_TOL)
    for buckets in (
        await reader.get_repository_buckets(seed.filter(), None, rates, ["repo-x"]),
        await reader.get_project_buckets(seed.filter(), rates),
    ):
        routed = [r for r in buckets if r["key"] == "b_route"]
        assert sum(float(r["cost_usd"]) for r in routed) == pytest.approx(expected, abs=_TOL)


async def test_the_python_priced_reads_join_the_stored_rows_one_per_session_and_model(env) -> None:
    """CR-002: `session_model_groups` joined to the token rows: the stored amount and status of each (session, model),
    one row each, and NULL for a session whose groups are stale (no row)."""
    engine, seed, _, sids = env
    reader = PostgresCliAnalyticsReader(engine)
    wanted = {
        name: (model, None if cost is None else float(cost), status)
        for name, (model, _, cost, status) in _SESSIONS.items()
    }

    def stored(rows: list[dict[str, Any]]) -> dict[str, tuple[str, float | None, str | None]]:
        assert len(rows) == len({(r["session_id"], r["model_name"]) for r in rows})
        return {r["session_id"]: (r["model_name"], r["stored_cost_usd"], r["price_status"]) for r in rows}  # float

    for rows in (
        await reader.get_session_model_costs(seed.filter()),
        await reader.get_session_funding_costs(seed.filter()),
    ):
        assert stored(rows) == {sids[n]: v for n, v in wanted.items()}
    detail = await reader.get_session_detail_model_costs(sids["priced"], scope=DETAIL_SCOPE)
    assert [(r["model_name"], r["stored_cost_usd"], r["price_status"]) for r in detail] == [wanted["priced"]]

    async with engine.acquire() as conn:  # the session whose groups are not valid: S carries it, no stored columns
        await conn.execute("DELETE FROM session_model_groups WHERE session_id = $1", sids["priced"])
    for rows in (
        await reader.get_session_model_costs(seed.filter()),
        await reader.get_session_funding_costs(seed.filter()),
    ):
        got = stored(rows)
        assert got[sids["priced"]] == ("claude-haiku-4-5", None, None)
        assert got[sids["partial"]] == wanted["partial"]
    detail = await reader.get_session_detail_model_costs(sids["priced"], scope=DETAIL_SCOPE)
    assert [(r["stored_cost_usd"], r["price_status"]) for r in detail] == [(None, None)]


async def test_the_python_priced_reads_carry_the_session_meta_models_only_while_the_switch_is_on(env) -> None:
    """B3 / AR-11: every row the Python pricers price carries its session's `price_meta -> 'models'`, read under the
    switch in the statement, so a live-priced row and the detail's events price with the session's effective rates."""
    engine, seed, _, sids = env
    reader = PostgresCliAnalyticsReader(engine)
    models = {"claude-haiku-4-5": {"input": 1e-6, "output": 5e-6}}
    meta = json.dumps({"version": 1, "source": "litellm", "source_date": "2026-12-01", "models": models})
    async with engine.acquire() as conn:
        await conn.execute("UPDATE session_dims SET price_meta = $2::jsonb WHERE session_id = $1", sids["priced"], meta)

    def meta_models_of(value: str | dict[str, Any] | None) -> dict[str, Any] | None:
        return json.loads(value) if isinstance(value, str) else value

    async def seen() -> list[dict[str, Any] | None]:
        out = []
        for rows in (
            await reader.get_session_model_costs(seed.filter()),
            await reader.get_session_funding_costs(seed.filter()),
        ):
            by_session = {r["session_id"]: meta_models_of(r["price_meta_models"]) for r in rows}
            assert by_session[sids["partial"]] is None  # a session without a meta
            out.append(by_session[sids["priced"]])
        (detail,) = await reader.get_session_detail_meta(sids["priced"], scope=DETAIL_SCOPE)
        out.append(meta_models_of(detail["price_meta_models"]))
        return out

    assert await seen() == [None, None, None]  # the switch is off by default
    async with engine.acquire() as conn:
        await conn.execute("UPDATE session_sort_keys_control SET price_meta_enabled = true")
    assert await seen() == [models, models, models]


# ── EPMCDME-17196 Step 3 (B3): the stored cost of a session with a price meta ─────────────────────────────────────────
# A private schema built by the migration chain (`schema_settings`), real ingest and refresh: the meta prices `m-meta`
# at input 1e-6 (the catalog says 3e-6); `m-cat` is not in the meta and prices from the catalog.
_META_MODEL, _CAT_MODEL = "m-meta", "m-cat"
_CAT_RATES = {"input": 3e-6, "output": 1.5e-5, "cache_read": 3e-7, "cache_write": 3.75e-6, "cache_write_1h": 6e-6}
_META_RATES = {**_CAT_RATES, "input": 1e-6}
# The tokens of one `usage_request` (hook_event_builders._usage_fields): input 12, output 295, cache read 48000, 1h
# cache write 2500.
_TOKENS = {"input": 12, "output": 295, "cache_read": 48_000, "cache_write_1h": 2_500}


def _usd(rates: dict[str, float]) -> float:
    return sum(n * rates[kind] for kind, n in _TOKENS.items())


def _catalog(names: list[str]) -> dict[str, ModelRates]:
    return {n: ModelRates(model=n, **_CAT_RATES) for n in names if n in (_META_MODEL, _CAT_MODEL)}


async def _stored(engine: AnalyticsPgEngine, sid: str) -> dict[str, Any]:
    async with engine.acquire() as conn:
        day = await conn.fetch(
            "SELECT model, priced_cost_usd, price_status FROM session_usage WHERE session_id = $1", sid
        )
        groups = await conn.fetch(
            "SELECT model_name, priced_cost_usd, price_status FROM session_model_groups WHERE session_id = $1", sid
        )
        key = await conn.fetchval("SELECT cost_key FROM session_dims WHERE session_id = $1", sid)
    return {
        "day": {r["model"]: (float(r["priced_cost_usd"]), r["price_status"]) for r in day},
        "groups": {r["model_name"]: (float(r["priced_cost_usd"]), r["price_status"]) for r in groups},
        "cost_key": float(key),
    }


async def test_a_session_meta_prices_its_day_rows_groups_cost_key_and_user_day_rollup(
    schema_settings,  # noqa: F811 - the fixture of test_live_price_meta, imported above
) -> None:
    from codemie.repository.cli_analytics.postgres import user_rollup as ur
    from codemie.repository.cli_analytics.postgres.rollups import RollupRefresher

    meta = {"version": 1, "source": "litellm", "source_date": "2026-12-01", "models": {_META_MODEL: _META_RATES}}
    async with _price_meta_run(schema_settings) as run:
        engine = run.engine
        async with engine.acquire() as conn:
            await conn.execute("UPDATE session_sort_keys_control SET price_meta_enabled = true")
        plain = _PriceMetaRun(engine)
        for target, extra in ((run, {"price_meta": meta}), (plain, {})):
            await target.ingest(
                target.usage(1, model_raw=_META_MODEL, model=_META_MODEL, **extra),
                target.usage(2, model_raw=_CAT_MODEL, model=_CAT_MODEL),
            )
        refresher = RollupRefresher(engine, batch_size=100)
        refresher.set_rates(lambda: "b3-rates", _catalog)
        await refresher.refresh()
        await refresher.refresh()  # the meta reaches session_dims in the first pass; the second prices with it

        meta_usd, cat_usd = _usd(_META_RATES), _usd(_CAT_RATES)
        priced = await _stored(engine, run.sid)
        assert priced["day"][_META_MODEL][0] == pytest.approx(meta_usd, abs=_TOL)
        assert priced["day"][_CAT_MODEL][0] == pytest.approx(cat_usd, abs=_TOL)
        assert priced["groups"] == priced["day"]  # one model per day row here: the group agrees with its day rows
        assert priced["cost_key"] == pytest.approx(meta_usd + cat_usd, abs=_TOL)
        unchanged = await _stored(engine, plain.sid)  # no meta: the catalog, as MR 5102 stored it
        assert unchanged["day"][_META_MODEL][0] == pytest.approx(cat_usd, abs=_TOL)
        assert unchanged["groups"] == unchanged["day"]
        assert unchanged["cost_key"] == pytest.approx(2 * cat_usd, abs=_TOL)

        reader = PostgresCliAnalyticsReader(engine)
        reader.set_rates(lambda: "b3-rates")

        def rate_of(name: str) -> ModelRates:
            return _catalog([name]).get(name) or ModelRates(model=name)

        async with engine.acquire() as conn:
            # the user rollup builds a session's start day: usage events alone leave no start
            started = datetime(2026, 12, 1, 10, tzinfo=timezone.utc)
            await conn.execute("UPDATE session_dims SET started_at = $1 WHERE started_at IS NULL", started)
            day = started.date()
            signatures = await ur.day_signatures(conn, day, day)
            await ur.build_day(reader, conn, day, rate_of, "b3-rates", signatures.get(day, ur._NO_SESSIONS))
            rollup = {
                r["model"]: float(r["cost"])
                for r in await conn.fetch("SELECT model, cost FROM user_day_model_rollup WHERE start_day = $1", day)
            }
        assert rollup[_META_MODEL] == pytest.approx(meta_usd + cat_usd, abs=_TOL)  # meta session + plain session
        assert rollup[_CAT_MODEL] == pytest.approx(2 * cat_usd, abs=_TOL)
