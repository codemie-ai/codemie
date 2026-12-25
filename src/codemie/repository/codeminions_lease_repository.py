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

"""Row leases that make one process the owner of a CodeMinions session's channel poll (spec: Owner and lease).

A lease is a row in its own table (``codeminions_owner_leases``); the session row is never touched, and no hook runs
on the renew path. Expiry is decided by the database clock only: every comparison and every new expiry value is
computed in SQL (``codemie.core.lease``), so a skewed application clock never shortens or extends a lease. ``claim``
takes over an expired lease with a guarded ``UPDATE ... WHERE expires_at < now`` and inserts a missing one with ``ON
CONFLICT DO NOTHING``, so two concurrent claims never both win a session. Each call is one short sync transaction on
the engine it was given (callable from ``asyncio.to_thread``).

Fencing token: the row's ``epoch`` is 1 on insert and one more on every takeover; a renew keeps it, and a release only
expires the row (it is never deleted while the session lives), so the epochs of one session only grow. Claim, renew
and held return it with the database's expiry and clock (``OwnerLease``). A poll task runs inside ``writing_as_owner``
with its owner id and epoch; while that context is set, every ORM session commit in it (on the task or in a worker
thread it hands work to) first reads the lease row under ``FOR SHARE`` and refuses the commit with ``LeaseLost`` unless
the row still carries that owner and epoch. The row lock makes the check and the commit one step against a takeover:
a takeover either committed before (the write is refused) or waits until the write committed.

Epoch rule (the host fences on it, contract 257a937): a session's owner lease epoch never decreases, under any
migration. The row is the session's only epoch, keyed by the session id; claim takes it over at ``epoch + 1``, renew
and release keep it, the row is never deleted while the session lives (it goes with the session, ON DELETE CASCADE),
and nothing resets it: a binding replaced, restored or continued stays on the same session, so on the same row and
epoch. A migration that moves or rebuilds this table must carry each session's highest epoch over; ``_acquire``
inserts epoch 1 only when the session has no row at all. The host keeps the highest ``lease_epoch`` it accepted
(``hello`` and ``messages`` carry it, ``sending_epoch``) and refuses a lower one with ``409 stale_lease``, so an
epoch that went back would lock the session's owner out.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import ColumnElement, Engine, Table, event, exists, func, or_, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session as OrmSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.dml import Insert
from sqlmodel import Session, select
from sqlmodel.sql.expression import Select, SelectOfScalar

from codemie.clients.postgres import get_session
from codemie.core.lease import db_expiry, db_now, is_postgres
from codemie.repository.codeminions_session_repository import current_binding_id
from codemie.rest_api.models.codeminions import (
    BINDING_KIND_SESSION,
    CodeMinionsBinding,
    CodeMinionsOwnerLease,
    CodeMinionsSession,
    SessionState,
)

_L = CodeMinionsOwnerLease
_S = CodeMinionsSession
_B = CodeMinionsBinding

# States whose channel is polled; the others have no sandbox to talk to.
POLLABLE_STATES = (
    SessionState.STARTING,
    SessionState.WORK,
    SessionState.RESUMING,
    SessionState.SUSPENDING,
    SessionState.STOPPING,
)

# How far in the past a released lease's expiry is set, so the next claim sees it expired at once.
_RELEASED_S = -1.0


@dataclass(frozen=True)
class OwnerLease:
    """One lease as the database granted it: its fencing ``epoch``, its expiry and the database clock, both read in the
    transaction that wrote them (naive UTC)."""

    session_id: str
    epoch: int
    until: datetime
    db_now: datetime


class LeaseLost(Exception):
    """A write as owner found the lease row at another owner or epoch; the transaction was not committed."""


@dataclass(frozen=True)
class OwnerToken:
    """Whom a poll task writes as. ``epoch`` is a view (the supervisor's current epoch of the session, ``None`` once
    it dropped the lease); ``on_lost`` is told the refused epoch, from whatever thread the commit ran on."""

    session_id: str
    owner_id: str
    epoch: Callable[[], int | None]
    on_lost: Callable[[int | None], None] = field(default=lambda _epoch: None)


_OWNER: ContextVar[OwnerToken | None] = ContextVar("codeminions_owner_token", default=None)


def current_owner() -> OwnerToken | None:
    """The owner token of this context (``writing_as_owner``), None outside a poll task."""
    return _OWNER.get()


@dataclass(frozen=True)
class LeaseRow:
    """Who holds a session's lease row now and at which epoch (expiry not considered)."""

    owner_id: str
    epoch: int


def lease_row_in(db: OrmSession, session_id: str) -> LeaseRow | None:
    """The session's lease row as it stands, read in ``db``; None when the session never had an owner."""
    row = db.execute(select(_L.owner_id, _L.epoch).where(_L.session_id == session_id)).first()
    return None if row is None else LeaseRow(row[0], row[1])


def sending_epoch_in(db: OrmSession, session_id: str) -> int | None:
    """The ``lease_epoch`` a request to ``session_id``'s host carries (contract 257a937), read in ``db``.

    Inside the session's poll task (``writing_as_owner``) it is the owner's own epoch view, the one its writes are
    fenced by; None once that owner dropped the lease (nothing may be sent then). Elsewhere (a request-path delivery on
    any pod) it is the lease row's current epoch, so the host takes the message while that lease stands and refuses it
    with ``stale_lease`` once a newer owner's request raised the host's threshold (the row stays pending for the
    owner). A session with no row (no owner yet) sends 1, the lowest epoch.
    """
    token = _OWNER.get()
    if token is not None and token.session_id == session_id:
        return token.epoch()
    row = lease_row_in(db, session_id)
    return 1 if row is None else row.epoch


@contextmanager
def writing_as_owner(token: OwnerToken) -> Iterator[None]:
    """Fence every session commit in this context (and the tasks and ``to_thread`` calls it starts) by ``token``."""
    reset = _OWNER.set(token)
    try:
        yield
    finally:
        _OWNER.reset(reset)


def owner_holds(db: OrmSession, session_id: str, owner_id: str, epoch: int) -> bool:
    """Whether the lease row of ``session_id`` carries ``owner_id`` and ``epoch``; on PostgreSQL the row stays share
    locked until the transaction ends, so no takeover commits in between. Expiry is not checked: an expired lease
    nobody took over is still this owner's (the owner's own deadline stops it first)."""
    statement = select(_L.session_id).where(_L.session_id == session_id, _L.owner_id == owner_id, _L.epoch == epoch)
    if is_postgres(db.get_bind().dialect.name):
        statement = statement.with_for_update(read=True)
    return db.execute(statement).first() is not None


@event.listens_for(OrmSession, "before_commit")
def _fence_owner_commit(db: OrmSession) -> None:
    token = _OWNER.get()
    if token is None:
        return
    epoch = token.epoch()
    if epoch is None or not owner_holds(db, token.session_id, token.owner_id, epoch):
        token.on_lost(epoch)
        raise LeaseLost(f"lease of session {token.session_id} is no longer held at epoch {epoch}")


def _dialect(db: Session) -> str:
    return db.get_bind().dialect.name


def _insert(db: Session, table: Table) -> Insert:
    """INSERT supporting ON CONFLICT DO NOTHING on PostgreSQL (production) and sqlite (tests)."""
    return (postgresql.insert if is_postgres(_dialect(db)) else sqlite.insert)(table)


def _has_open_binding() -> ColumnElement[bool]:
    """The session has an open binding holding a token: a binding opened before the channel columns existed has
    none, so its session is never claimed (nothing could say ``hello``, deliver or poll for it)."""
    return exists().where(
        _B.session_id == _S.id,
        _B.kind == BINDING_KIND_SESSION,
        _B.ended_at.is_(None),
        _B.token_enc.is_not(None),
    )


# The session's current binding (``current_binding_id``), joined once per session to read its contract version.
_CURRENT = aliased(_B, name="current_binding")


def _served(current: int) -> ColumnElement[bool]:
    """The current binding is not at a contract version above ``current``: a newer build wrote it, so this build
    leaves the session unclaimed. No version yet (NULL) and a retired one stay claimable (the owner fails a retired
    one)."""
    return or_(_CURRENT.contract_version.is_(None), _CURRENT.contract_version <= current)


def _free(
    db: Session,
    statement: Select | SelectOfScalar,
    current: int,
    *,
    cleanup_only: bool = False,
) -> Select | SelectOfScalar:
    """``statement`` narrowed to pollable sessions with an open binding at a version this build serves (``current``:
    this build's ``contract.current()``) and no live lease. When ``cleanup_only`` is True (feature disabled), only
    ``stopping`` or ``revoked`` sessions are eligible."""
    query = (
        statement.select_from(_S)
        .outerjoin(_L, _L.session_id == _S.id)
        .outerjoin(_CURRENT, _CURRENT.id == current_binding_id(_S.id))
        .where(_S.state.in_(POLLABLE_STATES), _has_open_binding(), _served(current))
        .where(or_(_L.session_id.is_(None), _L.expires_at < db_now(_dialect(db))))
    )
    if cleanup_only:
        query = query.where(or_(_S.state == SessionState.STOPPING, _S.revoked.is_(True)))
    return query


class CodeMinionsLeaseRepository:
    """Claim, renew, release and list session leases. Stateless."""

    def __init__(self, engine: Engine | None = None) -> None:
        # None means the application engine (``get_session`` default); the renew loop passes a dedicated one.
        self._engine = engine

    def claim(
        self, owner: str, limit: int, ttl: float, *, current: int, cleanup_only: bool = False
    ) -> list[OwnerLease]:
        """Take up to ``limit`` pollable sessions nobody holds and return the leases newly acquired by this call.

        A session is free when it has no lease row or its lease has expired (an expired lease of ``owner`` itself is
        re-acquired, at a new epoch, and counted), and its current binding is not at a contract version above
        ``current`` (this build's ``contract.current()``). When ``cleanup_only`` is True, only ``stopping`` or
        ``revoked`` sessions are claimed. Leases ``owner`` already holds live are neither touched nor returned: ask
        ``held`` for the full set.
        """
        with get_session(self._engine) as db:
            candidates = self._free_session_ids(db, limit, current, cleanup_only=cleanup_only)
            won = [session_id for session_id in candidates if self._acquire(db, owner, session_id, ttl)]
            leases = self._leases(db, owner, won)
            db.commit()
            return leases

    def renew(self, owner: str, session_ids: Sequence[str], ttl: float) -> list[OwnerLease]:
        """Extend the leases ``owner`` still owns among ``session_ids``; return them (their epochs unchanged).

        Ownership is the only condition: an expired lease nobody took over is renewed, one taken over is not.
        """
        if not session_ids:
            return []
        owned = (_L.owner_id == owner) & _L.session_id.in_(list(session_ids))
        with get_session(self._engine) as db:
            statement = update(_L).where(owned).values(expires_at=db_expiry(_dialect(db), ttl))
            db.exec(statement.execution_options(synchronize_session=False))
            leases = self._leases(db, owner, list(session_ids))
            db.commit()
            return leases

    def release(self, owner: str, session_id: str) -> None:
        """Expire ``owner``'s lease on the session at once (the row and its epoch stay, so the next claim is a takeover
        at a higher epoch); a lease held by someone else is left alone."""
        with get_session(self._engine) as db:
            db.exec(
                update(_L)
                .where(_L.session_id == session_id, _L.owner_id == owner)
                .values(expires_at=db_expiry(_dialect(db), _RELEASED_S))
                .execution_options(synchronize_session=False)
            )
            db.commit()

    def row(self, session_id: str) -> LeaseRow | None:
        """The session's lease row as it stands (``lease_row_in``)."""
        with get_session(self._engine) as db:
            return lease_row_in(db, session_id)

    def sending_epoch(self, session_id: str) -> int | None:
        """``sending_epoch_in`` in a session of its own."""
        with get_session(self._engine) as db:
            return sending_epoch_in(db, session_id)

    def held(self, owner: str) -> list[OwnerLease]:
        """The live (unexpired) leases ``owner`` holds."""
        with get_session(self._engine) as db:
            now = db_now(_dialect(db))
            statement = select(_L.session_id, _L.epoch, _L.expires_at, now).where(
                _L.owner_id == owner, _L.expires_at >= now
            )
            return [OwnerLease(*row) for row in db.exec(statement).all()]

    def free_count(self, *, current: int, cleanup_only: bool = False) -> int:
        """How many pollable sessions with a tokened open binding at a version up to ``current`` nobody holds a live
        lease on (RUN-7 capacity)."""
        with get_session(self._engine) as db:
            return db.exec(_free(db, select(func.count(_S.id)), current, cleanup_only=cleanup_only)).one()

    @staticmethod
    def _leases(db: Session, owner: str, session_ids: list[str]) -> list[OwnerLease]:
        """``owner``'s rows among ``session_ids``, read in the transaction that just wrote them, in the given order."""
        if not session_ids:
            return []
        statement = select(_L.session_id, _L.epoch, _L.expires_at, db_now(_dialect(db))).where(
            _L.owner_id == owner, _L.session_id.in_(session_ids)
        )
        rows = {row[0]: OwnerLease(*row) for row in db.exec(statement).all()}
        return [rows[session_id] for session_id in session_ids if session_id in rows]

    @staticmethod
    def _free_session_ids(db: Session, limit: int, current: int, *, cleanup_only: bool = False) -> list[str]:
        statement = (
            _free(db, select(_S.id), current, cleanup_only=cleanup_only)
            .order_by(_S.id)  # one global order, so concurrent claims lock rows in the same order
            .limit(limit)
        )
        return list(db.exec(statement).all())

    @staticmethod
    def _acquire(db: Session, owner: str, session_id: str, ttl: float) -> bool:
        """Take over an expired lease (one epoch up), else insert a missing one (epoch 1); ``True`` when this call won
        the session. The insert never replaces a row (``ON CONFLICT DO NOTHING``), so a session's epoch never goes back
        (module docstring, epoch rule)."""
        dialect = _dialect(db)
        takeover = (
            update(_L)
            .where(_L.session_id == session_id, _L.expires_at < db_now(dialect))
            .values(owner_id=owner, expires_at=db_expiry(dialect, ttl), epoch=_L.epoch + 1)
            .execution_options(synchronize_session=False)
        )
        if db.exec(takeover).rowcount == 1:
            return True
        insert = (
            _insert(db, _L.__table__)
            .values(session_id=session_id, owner_id=owner, expires_at=db_expiry(dialect, ttl), epoch=1)
            .on_conflict_do_nothing(index_elements=["session_id"])
        )
        return db.exec(insert).rowcount == 1
