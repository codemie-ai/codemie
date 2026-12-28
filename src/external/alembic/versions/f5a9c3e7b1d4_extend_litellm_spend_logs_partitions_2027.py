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

"""extend_litellm_spend_logs_partitions_2027

Revision ID: f5a9c3e7b1d4
Revises: b8e4f2a1c9d0
Create Date: 2026-12-28 00:00:00.000000

Horizon extension for `litellm_spend_logs`: one partition per UTC month for 2027-01 .. 2027-12.
`l1t2l3m5s6p7` stopped at 2026-12, so from 2027-01-01 every new row would land in the `DEFAULT`
partition, which is not a monthly partition, and which makes `CREATE TABLE ... PARTITION OF` fail for
any month it already holds rows for.

* **Idempotent.** `CREATE TABLE IF NOT EXISTS`, so a deployment whose operators already extended the
  horizon by hand still migrates.
* **Fails fast on a non-empty `DEFAULT`.** Rows of the new range sitting in `DEFAULT` would make the
  partition creation fail with a less readable error, and moving them is an operational repair, not a
  migration: it needs the hourly projection rebuilt and the drift check at 0 (see `c7f15537b2c3`).
* **Follows the write contract of `c7f15537b2c3`.** The transaction-level advisory lock of the uploader
  and a `SHARE ROW EXCLUSIVE` lock on the ledger are taken before the check, so no row can reach
  `DEFAULT` between the check and the creation. No ledger row changes here, so no projection rebuild.
* **Indexes are not repeated.** They are defined on the parent and every partition inherits them.
* **Downgrade drops only empty partitions** and refuses otherwise: dropping a partition with rows would
  delete ledger data and desynchronise `litellm_spend_hourly`.

The next extension is due before 2028-01-01.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "f5a9c3e7b1d4"
down_revision: Union[str, Sequence[str], None] = "b8e4f2a1c9d0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "litellm_spend_logs"
DEFAULT_PARTITION = f"{TABLE}_default"

#: The uploader's advisory lock key, see `c7f15537b2c3`. Taken as a transaction-level lock.
UPLOADER_LOCK_KEY = 5497854265336876612

#: (partition suffix, inclusive lower bound, exclusive upper bound) - half-open, UTC, so adjacent
#: partitions tile exactly and no row belongs to two.
PARTITIONS: tuple[tuple[str, str, str], ...] = (
    ("2027_01", "2027-01-01", "2027-02-01"),
    ("2027_02", "2027-02-01", "2027-03-01"),
    ("2027_03", "2027-03-01", "2027-04-01"),
    ("2027_04", "2027-04-01", "2027-05-01"),
    ("2027_05", "2027-05-01", "2027-06-01"),
    ("2027_06", "2027-06-01", "2027-07-01"),
    ("2027_07", "2027-07-01", "2027-08-01"),
    ("2027_08", "2027-08-01", "2027-09-01"),
    ("2027_09", "2027-09-01", "2027-10-01"),
    ("2027_10", "2027-10-01", "2027-11-01"),
    ("2027_11", "2027-11-01", "2027-12-01"),
    ("2027_12", "2027-12-01", "2028-01-01"),
)

RANGE_START = PARTITIONS[0][1]
RANGE_END = PARTITIONS[-1][2]


def upgrade() -> None:
    _lock_ledger()

    connection = op.get_bind()
    default_holds_rows = connection.execute(
        sa.text(
            f"SELECT EXISTS (SELECT 1 FROM {DEFAULT_PARTITION} "
            "WHERE start_time >= :range_start AND start_time < :range_end)"
        ),
        {"range_start": f"{RANGE_START} 00:00:00+00", "range_end": f"{RANGE_END} 00:00:00+00"},
    ).scalar_one()
    if default_holds_rows:
        raise RuntimeError(
            f"{DEFAULT_PARTITION} holds rows with start_time in [{RANGE_START}, {RANGE_END}); "
            "repair the DEFAULT partition (move the rows, rebuild litellm_spend_hourly, check drift = 0) "
            f"before running {revision}"
        )

    for suffix, lower, upper in PARTITIONS:
        op.execute(
            f"CREATE TABLE IF NOT EXISTS {TABLE}_{suffix} PARTITION OF {TABLE} "
            f"FOR VALUES FROM ('{lower} 00:00:00+00') TO ('{upper} 00:00:00+00')"
        )


def downgrade() -> None:
    _lock_ledger()

    connection = op.get_bind()
    names = [f"{TABLE}_{suffix}" for suffix, _, _ in PARTITIONS]

    non_empty = [
        name
        for name in names
        if connection.execute(sa.text("SELECT to_regclass(:name)"), {"name": name}).scalar_one() is not None
        and connection.execute(sa.text(f"SELECT EXISTS (SELECT 1 FROM {name})")).scalar_one()
    ]
    if non_empty:
        raise RuntimeError(
            f"cannot downgrade {revision}: partitions hold ledger rows: {', '.join(non_empty)}; "
            "dropping them would delete spend data"
        )

    for name in reversed(names):
        op.execute(f"DROP TABLE IF EXISTS {name}")


def _lock_ledger() -> None:
    op.execute(f"SELECT pg_advisory_xact_lock({UPLOADER_LOCK_KEY})")
    op.execute(f"LOCK TABLE {TABLE} IN SHARE ROW EXCLUSIVE MODE")
