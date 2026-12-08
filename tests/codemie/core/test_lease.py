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

"""The shared lease core: the grant's time left on an injected monotonic clock, and the database clock helpers."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import create_engine, select

from codemie.core.lease import LeaseGrant, db_expiry, db_now

NOW = datetime(2026, 12, 2, 12, 0, 0)


class Clock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def test_build_ends_at_the_earlier_of_the_lease_and_the_deadline():
    near, far = NOW + timedelta(seconds=30), NOW + timedelta(seconds=300)

    assert LeaseGrant.build(near, far, db_now=NOW, received_at=7.5) == LeaseGrant(near, NOW, 7.5)
    assert LeaseGrant.build(far, near, db_now=NOW, received_at=8.5).until == near
    assert LeaseGrant.build(far, db_now=NOW, received_at=1.0).until == far  # no deadline: the lease alone


def test_remaining_is_the_database_span_minus_the_monotonic_time_since_receipt():
    clock = Clock(100.0)
    grant = LeaseGrant(until=NOW + timedelta(seconds=30), db_now=NOW, received_at=100.0)

    assert grant.span == 30
    assert grant.deadline == 130.0
    assert grant.remaining(clock) == 30
    clock.now = 112.5
    assert grant.remaining(clock) == 17.5
    assert not grant.expired(clock)
    clock.now = 130.0
    assert grant.remaining(clock) == 0
    assert grant.expired(clock)
    clock.now = 131.0
    assert grant.remaining(clock) == -1


def test_a_skewed_application_wall_clock_does_not_matter():
    """Only the database's own difference and the monotonic clock count; the absolute database time does not."""
    clock = Clock(5.0)
    early = LeaseGrant(until=NOW + timedelta(seconds=10), db_now=NOW, received_at=5.0)
    shifted = LeaseGrant(until=NOW + timedelta(days=3, seconds=10), db_now=NOW + timedelta(days=3), received_at=5.0)

    assert early.remaining(clock) == shifted.remaining(clock) == 10


def test_shortened_keeps_a_margin_and_received_restamps():
    grant = LeaseGrant(until=NOW + timedelta(seconds=60), db_now=NOW, received_at=10.0)

    assert grant.shortened(15).deadline == 55.0
    assert grant.received(20.0).deadline == 80.0
    assert grant.received(20.0).until == grant.until


def test_sqlite_clock_helpers_read_as_datetimes():
    engine = create_engine("sqlite://")
    with engine.connect() as conn:
        now, later = conn.execute(select(db_now("sqlite"), db_expiry("sqlite", 30))).one()
    assert isinstance(now, datetime)
    assert timedelta(seconds=29) <= later - now <= timedelta(seconds=31)
