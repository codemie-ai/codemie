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

"""The CodeMinions lease repository tests re-run on PostgreSQL; need an isolated PostgreSQL database.

The bodies and the ``repo``/``make_session`` fixtures come from the sqlite module; only ``engine`` differs. Two more
tests are PostgreSQL-only: the database clock (not the application's) decides expiry, and two concurrent claims
never both win one session.
"""

from __future__ import annotations

import os
import uuid
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import create_engine, event, text, update
from sqlmodel import Session

from codemie.repository.codeminions_lease_repository import (
    CodeMinionsLeaseRepository,
    LeaseLost,
    OwnerToken,
    owner_holds,
    writing_as_owner,
)
from codemie.rest_api.models.codeminions import CodeMinionsSession
from tests.codemie.repository import test_codeminions_lease_repository as cases
from tests.codemie.repository.test_codeminions_lease_repository import ids

pytestmark = pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)


@pytest.fixture
def engine():
    """A throwaway schema: ``claim`` takes any free session it can see, so sessions other tests left in the shared
    database must stay out of sight."""
    schema = f"leases_{uuid.uuid4().hex[:12]}"
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"])

    @event.listens_for(engine, "connect")
    def _search_path(dbapi_connection, _record):
        with dbapi_connection.cursor() as cursor:
            cursor.execute(f"SET search_path TO {schema}")
        dbapi_connection.commit()  # a rolled-back first transaction would undo the SET on a pooled connection

    with engine.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {schema}"))
        conn.execute(text(f"SET search_path TO {schema}"))
        for table in cases.TABLES:
            table.create(conn)
    yield engine
    with engine.begin() as conn:
        conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
    engine.dispose()


@pytest.fixture(autouse=True)
def one_lease_test_at_a_time(engine):
    """``claim`` takes any free session in the database, so lease tests of parallel workers would see each other's
    sessions; hold a test-only advisory lock (on its own connection) for the length of each test."""
    with engine.connect() as conn:
        conn.execute(text("SELECT pg_advisory_lock(hashtext('codeminions_lease_repository_pg_test'))"))
        yield
        conn.execute(text("SELECT pg_advisory_unlock(hashtext('codeminions_lease_repository_pg_test'))"))


repo = cases.repo
make_session = cases.make_session

test_expired_lease_is_taken_over_and_live_one_is_not = cases.test_expired_lease_is_taken_over_and_live_one_is_not
test_claim_takes_only_pollable_sessions_with_an_open_binding = (
    cases.test_claim_takes_only_pollable_sessions_with_an_open_binding
)
test_claim_respects_the_limit_and_returns_only_new_leases = (
    cases.test_claim_respects_the_limit_and_returns_only_new_leases
)
test_claim_ignores_a_session_whose_binding_ended = cases.test_claim_ignores_a_session_whose_binding_ended
test_renew_extends_only_own_leases_and_returns_their_ids = (
    cases.test_renew_extends_only_own_leases_and_returns_their_ids
)
test_renew_of_an_expired_but_untaken_lease_succeeds = cases.test_renew_of_an_expired_but_untaken_lease_succeeds
test_release_drops_only_the_owners_lease = cases.test_release_drops_only_the_owners_lease
test_the_lease_never_changes_the_session_row = cases.test_the_lease_never_changes_the_session_row
test_free_count_counts_pollable_bound_sessions_without_a_live_lease = (
    cases.test_free_count_counts_pollable_bound_sessions_without_a_live_lease
)
test_a_session_at_a_newer_contract_version_is_never_claimed_nor_counted = (
    cases.test_a_session_at_a_newer_contract_version_is_never_claimed_nor_counted
)
test_a_session_with_no_version_or_a_retired_one_stays_claimable = (
    cases.test_a_session_with_no_version_or_a_retired_one_stays_claimable
)
test_the_newest_open_binding_decides_the_version = cases.test_the_newest_open_binding_decides_the_version
test_claim_and_renew_return_the_epoch_with_the_database_expiry = (
    cases.test_claim_and_renew_return_the_epoch_with_the_database_expiry
)
test_every_takeover_raises_the_epoch = cases.test_every_takeover_raises_the_epoch
test_the_epoch_sent_to_the_host_is_the_owners_own_view_else_the_rows = (
    cases.test_the_epoch_sent_to_the_host_is_the_owners_own_view_else_the_rows
)
test_a_write_with_a_taken_over_epoch_is_refused_and_the_new_owners_succeeds = (
    cases.test_a_write_with_a_taken_over_epoch_is_refused_and_the_new_owners_succeeds
)
test_commits_outside_an_owner_context_are_not_fenced = cases.test_commits_outside_an_owner_context_are_not_fenced


def _set_expiry_in_db(engine, session_id: str, offset_sql: str) -> None:
    """Set ``expires_at`` relative to the database's own clock."""
    with engine.begin() as conn:
        conn.execute(
            text(
                f"UPDATE codeminions_owner_leases SET expires_at = timezone('UTC', now()) + interval '{offset_sql}' "
                "WHERE session_id = :sid"
            ),
            {"sid": session_id},
        )


def test_the_database_clock_decides_expiry(repo, engine, make_session):
    sid = make_session()
    assert ids(repo.claim("A", 1, cases.TTL, current=cases.CURRENT)) == [sid]

    _set_expiry_in_db(engine, sid, "5 minutes")
    assert ids(repo.claim("B", 1, cases.TTL, current=cases.CURRENT)) == []
    assert ids(repo.held("A")) == [sid]

    _set_expiry_in_db(engine, sid, "-5 seconds")
    assert ids(repo.held("A")) == []
    assert ids(repo.claim("B", 1, cases.TTL, current=cases.CURRENT)) == [sid]
    assert ids(repo.renew("A", [sid], cases.TTL)) == []

    with engine.connect() as conn:  # the new expiry is the database clock plus the ttl, not an application time
        seconds = conn.execute(
            text(
                "SELECT extract(epoch FROM expires_at - timezone('UTC', now())) FROM codeminions_owner_leases "
                "WHERE session_id = :sid"
            ),
            {"sid": sid},
        ).scalar_one()
    assert 0 < seconds <= cases.TTL


def test_concurrent_claims_never_both_win_a_session(engine, make_session):
    made = [make_session() for _ in range(5)]
    owners = [CodeMinionsLeaseRepository(engine=engine) for _ in range(2)]

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(owner.claim, f"owner-{n}", 10, cases.TTL, current=cases.CURRENT)
            for n, owner in enumerate(owners)
        ]
        won = [future.result() for future in futures]

    assert sorted(ids(won[0]) + ids(won[1])) == sorted(made)
    assert set(ids(won[0])).isdisjoint(ids(won[1]))


def test_two_owners_a_stalled_owner_cannot_commit_after_a_takeover(repo, engine, make_session):
    """A takes the lease, it expires, B takes it over at a higher epoch; A's write is refused, B's commits."""
    sid = make_session()
    (a_lease,) = repo.claim("A", 1, cases.TTL, current=cases.CURRENT)
    _set_expiry_in_db(engine, sid, "-5 seconds")
    (b_lease,) = CodeMinionsLeaseRepository(engine=engine).claim("B", 1, cases.TTL, current=cases.CURRENT)
    assert b_lease.epoch == a_lease.epoch + 1

    with writing_as_owner(OwnerToken(sid, "A", epoch=lambda: a_lease.epoch)), pytest.raises(LeaseLost):
        cases.write_task(engine, sid, "A")
    with writing_as_owner(OwnerToken(sid, "B", epoch=lambda: b_lease.epoch)):
        cases.write_task(engine, sid, "B")
    assert cases.task_of(engine, sid) == "B"


def test_a_takeover_waits_for_a_write_that_passed_the_fence(repo, engine, make_session):
    """The fence share-locks the lease row: a takeover racing a fenced commit waits until it committed."""
    sid = make_session()
    (a_lease,) = repo.claim("A", 1, cases.TTL, current=cases.CURRENT)
    _set_expiry_in_db(engine, sid, "-5 seconds")

    with Session(engine) as db, ThreadPoolExecutor(max_workers=1) as pool:
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == sid).values(task="A"))
        assert owner_holds(db, sid, "A", a_lease.epoch)  # the check A's commit runs; the row stays share locked
        takeover = pool.submit(
            CodeMinionsLeaseRepository(engine=engine).claim, "B", 1, cases.TTL, current=cases.CURRENT
        )
        time.sleep(0.5)
        assert not takeover.done()
        db.commit()
        (b_lease,) = takeover.result(timeout=10)

    assert b_lease.epoch == a_lease.epoch + 1
    assert cases.task_of(engine, sid) == "A"  # committed before the takeover, never after it
