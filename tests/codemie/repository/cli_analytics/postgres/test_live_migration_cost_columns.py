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

"""Live-Postgres check of revision a1c1a0000023 (the cost columns) through the real migration runner.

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

_HEAD = "a1c1a0000024"  # a1c1a0000024 adds the stored cache-read columns; run_migrations reaches it
_PREVIOUS = "a1c1a0000022"
_NEW_COLUMNS = {
    ("session_usage", "priced_cost_usd"): ("numeric", 20, 9),
    ("session_usage", "price_status"): ("text", None, None),
    ("session_model_groups", "priced_cost_usd"): ("numeric", 20, 9),
    ("session_model_groups", "price_status"): ("text", None, None),
    ("session_dims", "price_meta"): ("jsonb", None, None),
    ("session_dims", "price_meta_key"): ("text", None, None),
    ("session_dims", "priced_meta_key"): ("text", None, None),
    ("session_dims", "price_meta_failed_key"): ("text", None, None),
}
# The switch of the readers of the stored cost, next to the other kill-switches of the one-row control table.
_SWITCH_COLUMNS = {
    ("session_sort_keys_control", "price_meta_enabled"): ("boolean", None, None),
    ("session_sort_keys_control", "price_meta_operator_disabled"): ("boolean", None, None),
}
_ALL_NEW = {**_NEW_COLUMNS, **_SWITCH_COLUMNS}
_TABLES = ("session_usage", "session_model_groups", "session_dims", "session_sort_keys_control")
_INDEX = "session_dims_price_meta_pending"
# a1c1a0000024 adds these on top; this file checks the columns of a1c1a0000023 alone, so they are left out of the view
_LATER_COLUMNS = {
    ("session_usage", "priced_cache_read_cost_usd"),
    ("session_model_groups", "priced_cache_read_cost_usd"),
}


@pytest.fixture
def schema_settings():
    schema = f"mig_cost_{uuid.uuid4().hex[:8]}"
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
    path = next((Path(migrations.ALEMBIC_DIR) / "versions").glob("a1c1a0000023_*.py"))
    spec = importlib.util.spec_from_file_location("a1c1a0000023_live", path)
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
    return {
        (r.table_name, r.column_name): tuple(r)[2:] for r in rows if (r.table_name, r.column_name) not in _LATER_COLUMNS
    }


def _pending_index(connection, schema: str):
    """(is partial, is valid, indexed columns, predicate) of the pending index, or None when it does not exist."""
    row = connection.execute(
        text(
            "SELECT i.indpred IS NOT NULL AS partial, i.indisvalid AS valid, "
            "pg_get_indexdef(i.indexrelid) AS definition, pg_get_expr(i.indpred, i.indrelid) AS predicate "
            "FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE c.relnamespace = to_regnamespace(:s) AND c.relname = :n"
        ),
        {"s": schema, "n": _INDEX},
    ).first()
    return None if row is None else (row.partial, row.valid, row.definition, row.predicate)


def _version(connection, schema: str) -> str:
    return connection.execute(text(f'SELECT version_num FROM "{schema}".cli_analytics_alembic_version')).scalar()


def test_the_head_adds_the_columns_idempotently_and_the_downgrade_drops_exactly_them(schema_settings) -> None:
    settings, engine = schema_settings
    schema = settings.schema
    _upgrade_up_to(settings, _PREVIOUS)
    with engine.connect() as connection:
        assert _version(connection, schema) == _PREVIOUS
        before = _columns(connection, schema)
        assert _pending_index(connection, schema) is None
    assert not set(_ALL_NEW) & set(before)

    migrations.run_migrations(settings)

    with engine.connect() as connection:
        assert _version(connection, schema) == _HEAD
        after = _columns(connection, schema)
    assert set(after) - set(before) == set(_ALL_NEW)
    assert {k: v for k, v in after.items() if k in before} == before  # nothing else changed
    for key, (data_type, precision, scale) in _NEW_COLUMNS.items():
        assert after[key] == (data_type, precision, scale, "YES", None), key  # nullable, no default
    for key, (data_type, precision, scale) in _SWITCH_COLUMNS.items():
        assert after[key] == (data_type, precision, scale, "NO", "false"), key  # the switch is off by default

    migrations.run_migrations(settings)  # a second upgrade changes nothing
    with engine.connect() as connection:
        assert _version(connection, schema) == _HEAD
        assert _columns(connection, schema) == after

    revision = _revision_module()
    with engine.begin() as connection:  # the statements themselves are idempotent
        connection.execute(text(f'SET search_path TO "{schema}"'))
        for statement in [*revision.UPGRADE, *revision.index_statements()]:
            connection.execute(text(statement))
    with engine.connect() as connection:
        assert _columns(connection, schema) == after
        assert _pending_index(connection, schema) is not None

    with engine.begin() as connection:
        connection.execute(text(f'SET search_path TO "{schema}"'))
        for statement in revision.DOWNGRADE:
            connection.execute(text(statement))
    with engine.connect() as connection:
        assert _columns(connection, schema) == before
        assert _version(connection, schema) == _HEAD  # the statements alone leave the stamp on the new revision
        assert _pending_index(connection, schema) is None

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


def test_the_switch_is_off_in_the_control_row_and_the_pending_index_has_the_predicate_of_the_queue(
    schema_settings,
) -> None:
    from codemie.repository.cli_analytics.postgres.price_meta_switch import PENDING_META_ON

    settings, engine = schema_settings
    schema = settings.schema
    migrations.run_migrations(settings)

    with engine.begin() as connection:
        connection.execute(text(f'SET search_path TO "{schema}"'))
        rows = connection.execute(
            text("SELECT price_meta_enabled, price_meta_operator_disabled FROM session_sort_keys_control")
        ).all()
        assert rows and all(tuple(row) == (False, False) for row in rows)

        partial, valid, definition, predicate = _pending_index(connection, schema)
        assert partial and valid
        assert "ON " in definition and "(session_id)" in definition and "session_dims" in definition
        # The index must hold exactly the queue: its predicate equals the one Postgres derives from the constant.
        connection.execute(
            text(f"CREATE INDEX probe_same_predicate ON session_dims (session_id) WHERE {PENDING_META_ON}")
        )
        probe = connection.execute(
            text(
                "SELECT pg_get_expr(i.indpred, i.indrelid) FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                "WHERE c.relnamespace = to_regnamespace(:s) AND c.relname = 'probe_same_predicate'"
            ),
            {"s": schema},
        ).scalar()
        assert predicate == probe
