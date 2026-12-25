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

"""CodeMinions background jobs and monitors: limit_scope, background_tasks table, overflow timestamp, and indexes.

Revision ID: e19280a1b2c3
Revises: d3f6b8a2c150
Create Date: 2026-12-23 14:00:00.000000
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "e19280a1b2c3"
down_revision: Union[str, Sequence[str], None] = "d3f6b8a2c150"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SESSIONS = "codeminions_sessions"
POSITIONS = "codeminions_channel_positions"
EVENTS = "codeminions_session_events"
BACKGROUND_TASKS = "codeminions_background_tasks"

BACKGROUND_TASKS_SESSION_STATUS_INDEX = "ix_codeminions_background_tasks_session_status"
BACKGROUND_TASKS_ACTIVE_INDEX = "ix_codeminions_background_tasks_active"
BACKGROUND_TASKS_ACTIVE_SQL = "status = 'running' OR pending_delivery_id IS NOT NULL"

BACKGROUND_DELIVERY_INDEX = "uq_codeminions_events_background_delivery"
BACKGROUND_DELIVERY_EXPR = "(payload->>'delivery_id')"
BACKGROUND_DELIVERY_SQL = "kind = 'background.turn.started'"

BACKGROUND_TASK_EVENT_INDEX = "ix_codeminions_events_background_task_event"
BACKGROUND_TASK_EVENT_EXPR = "(payload->>'event_id')"
BACKGROUND_TASK_EVENT_SQL = "kind = 'background.task.event'"

ACTIVITY_KINDS_INDEX = "ix_codeminions_session_events_activity_kinds"
ACTIVITY_KINDS_OLD_SQL = (
    "kind IN ('user.message', 'user.answer', 'agent.turn_end', 'agent.question', "
    "'approval.requested', 'approval.decided')"
)
ACTIVITY_KINDS_NEW_SQL = (
    "kind IN ('user.message', 'user.answer', 'agent.turn_end', 'agent.question', "
    "'approval.requested', 'approval.decided', "
    "'background.task.started', 'background.task.event', 'background.task.ended', "
    "'background.turn.started', 'background.turn.ended')"
)

OPENER_KINDS_INDEX = "ix_codeminions_session_events_opener_kinds"
OPENER_KINDS_OLD_SQL = (
    "kind IN ('user.message', 'user.answer', 'approval.decided', 'agent.turn_end', 'session.stopped', "
    "'message.refused', 'session.status')"
)
OPENER_KINDS_NEW_SQL = (
    "kind IN ('user.message', 'user.answer', 'approval.decided', 'agent.turn_end', 'session.stopped', "
    "'message.refused', 'session.status', 'background.turn.started', 'background.turn.ended')"
)

TURN_KINDS_INDEX = "ix_codeminions_session_events_turn_kinds"
TURN_KINDS_OLD_SQL = "kind IN ('agent.turn_end', 'session.stopped', 'setup.done')"
TURN_KINDS_NEW_SQL = "kind IN ('agent.turn_end', 'session.stopped', 'setup.done', 'background.turn.ended')"


def _index_status(name: str) -> tuple[bool, bool]:
    """Return ``(exists, is_valid)`` for index ``name`` in ``current_schema()`` (offline SQL mode returns False/False)."""
    ctx = op.get_context()
    if ctx.as_sql:
        return False, False
    row = (
        op.get_bind()
        .execute(
            sa.text(
                """
            SELECT i.indisvalid
            FROM pg_index i
            JOIN pg_class c ON c.oid = i.indexrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = current_schema() AND c.relname = :name
            """
            ),
            {"name": name},
        )
        .first()
    )
    if row is None:
        return False, False
    return True, bool(row[0])


def _ensure_valid_concurrent_index(
    name: str,
    columns: list[object],
    *,
    where_sql: str,
    unique: bool = False,
) -> None:
    """Create a concurrent index, dropping any leftover ``INVALID`` index from an interrupted retry first."""
    exists, is_valid = _index_status(name)
    if exists and is_valid:
        return
    if exists:
        op.drop_index(name, table_name=EVENTS, postgresql_concurrently=True, if_exists=True)
    op.create_index(
        name,
        EVENTS,
        columns,
        unique=unique,
        postgresql_where=sa.text(where_sql),
        postgresql_concurrently=True,
        if_not_exists=True,
    )
    if not op.get_context().as_sql and _index_status(name) != (True, True):
        raise RuntimeError(f"Index {name} is invalid after concurrent creation")


def _rebuild_partial_index_concurrently(name: str, where_sql: str) -> None:
    tmp = f"{name}_new"
    _ensure_valid_concurrent_index(tmp, ["session_id", "ordinal"], where_sql=where_sql)
    op.drop_index(name, table_name=EVENTS, postgresql_concurrently=True, if_exists=True)
    op.execute(f"ALTER INDEX {tmp} RENAME TO {name}")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")

    op.execute(f"ALTER TABLE {SESSIONS} ADD COLUMN IF NOT EXISTS limit_scope TEXT")
    op.execute(f"ALTER TABLE {POSITIONS} ADD COLUMN IF NOT EXISTS background_overflow_at TIMESTAMP WITHOUT TIME ZONE")
    op.create_table(
        BACKGROUND_TASKS,
        sa.Column("session_id", sa.String(), sa.ForeignKey(f"{SESSIONS}.id", ondelete="CASCADE"), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.String(length=128), nullable=False),
        sa.Column("task_kind", sa.String(length=128), nullable=False, server_default="unknown"),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="running"),
        sa.Column("pending_delivery_id", sa.String(length=128), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("ended_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("session_id", "generation", "task_id"),
        if_not_exists=True,
    )
    op.create_index(
        BACKGROUND_TASKS_SESSION_STATUS_INDEX,
        BACKGROUND_TASKS,
        ["session_id", "status"],
        if_not_exists=True,
    )
    op.create_index(
        BACKGROUND_TASKS_ACTIVE_INDEX,
        BACKGROUND_TASKS,
        ["session_id", "generation"],
        postgresql_where=sa.text(BACKGROUND_TASKS_ACTIVE_SQL),
        if_not_exists=True,
    )

    with op.get_context().autocommit_block():
        _ensure_valid_concurrent_index(
            BACKGROUND_DELIVERY_INDEX,
            ["session_id", sa.text(BACKGROUND_DELIVERY_EXPR)],
            where_sql=BACKGROUND_DELIVERY_SQL,
            unique=True,
        )
        _ensure_valid_concurrent_index(
            BACKGROUND_TASK_EVENT_INDEX,
            ["session_id", "generation", sa.text(BACKGROUND_TASK_EVENT_EXPR)],
            where_sql=BACKGROUND_TASK_EVENT_SQL,
        )
        _rebuild_partial_index_concurrently(ACTIVITY_KINDS_INDEX, ACTIVITY_KINDS_NEW_SQL)
        _rebuild_partial_index_concurrently(OPENER_KINDS_INDEX, OPENER_KINDS_NEW_SQL)
        _rebuild_partial_index_concurrently(TURN_KINDS_INDEX, TURN_KINDS_NEW_SQL)


def downgrade() -> None:
    with op.get_context().autocommit_block():
        _rebuild_partial_index_concurrently(TURN_KINDS_INDEX, TURN_KINDS_OLD_SQL)
        _rebuild_partial_index_concurrently(OPENER_KINDS_INDEX, OPENER_KINDS_OLD_SQL)
        _rebuild_partial_index_concurrently(ACTIVITY_KINDS_INDEX, ACTIVITY_KINDS_OLD_SQL)
        op.drop_index(BACKGROUND_TASK_EVENT_INDEX, table_name=EVENTS, postgresql_concurrently=True, if_exists=True)
        op.drop_index(BACKGROUND_DELIVERY_INDEX, table_name=EVENTS, postgresql_concurrently=True, if_exists=True)

    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_index(BACKGROUND_TASKS_ACTIVE_INDEX, table_name=BACKGROUND_TASKS, if_exists=True)
    op.drop_index(BACKGROUND_TASKS_SESSION_STATUS_INDEX, table_name=BACKGROUND_TASKS, if_exists=True)
    op.execute(f"DROP TABLE IF EXISTS {BACKGROUND_TASKS}")
    op.execute(f"ALTER TABLE {POSITIONS} DROP COLUMN IF EXISTS background_overflow_at")
    op.execute(f"ALTER TABLE {SESSIONS} DROP COLUMN IF EXISTS limit_scope")
