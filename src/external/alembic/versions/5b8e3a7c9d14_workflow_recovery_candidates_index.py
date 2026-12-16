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


"""Add partial index serving the workflow recovery candidate query.

Revision ID: 5b8e3a7c9d14
Revises: c7d2e9a4b1f6
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "5b8e3a7c9d14"
down_revision: Union[str, None] = "c7d2e9a4b1f6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_INDEX_NAME = "ix_workflow_executions_recovery_candidates"
_TABLE = "workflow_executions"
_PREDICATE = (
    "parent_execution_id IS NULL AND recovery_generation IS NOT NULL AND overall_status IN ('IN_PROGRESS','RECOVERING')"
)


def upgrade() -> None:
    # CONCURRENTLY cannot run inside a transaction block.
    with op.get_context().autocommit_block():
        op.create_index(
            _INDEX_NAME,
            _TABLE,
            ["overall_status"],
            postgresql_where=sa.text(_PREDICATE),
            postgresql_concurrently=True,
            if_not_exists=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(
            _INDEX_NAME,
            table_name=_TABLE,
            postgresql_concurrently=True,
            if_exists=True,
        )
