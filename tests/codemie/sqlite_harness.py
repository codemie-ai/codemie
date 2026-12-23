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

"""An in-memory sqlite engine that enforces foreign keys and supports real SAVEPOINTs."""

from __future__ import annotations

import json
import threading

from sqlalchemy import Engine, create_engine, event, exc
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import QueuePool


class _SingleConnectionPool(QueuePool):
    """A one-connection pool for an in-memory SQLite database.

    Different threads wait for check-in (after the driver's commit or rollback finishes).
    A thread that already holds the sole connection cannot wait on itself, so fail fast
    instead of stalling for ``pool_timeout`` seconds.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._owner_tid: int | None = None

    def _do_get(self):
        tid = threading.get_ident()
        if self._owner_tid == tid:
            raise exc.TimeoutError("Same-thread nested checkout on single-connection SQLite pool would self-deadlock")
        conn = super()._do_get()
        self._owner_tid = tid
        return conn

    def _do_return_conn(self, record):
        self._owner_tid = None
        super()._do_return_conn(record)

    def dispose(self) -> None:
        self._owner_tid = None
        super().dispose()


@compiles(JSONB, "sqlite")
@compiles(ARRAY, "sqlite")
def _as_json(_type, compiler, **_kw):
    return "JSON"


def _jsonb_typeof(value: str | None) -> str | None:
    """sqlite stand-in for Postgres ``jsonb_typeof`` over the JSON text a sqlite ``->`` returns."""
    if value is None:
        return None
    parsed = json.loads(value)
    if parsed is None:
        return "null"
    for python_type, name in ((bool, "boolean"), ((int, float), "number"), (str, "string"), (list, "array")):
        if isinstance(parsed, python_type):
            return name
    return "object"


def constrained_sqlite_engine() -> Engine:
    """Return a single-connection sqlite engine with foreign keys on and SQLAlchemy-owned transactions.

    pysqlite's own transaction handling breaks SAVEPOINT, so the driver's BEGIN is turned off and
    SQLAlchemy emits it instead (SQLAlchemy's pysqlite serializable/savepoint recipe).
    """
    # The in-memory database lives on one connection. Give each worker exclusive use through
    # check-in, including the driver's commit or rollback, which runs after SQLAlchemy's events.
    engine = create_engine(
        "sqlite://",
        poolclass=_SingleConnectionPool,
        pool_size=1,
        max_overflow=0,
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_connection, _connection_record):
        dbapi_connection.isolation_level = None
        dbapi_connection.create_function("jsonb_typeof", 1, _jsonb_typeof, deterministic=True)
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    @event.listens_for(engine, "begin")
    def _on_begin(connection):
        connection.exec_driver_sql("BEGIN")

    return engine
