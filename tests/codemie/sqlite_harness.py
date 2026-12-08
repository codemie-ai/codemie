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
import time

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool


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
    # No reset on return: the pool's own rollback would end whichever transaction another thread has begun by then.
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}, pool_reset_on_return=None
    )

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_connection, _connection_record):
        dbapi_connection.isolation_level = None
        dbapi_connection.create_function("jsonb_typeof", 1, _jsonb_typeof, deterministic=True)
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    # One shared connection: threads (``asyncio.to_thread`` offloads) run their transactions in turn, as a pool of one
    # would. The turn is taken at BEGIN and given back at COMMIT/ROLLBACK, always on the thread running the transaction.
    turn = threading.RLock()
    taken: dict[int, bool] = {}

    @event.listens_for(engine, "begin")
    def _on_begin(connection):
        turn.acquire()
        taken[id(connection)] = True
        # The commit/rollback events fire just before the driver ends the previous transaction: wait for that to finish.
        driver = connection.connection.dbapi_connection
        deadline = time.monotonic() + 5
        while driver.in_transaction and time.monotonic() < deadline:
            time.sleep(0.0005)
        connection.exec_driver_sql("BEGIN")

    def _give_back(connection):
        if taken.pop(id(connection), False):
            turn.release()

    event.listen(engine, "commit", _give_back)
    event.listen(engine, "rollback", _give_back)

    return engine
