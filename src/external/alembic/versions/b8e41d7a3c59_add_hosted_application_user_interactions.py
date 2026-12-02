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

"""Add the hosted application user interactions table.

Revision ID: b8e41d7a3c59
Revises: e4c1a7b9d2f6

Usage is counted from the release: the table is written by the live open path only, one record per
(application, user) at their latest open. There is no backfill of historical opens.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision: str = "b8e41d7a3c59"
down_revision: str = "e4c1a7b9d2f6"
branch_labels: tuple[str, ...] | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "hosted_application_user_interactions",
        sa.Column("app_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column("last_opened_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("app_id", "user_id"),
        sa.ForeignKeyConstraint(["app_id"], ["hosted_applications.id"], ondelete="CASCADE"),
        sa.CheckConstraint("char_length(user_id) BETWEEN 1 AND 255"),
    )


def downgrade() -> None:
    op.drop_table("hosted_application_user_interactions")
