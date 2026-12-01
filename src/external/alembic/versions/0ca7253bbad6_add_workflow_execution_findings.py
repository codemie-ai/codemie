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

"""add_workflow_execution_findings

Revision ID: 0ca7253bbad6
Revises: 50ff2d528663
Create Date: 2026-11-12 00:00:00.000000

EPMCDME-16507: runtime contract findings table plus config_hash and findings_total on workflow_executions.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0ca7253bbad6"
down_revision: Union[str, None] = "50ff2d528663"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "workflow_execution_state_findings",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("date", sa.DateTime(), nullable=True),
        sa.Column("update_date", sa.DateTime(), nullable=True),
        sa.Column("execution_id", sa.String(), nullable=False),
        sa.Column("execution_state_id", sa.String(), nullable=False),
        sa.Column("state_id", sa.String(), nullable=False),
        sa.Column("iteration_key", sa.String(), nullable=False),
        sa.Column("check", sa.String(), nullable=False),
        sa.Column("field", sa.String(), nullable=False),
        sa.Column("expected", sa.String(), nullable=True),
        sa.Column("actual", sa.String(), nullable=True),
        sa.Column("mode", sa.String(), nullable=False),
        sa.Column("message", sa.String(), nullable=False),
        sa.Column("provenance", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "execution_id", "state_id", "iteration_key", "check", "field", name="uq_wf_state_finding_identity"
        ),
    )
    op.create_index(
        "ix_workflow_execution_state_findings_execution_id",
        "workflow_execution_state_findings",
        ["execution_id"],
    )
    op.create_index(
        "ix_workflow_execution_state_findings_execution_state_id",
        "workflow_execution_state_findings",
        ["execution_state_id"],
    )
    op.add_column("workflow_executions", sa.Column("config_hash", sa.String(), nullable=True))
    op.add_column(
        "workflow_executions",
        sa.Column("findings_total", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )


def downgrade() -> None:
    op.drop_column("workflow_executions", "findings_total")
    op.drop_column("workflow_executions", "config_hash")
    op.drop_index("ix_workflow_execution_state_findings_execution_state_id", "workflow_execution_state_findings")
    op.drop_index("ix_workflow_execution_state_findings_execution_id", "workflow_execution_state_findings")
    op.drop_table("workflow_execution_state_findings")
