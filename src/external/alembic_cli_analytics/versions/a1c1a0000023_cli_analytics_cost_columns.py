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
"""CLI analytics: the empty columns for the stored cost and the price meta of a session, and the queue that follows them.

Revision ID: a1c1a0000023
Revises: a1c1a0000022
Create Date: 2026-12-07

Nothing writes the cost columns in this revision; they stay NULL until a later stage fills them. The one exception is
`session_dims.price_meta_key`, which the session recompute writes together with `price_meta`.

- `session_usage.priced_cost_usd` (numeric(20,9)) and `session_usage.price_status` (text): the money of a session-day.
- `session_model_groups.priced_cost_usd` (numeric(20,9)) and `session_model_groups.price_status` (text): the money of
  a session's model group.
- `session_dims.price_meta` (jsonb): the latest valid `price_meta` the CLI sent for the session.
- `session_dims.price_meta_key` (text): the version of the stored meta, `left(md5((price_meta -> 'models')::text), 16)`.
  `priced_meta_key` (text): the `price_meta_key` the stored costs were priced with (NULL: the catalog only).
  `price_meta_failed_key` (text): the `price_meta_key` whose re-price failed deterministically.
- `session_sort_keys_control.price_meta_enabled` and `price_meta_operator_disabled` (boolean NOT NULL DEFAULT false):
  the switch of the readers of the stored cost. The table has one row, so the default costs nothing.

The columns of the big tables have no default and no NOT NULL: a nullable column without a default is a metadata-only
change. Every statement is guarded (a column that exists is not altered: ALTER TABLE asks for ACCESS EXCLUSIVE even
then) and runs under a lock wait bounded to 5 seconds, so a long reader of a large table fails the job fast instead of
queueing every writer.

Then the partial index `session_dims_price_meta_pending` on the sessions whose meta version is not the priced one
(`PENDING_META_ON`, the one definition of the queue, in `price_meta_switch`). It is created as a1c1a0000013 creates its
index, through the same code: committed after the columns, a plain `CREATE INDEX IF NOT EXISTS` on a table of up to
`CONCURRENT_ROWS` rows, and `CONCURRENTLY` on an AUTOCOMMIT connection above it. Both key columns are NULL on every
existing row, so the index starts empty.
"""

import importlib.util
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType

from alembic import op
from sqlalchemy import text

revision: str = "a1c1a0000023"
down_revision: str | None = "a1c1a0000022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOCK_TIMEOUT = "5s"
PENDING_INDEX = "session_dims_price_meta_pending"

# (table, column, definition), one table at a time
COLUMNS = [
    ("session_usage", "priced_cost_usd", "numeric(20,9)"),
    ("session_usage", "price_status", "text"),
    ("session_model_groups", "priced_cost_usd", "numeric(20,9)"),
    ("session_model_groups", "price_status", "text"),
    ("session_dims", "price_meta", "jsonb"),
    ("session_dims", "price_meta_key", "text"),
    ("session_dims", "priced_meta_key", "text"),
    ("session_dims", "price_meta_failed_key", "text"),
    ("session_sort_keys_control", "price_meta_enabled", "boolean NOT NULL DEFAULT false"),
    ("session_sort_keys_control", "price_meta_operator_disabled", "boolean NOT NULL DEFAULT false"),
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
    f"DROP INDEX IF EXISTS {PENDING_INDEX}",
    *[f"ALTER TABLE {table} DROP COLUMN IF EXISTS {name}" for table, name, _ in reversed(COLUMNS)],
]


def _model_groups() -> ModuleType:
    """The revision a1c1a0000013, whose size probe, invalid-leftover drop and concurrent build this one reuses. Alembic
    loads a revision from its file, so it is not importable by name."""
    path = Path(__file__).with_name("a1c1a0000013_cli_analytics_session_model_groups.py")
    spec = importlib.util.spec_from_file_location("a1c1a0000013_shared", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _runner_lock_timeout() -> str:
    # Imported here: the runner imports Alembic, not the reverse.
    from codemie.repository.cli_analytics.postgres.migrations import LOCK_TIMEOUT as RUNNER_LOCK_TIMEOUT

    return RUNNER_LOCK_TIMEOUT


def _pending_predicate() -> str:
    # Imported here: the runner imports Alembic, not the reverse. The queue is defined once, in session_sort_keys, and
    # the index is created with that very text.
    from codemie.repository.cli_analytics.postgres.price_meta_switch import PENDING_META_ON

    return PENDING_META_ON


def _create_index(concurrently: bool = False) -> str:
    keyword = "CONCURRENTLY " if concurrently else ""
    return (
        f"CREATE INDEX {keyword}IF NOT EXISTS {PENDING_INDEX} ON session_dims (session_id) "
        f"WHERE {_pending_predicate()}"
    )


def index_statements() -> list[str]:
    """The index on a small table, in the transaction that follows the commit of the columns: the bound on the lock
    wait, the index (an invalid leftover dropped first), and the runner's wait restored."""
    groups = _model_groups()
    return [
        f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'",
        groups.drop_if_invalid(PENDING_INDEX),
        _create_index(),
        f"SET LOCAL lock_timeout = '{_runner_lock_timeout()}'",
    ]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)
    # The columns are what the recompute writes: they must outlive a failure of the index build below.
    bind = op.get_bind()
    bind.commit()
    groups = _model_groups()
    large = (bind.execute(text(groups.COUNT_ROWS)).scalar() or 0) > groups.CONCURRENT_ROWS
    if not large:
        for statement in index_statements():
            op.execute(statement)
        return
    bind.commit()  # end the transaction the size probe started: CONCURRENTLY cannot run inside one
    groups.build_index_concurrently(bind, PENDING_INDEX, _create_index(concurrently=True))


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
