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

"""CodeMinions admin bulk operation tables and composite listing/snapshot indexes.

Adds ``codeminions_bulk_operations`` and ``codeminions_bulk_operation_items`` for preview/execute/retry tracking of
bulk admin actions, plus five composite descending indexes on ``codeminions_sessions`` and
``codeminions_session_snapshots`` to support keyset/paginated admin queries.

Plain transactional ``CREATE INDEX`` is intentional here (matching ``c6f15537a1b2``):
- ``env.py`` runs every migration in one transaction holding ``LOCK TABLE alembic_version IN ACCESS EXCLUSIVE MODE``
  to serialize multi-pod startup; an ``autocommit_block()`` would commit that transaction and drop the startup lock
  prematurely.
- Keeping all DDL in one transaction holds the startup lock through revision stamping and rolls back atomically on
  failure on these pilot-sized tables.

Revision ID: b8e4f2a1c9d0
Revises: e19280a1b2c3
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b8e4f2a1c9d0"
down_revision: str | None = "e19280a1b2c3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

BULK_OPERATIONS = "codeminions_bulk_operations"
BULK_OPERATION_ITEMS = "codeminions_bulk_operation_items"
SESSIONS = "codeminions_sessions"
SNAPSHOTS = "codeminions_session_snapshots"

BULK_OPS_ACTOR_INDEX = "ix_codeminions_bulk_operations_actor_user_id"
BULK_OPS_EXPIRES_INDEX = "ix_codeminions_bulk_operations_expires_at"
BULK_ITEMS_OP_INDEX = "ix_codeminions_bulk_operation_items_operation_id"
BULK_ITEMS_SESSION_INDEX = "ix_codeminions_bulk_operation_items_session_id"
BULK_ITEMS_UNIQUE = "uq_codeminions_bulk_operation_items_operation_session"

SESSIONS_PROJECT_CREATED_ID_INDEX = "ix_codeminions_sessions_project_created_at_id"
SESSIONS_USER_CREATED_ID_INDEX = "ix_codeminions_sessions_user_id_created_at_id"
SESSIONS_CREATED_ID_INDEX = "ix_codeminions_sessions_created_at_id"
SNAPSHOTS_SESSION_TAKEN_ID_INDEX = "ix_codeminions_session_snapshots_session_id_taken_at_id"
SNAPSHOTS_TAKEN_ID_INDEX = "ix_codeminions_session_snapshots_taken_at_id"

_CREATED_AT_DESC = "created_at DESC"
_TAKEN_AT_DESC = "taken_at DESC"
_ID_DESC = "id DESC"


def _is_postgresql() -> bool:
    ctx = op.get_context()
    if ctx is not None and ctx.dialect is not None:
        return ctx.dialect.name == "postgresql"
    bind = op.get_bind()
    return bind is not None and bind.dialect.name == "postgresql"


def _existing_table_indexes() -> tuple[tuple[str, str, list[object]], ...]:
    return (
        (SESSIONS_PROJECT_CREATED_ID_INDEX, SESSIONS, ["project", sa.text(_CREATED_AT_DESC), sa.text(_ID_DESC)]),
        (SESSIONS_USER_CREATED_ID_INDEX, SESSIONS, ["user_id", sa.text(_CREATED_AT_DESC), sa.text(_ID_DESC)]),
        (SESSIONS_CREATED_ID_INDEX, SESSIONS, [sa.text(_CREATED_AT_DESC), sa.text(_ID_DESC)]),
        (
            SNAPSHOTS_SESSION_TAKEN_ID_INDEX,
            SNAPSHOTS,
            ["session_id", sa.text(_TAKEN_AT_DESC), sa.text(_ID_DESC)],
        ),
        (SNAPSHOTS_TAKEN_ID_INDEX, SNAPSHOTS, [sa.text(_TAKEN_AT_DESC), sa.text(_ID_DESC)]),
    )


def upgrade() -> None:
    if _is_postgresql():
        op.execute("SET LOCAL lock_timeout = '5s'")

    op.create_table(
        BULK_OPERATIONS,
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("actor_user_id", sa.String(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("scope", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False, server_default="previewed"),
        sa.Column("eligible_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("ineligible_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("executed_at", sa.DateTime(), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(), nullable=True),
    )
    op.create_index(BULK_OPS_ACTOR_INDEX, BULK_OPERATIONS, ["actor_user_id"])
    op.create_index(BULK_OPS_EXPIRES_INDEX, BULK_OPERATIONS, ["expires_at"])

    op.create_table(
        BULK_OPERATION_ITEMS,
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column(
            "operation_id",
            sa.String(),
            sa.ForeignKey(f"{BULK_OPERATIONS}.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("eligible", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("outcome", sa.String(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("shutdown_confirmed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("retryable", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("status_snapshot", sa.String(), nullable=True),
        sa.Column("revoked_snapshot", sa.Boolean(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("operation_id", "session_id", name=BULK_ITEMS_UNIQUE),
    )
    op.create_index(BULK_ITEMS_OP_INDEX, BULK_OPERATION_ITEMS, ["operation_id"])
    op.create_index(BULK_ITEMS_SESSION_INDEX, BULK_OPERATION_ITEMS, ["session_id"])

    for idx_name, table_name, columns in _existing_table_indexes():
        op.create_index(idx_name, table_name, columns, if_not_exists=True)


def downgrade() -> None:
    for idx_name, table_name, _columns in reversed(_existing_table_indexes()):
        op.drop_index(idx_name, table_name=table_name, if_exists=True)

    op.drop_index(BULK_ITEMS_SESSION_INDEX, table_name=BULK_OPERATION_ITEMS)
    op.drop_index(BULK_ITEMS_OP_INDEX, table_name=BULK_OPERATION_ITEMS)
    op.drop_table(BULK_OPERATION_ITEMS)

    op.drop_index(BULK_OPS_EXPIRES_INDEX, table_name=BULK_OPERATIONS)
    op.drop_index(BULK_OPS_ACTOR_INDEX, table_name=BULK_OPERATIONS)
    op.drop_table(BULK_OPERATIONS)
