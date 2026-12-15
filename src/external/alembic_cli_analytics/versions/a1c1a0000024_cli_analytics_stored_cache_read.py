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
"""CLI analytics: the empty columns for the cost of a request-rate pricing and the stored cache-read cost.

Revision ID: a1c1a0000024
Revises: a1c1a0000023
Create Date: 2026-12-10


- `session_usage.priced_cache_read_cost_usd` and `session_model_groups.priced_cache_read_cost_usd` (numeric(20,9)):
  the part of the stored cost of a session-day and of a model group (a1c1a0000023) that the cache reads cost, priced
  with the same rates, so a stored cache-read figure no longer follows the live catalog (EPMCDME-18941).

The columns have no default and no NOT NULL: a nullable column without a default is a metadata-only change on a large
table. Every statement is guarded (a column that exists is not altered: ALTER TABLE asks for ACCESS EXCLUSIVE even
then) and runs under a lock wait bounded to 5 seconds, so a long reader of a large table fails the job fast instead of
queueing every writer. There is no index and no data change.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "a1c1a0000024"
down_revision: str | None = "a1c1a0000023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOCK_TIMEOUT = "5s"

# (table, column, definition), one table at a time
COLUMNS = [
    ("session_usage", "priced_cache_read_cost_usd", "numeric(20,9)"),
    ("session_model_groups", "priced_cache_read_cost_usd", "numeric(20,9)"),
]


def add_column_if_missing(table: str, name: str, definition: str) -> str:
    """`ADD COLUMN IF NOT EXISTS` asks for ACCESS EXCLUSIVE even when the column exists, so under the 5 s lock wait it
    fails behind any long reader of the table, on every retry. Ask for the lock only when the column is missing."""
    return (
        "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_attribute "
        f"WHERE attrelid = '{table}'::regclass AND attname = '{name}' AND NOT attisdropped) "
        f"THEN ALTER TABLE {table} ADD COLUMN {name} {definition}; END IF; END $$"
    )


UPGRADE = [
    f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'",
    *[add_column_if_missing(table, name, definition) for table, name, definition in COLUMNS],
]

DOWNGRADE = [
    f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'",
    *[f"ALTER TABLE {table} DROP COLUMN IF EXISTS {name}" for table, name, _ in reversed(COLUMNS)],
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
