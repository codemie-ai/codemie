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

"""Round trip and model parity of the EPMCDME-17754 consolidated revisions against a real PostgreSQL.

Skipped unless ``HOSTED_TEST_DATABASE_URL`` points at a server the test may create and drop databases on. The real
``env.py`` is driven from base in a throwaway database, as ``tests/codemie_acs/conftest.py`` does.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Iterator
from typing import Any

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Column, String, Table, create_engine, text
from sqlalchemy.engine import Engine, make_url
from sqlmodel import SQLModel

from codemie.clients.postgres import PostgresClient
from codemie.configs import config

HOSTED_TEST_DATABASE_URL = os.environ.get("HOSTED_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(not HOSTED_TEST_DATABASE_URL, reason="HOSTED_TEST_DATABASE_URL is not set")

MAIN_HEAD = "9d3b6e0a4f17"
CODEMINIONS_HEAD = "8b1d5e6f2a90"
SCHEMA = config.DEFAULT_DB_SCHEMA
CODEMINIONS_TABLES = 10
# Alembic cannot compare an expression index with the reflected one and reports it as a remove plus an add; the DDL
# is identical to the pre-consolidation chain, so only this index is left out of the parity check.
EXPRESSION_INDEXES = {"ix_codeminions_events_tool_call_id"}
ADDED_COLUMNS = (
    ("conversations", "history_tombstones"),
    ("assistants", "codeminion"),
    ("assistant_configurations", "codeminion"),
)


def _reset_engine_caches() -> None:
    PostgresClient._engines.clear()
    PostgresClient._async_engines.clear()
    PostgresClient._ledger_async_engines.clear()
    PostgresClient._ledger_stream_slots.clear()


def _alembic_config() -> Config:
    cfg = Config(config.ALEMBIC_INI_PATH)
    cfg.set_main_option("script_location", str(config.ALEMBIC_MIGRATIONS_DIR))
    return cfg


@pytest.fixture
def migration_db(monkeypatch: pytest.MonkeyPatch) -> Iterator[Engine]:
    """Create a throwaway database, point ``config.PG_URL`` at it and return an engine on it."""
    admin_url = make_url(HOSTED_TEST_DATABASE_URL).set(drivername="postgresql")
    name = f"mig_17754_{secrets.token_hex(4)}"
    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with admin_engine.connect() as admin:
        admin.execute(text(f'CREATE DATABASE "{name}"'))
    db_url = admin_url.set(database=name)
    monkeypatch.setattr(config, "PG_URL", db_url.render_as_string(False))
    _reset_engine_caches()
    # The suite-wide autouse fixture replaces PostgresClient.get_engine with a mock; env.py needs a real engine.
    engine = create_engine(db_url, connect_args={"options": f"-c search_path={SCHEMA},public"})
    monkeypatch.setattr(PostgresClient, "get_engine", classmethod(lambda cls: engine))
    try:
        yield engine
    finally:
        engine.dispose()
        PostgresClient.cleanup_engine()
        _reset_engine_caches()
        with admin_engine.connect() as admin:
            admin.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin_engine.dispose()


def _scalar(engine: Engine, sql: str, **params: object) -> Any:
    with engine.connect() as conn:
        return conn.execute(text(sql), params).scalar_one()


def _tables(engine: Engine) -> set[str]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = :s "
                "AND (table_name LIKE 'codeminions\\_%' OR table_name = 'integration_gateway_audit')"
            ),
            {"s": SCHEMA},
        )
        return {row[0] for row in rows}


def _has_column(engine: Engine, table: str, column: str) -> bool:
    return bool(
        _scalar(
            engine,
            "SELECT count(*) FROM information_schema.columns WHERE table_schema = :s AND table_name = :t "
            "AND column_name = :c",
            s=SCHEMA,
            t=table,
            c=column,
        )
    )


def _enum_label_present(engine: Engine) -> bool:
    return bool(
        _scalar(
            engine,
            "SELECT count(*) FROM pg_enum e JOIN pg_type t ON t.oid = e.enumtypid "
            "JOIN pg_namespace n ON n.oid = t.typnamespace "
            "WHERE n.nspname = :s AND t.typname = 'assistanttype' AND e.enumlabel = 'CODEMINION'",
            s=SCHEMA,
        )
    )


def test_upgrade_downgrade_round_trip(migration_db: Engine) -> None:
    cfg = _alembic_config()

    command.upgrade(cfg, CODEMINIONS_HEAD)

    tables = _tables(migration_db)
    assert len(tables) == CODEMINIONS_TABLES + 1
    assert "integration_gateway_audit" in tables
    assert "codeminions_approvals" not in tables
    assert not _has_column(migration_db, "codeminions_sessions", "auto_approve")
    for table, column in ADDED_COLUMNS:
        assert _has_column(migration_db, table, column)
    predicate = _scalar(
        migration_db,
        "SELECT pg_get_expr(i.indpred, i.indrelid) FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
        "WHERE c.relname = 'ix_codeminions_session_events_turn_kinds'",
    )
    assert "session.stopped" in predicate
    default = _scalar(
        migration_db,
        "SELECT column_default FROM information_schema.columns WHERE table_schema = :s "
        "AND table_name = 'codeminions_sessions' AND column_name = 'tool_call_policy'",
        s=SCHEMA,
    )
    assert default.startswith("'approve_for_me'")
    assert _enum_label_present(migration_db)

    command.downgrade(cfg, MAIN_HEAD)

    assert _tables(migration_db) == set()
    for table, column in ADDED_COLUMNS:
        assert not _has_column(migration_db, table, column)
    assert not _enum_label_present(migration_db)

    command.upgrade(cfg, CODEMINIONS_HEAD)
    assert len(_tables(migration_db)) == CODEMINIONS_TABLES + 1


def _is_own_diff(diff: tuple | list) -> bool:
    """Whether an autogenerate diff names a table or column that the consolidated revisions own."""
    items = diff if isinstance(diff, list) else [diff]
    for item in items:
        kind = item[0]
        if kind in ("add_table", "remove_table"):
            names = {item[1].name}
        elif kind in ("add_column", "remove_column"):
            names = {item[2], item[3].name}
            if (item[2], item[3].name) in ADDED_COLUMNS:
                return True
        elif kind.endswith("_index") and item[1].name in EXPRESSION_INDEXES:
            continue
        elif kind.endswith("_index") or kind.endswith("_constraint") or kind.endswith("_fk"):
            names = {item[1].table.name}
        else:
            names = {item[2], (item[2], item[3])}
            if (item[2], item[3]) in ADDED_COLUMNS:
                return True
        if any(
            isinstance(n, str) and (n.startswith("codeminions_") or n == "integration_gateway_audit") for n in names
        ):
            return True
    return False


def test_models_match_migrated_schema(migration_db: Engine) -> None:
    # Running env.py imports every model, which is what populates SQLModel.metadata for the comparison below.
    command.upgrade(_alembic_config(), "head")

    # UserDB is declared without a schema while user_enrichment references ``codemie.users``, so the full metadata
    # cannot be sorted by autogenerate; a stand-in for that one referenced table, removed afterwards, lets it resolve.
    stub = Table("users", SQLModel.metadata, Column("id", String), Column("email", String), schema=SCHEMA)
    try:
        diffs = _own_diffs(migration_db)
    finally:
        SQLModel.metadata.remove(stub)

    assert diffs == []


def _own_diffs(engine: Engine) -> list:
    with engine.connect() as conn:
        context = MigrationContext.configure(conn, opts={"compare_type": True})
        return [d for d in compare_metadata(context, SQLModel.metadata) if _is_own_diff(d)]
