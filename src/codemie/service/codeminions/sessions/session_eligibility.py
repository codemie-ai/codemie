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

"""Single source of truth for CodeMinions session shutdown/stop/revoke eligibility.

Shared by ``AdminQueryService`` (list/detail action flags) and admin single/bulk action
services (preview SQL filters and execution guards), so UI buttons, bulk previews, and
execution preconditions never diverge.
"""

from __future__ import annotations

from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy import and_, exists, or_

from codemie.rest_api.models.codeminions import (
    BINDING_KIND_SESSION,
    CodeMinionsBinding,
    CodeMinionsSession,
    SessionState,
    utcnow,
)
from codemie.rest_api.models.codeminions_admin import AdminAction

TERMINAL_STATES = frozenset({SessionState.STOPPED.value, SessionState.FAILED.value})


def _to_naive_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def is_shutdown_confirmed(state: str, has_open_session_binding: bool) -> bool:
    """True when the session is in a terminal state with no open ``session`` binding."""
    return state in TERMINAL_STATES and not has_open_session_binding


def can_stop_session(state: str, revoked: bool, has_open_session_binding: bool) -> bool:
    """Whether an admin may stop (or retry actor deletion on) this session.

    Includes terminal ``stopped`` and ``failed`` sessions that still hold an open ``session``
    binding so operators can retry actor cleanup whenever ``shutdown_confirmed`` is False.
    """
    return not revoked and (state not in TERMINAL_STATES or has_open_session_binding)


def can_revoke_session(
    state: str,
    revoked: bool,
    has_open_session_binding: bool,
    *,
    continue_until: datetime | None = None,
    now: datetime | None = None,
) -> bool:
    """Whether an admin may revoke (or retry actor deletion on) this session."""
    if not is_shutdown_confirmed(state, has_open_session_binding):
        return True
    if revoked:
        return False
    if state == SessionState.STOPPED.value and continue_until is not None:
        current = _to_naive_utc(now) if now is not None else utcnow()
        return _to_naive_utc(continue_until) > current
    return False


def check_action_eligibility(
    action: AdminAction,
    *,
    state: str,
    revoked: bool,
    has_open_session_binding: bool,
    continue_until: datetime | None = None,
    now: datetime | None = None,
) -> tuple[bool, str | None]:
    """Return ``(eligible, skip_reason)`` for ``action`` using the shared eligibility predicates."""
    if action == "stop":
        if revoked:
            return False, "already_revoked"
        if not can_stop_session(state, revoked, has_open_session_binding):
            return False, "already_stopped"
        return True, None

    if can_revoke_session(state, revoked, has_open_session_binding, continue_until=continue_until, now=now):
        return True, None
    return False, ("already_revoked" if revoked else "already_stopped")


def has_open_session_binding_expr() -> sa.ColumnElement[bool]:
    """SQL EXISTS predicate matching any open ``session`` binding for ``CodeMinionsSession``."""
    return exists().where(
        CodeMinionsBinding.session_id == CodeMinionsSession.id,
        CodeMinionsBinding.kind == BINDING_KIND_SESSION,
        CodeMinionsBinding.ended_at.is_(None),
    )


def eligible_for_stop_expr() -> sa.ColumnElement[bool]:
    """SQL WHERE predicate matching ``can_stop_session``."""
    return and_(
        CodeMinionsSession.revoked.is_(False),
        or_(
            CodeMinionsSession.state.not_in(tuple(TERMINAL_STATES)),
            has_open_session_binding_expr(),
        ),
    )


def eligible_for_revoke_expr(now: datetime) -> sa.ColumnElement[bool]:
    """SQL WHERE predicate matching ``can_revoke_session``."""
    naive_now = _to_naive_utc(now)
    return or_(
        CodeMinionsSession.state.not_in(tuple(TERMINAL_STATES)),
        has_open_session_binding_expr(),
        and_(
            CodeMinionsSession.revoked.is_(False),
            CodeMinionsSession.state == SessionState.STOPPED.value,
            CodeMinionsSession.continue_until.is_not(None),
            CodeMinionsSession.continue_until > naive_now,
        ),
    )
