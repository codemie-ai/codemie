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

"""Live-Postgres proof of EPMCDME-18941: the readers read the stored cache-read cost of a stored row, so a catalog
change moves neither the stored total nor its cache-read money figure, on /cost's grouped path and on the Python-priced
rows (`price_session_models` over `get_session_model_costs`).

Runs on a throwaway schema built by the real migration chain (the `schema_settings` fixture of `test_live_price_meta`).
Skipped when `TEST_LOCAL_PG_URL` is not set or the database is unreachable."""

from __future__ import annotations

from datetime import timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from codemie.configs.llm_config import CostConfig
from codemie.repository.cli_analytics.filters import LocalAnalyticsFilter
from codemie.repository.cli_analytics.ports import G_TOTAL, ModelRates
from codemie.repository.cli_analytics.postgres import session_sort_keys as keys
from codemie.repository.cli_analytics.postgres.reader import PostgresCliAnalyticsReader
from codemie.repository.cli_analytics.postgres.rollups import RollupRefresher
from codemie.service.analytics.handlers.coding_agent_pricing import CatalogPricer
from codemie.service.analytics.handlers.session_money import price_session_models
from tests.codemie.repository.cli_analytics.postgres.test_live_price_meta import (  # noqa: F401 - the fixture
    _LOCAL_PG_URL,
    _T0,
    _Run,
    _run,
    schema_settings,
)
from tests.codemie.repository.cli_analytics.support.scopes import EXCLUDE_SCOPE

pytestmark = [
    pytest.mark.skipif(not _LOCAL_PG_URL, reason="TEST_LOCAL_PG_URL is not set: no database to run against"),
    pytest.mark.asyncio,
]

_CATALOG_MODULE = "codemie.service.analytics.handlers.coding_agent_pricing.llm_service.get_all_llm_model_info"
SONNET = "claude-sonnet-4-5"
_TOL = 1e-9

# The 18941 session, ingested without a price meta.
_TOKENS = {
    "input_tokens": 125_000,
    "output_tokens": 25_000,
    "thinking_tokens": 0,
    "cache_read_tokens": 100_000,
    "cache_creation_5m_tokens": 25_000,
    "cache_creation_1h_tokens": 25_000,
}
# Sonnet-like rates: input, output, cache read, 5m write, 1h write (per token).
_RATES = (3e-06, 1.5e-05, 3e-07, 3.75e-06, 6e-06)
_DOUBLED = tuple(2 * r for r in _RATES)
_STORED_TOTAL = 125_000 * 3e-06 + 25_000 * 1.5e-05 + 100_000 * 3e-07 + 25_000 * 3.75e-06 + 25_000 * 6e-06  # 1.02375
_STORED_READ = 100_000 * 3e-07  # 0.03


def _model_rates(rates: tuple[float, ...] | None) -> list[ModelRates]:
    return [] if rates is None else [ModelRates(SONNET, *rates)]


def _catalog(rates: tuple[float, ...] | None) -> list[MagicMock]:
    if rates is None:
        return []
    model = MagicMock()
    model.deployment_name = None
    model.base_name = SONNET
    inp, out, read, write_5m, write_1h = rates
    model.cost = CostConfig(
        input=inp,
        output=out,
        cache_read_input_token_cost=read,
        cache_creation_input_token_cost=write_5m,
        cache_creation_input_token_cost_above_1hr=write_1h,
    )
    return [model]


def _filter(sid: str) -> LocalAnalyticsFilter:
    naive = lambda d: d.astimezone(timezone.utc).replace(tzinfo=None)  # noqa: E731
    f = LocalAnalyticsFilter(
        scope=EXCLUDE_SCOPE,
        start_dt=naive(_T0 - timedelta(days=1)),
        end_dt=naive(_T0 + timedelta(days=1)),
    )
    f.session_ids = [sid]
    return f


async def _stored_session(run: _Run) -> None:
    """Ingest the session, price it at `_RATES` and switch the stored groups on."""
    await run.ingest(run.summary(10), run.usage(5, model_raw=SONNET, model=SONNET, **_TOKENS))
    refresher = RollupRefresher(run.engine, batch_size=100)
    table = {SONNET: ModelRates(SONNET, *_RATES)}
    refresher.set_rates(lambda: "v0", lambda names: {n: table[n] for n in names if n in table})
    await refresher.refresh()
    async with run.engine.acquire() as conn:
        # the window reads a session's start, which usage events alone leave unset
        await conn.execute(
            "UPDATE session_dims SET started_at = $2, project_name = 'proj-x' WHERE session_id = $1", run.sid, _T0
        )
        await keys.enable_model_groups(conn)
        group = await conn.fetchrow(
            "SELECT priced_cost_usd, price_status, priced_cache_read_cost_usd FROM session_model_groups "
            "WHERE session_id = $1",
            run.sid,
        )
    assert group["price_status"] == "priced"
    assert float(group["priced_cost_usd"]) == pytest.approx(_STORED_TOTAL, abs=_TOL)
    assert float(group["priced_cache_read_cost_usd"]) == pytest.approx(_STORED_READ, abs=_TOL)


async def _read(reader: PostgresCliAnalyticsReader, sid: str, rates: tuple[float, ...] | None) -> dict[str, float]:
    """The total and cache-read money of the session under the catalog `rates` (None: empty), on both paths."""
    money = await reader.get_cost_money(_filter(sid), _model_rates(rates), buckets=False)
    (total,) = money.groups[G_TOTAL]
    rows = await reader.get_session_model_costs(_filter(sid))
    with patch(_CATALOG_MODULE, return_value=_catalog(rates)):
        priced = price_session_models(rows, CatalogPricer())
    return {
        "grouped_total": total.cost_usd,
        "grouped_read": total.cache_read_cost_usd,
        "python_total": priced.total,
        "python_read": priced.cache_read,
        "python_read_by_session": priced.cache_read_by_session[sid],
    }


async def test_the_stored_total_and_cache_read_do_not_move_with_the_catalog(schema_settings) -> None:  # noqa: F811
    async with _run(schema_settings) as run:
        await _stored_session(run)
        reader = PostgresCliAnalyticsReader(run.engine)

        expected = {
            "grouped_total": _STORED_TOTAL,
            "grouped_read": _STORED_READ,
            "python_total": _STORED_TOTAL,
            "python_read": _STORED_READ,
            "python_read_by_session": _STORED_READ,
        }
        for rates in (_RATES, _DOUBLED, None):
            got = await _read(reader, run.sid, rates)
            assert got == {k: pytest.approx(v, abs=_TOL) for k, v in expected.items()}, rates


async def test_a_legacy_stored_row_keeps_the_live_cache_read_capped_at_its_stored_cost(schema_settings) -> None:  # noqa: F811
    async with _run(schema_settings) as run:
        await _stored_session(run)
        async with run.engine.acquire() as conn:  # stored before the column existed: a cost and no cache-read
            await conn.execute(
                "UPDATE session_model_groups SET priced_cache_read_cost_usd = NULL WHERE session_id = $1", run.sid
            )
        reader = PostgresCliAnalyticsReader(run.engine)

        doubled = await _read(reader, run.sid, _DOUBLED)
        assert doubled["grouped_total"] == pytest.approx(_STORED_TOTAL, abs=_TOL)
        assert doubled["grouped_read"] == pytest.approx(2 * _STORED_READ, abs=_TOL)  # live, under the cap
        assert doubled["python_read"] == pytest.approx(2 * _STORED_READ, abs=_TOL)
        empty = await _read(reader, run.sid, None)
        assert empty["grouped_read"] == 0 and empty["python_read"] == 0

        async with run.engine.acquire() as conn:  # a cost below the live cache-read: the cap holds
            await conn.execute("UPDATE session_model_groups SET priced_cost_usd = 0.01 WHERE session_id = $1", run.sid)
        capped = await _read(reader, run.sid, _DOUBLED)
        assert capped["grouped_read"] == pytest.approx(0.01, abs=_TOL)
        assert capped["python_read"] == pytest.approx(0.01, abs=_TOL)


async def test_a_live_row_keeps_the_live_cache_read(schema_settings) -> None:  # noqa: F811
    async with _run(schema_settings) as run:
        await _stored_session(run)
        async with run.engine.acquire() as conn:  # no stored status: the row prices live, whatever it holds
            await conn.execute(
                "UPDATE session_model_groups SET priced_cost_usd = NULL, price_status = NULL WHERE session_id = $1",
                run.sid,
            )
        reader = PostgresCliAnalyticsReader(run.engine)

        doubled = await _read(reader, run.sid, _DOUBLED)
        assert doubled["grouped_total"] == pytest.approx(2 * _STORED_TOTAL, abs=_TOL)
        assert doubled["grouped_read"] == pytest.approx(2 * _STORED_READ, abs=_TOL)
        assert doubled["python_total"] == pytest.approx(2 * _STORED_TOTAL, abs=_TOL)
        assert doubled["python_read"] == pytest.approx(2 * _STORED_READ, abs=_TOL)


async def test_before_the_migration_adds_the_column_the_stored_reads_keep_the_stored_totals(schema_settings) -> None:  # noqa: F811
    # The migration runs in the background after a pod starts: a request that comes first must not fail on the
    # missing column. Every stored row then reads as a legacy one (stored total, live cache-read capped at it).
    async with _run(schema_settings) as run:
        await _stored_session(run)
        async with run.engine.acquire() as conn:
            await conn.execute("ALTER TABLE session_model_groups DROP COLUMN priced_cache_read_cost_usd")
        reader = PostgresCliAnalyticsReader(run.engine)

        doubled = await _read(reader, run.sid, _DOUBLED)
        assert doubled["grouped_total"] == pytest.approx(_STORED_TOTAL, abs=_TOL)
        assert doubled["python_total"] == pytest.approx(_STORED_TOTAL, abs=_TOL)
        assert doubled["grouped_read"] == pytest.approx(2 * _STORED_READ, abs=_TOL)
        assert doubled["python_read"] == pytest.approx(2 * _STORED_READ, abs=_TOL)
        funding = await reader.get_session_funding_costs(_filter(run.sid))
        assert [r["stored_cache_read_cost_usd"] for r in funding] == [None]
        assert float(funding[0]["stored_cost_usd"]) == pytest.approx(_STORED_TOTAL, abs=_TOL)
        detail = await reader.get_session_detail_model_costs(run.sid, scope=EXCLUDE_SCOPE)
        assert [r["stored_cache_read_cost_usd"] for r in detail] == [None]
        assert float(detail[0]["stored_cost_usd"]) == pytest.approx(_STORED_TOTAL, abs=_TOL)
