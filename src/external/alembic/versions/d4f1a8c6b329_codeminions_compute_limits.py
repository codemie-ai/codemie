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

"""CodeMinions compute limits: usage, quota-notice and pending-answer tables, and the session usage cursor.

Adds tables and columns. ``sessions.size`` is a new NOT NULL column filled in the same step (every existing session
gets ``standard``). The ``standard`` server default is kept, so old replicas that insert sessions without a size
keep working during a rolling upgrade.

Transaction notes:

* The revision runs in the single transaction ``env.py`` opens for the whole upgrade. It first sets a 5 second
  ``lock_timeout``, which lasts until that transaction commits.
* The backfill sets ``usage_cursor = now()`` on every session in a compute (billed) state, so usage counting starts at
  the upgrade and does not charge the time before it.

Revision ID: d4f1a8c6b329
Revises: 178cdb6d0189
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "d4f1a8c6b329"
down_revision: Union[str, None] = "178cdb6d0189"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SESSIONS = "codeminions_sessions"
USAGE = "codeminions_compute_usage"
NOTICES = "codeminions_quota_notices"
ANSWERS = "codeminions_pending_answers"

USAGE_UNIQUE = "uq_codeminions_compute_usage_scope"
NOTICE_UNIQUE = "uq_codeminions_quota_notices_scope"
ANSWER_UNIQUE = "uq_codeminions_pending_answers_question"
ANSWERS_SESSION_INDEX = "ix_codeminions_pending_answers_session_id"

# The values are enum constants, never user input, so they are safe to render as SQL literals.
# A literal copy of quota.policy.COMPUTE_STATES: a migration must not import app code (a test pins the two equal).
COMPUTE_STATES = ("starting", "work", "suspending", "resuming", "stopping")
COMPUTE_STATE_LITERALS = ", ".join(f"'{state}'" for state in COMPUTE_STATES)
BACKFILL_SQL = f"""
UPDATE {SESSIONS} AS s
SET usage_cursor = now()
WHERE s.state IN ({COMPUTE_STATE_LITERALS})
"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")

    op.add_column(SESSIONS, sa.Column("usage_cursor", sa.DateTime(timezone=True), nullable=True))
    op.add_column(SESSIONS, sa.Column("stop_requested_at", sa.DateTime(timezone=True), nullable=True))

    op.add_column(SESSIONS, sa.Column("size", sa.Text(), nullable=False, server_default="standard"))

    op.create_table(
        USAGE,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("project", sa.Text(), nullable=False),
        sa.Column("user_id", sa.String(), nullable=False),
        sa.Column("month_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("size", sa.Text(), nullable=False),
        sa.Column("seconds", sa.Float(), nullable=False, server_default="0"),
        sa.UniqueConstraint("project", "user_id", "month_start", "size", name=USAGE_UNIQUE),
    )
    op.create_table(
        NOTICES,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.String(), nullable=False),
        sa.Column("scope_kind", sa.String(), nullable=False),
        sa.Column("scope_key", sa.String(), nullable=False),
        sa.Column("month", sa.String(), nullable=False),
        sa.UniqueConstraint("user_id", "scope_kind", "scope_key", "month", name=NOTICE_UNIQUE),
    )
    op.create_table(
        ANSWERS,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("session_id", sa.String(), sa.ForeignKey(f"{SESSIONS}.id", ondelete="CASCADE"), nullable=False),
        sa.Column("question_id", sa.String(), nullable=False),
        sa.Column("question_text", sa.Text(), nullable=False),
        sa.Column("answer", sa.Text(), nullable=True),
        sa.Column("file_names", postgresql.JSONB(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("applied_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("session_id", "question_id", name=ANSWER_UNIQUE),
    )
    op.create_index(ANSWERS_SESSION_INDEX, ANSWERS, ["session_id"])

    op.execute(BACKFILL_SQL)


def downgrade() -> None:
    op.drop_index(ANSWERS_SESSION_INDEX, table_name=ANSWERS)
    op.drop_table(ANSWERS)
    op.drop_table(NOTICES)
    op.drop_table(USAGE)
    op.drop_column(SESSIONS, "size")
    op.drop_column(SESSIONS, "stop_requested_at")
    op.drop_column(SESSIONS, "usage_cursor")
