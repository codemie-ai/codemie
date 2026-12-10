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
"""Live-Postgres proof of `sort_keys_cli mark-partial-reprice` (EPMCDME-17196, AR-7): the one-time mark of the sessions
whose stored cost carries a `partial` day row, priced before the shared rate chain priced a missing cache rate.

Runs on a throwaway schema built by the real migration chain and dropped at the end, never on `codemie_analytics`.
Skipped when `TEST_LOCAL_PG_URL` is not set or the database is unreachable.
"""

from __future__ import annotations

import os
import uuid
from datetime import date, datetime, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from codemie.configs.config import Config
from codemie.repository.cli_analytics.postgres import migrations, sort_keys_cli
from codemie.repository.cli_analytics.postgres.engine import AnalyticsPgEngine
from codemie.repository.cli_analytics.postgres.price_meta_switch import PENDING_META_OFF, REPRICE_MARK
from codemie.repository.cli_analytics.postgres.settings import AnalyticsPgSettings

_LOCAL_PG_URL = os.environ.get("TEST_LOCAL_PG_URL", "")
pytestmark = pytest.mark.skipif(not _LOCAL_PG_URL, reason="TEST_LOCAL_PG_URL is not set: no database to run against")

_OLD = datetime(2026, 1, 1, tzinfo=timezone.utc)
_DAY = date(2026, 12, 1)
_DIMS = """INSERT INTO session_dims (session_id, updated_at, price_meta_key, priced_meta_key, price_meta_failed_key)
           VALUES ($1, $2, $3, $4, $5)"""
_USAGE = """INSERT INTO session_usage (session_id, day, model, speed, inference_geo, scope_kind, scope_name, agent_id,
                                       input_tokens, priced_cost_usd, price_status)
            VALUES ($1, $2, $3, '', '', '', '', '', 10, $4, $5)"""
_GROUP = """INSERT INTO session_model_groups (session_id, model_name, normalized_model_name, input_tokens, output_tokens,
                                              cache_read_tokens, cache_creation_tokens, has_cost_daily,
                                              priced_cost_usd, price_status)
            VALUES ($1, $2, $2, 10, 0, 0, 0, true, $3, $4)"""
_DIMS_ROW = "SELECT * FROM session_dims WHERE session_id = $1"
_USAGE_ROWS = "SELECT * FROM session_usage WHERE session_id = $1 ORDER BY model"


@pytest.fixture
def schema_settings():
    """A unique schema with the real migration chain; dropped with CASCADE at the end."""
    schema = f"mpr_{uuid.uuid4().hex[:10]}"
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
        yield settings
    finally:
        with admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


# (session, (price_meta_key, priced_meta_key, price_meta_failed_key), [(model, priced_cost_usd, price_status)])
_SESSIONS = [
    ("partial-no-meta", (None, None, None), [("m1", "0.000010000", "partial")]),
    ("partial-meta", ("k1", "k1", None), [("m1", "0.000010000", "partial"), ("m2", "0.000020000", "priced")]),
    ("partial-failed", ("k2", "k1", "k2"), [("m1", "0.000010000", "partial")]),
    ("priced-meta", ("k1", "k1", None), [("m1", "0.000010000", "priced")]),
    ("unpriced-only", (None, None, "k0"), [("m1", None, "unpriced")]),
    ("not-priced-yet", (None, None, None), [("m1", None, None)]),
    ("group-partial-only", (None, None, None), [("m1", "0.000010000", "priced")]),
]
# (session, model, priced_cost_usd, price_status) of the stored model groups: a session whose only `partial` row is a
# group row (a route name, groups from cost_daily or subagent totals) is marked too.
_GROUPS = [
    ("group-partial-only", "vertex_ai/m1", "0.000010000", "partial"),
    ("priced-meta", "m1", "0.000010000", "priced"),
]
_MARKED = {"partial-no-meta", "partial-meta", "partial-failed", "group-partial-only"}


@pytest.mark.asyncio
async def test_mark_partial_reprice_marks_exactly_the_sessions_with_a_stored_partial_row(schema_settings) -> None:
    engine = AnalyticsPgEngine(schema_settings)
    try:
        async with engine.acquire() as conn:
            for sid, keys, rows in _SESSIONS:
                await conn.execute(_DIMS, sid, _OLD, *keys)
                for model, cost, status in rows:
                    await conn.execute(_USAGE, sid, _DAY, model, None if cost is None else float(cost), status)
            for sid, model, cost, status in _GROUPS:
                await conn.execute(_GROUP, sid, model, float(cost), status)
            before = {
                sid: (await conn.fetchrow(_DIMS_ROW, sid), await conn.fetch(_USAGE_ROWS, sid)) for sid, *_ in _SESSIONS
            }

        args = sort_keys_cli._parser().parse_args(["mark-partial-reprice", "--batch", "2"])
        outcome = await sort_keys_cli.run(engine, args)
        again = await sort_keys_cli.run(engine, args)

        async with engine.acquire() as conn:
            for sid, *_ in _SESSIONS:
                dims, usage = await conn.fetchrow(_DIMS_ROW, sid), await conn.fetch(_USAGE_ROWS, sid)
                old_dims, old_usage = before[sid]
                assert usage == old_usage, sid  # no cost or status change
                if sid in _MARKED:
                    assert dims["priced_meta_key"] == REPRICE_MARK and dims["price_meta_failed_key"] is None, sid
                    changed = {k for k in dims.keys() if dims[k] != old_dims[k]}  # noqa: SIM118 - a Record iterates values
                    assert changed <= {"priced_meta_key", "price_meta_failed_key"}, (sid, changed)
                    assert dims["updated_at"] == old_dims["updated_at"] == _OLD
                else:
                    assert dims == old_dims, sid
            queued = await conn.fetch(f"SELECT session_id FROM session_dims WHERE {PENDING_META_OFF}")  # noqa: S608
    finally:
        await engine.close()

    assert outcome.startswith("mark-partial-reprice: 4 sessions marked")
    assert again.startswith("mark-partial-reprice: 0 sessions marked")
    assert {r["session_id"] for r in queued} == _MARKED
