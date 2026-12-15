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

"""Live-Postgres check of revision a1c1a0000024 (the stored cache-read columns) through the real migration runner.

Runs the real chain on a throwaway schema, dropped at the end; never touches `codemie_analytics`. Skipped (not failed)
when `TEST_LOCAL_PG_URL` is not set or the database is unreachable.
"""

from __future__ import annotations

import importlib.util
import os
import uuid
from pathlib import Path

import pytest
from alembic.config import Config as AlembicConfig
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from codemie.configs.config import Config
from codemie.repository.cli_analytics.postgres import migrations
from codemie.repository.cli_analytics.postgres.settings import AnalyticsPgSettings

_LOCAL_PG_URL = os.environ.get("TEST_LOCAL_PG_URL", "")
pytestmark = pytest.mark.skipif(not _LOCAL_PG_URL, reason="TEST_LOCAL_PG_URL is not set: no database to run against")

_HEAD = "a1c1a0000024"
_PREVIOUS = "a1c1a0000023"
_NEW_COLUMNS = {
    ("session_usage", "priced_cache_read_cost_usd"): ("numeric", 20, 9),
    ("session_model_groups", "priced_cache_read_cost_usd"): ("numeric", 20, 9),
}
_TABLES = ("session_usage", "session_model_groups")


@pytest.fixture
def schema_settings():
    schema = f"mig_reqcost_{uuid.uuid4().hex[:8]}"
    settings = AnalyticsPgSettings.from_config(
        Config(PG_URL=_LOCAL_PG_URL, CLI_ANALYTICS_PG_URL=_LOCAL_PG_URL, CLI_ANALYTICS_PG_SCHEMA=schema)
    )
    assert settings.schema == schema
    engine = create_engine(settings.sqlalchemy_url)
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except OperationalError as exc:
        engine.dispose()
        pytest.skip(f"local analytics Postgres is not reachable: {exc!r}")
    yield settings, engine
    with engine.begin() as connection:
        connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
    engine.dispose()


def _upgrade_up_to(settings: AnalyticsPgSettings, last: str) -> None:
    alembic_cfg = AlembicConfig()
    alembic_cfg.set_main_option("script_location", str(migrations.ALEMBIC_DIR))
    alembic_cfg.attributes["schema"] = settings.schema
    engine = create_engine(settings.sqlalchemy_url)
    try:
        for revision in migrations._revisions_oldest_first(alembic_cfg):
            migrations._upgrade_to(engine, settings, alembic_cfg, revision)
            if revision == last:
                break
    finally:
        engine.dispose()


def _revision_module():
    path = next((Path(migrations.ALEMBIC_DIR) / "versions").glob("a1c1a0000024_*.py"))
    spec = importlib.util.spec_from_file_location("a1c1a0000024_live", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _columns(connection, schema: str) -> dict[tuple[str, str], tuple]:
    rows = connection.execute(
        text(
            "SELECT table_name, column_name, data_type, numeric_precision, numeric_scale, is_nullable, column_default "
            "FROM information_schema.columns WHERE table_schema = :s AND table_name = ANY(:t)"
        ),
        {"s": schema, "t": list(_TABLES)},
    )
    return {(r.table_name, r.column_name): tuple(r)[2:] for r in rows}


def _version(connection, schema: str) -> str:
    return connection.execute(text(f'SELECT version_num FROM "{schema}".cli_analytics_alembic_version')).scalar()


def test_the_head_adds_the_columns_idempotently_and_the_downgrade_drops_exactly_them(schema_settings) -> None:
    settings, engine = schema_settings
    schema = settings.schema
    _upgrade_up_to(settings, _PREVIOUS)
    with engine.connect() as connection:
        assert _version(connection, schema) == _PREVIOUS
        before = _columns(connection, schema)
    assert before and not set(_NEW_COLUMNS) & set(before)

    migrations.run_migrations(settings)

    with engine.connect() as connection:
        assert _version(connection, schema) == _HEAD
        after = _columns(connection, schema)
    assert set(after) - set(before) == set(_NEW_COLUMNS)
    assert {k: v for k, v in after.items() if k in before} == before  # nothing else changed
    for key, (data_type, precision, scale) in _NEW_COLUMNS.items():
        assert after[key] == (data_type, precision, scale, "YES", None), key  # nullable, no default

    migrations.run_migrations(settings)  # a second upgrade changes nothing
    with engine.connect() as connection:
        assert _version(connection, schema) == _HEAD
        assert _columns(connection, schema) == after

    revision = _revision_module()
    with engine.begin() as connection:  # the statements themselves are idempotent
        connection.execute(text(f'SET search_path TO "{schema}"'))
        for statement in revision.UPGRADE:
            connection.execute(text(statement))
    with engine.connect() as connection:
        assert _columns(connection, schema) == after

    with engine.begin() as connection:
        connection.execute(text(f'SET search_path TO "{schema}"'))
        for statement in revision.DOWNGRADE:
            connection.execute(text(statement))
    with engine.connect() as connection:
        assert _columns(connection, schema) == before
        assert _version(connection, schema) == _HEAD  # the statements alone leave the stamp on the new revision

    # the runbook's second step (cli-analytics-storage.md, "Rollback of the application"): put the stamp back
    with engine.begin() as connection:
        stamped = connection.execute(
            text(
                f'UPDATE "{schema}".cli_analytics_alembic_version SET version_num = :previous '
                "WHERE version_num = :head"
            ),
            {"previous": _PREVIOUS, "head": _HEAD},
        )
        assert stamped.rowcount == 1
    with engine.connect() as connection:
        assert _version(connection, schema) == _PREVIOUS

    migrations.run_migrations(settings)  # the next rollout upgrades from the restored stamp
    with engine.connect() as connection:
        assert _version(connection, schema) == _HEAD
        assert _columns(connection, schema) == after
