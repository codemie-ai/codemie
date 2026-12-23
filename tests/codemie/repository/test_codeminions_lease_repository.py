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

"""The CodeMinions lease repository against a real (sqlite) database.

The test bodies and the ``repo``/``make_session`` fixtures are reused by ``test_codeminions_lease_repository_pg.py``,
which supplies its own ``engine`` fixture. Expiry is set far from "now" (hours), so the sqlite clock needs no control.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import update
from sqlmodel import Session, SQLModel, delete, select

from codemie.repository.codeminions_lease_repository import (
    CodeMinionsLeaseRepository,
    LeaseLost,
    OwnerLease,
    OwnerToken,
    writing_as_owner,
)
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsOwnerLease,
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
    SessionState,
    utcnow,
)
from tests.codemie.sqlite_harness import constrained_sqlite_engine
from tests.codemie.service.codeminions._support.admission import no_admit

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsOwnerLease.__table__,
]
TTL = 60.0
SEALED = "kms:stand-in-ciphertext"  # a stand-in ciphertext; the lease never opens it
CURRENT = 2  # the contract version this build speaks (``contract.current()``), as the owner passes it in


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def repo(engine):
    return CodeMinionsLeaseRepository(engine=engine)


@pytest.fixture
def make_session(engine):
    """Create sessions (with an open binding unless asked otherwise); delete them afterwards."""
    created: list[str] = []
    sessions = CodeMinionsSessionRepository(engine=engine, admit=no_admit)

    def make(
        state: str = SessionState.WORK, bound: bool = True, sealed: bool = True, contract_version: int | None = None
    ) -> str:
        n = len(created)
        row = sessions.insert_session(
            user_id="u1",
            task="t",
            configuration={},
            actor_name=f"actor-{id(created)}-{n}" if bound else None,
            token_enc=SEALED if sealed else None,
            contract_version=contract_version,
        )
        created.append(row.id)
        if state != SessionState.STARTING:
            with Session(engine) as db:
                db.exec(
                    update(CodeMinionsSession).where(CodeMinionsSession.id == row.id).values(state=state, phase="work")
                )
                db.commit()
        return row.id

    yield make
    with Session(engine) as db:
        db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id.in_(created)))
        db.commit()


def ids(leases: list[OwnerLease]) -> list[str]:
    return [lease.session_id for lease in leases]


def shift_expiry(engine, session_id: str, delta: timedelta) -> None:
    """Move the lease's expiry to Python-now plus ``delta`` (tests use hours, so clock skew is irrelevant)."""
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsOwnerLease)
            .where(CodeMinionsOwnerLease.session_id == session_id)
            .values(expires_at=utcnow() + delta)
        )
        db.commit()


def lease_owner(engine, session_id: str) -> str | None:
    with Session(engine) as db:
        row = db.exec(select(CodeMinionsOwnerLease).where(CodeMinionsOwnerLease.session_id == session_id)).first()
    return row.owner_id if row else None


def test_expired_lease_is_taken_over_and_live_one_is_not(repo, engine, make_session):
    sid = make_session()
    assert ids(repo.claim("A", 10, TTL, current=CURRENT)) == [sid]
    shift_expiry(engine, sid, timedelta(hours=1))

    assert ids(repo.claim("B", 10, TTL, current=CURRENT)) == []
    assert lease_owner(engine, sid) == "A"

    shift_expiry(engine, sid, -timedelta(hours=1))
    assert ids(repo.claim("B", 10, TTL, current=CURRENT)) == [sid]
    assert lease_owner(engine, sid) == "B"
    assert ids(repo.renew("A", [sid], TTL)) == []


def test_claim_takes_only_pollable_sessions_with_an_open_binding(repo, make_session):
    pollable = [
        make_session(state)
        for state in (
            SessionState.STARTING,
            SessionState.WORK,
            SessionState.RESUMING,
            SessionState.SUSPENDING,
            SessionState.STOPPING,
        )
    ]
    make_session(SessionState.SUSPENDED)
    make_session(SessionState.STOPPED)
    make_session(SessionState.FAILED)
    make_session(SessionState.WORK, bound=False)

    assert sorted(ids(repo.claim("A", 20, TTL, current=CURRENT))) == sorted(pollable)


def test_claim_respects_the_limit_and_returns_only_new_leases(repo, make_session):
    made = [make_session() for _ in range(3)]

    first = ids(repo.claim("A", 2, TTL, current=CURRENT))
    assert len(first) == 2
    second = ids(repo.claim("A", 2, TTL, current=CURRENT))
    assert second == [i for i in made if i not in first]
    assert ids(repo.claim("A", 2, TTL, current=CURRENT)) == []
    assert sorted(ids(repo.held("A"))) == sorted(made)
    assert ids(repo.held("B")) == []


def test_claim_ignores_a_binding_with_no_token(repo, make_session):
    make_session(sealed=False)  # a binding opened before the channel columns existed

    assert ids(repo.claim("A", 10, TTL, current=CURRENT)) == []
    assert repo.free_count(current=CURRENT) == 0


def test_claim_ignores_a_session_whose_binding_ended(repo, engine, make_session):
    sid = make_session()
    CodeMinionsSessionRepository(engine=engine, admit=no_admit).end_binding(sid)

    assert ids(repo.claim("A", 10, TTL, current=CURRENT)) == []


def test_renew_extends_only_own_leases_and_returns_their_ids(repo, engine, make_session):
    mine, theirs = make_session(), make_session()
    repo.claim("A", 1, TTL, current=CURRENT)
    repo.claim("B", 1, TTL, current=CURRENT)
    owned_by = {s: lease_owner(engine, s) for s in (mine, theirs)}
    a_id = next(s for s, o in owned_by.items() if o == "A")
    b_id = next(s for s, o in owned_by.items() if o == "B")
    shift_expiry(engine, a_id, timedelta(seconds=5))

    assert ids(repo.renew("A", [a_id, b_id], 3600)) == [a_id]

    with Session(engine) as db:
        expires = db.exec(
            select(CodeMinionsOwnerLease.expires_at).where(CodeMinionsOwnerLease.session_id == a_id)
        ).one()
    assert expires > utcnow() + timedelta(minutes=30)
    assert ids(repo.renew("A", [], TTL)) == []


def test_renew_of_an_expired_but_untaken_lease_succeeds(repo, engine, make_session):
    sid = make_session()
    repo.claim("A", 1, TTL, current=CURRENT)
    shift_expiry(engine, sid, -timedelta(hours=1))

    assert ids(repo.renew("A", [sid], TTL)) == [sid]
    assert ids(repo.claim("B", 1, TTL, current=CURRENT)) == []


def test_release_drops_only_the_owners_lease(repo, engine, make_session):
    sid = make_session()
    repo.claim("A", 1, TTL, current=CURRENT)

    repo.release("B", sid)
    assert ids(repo.held("A")) == [sid]
    repo.release("A", sid)
    assert ids(repo.held("A")) == []  # expired in place: the row and its epoch stay
    assert ids(repo.claim("B", 1, TTL, current=CURRENT)) == [sid]
    assert lease_owner(engine, sid) == "B"


def test_the_lease_never_changes_the_session_row(repo, engine, make_session):
    sid = make_session()
    with Session(engine) as db:
        before = db.get(CodeMinionsSession, sid).model_dump()

    repo.claim("A", 1, TTL, current=CURRENT)
    repo.renew("A", [sid], TTL)
    repo.release("A", sid)

    with Session(engine) as db:
        assert db.get(CodeMinionsSession, sid).model_dump() == before


def test_free_count_counts_pollable_bound_sessions_without_a_live_lease(repo, engine, make_session):
    held, expired = make_session(), make_session()
    assert sorted(ids(repo.claim("A", 10, TTL, current=CURRENT))) == sorted([held, expired])
    shift_expiry(engine, expired, -timedelta(hours=1))
    make_session()  # pollable, no lease
    make_session(SessionState.SUSPENDED)
    make_session(SessionState.WORK, bound=False)

    assert repo.free_count(current=CURRENT) == 2  # the expired lease and the session with no lease


def set_version(engine, session_id: str, version: int | None) -> None:
    """Store ``version`` on every binding of the session."""
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsBinding)
            .where(CodeMinionsBinding.session_id == session_id)
            .values(contract_version=version)
        )
        db.commit()


def test_a_session_at_a_newer_contract_version_is_never_claimed_nor_counted(repo, engine, make_session):
    first, second = sorted([make_session(), make_session()])
    set_version(engine, first, CURRENT + 1)  # written by a newer build; first in id (claim) order
    set_version(engine, second, CURRENT)

    assert repo.free_count(current=CURRENT) == 1
    assert ids(repo.claim("A", 1, TTL, current=CURRENT)) == [second]  # the servable session after it is claimed
    assert ids(repo.claim("A", 1, TTL, current=CURRENT)) == []  # a second pass leaves it unclaimed too
    assert lease_owner(engine, first) is None
    assert repo.free_count(current=CURRENT) == 0
    assert ids(repo.claim("A", 1, TTL, current=CURRENT + 1)) == [first]  # the newer build claims it


def test_a_session_with_no_version_or_a_retired_one_stays_claimable(repo, make_session):
    unversioned = make_session()
    retired = make_session(contract_version=CURRENT - 1)  # claimed so the owner can fail it

    assert sorted(ids(repo.claim("A", 10, TTL, current=CURRENT))) == sorted([unversioned, retired])


def test_the_newest_open_binding_decides_the_version(repo, engine, make_session):
    sid = make_session(contract_version=CURRENT)  # the old, servable binding
    CodeMinionsSessionRepository(engine=engine, admit=no_admit).insert_binding(
        sid, f"actor-newer-{sid}", token_enc=SEALED, contract_version=CURRENT + 1
    )

    assert repo.free_count(current=CURRENT) == 0
    assert ids(repo.claim("A", 10, TTL, current=CURRENT)) == []


# --- the fencing epoch -------------------------------------------------------------------------------------------


def epoch_of(engine, session_id: str) -> int:
    with Session(engine) as db:
        return db.exec(select(CodeMinionsOwnerLease.epoch).where(CodeMinionsOwnerLease.session_id == session_id)).one()


def test_claim_and_renew_return_the_epoch_with_the_database_expiry(repo, make_session):
    sid = make_session()

    (claimed,) = repo.claim("A", 1, TTL, current=CURRENT)
    assert (claimed.session_id, claimed.epoch) == (sid, 1)  # the first insert
    assert timedelta(seconds=TTL - 2) <= claimed.until - claimed.db_now <= timedelta(seconds=TTL + 2)

    (renewed,) = repo.renew("A", [sid], TTL)
    assert renewed.epoch == 1  # a renew keeps the epoch
    assert renewed.until >= claimed.until
    assert [(lease.session_id, lease.epoch) for lease in repo.held("A")] == [(sid, 1)]


def test_every_takeover_raises_the_epoch(repo, engine, make_session):
    sid = make_session()
    repo.claim("A", 1, TTL, current=CURRENT)

    shift_expiry(engine, sid, -timedelta(hours=1))
    assert [lease.epoch for lease in repo.claim("B", 1, TTL, current=CURRENT)] == [2]

    repo.release("B", sid)  # a release expires the row; the next claim is a takeover, never a fresh insert
    assert [lease.epoch for lease in repo.claim("B", 1, TTL, current=CURRENT)] == [3]

    shift_expiry(engine, sid, -timedelta(hours=1))
    assert [lease.epoch for lease in repo.claim("B", 1, TTL, current=CURRENT)] == [4]  # re-acquiring its own, too
    assert epoch_of(engine, sid) == 4


def test_the_epoch_sent_to_the_host_is_the_owners_own_view_else_the_rows(repo, engine, make_session):
    """``sending_epoch``: inside the session's poll task the owner's epoch view (None once dropped); anywhere else the
    lease row's epoch; 1 for a session no owner ever held. The row only ever moves up."""
    sid = make_session()
    assert repo.row(sid) is None
    assert repo.sending_epoch(sid) == 1

    repo.claim("A", 1, TTL, current=CURRENT)
    shift_expiry(engine, sid, -timedelta(hours=1))
    repo.claim("B", 1, TTL, current=CURRENT)
    assert (repo.row(sid).owner_id, repo.row(sid).epoch) == ("B", 2)
    assert repo.sending_epoch(sid) == 2

    with writing_as_owner(OwnerToken(sid, "A", epoch=lambda: 1)):
        assert repo.sending_epoch(sid) == 1  # the owner's own view: the host refuses it if B has spoken
    with writing_as_owner(OwnerToken(sid, "A", epoch=lambda: None)):
        assert repo.sending_epoch(sid) is None  # the lease was dropped: nothing may be sent
    with writing_as_owner(OwnerToken("another-session", "A", epoch=lambda: 9)):
        assert repo.sending_epoch(sid) == 2  # another session's task: the row's epoch

    repo.release("B", sid)
    assert repo.row(sid).epoch == 2  # a release keeps the epoch


def write_task(engine, session_id: str, task: str) -> None:
    """One ORM write to the session row, committed the way the repositories commit."""
    with Session(engine) as db:
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == session_id).values(task=task))
        db.commit()


def task_of(engine, session_id: str) -> str:
    with Session(engine) as db:
        return db.get(CodeMinionsSession, session_id).task


def test_a_write_with_a_taken_over_epoch_is_refused_and_the_new_owners_succeeds(repo, engine, make_session):
    sid = make_session()
    (a_lease,) = repo.claim("A", 1, TTL, current=CURRENT)
    shift_expiry(engine, sid, -timedelta(hours=1))  # A's lease expires
    (b_lease,) = repo.claim("B", 1, TTL, current=CURRENT)
    assert b_lease.epoch > a_lease.epoch

    lost: list[int | None] = []
    a_token = OwnerToken(sid, "A", epoch=lambda: a_lease.epoch, on_lost=lost.append)
    with writing_as_owner(a_token), pytest.raises(LeaseLost):
        write_task(engine, sid, "written by A")
    assert task_of(engine, sid) == "t"  # nothing of A's transaction was committed
    assert lost == [a_lease.epoch]

    with writing_as_owner(OwnerToken(sid, "B", epoch=lambda: b_lease.epoch)):
        write_task(engine, sid, "written by B")
    assert task_of(engine, sid) == "written by B"

    stale_b = OwnerToken(sid, "B", epoch=lambda: a_lease.epoch)  # the right owner at an old epoch
    with writing_as_owner(stale_b), pytest.raises(LeaseLost):
        write_task(engine, sid, "stale B")
    with writing_as_owner(OwnerToken(sid, "B", epoch=lambda: None)), pytest.raises(LeaseLost):
        write_task(engine, sid, "dropped")  # the supervisor dropped the lease: no epoch, no write
    assert task_of(engine, sid) == "written by B"


def test_commits_outside_an_owner_context_are_not_fenced(repo, engine, make_session):
    sid = make_session()
    repo.claim("A", 1, TTL, current=CURRENT)

    write_task(engine, sid, "request path")  # admin and user writes never carry an owner token
    assert task_of(engine, sid) == "request path"
