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
from contextlib import contextmanager
from enum import IntEnum
from typing import Final

from sqlalchemy import Integer, cast, func, select
from sqlalchemy.engine import Connection, Engine

ACS_LOCK_NAMESPACE: Final = 0x0041_4353
JOB_LOCK_TIMEOUT_MS: Final = 10_000


class AcsLockKey(IntEnum):
    REGISTRY = 1
    FENCE = 2
    PARTITION = 3
    GAP = 4
    HISTORY_DIGEST = 5


def xact_lock(connection: Connection, key: AcsLockKey) -> None:
    connection.execute(select(func.pg_advisory_xact_lock(cast(ACS_LOCK_NAMESPACE, Integer), cast(int(key), Integer))))


def xact_lock_shared(connection: Connection, key: AcsLockKey) -> None:
    connection.execute(
        select(func.pg_advisory_xact_lock_shared(cast(ACS_LOCK_NAMESPACE, Integer), cast(int(key), Integer)))
    )


@contextmanager
def job_transaction(engine: Engine) -> Iterator[Connection]:
    with engine.begin() as connection:
        connection.exec_driver_sql(f"SET LOCAL lock_timeout = {JOB_LOCK_TIMEOUT_MS}")
        yield connection
