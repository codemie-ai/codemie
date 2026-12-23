# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from typing import Final, NamedTuple

from sqlalchemy import Text, bindparam, cast, column, func, insert, literal_column, not_, select, table, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Connection

from codemie_acs.models import PgSnapshot, acs_history_digest
from codemie_acs.repository.schema_sql import configured_schema

DIGEST_CHAINS: Final = {
    "acs_history_event": "xact_id",
    "acs_decision_event": "writer_xact_id",
    "acs_delegated_use_event": "writer_xact_id",
}
READ_BATCH: Final = 1000

_SET_UTC = text("SELECT set_config('TimeZone', 'UTC', true)")
_STORED_COLUMNS = (
    acs_history_digest.c.digest_id,
    acs_history_digest.c.chain,
    acs_history_digest.c.snapshot,
    acs_history_digest.c.previous_digest,
    acs_history_digest.c.digest,
    acs_history_digest.c.created_at,
)


class StoredDigest(NamedTuple):
    digest_id: int
    chain: str
    snapshot: str
    previous_digest: str
    digest: str
    created_at: datetime


class NewDigest(NamedTuple):
    chain: str
    snapshot: str
    previous_digest: str
    digest: str
    row_count: int


def _stored(connection: Connection, statement) -> StoredDigest | None:
    row = connection.execute(statement).first()
    return None if row is None else StoredDigest(*row)


def last_digest(connection: Connection, chain: str) -> StoredDigest | None:
    newest_first = acs_history_digest.c.digest_id.desc()
    return _stored(
        connection,
        select(*_STORED_COLUMNS).where(acs_history_digest.c.chain == chain).order_by(newest_first).limit(1),
    )


def digest_by_id(connection: Connection, digest_id: int) -> StoredDigest | None:
    return _stored(connection, select(*_STORED_COLUMNS).where(acs_history_digest.c.digest_id == digest_id))


def digest_by_value(connection: Connection, chain: str, digest: str) -> StoredDigest | None:
    return _stored(
        connection,
        select(*_STORED_COLUMNS).where(acs_history_digest.c.chain == chain, acs_history_digest.c.digest == digest),
    )


def database_time(connection: Connection) -> datetime:
    return connection.execute(select(func.clock_timestamp())).scalar_one()


def current_snapshot(connection: Connection) -> str:
    return connection.execute(select(cast(func.pg_current_snapshot(), Text))).scalar_one()


def use_utc(connection: Connection) -> None:
    connection.execute(_SET_UTC)


def covered_lines(connection: Connection, chain: str, snapshot: str, previous_snapshot: str | None) -> Iterator[str]:
    writer_column = DIGEST_CHAINS[chain]
    rows = table(
        chain, column(writer_column), column("occurred_at"), column("event_id"), schema=configured_schema()
    ).alias("r")
    writer = rows.c[writer_column]
    covering = cast(bindparam("snapshot", snapshot, Text), PgSnapshot)
    window = [writer < func.pg_snapshot_xmax(covering), func.pg_visible_in_snapshot(writer, covering)]
    if previous_snapshot is not None:
        previous = cast(bindparam("previous", previous_snapshot, Text), PgSnapshot)
        window += [
            writer >= func.pg_snapshot_xmin(previous),
            not_(func.pg_visible_in_snapshot(writer, previous)),
        ]
    members = func.jsonb_each(func.to_jsonb(rows.table_valued())).table_valued(
        column("key", Text), column("value", JSONB)
    )
    line = (
        select(func.jsonb_object_agg(members.c.key, members.c.value))
        .where(members.c.value != cast(literal_column("'null'"), JSONB))
        .correlate(rows)
        .scalar_subquery()
    )
    statement = (
        select(cast(line, Text))
        .select_from(rows)
        .where(*window)
        .order_by(rows.c.occurred_at, rows.c.event_id.collate("C"))
    )
    return connection.execute(statement, execution_options={"yield_per": READ_BATCH}).scalars()


def insert_digest(connection: Connection, new_digest: NewDigest) -> None:
    connection.execute(insert(acs_history_digest).values(**new_digest._asdict()))
