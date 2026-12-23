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

import time

from sqlalchemy import Engine, text

from codemie_acs.repository.locks import AcsLockKey

LOCK_WAIT_SECONDS = 10
LOCK_POLL_SECONDS = 0.005
HOLD_REGISTRY_LOCK = text("SELECT pg_advisory_xact_lock(4277075, 1)")
TRY_REGISTRY_LOCK = text("SELECT pg_try_advisory_xact_lock(4277075, 1)")
HOLD_SHARED_FENCE = text("SELECT pg_advisory_xact_lock_shared(4277075, 2)")
WAITING_EXCLUSIVE_LOCKS = text(
    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND classid = 4277075 AND objid = :key "
    "AND mode = 'ExclusiveLock' AND NOT granted "
    "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
)


def waiting_exclusive_locks(engine: Engine, key: AcsLockKey, expected: int) -> int:
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        with engine.connect() as connection:
            waiting = connection.execute(WAITING_EXCLUSIVE_LOCKS, {"key": int(key)}).scalar_one()
        if waiting >= expected or time.monotonic() >= deadline:
            return waiting
        time.sleep(LOCK_POLL_SECONDS)
