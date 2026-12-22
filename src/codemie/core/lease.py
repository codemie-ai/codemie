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

"""The lease core shared by every database lease in the backend (CodeMinion owners, hosted-application writers).

A lease is granted by the database: its expiry and the moment it was read are both database time, so a skewed
application clock never shortens or extends it. The holder carries the grant forward on its own monotonic clock:
time left is the database's ``until - db_now`` minus the monotonic time since the grant arrived (or was asked for,
when the holder wants the conservative bound). Nothing here knows which table a lease lives in; the SQL helpers give
the database clock expressions the lease tables compare and store, in the naive-UTC form they are stored in.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import DateTime, func

Clock = Callable[[], float]


@dataclass(frozen=True)
class LeaseGrant:
    """What a holder may rely on after one claim or renew of a database lease.

    ``until`` and ``db_now`` are database time read in the same transaction; ``received_at`` is the holder's monotonic
    clock at the grant (when the result arrived, or when the request was sent for a bound that never overshoots).
    """

    until: datetime
    db_now: datetime
    received_at: float

    @classmethod
    def build(
        cls, lease_until: datetime, deadline: datetime | None = None, *, db_now: datetime, received_at: float
    ) -> LeaseGrant:
        """The grant ends at the earlier of the lease and the holder's own deadline (when it has one)."""
        until = lease_until if deadline is None else min(lease_until, deadline)
        return cls(until=until, db_now=db_now, received_at=received_at)

    @property
    def span(self) -> float:
        """Seconds the database granted, measured on the database clock."""
        return (self.until - self.db_now).total_seconds()

    @property
    def deadline(self) -> float:
        """The monotonic instant the grant runs out."""
        return self.received_at + self.span

    def remaining(self, clock: Clock = time.monotonic) -> float:
        """Seconds left: ``(until - db_now) - (clock() - received_at)``; negative once it ran out."""
        return self.deadline - clock()

    def expired(self, clock: Clock = time.monotonic) -> bool:
        return self.remaining(clock) <= 0

    def shortened(self, seconds: float) -> LeaseGrant:
        """The same grant ending ``seconds`` earlier: a safety margin the holder keeps before the real expiry."""
        return LeaseGrant(
            until=self.until - timedelta(seconds=seconds), db_now=self.db_now, received_at=self.received_at
        )

    def received(self, received_at: float) -> LeaseGrant:
        """The same grant stamped with another monotonic receipt time."""
        return LeaseGrant(until=self.until, db_now=self.db_now, received_at=received_at)


def is_postgres(dialect_name: str) -> bool:
    return dialect_name == "postgresql"


def db_now(dialect_name: str) -> Any:
    """The database clock as naive UTC: ``timezone('UTC', now())`` on PostgreSQL, ``datetime('now')`` on sqlite.

    Stamp convention: every timestamp the database writes and a reader compares with the database's "now" is
    stamped with this expression, never with a bare ``func.now()`` (a timestamptz column of a naive-UTC value would
    otherwise be read in the connection's time zone and skew every comparison by its offset).
    """
    if is_postgres(dialect_name):
        return func.timezone("UTC", func.now(), type_=DateTime)
    return func.datetime("now", type_=DateTime)


def db_expiry(dialect_name: str, ttl: float) -> Any:
    """The database clock plus ``ttl`` seconds (negative: in the past), as naive UTC."""
    if is_postgres(dialect_name):
        return func.timezone("UTC", func.now(), type_=DateTime) + func.make_interval(0, 0, 0, 0, 0, 0, ttl)
    return func.datetime("now", f"{ttl:+} seconds", type_=DateTime)
