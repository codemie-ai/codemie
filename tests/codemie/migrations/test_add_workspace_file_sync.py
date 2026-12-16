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

"""Tests for the add_workspace_file_sync migration (EPMCDME-18557).

The recorder tests need no database. The PostgreSQL tests run the real ``env.py`` and are skipped unless
``HOSTED_TEST_DATABASE_URL`` points at a server the test may create and drop databases on.
"""

from __future__ import annotations

import importlib
import os
import secrets
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url

from codemie.clients.postgres import PostgresClient
from codemie.configs import config

MODULE = "external.alembic.versions.a9c4e7b2d5f1_add_workspace_file_sync"
PREVIOUS_HEAD = "c7d8e9f0a1b2"
NEW_HEAD = "a9c4e7b2d5f1"
FILE_COLUMNS = (
    "source",
    "sync_state",
    "sync_reason",
    "confirmed_sha256",
    "file_id",
    "delivered_path",
    "origin_blob_owner",
    "origin_blob_name",
    "reference_path",
)
BINDING_COLUMNS = ("supports_files", "start_id", "mirrored_start_id")
SCHEMA = config.DEFAULT_DB_SCHEMA
HOSTED_TEST_DATABASE_URL = os.environ.get("HOSTED_TEST_DATABASE_URL")
PATH_UNIQUE = "uq_agent_workspace_files_workspace_path"


class _OpRecorder:
    """Minimal stand-in for alembic's `op`, recording the calls a migration makes."""

    def __init__(self):
        self.calls: list[tuple[str, object]] = []

    def add_column(self, table_name, column):
        self.calls.append(("add_column", (table_name, column)))

    def drop_column(self, table_name, column_name):
        self.calls.append(("drop_column", (table_name, column_name)))

    def create_index(self, index_name, table_name, columns, **kwargs):
        self.calls.append(("create_index", (index_name, table_name, tuple(columns), kwargs)))

    def drop_index(self, index_name, table_name=None):
        self.calls.append(("drop_index", (index_name, table_name)))

    def drop_constraint(self, name, table, type_=None):
        self.calls.append(("drop_constraint", (name, table, type_)))

    def create_unique_constraint(self, name, table, columns):
        self.calls.append(("create_unique_constraint", (name, table, tuple(columns))))

    def execute(self, sqltext, *args, **kwargs):
        self.calls.append(("execute", str(sqltext)))


def _module():
    return importlib.import_module(MODULE)


def _run(monkeypatch, step: str) -> _OpRecorder:
    module = _module()
    recorder = _OpRecorder()
    monkeypatch.setattr(module, "op", recorder)
    getattr(module, step)()
    return recorder


def _added(recorder: _OpRecorder, table: str) -> dict[str, sa.Column]:
    return {call[1][1].name: call[1][1] for call in recorder.calls if call[0] == "add_column" and call[1][0] == table}


def test_upgrade_adds_the_sync_columns_with_the_defaults_the_models_expect(monkeypatch):
    recorder = _run(monkeypatch, "upgrade")

    files = _added(recorder, "agent_workspace_files")
    assert set(files) == set(FILE_COLUMNS)
    assert (files["source"].nullable, str(files["source"].server_default.arg)) == (False, "chat")
    assert (files["sync_state"].nullable, str(files["sync_state"].server_default.arg)) == (False, "synced")
    assert all(files[name].nullable for name in FILE_COLUMNS if name not in ("source", "sync_state"))
    assert set(_added(recorder, "agent_workspaces")) == {"pending_notes"}
    bindings = _added(recorder, "codeminions_bindings")
    assert set(bindings) == set(BINDING_COLUMNS)
    assert isinstance(bindings["supports_files"].type, sa.Boolean) and not bindings["supports_files"].nullable
    assert "false" in str(bindings["supports_files"].server_default.arg).lower()


def test_upgrade_replaces_the_unique_constraint_by_the_final_index_directly(monkeypatch):
    recorder = _run(monkeypatch, "upgrade")

    kinds = [call[0] for call in recorder.calls]
    assert kinds.count("drop_constraint") == 1 and kinds.count("create_index") == 1  # no create-then-alter
    [(name, table, columns, kwargs)] = [call[1] for call in recorder.calls if call[0] == "create_index"]
    assert (name, table, columns) == (PATH_UNIQUE, "agent_workspace_files", ("workspace_id", "path"))
    assert kwargs["unique"] is True and "pending_put" in str(kwargs["postgresql_where"])


def test_downgrade_removes_exactly_the_added_columns_and_restores_the_constraint(monkeypatch):
    recorder = _run(monkeypatch, "downgrade")

    dropped = {(c[1][0], c[1][1]) for c in recorder.calls if c[0] == "drop_column"}
    assert dropped == (
        {("agent_workspace_files", name) for name in FILE_COLUMNS}
        | {("agent_workspaces", "pending_notes")}
        | {("codeminions_bindings", name) for name in BINDING_COLUMNS}
    )
    kinds = [call[0] for call in recorder.calls]
    assert kinds.index("drop_index") < kinds.index("execute") < kinds.index("create_unique_constraint")
    statements = [call[1] for call in recorder.calls if call[0] == "execute"]
    assert len(statements) == 1 and statements[0].startswith("DELETE") and "pending_put" in statements[0]
    # the rows that would violate the constraint go before the columns the statement reads are dropped
    assert recorder.calls.index(("execute", statements[0])) < recorder.calls.index(
        ("drop_column", ("agent_workspace_files", "sync_state"))
    )


def test_the_new_revision_chains_onto_the_previous_head_and_is_the_only_head():
    script = ScriptDirectory(str(Path(__file__).resolve().parents[3] / "src" / "external" / "alembic"))
    revision = script.get_revision(NEW_HEAD)

    assert revision is not None
    assert revision.down_revision == PREVIOUS_HEAD
    assert script.get_heads() == [NEW_HEAD], f"expected a single Alembic head, got {script.get_heads()}"


# ---------------------------------------------------------------------------------------------------------------------
# PostgreSQL round trip
# ---------------------------------------------------------------------------------------------------------------------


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
    if not HOSTED_TEST_DATABASE_URL:
        pytest.skip("HOSTED_TEST_DATABASE_URL is not set")
    admin_url = make_url(HOSTED_TEST_DATABASE_URL).set(drivername="postgresql")
    name = f"mig_file_sync_{secrets.token_hex(4)}"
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


def _column_default(engine: Engine, table: str, column: str) -> Any:
    with engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT column_default FROM information_schema.columns WHERE table_schema = :s "
                "AND table_name = :t AND column_name = :c"
            ),
            {"s": SCHEMA, "t": table, "c": column},
        ).scalar_one_or_none()


def _has_column(engine: Engine, table: str, column: str) -> bool:
    with engine.connect() as conn:
        return bool(
            conn.execute(
                text(
                    "SELECT count(*) FROM information_schema.columns WHERE table_schema = :s "
                    "AND table_name = :t AND column_name = :c"
                ),
                {"s": SCHEMA, "t": table, "c": column},
            ).scalar_one()
        )


def _insert_existing_rows(engine: Engine) -> tuple[str, str]:
    """Insert one workspace file and one session binding as they exist before this revision."""
    workspace_id = uuid.uuid4().hex
    file_id = uuid.uuid4().hex
    session_id = uuid.uuid4().hex
    binding_id = uuid.uuid4().hex
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO agent_workspaces (id, conversation_id, user_id, status) "
                "VALUES (:id, 'conv', 'user', 'active')"
            ),
            {"id": workspace_id},
        )
        conn.execute(
            text(
                "INSERT INTO agent_workspace_files (id, workspace_id, path, blob_owner, blob_name, mime_type, "
                "checksum, size, version) VALUES (:id, :w, '/a.txt', 'o', 'b', 'text/plain', 'c', 1, 1)"
            ),
            {"id": file_id, "w": workspace_id},
        )
        conn.execute(
            text(
                "INSERT INTO codeminions_sessions (id, user_id, task, configuration, configuration_version, state, "
                "phase, version, created_at, updated_at, state_since) "
                "VALUES (:id, 'user', 'task', '{}'::json, 1, 'starting', 'setup', 1, now(), now(), now())"
            ),
            {"id": session_id},
        )
        conn.execute(
            text(
                "INSERT INTO codeminions_bindings (id, session_id, actor_name, kind, created_at, hello_due) "
                "VALUES (:id, :s, :a, 'session', now(), false)"
            ),
            {"id": binding_id, "s": session_id, "a": f"actor-{binding_id}"},
        )
    return file_id, binding_id


def test_upgrade_gives_existing_rows_defaults_and_downgrade_is_clean(migration_db: Engine) -> None:
    cfg = _alembic_config()
    command.upgrade(cfg, PREVIOUS_HEAD)
    file_id, binding_id = _insert_existing_rows(migration_db)

    command.upgrade(cfg, NEW_HEAD)

    for column in FILE_COLUMNS:
        assert _has_column(migration_db, "agent_workspace_files", column)
    for column in BINDING_COLUMNS:
        assert _has_column(migration_db, "codeminions_bindings", column)
    with migration_db.connect() as conn:
        file_row = conn.execute(
            text(
                "SELECT source, sync_state, confirmed_sha256, file_id, delivered_path "
                "FROM agent_workspace_files WHERE id = :id"
            ),
            {"id": file_id},
        ).one()
        binding_row = conn.execute(
            text("SELECT supports_files FROM codeminions_bindings WHERE id = :id"), {"id": binding_id}
        ).one()
    assert tuple(file_row) == ("chat", "synced", None, None, None)
    assert binding_row[0] is False

    # an upload staged next to the file it replaces is allowed now; the old constraint cannot hold it
    with migration_db.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO agent_workspace_files (id, workspace_id, path, blob_owner, blob_name, mime_type, checksum, "
                "size, version, sync_state) SELECT 'staged-1', workspace_id, path, 'o', 'b2', 'text/plain', 'c2', 1, 1, "
                "'pending_put' FROM agent_workspace_files WHERE id = :id"
            ),
            {"id": file_id},
        )

    command.downgrade(cfg, PREVIOUS_HEAD)

    for column in FILE_COLUMNS:
        assert not _has_column(migration_db, "agent_workspace_files", column)
    for column in BINDING_COLUMNS:
        assert not _has_column(migration_db, "codeminions_bindings", column)
    with migration_db.connect() as conn:
        assert [row[0] for row in conn.execute(text("SELECT id FROM agent_workspace_files"))] == [file_id]
        constraint = conn.execute(
            text("SELECT count(*) FROM pg_constraint WHERE conname = :n AND contype = 'u'"), {"n": PATH_UNIQUE}
        ).scalar_one()
    assert constraint == 1

    command.upgrade(cfg, NEW_HEAD)
    assert _has_column(migration_db, "agent_workspace_files", "sync_state")
    assert _column_default(migration_db, "agent_workspace_files", "sync_state") is not None
