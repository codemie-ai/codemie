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

"""The admission gate: whether a session may take a concurrency slot, for its user and in its project.

``gate`` runs on the database session of the write that activates the session: the insert of a start, and the
transition into ``resuming`` of a wake, a continue or a restore from a state that holds no slot (suspended, stopped,
failed). Callers: ``insert_session`` (the row is not stored yet) and ``CodeMinionsSessionRepository.transition``
(``_run_admission``: old state not in ``SLOT_HOLDING_STATES``). A stopped session with an open binding reaches it
and holds its slot already. A ``work`` session never reaches it (``work`` is a slot-holding state), so the gate has
no special case for it. Recovery and restore-from-work never reach it either. On PostgreSQL the gate first takes a
transaction-level advisory lock per user, then one per project (also for a slot holder, whose monthly quota check
reads the project's usage), so two activations of one user (or project) decide one after the other; the locks are
released with the transaction, a refusal rolls the write back, and a wait over ``LOCK_TIMEOUT_MS`` is
``AdmissionBusy``. The lock order is the user, then the project, then the session row.

Order: the per-user ceiling over all projects (``TooManySessions``); a session with no project stops there; then the
project's concurrency, the member's concurrency, then the monthly quota (``quota_refusal``: the project's, then the
member's). A session that already holds its slot skips the ceiling and the concurrency limits but is always checked
against the monthly quota. A slot weighs by the session's size (``concurrency_weight``) and pending and uncertain
allocations hold one (``holds_slot``), so they never let a session in above a threshold.
"""

import hashlib
from datetime import datetime
from typing import Protocol

from sqlalchemy import exists, func, or_, text
from sqlalchemy.exc import DBAPIError
from sqlmodel import Session, select

from codemie.repository.hosted_applications.repository import is_lock_timeout
from codemie.rest_api.models.codeminions import CodeMinionsBinding, CodeMinionsSession
from codemie.service.codeminions.quota.policy import SLOT_HOLDING_STATES, Limits, holds_slot, limits_for, size_factors
from codemie.service.codeminions.quota.refusal import quota_refusal
from codemie.service.codeminions.sessions.refusals import (
    AdmissionBusy,
    MemberConcurrency,
    ProjectConcurrency,
    TooManySessions,
)

_S = CodeMinionsSession
_B = CodeMinionsBinding

# First key of the two-argument advisory locks; distinct from the other registered namespaces (scheduler runs use
# 1_357_924_681), the second key is the hash of the project's or the user's name.
ADMISSION_LOCK_NS = 1_357_924_682
USER_LOCK_NS = 1_357_924_683
LOCK_TIMEOUT_MS = 5000


class Admittee(Protocol):
    """What the gate reads of a session: a stored row or one that is about to be inserted."""

    id: str
    project: str | None
    user_id: str
    size: str


def project_lock_key(project: str) -> int:
    """Stable signed 32-bit key of a project or user name (the built-in ``hash()`` is salted per process, so
    replicas would not contend)."""
    digest = hashlib.blake2b(project.encode("utf-8"), digest_size=4).digest()
    return int.from_bytes(digest, "big", signed=True)


def gate(db: Session, session: Admittee, now: datetime) -> None:
    """Admit ``session`` or raise the refusal that names the limit. A session that already holds its slot (its stored
    state and binding say so) skips the concurrency limits, never the monthly quota; a session with no project is
    held to the user's ceiling only."""
    _lock_user(db, session.user_id)
    holds = _holds_its_slot(db, session.id)
    project = session.project
    limits = limits_for(project)
    if not holds:
        _check_user_ceiling(db, session, limits.user_live_max)
    if project is None:
        return
    _lock_project(db, project)
    if not holds:
        _check_concurrency(db, session, project, limits)
    refusal = quota_refusal(db, project, session.user_id, now, limits=limits)
    if refusal is not None:
        raise refusal


def _check_user_ceiling(db: Session, session: Admittee, ceiling: int) -> None:
    weight = size_factors(session.size).concurrency_weight
    held = held_weight(db, user_id=session.user_id).get(session.user_id, 0)
    if held + weight > ceiling:
        raise TooManySessions(
            f"You already hold {held} of the {ceiling} CodeMinions sandboxes allowed; " "stop one to start another"
        )


def _check_concurrency(db: Session, session: Admittee, project: str, limits: Limits) -> None:
    weight = size_factors(session.size).concurrency_weight
    per_member = held_weight(db, project=project)
    if sum(per_member.values()) + weight > limits.project_concurrency:
        raise ProjectConcurrency(f"The project has reached its limit of {limits.project_concurrency} sandboxes")
    if per_member.get(session.user_id, 0) + weight > limits.member_concurrency:
        raise MemberConcurrency(f"You have reached the limit of {limits.member_concurrency} sandboxes in the project")


def _lock_user(db: Session, user_id: str) -> None:
    """Take the user's advisory lock for the rest of the transaction (PostgreSQL only); see ``_advisory_lock``."""
    _advisory_lock(db, USER_LOCK_NS, user_id)


def _lock_project(db: Session, project: str) -> None:
    """Take the project's advisory lock for the rest of the transaction (PostgreSQL only); see ``_advisory_lock``."""
    _advisory_lock(db, ADMISSION_LOCK_NS, project)


def _advisory_lock(db: Session, namespace: int, name: str) -> None:
    """Take the advisory lock of ``name`` in ``namespace`` for the rest of the transaction (PostgreSQL only), waiting
    at most ``LOCK_TIMEOUT_MS``; a timeout is ``AdmissionBusy``. The wait bound is lifted again afterwards, so the
    writes that follow keep their own waits."""
    if db.get_bind().dialect.name != "postgresql":
        return
    try:
        db.exec(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT_MS}ms'"))
        db.exec(select(func.pg_advisory_xact_lock(namespace, project_lock_key(name))))
        db.exec(text("RESET lock_timeout"))
    except DBAPIError as exc:
        if is_lock_timeout(exc):
            raise AdmissionBusy("Admission is busy, try again") from None
        raise


def _open_binding():
    return exists().where(_B.session_id == _S.id, _B.ended_at.is_(None))


def _holds_its_slot(db: Session, session_id: str) -> bool:
    """Whether the stored session occupies a slot now; a session not stored yet does not."""
    state = db.exec(select(_S.state).where(_S.id == session_id)).first()
    if state is None:
        return False
    binding_open = db.exec(select(exists().where(_B.session_id == session_id, _B.ended_at.is_(None)))).one()
    return holds_slot(state, binding_open)


def held_weight(db: Session, project: str | None = None, user_id: str | None = None) -> dict[str, int]:
    """Concurrency weight of the sessions that hold a slot (``holds_slot`` in SQL), by user; ``project`` and
    ``user_id`` narrow the sessions counted. Weighed per size, so a heavier size takes more of the limit."""
    holding = or_(_S.state.in_(SLOT_HOLDING_STATES), _open_binding())
    statement = select(_S.user_id, _S.size, func.count()).where(holding).group_by(_S.user_id, _S.size)
    if project is not None:
        statement = statement.where(_S.project == project)
    if user_id is not None:
        statement = statement.where(_S.user_id == user_id)
    weights: dict[str, int] = {}
    for user, size, count in db.exec(statement).all():
        weights[user] = weights.get(user, 0) + count * size_factors(size).concurrency_weight
    return weights
