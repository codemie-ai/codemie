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

"""integration_gateway_audit: the audit trail of every call through the integration gateway (EPMCDME-17754)

Revision ID: 3f7a91c2d4e8
Revises: 9d3b6e0a4f17
Create Date: 2026-12-09 10:00:00.000000

Creates the audit table of the integration gateway.

* ``integration_gateway_audit`` holds one row per gateway decision: the caller, the request, the approval and the
  credential it concerned, the ``tool_call_id`` it belongs to, and the ``lane`` (``integration`` or ``fast``) that
  selects its retention.
* ``ix_integration_gateway_audit_time`` indexes ``time``.
* ``ix_integration_gateway_audit_lane_time`` indexes ``lane`` and ``time``.

Transaction notes:

* The revision runs in the single transaction ``env.py`` opens for the whole upgrade.
* The indexes are plain ``CREATE INDEX`` statements, deliberately neither ``CONCURRENTLY`` nor inside
  ``autocommit_block()``, because an autocommit block would commit that transaction. The table is new, so nothing else
  reads or writes it while they build.

Downgrade drops both indexes and the table.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "3f7a91c2d4e8"
down_revision: Union[str, None] = "9d3b6e0a4f17"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "integration_gateway_audit"
TIME_INDEX = "ix_integration_gateway_audit_time"
LANE_INDEX = "ix_integration_gateway_audit_lane_time"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("decision", sa.String(), nullable=False),
        sa.Column("reason", sa.String(), nullable=True),
        sa.Column("caller_kind", sa.String(), nullable=True),
        sa.Column("caller_iss", sa.String(), nullable=True),
        sa.Column("caller_sub", sa.String(), nullable=True),
        sa.Column("user_id", sa.String(), nullable=True),
        sa.Column("project", sa.String(), nullable=True),
        sa.Column("caller_attributes", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column("method", sa.String(), nullable=True),
        sa.Column("url", sa.String(), nullable=True),
        sa.Column("route", sa.String(), nullable=True),
        sa.Column("request_id", sa.String(), nullable=True),
        sa.Column("trace_id", sa.String(), nullable=True),
        sa.Column("approval_id", sa.String(), nullable=True),
        sa.Column("credential_id", sa.String(), nullable=True),
        sa.Column("credential_fp", sa.String(), nullable=True),
        sa.Column("tool_call_id", sa.String(), nullable=True),
        sa.Column("lane", sa.Text(), nullable=False, server_default=sa.text("'integration'")),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(TIME_INDEX, TABLE, ["time"])
    op.create_index(LANE_INDEX, TABLE, ["lane", "time"])


def downgrade() -> None:
    op.drop_index(LANE_INDEX, table_name=TABLE)
    op.drop_index(TIME_INDEX, table_name=TABLE)
    op.drop_table(TABLE)
