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

"""Add workflow recovery status labels.

Downgrade rewrites the rows that hold the new labels to FAILED: the older code cannot load them, and cannot
recover such an execution either. PostgreSQL cannot drop a label from an enum, so the two labels stay in the type.

Revision ID: f0a1b2c3d4e5
Revises: a9c4e7b2d5f1
"""

from typing import Sequence, Union

from alembic import op

revision: str = "f0a1b2c3d4e5"
down_revision: Union[str, None] = "a9c4e7b2d5f1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_NEW_STATUSES = ("RECOVERING", "NEEDS_TRIAGE")
# (table, column) pairs that use the workflowexecutionstatusenum type.
_STATUS_COLUMNS = (("workflow_executions", "overall_status"), ("workflow_execution_states", "status"))


def upgrade() -> None:
    op.execute("ALTER TYPE workflowexecutionstatusenum ADD VALUE IF NOT EXISTS 'RECOVERING'")
    op.execute("ALTER TYPE workflowexecutionstatusenum ADD VALUE IF NOT EXISTS 'NEEDS_TRIAGE'")


def downgrade() -> None:
    statuses = ", ".join(f"'{status}'" for status in _NEW_STATUSES)
    for table, column in _STATUS_COLUMNS:
        op.execute(f"UPDATE {table} SET {column} = 'FAILED' WHERE {column} IN ({statuses})")
