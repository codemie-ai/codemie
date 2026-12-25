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

"""Upgrade/downgrade tests for Alembic revision ``e19280a1b2c3`` (CodeMinions background jobs)."""

from __future__ import annotations

import importlib.util
import io
import os
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

MIGRATION_PATH = (
    Path(__file__).resolve().parents[4]
    / "src"
    / "external"
    / "alembic"
    / "versions"
    / "e19280a1b2c3_codeminions_background_jobs.py"
)


def _load_migration():
    assert MIGRATION_PATH.is_file(), f"Missing migration file: {MIGRATION_PATH}"
    spec = importlib.util.spec_from_file_location("e19280a1b2c3_codeminions_background_jobs", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _render_sql(module, fn_name: str) -> str:
    buf = io.StringIO()
    ctx = MigrationContext.configure(
        dialect_name="postgresql",
        opts={"as_sql": True, "output_buffer": buf},
    )
    with Operations.context(ctx):
        getattr(module, fn_name)()
    return buf.getvalue()


def test_background_migration_sql_upgrade_and_downgrade():
    module = _load_migration()
    assert module.revision == "e19280a1b2c3"
    assert module.down_revision == "d3f6b8a2c150"

    upgrade_sql = _render_sql(module, "upgrade")
    assert "SET LOCAL lock_timeout = '5s'" in upgrade_sql
    assert "ADD COLUMN IF NOT EXISTS limit_scope" in upgrade_sql
    assert "ADD COLUMN IF NOT EXISTS background_overflow_at" in upgrade_sql
    assert "background_hold" not in upgrade_sql
    assert "CREATE TABLE IF NOT EXISTS codeminions_background_tasks" in upgrade_sql
    assert "ix_codeminions_background_tasks_session_status" in upgrade_sql
    assert "ix_codeminions_background_tasks_active" in upgrade_sql
    assert "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS uq_codeminions_events_background_delivery" in upgrade_sql
    assert "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_codeminions_events_background_task_event" in upgrade_sql
    assert "CREATE INDEX CONCURRENTLY IF NOT EXISTS" in upgrade_sql
    assert "DROP INDEX CONCURRENTLY IF EXISTS" in upgrade_sql
    assert "payload->>'delivery_id'" in upgrade_sql
    assert "payload->>'event_id'" in upgrade_sql
    assert "WHERE kind = 'background.turn.started'" in upgrade_sql
    for kind in (
        "background.task.started",
        "background.task.event",
        "background.task.ended",
        "background.turn.started",
        "background.turn.ended",
    ):
        assert kind in upgrade_sql
    assert "ix_codeminions_session_events_activity_kinds" in upgrade_sql
    assert "ix_codeminions_session_events_opener_kinds" in upgrade_sql
    assert "ix_codeminions_session_events_turn_kinds" in upgrade_sql

    downgrade_sql = _render_sql(module, "downgrade")
    assert "DROP INDEX CONCURRENTLY IF EXISTS uq_codeminions_events_background_delivery" in downgrade_sql
    assert "DROP INDEX CONCURRENTLY IF EXISTS ix_codeminions_events_background_task_event" in downgrade_sql
    assert "DROP TABLE IF EXISTS codeminions_background_tasks" in downgrade_sql
    assert "DROP COLUMN IF EXISTS background_overflow_at" in downgrade_sql
    assert "DROP COLUMN IF EXISTS limit_scope" in downgrade_sql
    assert "background.turn.ended" not in downgrade_sql
    assert "background.task.started" not in downgrade_sql


@pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)
def test_background_migration_upgrade_downgrade_pg():
    module = _load_migration()
    schema = f"cm_bg_mig_{uuid4().hex[:12]}"
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"])
    try:
        with engine.begin() as conn:
            conn.execute(text(f"CREATE SCHEMA {schema}"))
            conn.execute(text(f"SET LOCAL search_path TO {schema}"))
            conn.execute(
                text(
                    """
                    CREATE TABLE codeminions_sessions (
                        id VARCHAR PRIMARY KEY
                    );
                    CREATE TABLE codeminions_channel_positions (
                        session_id VARCHAR PRIMARY KEY REFERENCES codeminions_sessions(id) ON DELETE CASCADE
                    );
                    CREATE TABLE codeminions_session_events (
                        id VARCHAR PRIMARY KEY,
                        session_id VARCHAR NOT NULL REFERENCES codeminions_sessions(id) ON DELETE CASCADE,
                        ordinal BIGINT NOT NULL,
                        kind VARCHAR NOT NULL,
                        payload JSONB NOT NULL
                    );
                    CREATE INDEX ix_codeminions_session_events_activity_kinds
                        ON codeminions_session_events (session_id, ordinal)
                        WHERE kind IN ('user.message', 'user.answer', 'agent.turn_end', 'agent.question',
                                       'approval.requested', 'approval.decided');
                    CREATE INDEX ix_codeminions_session_events_opener_kinds
                        ON codeminions_session_events (session_id, ordinal)
                        WHERE kind IN ('user.message', 'user.answer', 'approval.decided', 'agent.turn_end',
                                       'session.stopped', 'message.refused', 'session.status');
                    CREATE INDEX ix_codeminions_session_events_turn_kinds
                        ON codeminions_session_events (session_id, ordinal)
                        WHERE kind IN ('agent.turn_end', 'session.stopped', 'setup.done');
                    """
                )
            )
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                module.upgrade()

            cols = {
                (r[0], r[1]): (r[2], r[3])
                for r in conn.execute(
                    text(
                        """
                        SELECT table_name, column_name, is_nullable, column_default
                        FROM information_schema.columns
                        WHERE table_schema = :schema
                          AND (
                              (table_name = 'codeminions_sessions' AND column_name = 'limit_scope')
                              OR (
                                  table_name = 'codeminions_channel_positions'
                                  AND column_name = 'background_overflow_at'
                              )
                          )
                        """
                    ),
                    {"schema": schema},
                ).all()
            }
            assert cols[("codeminions_sessions", "limit_scope")][0] == "YES"
            assert cols[("codeminions_channel_positions", "background_overflow_at")][0] == "YES"

            indexes = {
                r[0]: r[1]
                for r in conn.execute(
                    text("SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = :schema"),
                    {"schema": schema},
                ).all()
            }
            assert "uq_codeminions_events_background_delivery" in indexes
            assert "UNIQUE INDEX" in indexes["uq_codeminions_events_background_delivery"]
            assert "background.turn.started" in indexes["uq_codeminions_events_background_delivery"]
            assert "ix_codeminions_events_background_task_event" in indexes
            assert "ix_codeminions_background_tasks_session_status" in indexes
            assert "ix_codeminions_background_tasks_active" in indexes
            assert "background.task.started" in indexes["ix_codeminions_session_events_activity_kinds"]
            assert "background.turn.ended" in indexes["ix_codeminions_session_events_activity_kinds"]
            assert "background.turn.started" in indexes["ix_codeminions_session_events_opener_kinds"]
            assert "background.turn.ended" in indexes["ix_codeminions_session_events_opener_kinds"]
            assert "background.turn.ended" in indexes["ix_codeminions_session_events_turn_kinds"]
            assert "background.turn.started" not in indexes["ix_codeminions_session_events_turn_kinds"]

            conn.execute(text("INSERT INTO codeminions_sessions (id) VALUES ('s1')"))
            conn.execute(
                text(
                    """
                    INSERT INTO codeminions_session_events (id, session_id, ordinal, kind, payload)
                    VALUES ('e1', 's1', 1, 'background.turn.started', '{"delivery_id": "d1"}'::jsonb)
                    """
                )
            )
            with pytest.raises(IntegrityError):
                with conn.begin_nested():
                    conn.execute(
                        text(
                            """
                            INSERT INTO codeminions_session_events (id, session_id, ordinal, kind, payload)
                            VALUES ('e2', 's1', 2, 'background.turn.started', '{"delivery_id": "d1"}'::jsonb)
                            """
                        )
                    )

            with Operations.context(ctx):
                module.downgrade()

            remaining_cols = (
                conn.execute(
                    text(
                        """
                    SELECT column_name FROM information_schema.columns
                    WHERE table_schema = :schema
                      AND column_name IN ('limit_scope', 'background_overflow_at')
                    """
                    ),
                    {"schema": schema},
                )
                .scalars()
                .all()
            )
            assert remaining_cols == []

            downgraded_indexes = {
                r[0]: r[1]
                for r in conn.execute(
                    text("SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = :schema"),
                    {"schema": schema},
                ).all()
            }
            assert "uq_codeminions_events_background_delivery" not in downgraded_indexes
            assert "ix_codeminions_events_background_task_event" not in downgraded_indexes
            assert "ix_codeminions_background_tasks_active" not in downgraded_indexes
            assert "background.task.started" not in downgraded_indexes["ix_codeminions_session_events_activity_kinds"]
            assert "background.turn.started" not in downgraded_indexes["ix_codeminions_session_events_opener_kinds"]
            assert "background.turn.ended" not in downgraded_indexes["ix_codeminions_session_events_turn_kinds"]
    finally:
        with engine.begin() as conn:
            conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        engine.dispose()
