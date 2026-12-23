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

"""create_cohorts: cohort, cohort_member and cohort_model_assignment (EPMCDME-19240)

Revision ID: b3c5d7e9f1a2
Revises: 178cdb6d0189
Create Date: 2026-12-18 12:00:00.000000

The assignment key is (kind, key_a, key_b). A custom cohort uses its id as key_a and a NULL key_b; a predefined
cohort uses attribute and value. NULLs compare distinct in a plain unique constraint, so uniqueness is a unique
index on (kind, key_a, coalesce(key_b, '')).
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b3c5d7e9f1a2"
down_revision: Union[str, Sequence[str], None] = "d4f1a8c6b329"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "cohort",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("failure_reason", sa.String(), nullable=True),
        sa.Column("member_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        schema="codemie",
    )
    op.create_index("ux_cohort_name_lower", "cohort", [sa.text("lower(name)")], unique=True, schema="codemie")
    op.create_table(
        "cohort_member",
        sa.Column("cohort_id", sa.String(), nullable=False),
        sa.Column("email", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(["cohort_id"], ["codemie.cohort.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("cohort_id", "email"),
        schema="codemie",
    )
    op.create_index("ix_cohort_member_email", "cohort_member", ["email"], schema="codemie")
    op.create_table(
        "cohort_model_assignment",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("key_a", sa.String(), nullable=False),
        sa.Column("key_b", sa.String(), nullable=True),
        sa.Column("models", postgresql.JSONB(), nullable=False),
        sa.Column("default_model", sa.String(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        schema="codemie",
    )
    op.create_index(
        "uq_cohort_model_assignment_key",
        "cohort_model_assignment",
        ["kind", "key_a", sa.text("coalesce(key_b, '')")],
        unique=True,
        schema="codemie",
    )


def downgrade() -> None:
    op.drop_index("uq_cohort_model_assignment_key", table_name="cohort_model_assignment", schema="codemie")
    op.drop_table("cohort_model_assignment", schema="codemie")
    op.drop_index("ix_cohort_member_email", table_name="cohort_member", schema="codemie")
    op.drop_table("cohort_member", schema="codemie")
    op.drop_index("ux_cohort_name_lower", table_name="cohort", schema="codemie")
    op.drop_table("cohort", schema="codemie")
