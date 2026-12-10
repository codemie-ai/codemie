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

"""Live-Postgres proof of the price_meta intake (a1c1a0000023): ingest, validation and the session recompute.

Runs on a throwaway schema built by the real migration chain and dropped at the end, never on `codemie_analytics`.
Real ingest through `PostgresTelemetryIngestor`, refresh through `RollupRefresher` under `live_rollup_lock`. Skipped when
`TEST_LOCAL_PG_URL` is not set or the database is unreachable.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import asyncpg
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from codemie.configs.config import Config
from codemie.repository.cli_analytics.postgres import migrations
from codemie.repository.cli_analytics.postgres.engine import AnalyticsPgEngine
from codemie.repository.cli_analytics.postgres.ingestor import PostgresTelemetryIngestor
from codemie.repository.cli_analytics.postgres.rollups import RollupRefresher
from codemie.repository.cli_analytics.postgres.settings import AnalyticsPgSettings
from codemie.service.analytics.handlers.coding_agent_pricing import model_rates_for
from tests.codemie.repository.cli_analytics.support.hook_event_builders import session_summary, usage_request
from tests.codemie.repository.cli_analytics.support.live_rollup_lock import live_rollup_lock

_LOCAL_PG_URL = os.environ.get("TEST_LOCAL_PG_URL", "")
pytestmark = pytest.mark.skipif(not _LOCAL_PG_URL, reason="TEST_LOCAL_PG_URL is not set: no database to run against")

_RATES_VERSION = "test-price-meta-rates"
_EMAIL = "price-meta@example.com"
_T0 = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)


def _rates_for(models):
    return {model: model_rates_for(model) for model in models}


def _meta(input_price: float, model: str = "claude-sonnet-4-5") -> dict:
    return {
        "version": 1,
        "source": "litellm",
        "source_date": "2026-12-01",
        "models": {model: {"input": input_price, "output": 1.5e-05, "cache_read": 3e-07, "cache_write": 3.75e-06}},
    }


def _at(minutes: float) -> str:
    return (_T0 + timedelta(minutes=minutes)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@pytest.fixture
def schema_settings():
    """A unique schema with the real migration chain; dropped with CASCADE at the end."""
    schema = f"pm_{uuid.uuid4().hex[:10]}"
    settings = AnalyticsPgSettings.from_config(
        Config(PG_URL=_LOCAL_PG_URL, CLI_ANALYTICS_PG_URL=_LOCAL_PG_URL, CLI_ANALYTICS_PG_SCHEMA=schema)
    )
    assert settings.schema == schema and schema != "codemie_analytics"
    admin = create_engine(settings.sqlalchemy_url)
    try:
        with admin.connect() as connection:
            connection.execute(text("SELECT 1"))
    except OperationalError as exc:
        admin.dispose()
        pytest.skip(f"local analytics Postgres is not reachable: {exc!r}")
    try:
        migrations.run_migrations(settings)
        with admin.begin() as connection:
            connection.execute(text(f'SET search_path TO "{schema}"'))
            # The maintenance job adds the weekly partitions; a default one takes the test's events.
            partitioned = (
                connection.execute(
                    text(
                        "SELECT c.relname FROM pg_partitioned_table p JOIN pg_class c ON c.oid = p.partrelid "
                        "WHERE c.relnamespace = to_regnamespace(:s)"
                    ),
                    {"s": schema},
                )
                .scalars()
                .all()
            )
            for table in partitioned:
                connection.execute(text(f"CREATE TABLE IF NOT EXISTS {table}_default PARTITION OF {table} DEFAULT"))
        yield settings
    finally:
        with admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


class _Run:
    def __init__(self, engine: AnalyticsPgEngine) -> None:
        self.engine = engine
        self.ingestor = PostgresTelemetryIngestor(engine)
        self.sid = f"pm-{uuid.uuid4().hex[:12]}"
        self.seq = 0

    def summary(self, minutes: float, **over) -> dict:
        self.seq += 1
        return session_summary(
            session_id=self.sid, timestamp=_at(minutes), event_id=f"sum-{self.seq}", started_at=_at(0), **over
        )

    def usage(self, minutes: float, **over) -> dict:
        self.seq += 1
        fields = {"request_id": f"req-{self.seq}", "model_raw": "claude-sonnet-4-5", "model": "claude-sonnet-4-5"}
        return usage_request(
            session_id=self.sid, timestamp=_at(minutes), event_id=f"use-{self.seq}", **{**fields, **over}
        )

    async def ingest(self, *events: dict) -> None:
        await self.ingestor.ingest_hook_events(list(events), _EMAIL, 0)

    async def refresh(self, rates: bool = False) -> None:
        refresher = RollupRefresher(self.engine, batch_size=100)
        if rates:
            refresher.set_rates(lambda: _RATES_VERSION, _rates_for)
        await refresher.refresh()

    async def dims(self) -> asyncpg.Record | None:
        async with self.engine.acquire() as conn:
            return await conn.fetchrow(
                "SELECT price_meta::text AS pm, coalesce(attrs ? 'price_meta', false) AS in_attrs, title, turns "
                "FROM session_dims WHERE session_id = $1",
                self.sid,
            )

    async def keys(self) -> tuple[str | None, str | None]:
        """(stored price_meta_key, the key Postgres computes from the stored models: left(md5(models::text), 16))."""
        async with self.engine.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT price_meta_key, left(md5((price_meta -> 'models')::text), 16) AS expected "
                "FROM session_dims WHERE session_id = $1",
                self.sid,
            )
        return row["price_meta_key"], row["expected"]

    async def meta(self) -> dict | None:
        row = await self.dims()
        assert row is not None and row["in_attrs"] is False  # never in the generic attrs
        return json.loads(row["pm"]) if row["pm"] is not None else None


@asynccontextmanager
async def _run(settings: AnalyticsPgSettings) -> AsyncIterator[_Run]:
    engine = AnalyticsPgEngine(settings)
    try:
        async with live_rollup_lock(engine):
            yield _Run(engine)
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_a_summary_meta_reaches_session_dims_and_stays_out_of_attrs(schema_settings) -> None:
    async with _run(schema_settings) as run:
        await run.ingest(run.summary(10, price_meta=_meta(3e-06)))
        await run.refresh()

        assert await run.meta() == _meta(3e-06)


@pytest.mark.asyncio
async def test_a_meta_only_on_the_first_usage_events_reaches_session_dims(schema_settings) -> None:
    async with _run(schema_settings) as run:
        await run.ingest(run.usage(1, price_meta=_meta(3e-06)), run.usage(2), run.usage(3))
        await run.refresh()

        assert await run.meta() == _meta(3e-06)


@pytest.mark.asyncio
async def test_a_later_meta_replaces_and_a_later_absent_or_invalid_meta_keeps_the_earlier_one(schema_settings) -> None:
    async with _run(schema_settings) as run:
        await run.ingest(run.summary(10, price_meta=_meta(3e-06)))
        await run.refresh()
        await run.ingest(run.summary(20, price_meta=_meta(4e-06)))
        await run.refresh()
        assert await run.meta() == _meta(4e-06)  # a later summary with a different meta replaces it

        await run.ingest(run.summary(30))
        await run.refresh()
        assert await run.meta() == _meta(4e-06)  # a later summary without a meta keeps it

        await run.ingest(run.summary(40, price_meta={"models": {"m": {"input": -1.0}}}))
        await run.refresh()
        assert await run.meta() == _meta(4e-06)  # a meta dropped as invalid keeps it too


@pytest.mark.asyncio
async def test_at_an_equal_time_the_summary_meta_wins_over_the_usage_meta(schema_settings) -> None:
    async with _run(schema_settings) as run:
        await run.ingest(run.usage(10, price_meta=_meta(1e-06)), run.summary(10, price_meta=_meta(2e-06)))
        await run.refresh()

        assert await run.meta() == _meta(2e-06)


@pytest.mark.asyncio
async def test_a_session_without_a_meta_has_a_null_price_meta(schema_settings) -> None:
    async with _run(schema_settings) as run:
        await run.ingest(run.summary(10), run.usage(5))
        await run.refresh()

        assert await run.meta() is None


@pytest.mark.asyncio
async def test_an_oversized_meta_does_not_fail_the_request_or_lose_the_rest_of_the_data(schema_settings) -> None:
    async with _run(schema_settings) as run:
        oversized = {**_meta(3e-06), "source": "x" * (16 * 1024)}
        await run.ingest(run.summary(10, price_meta=oversized), run.usage(5, price_meta=oversized))
        await run.refresh()

        row = await run.dims()
        assert row["title"] == "Add PostgreSQL ingest" and row["turns"] == 20
        assert await run.meta() is None
        async with run.engine.acquire() as conn:
            usage_rows = await conn.fetchval("SELECT count(*) FROM usage_requests WHERE session_id = $1", run.sid)
        assert usage_rows == 1


@pytest.mark.asyncio
async def test_the_key_is_the_md5_prefix_of_the_models_and_changes_with_a_price(schema_settings) -> None:
    async with _run(schema_settings) as run:
        await run.ingest(run.summary(10, price_meta=_meta(3e-06)))
        await run.refresh()
        key, expected = await run.keys()
        assert key is not None and len(key) == 16 and key == expected

        await run.ingest(run.summary(20, price_meta=_meta(4e-06)))
        await run.refresh()
        new_key, new_expected = await run.keys()
        assert new_key == new_expected and new_key != key  # another price is another version


@pytest.mark.asyncio
async def test_another_source_date_with_equal_prices_keeps_the_key(schema_settings) -> None:
    async with _run(schema_settings) as run:
        await run.ingest(run.summary(10, price_meta=_meta(3e-06)))
        await run.refresh()
        key, _ = await run.keys()

        resent = {**_meta(3e-06), "source_date": "2026-12-05"}
        await run.ingest(run.summary(20, price_meta=resent))
        await run.refresh()

        assert (await run.meta())["source_date"] == "2026-12-05"  # the later meta is stored ...
        assert (await run.keys())[0] == key  # ... and the version of the prices is the same


@pytest.mark.asyncio
async def test_a_later_event_without_a_meta_keeps_the_key(schema_settings) -> None:
    async with _run(schema_settings) as run:
        await run.ingest(run.summary(10, price_meta=_meta(3e-06)))
        await run.refresh()
        key, _ = await run.keys()
        assert key is not None

        await run.ingest(run.summary(20), run.usage(25))
        await run.refresh()

        assert (await run.keys())[0] == key


@pytest.mark.asyncio
async def test_a_session_without_a_meta_has_a_null_key(schema_settings) -> None:
    async with _run(schema_settings) as run:
        await run.ingest(run.summary(10), run.usage(5))
        await run.refresh()

        assert await run.keys() == (None, None)


@pytest.mark.asyncio
async def test_a_meta_without_models_replaces_the_key_and_queues_the_session_for_a_reprice(schema_settings) -> None:
    from codemie.repository.cli_analytics.postgres.price_meta_switch import PENDING_META_ON

    no_models = {"version": 1, "source": "litellm", "source_date": "2026-12-02"}
    async with _run(schema_settings) as run:
        await run.ingest(run.summary(10, price_meta=_meta(3e-06)))
        await run.refresh()
        key, _ = await run.keys()
        async with run.engine.acquire() as conn:  # the stored costs were priced with this version
            await conn.execute(
                "UPDATE session_dims SET priced_meta_key = price_meta_key WHERE session_id = $1", run.sid
            )

        await run.ingest(run.summary(20, price_meta=no_models))
        await run.refresh()

        async with run.engine.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT price_meta_key, price_meta->>'source_date' AS day, left(md5('{}'::jsonb::text), 16) AS empty, "
                f"({PENDING_META_ON}) AS pending FROM session_dims WHERE session_id = $1",  # noqa: S608 - a constant
                run.sid,
            )
        assert row["day"] == "2026-12-02"  # the meta without models is the stored one ...
        assert row["price_meta_key"] == row["empty"] != key  # ... and its key moved with it, not stayed on the old one
        assert row["pending"] is True
