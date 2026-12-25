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

"""The kinds the backend writes for the user-facing session API, and the kinds a user may see.

``user.message``, ``user.answer``, ``session.status``, ``llm.refused`` and ``quota.warning`` are backend-only: they
never travel on the host channel (E2), carry no E3 schema, and are stored with source ``user``, ``platform`` or
(backend-only kinds the gateway itself observes, ``llm.refused``) ``gateway``. ``VISIBLE_KINDS`` is the contract's
§3.4 list the user events page returns; every other kind is hidden. ``status_of`` is the user-facing status name of a
session state, shared by the session view and the status events.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

import sqlalchemy as sa

from codemie.core.constants import BUDGET_EXCEEDED as BUDGET_EXCEEDED  # noqa: PLC0414  # re-exported for the session modules
from codemie.core.text_redaction import redact_values
from codemie.rest_api.models.codeminions import HOSTLESS_SESSION_STATES, CodeMinionsSession, SessionState
from codemie.service.codeminions.background_state import background_state_from_table, reconcile_background_state
from codemie.service.codeminions.event_kinds import (
    AGENT_QUESTION,
    AGENT_START,
    AGENT_TURN_END,
    AGENT_UPDATE,
    APPROVAL_DECIDED,
    APPROVAL_REQUESTED,
    BACKGROUND_TASK_ENDED,
    BACKGROUND_TASK_EVENT,
    BACKGROUND_TASK_STARTED,
    BACKGROUND_TURN_ENDED,
    BACKGROUND_TURN_STARTED,
    GATEWAY_DECISION,
    GATEWAY_SUMMARY,
    LLM_REFUSED,
    MESSAGE_REFUSED,
    QUOTA_WARNING,
    SESSION_PHASE,
    SESSION_STATUS,
    SETUP_DONE,
    SETUP_LOG,
    SETUP_PHASE,
    USER_ANSWER,
    USER_MESSAGE,
)


@dataclass(frozen=True)
class AgentView:
    """What the newest agent.state snapshot says, once it has passed ``agent_view``'s rules."""

    state: str
    turn: str
    input_message_id: str | None
    open_question_ids: tuple[str, ...]  # ask order
    active_background_task_ids: tuple[str, ...] = ()
    pending_delivery_ids: tuple[str, ...] = ()
    background_turn_delivery_id: str | None = None
    active_background_tasks: int = 0
    active_background_tasks_overflow: int = 0
    pending_deliveries_overflow: int = 0


@dataclass(frozen=True)
class AgentContext:
    """What ``agent_view`` needs, read for a session by the caller."""

    state: SessionState  # the caller's (possibly projected) state
    generation: int | None  # the channel position's generation
    retired: tuple[int, int] | None  # the position's retire mark: (generation, seq)
    snapshot: Any | None  # the newest agent.state row by ordinal: generation, seq, payload
    # user.answer ids with ordinal above the current generation's first host row, outbox not refused or lost
    answered: frozenset[str]
    # Questions the chat's Clear closed: ids whose first ``agent.question`` ordinal is at or below the session's
    # ``reset_seq`` (an id the journal never asked is not among them); ``all_stale`` is the owed reset (phase
    # ``host_owed`` or ``agent_due``): history was cleared and the host still holds its old agent session, or has not
    # started the new one, so no question is current.
    stale: frozenset[str] = frozenset()
    all_stale: bool = False
    background_task_events: tuple[Any, ...] = ()
    active_background_task_ids: tuple[str, ...] = ()
    pending_delivery_ids: tuple[str, ...] = ()

    def is_stale(self, question_id: str) -> bool:
        """Whether ``question_id`` was asked before the chat's last Clear."""
        return self.all_stale or question_id in self.stale


_HOSTLESS_STATES = HOSTLESS_SESSION_STATES


def agent_view(context: AgentContext) -> AgentView | None:
    """The agent's state as the newest agent.state snapshot reports it, or None when no live host stands behind it.

    The newest snapshot by ordinal is used whole, with no merge of older ones. It is dropped when: there is none; its
    generation is not the channel position's generation; its (generation, seq) is at or below the position's retire
    mark (the snapshot was taken before a suspend or replace retired its host); or the session is ``suspended``,
    ``resuming``, ``stopped`` or ``failed`` (no host holds a question). ``suspending`` is not one of them: a failed
    suspend puts the state back at ``work`` and the host keeps its question.

    ``open_question_ids`` is the snapshot's ``open_question_ids`` (which never carries the oversize marker, so it
    survives when ``open_questions`` is replaced by it) in ask order, minus ``context.answered``: the ids a
    ``user.answer`` of the current generation already answers, and minus the ids ``context.is_stale`` (asked before
    the chat's last Clear: a re-listed old question is no question). A generation starts at its first host row, so an
    answer counts from the ordinal above it; an answer is admitted only against a snapshot of the current
    generation. The runtime gives every ask a fresh question id and never reuses one, so an id stays closed even if a
    later snapshot still lists it, and reopens only when its answer's outbox row is refused or lost (it then is not in
    ``answered``).
    """
    snapshot = context.snapshot
    if snapshot is None or context.generation is None or snapshot.generation != context.generation:
        return None
    if context.state in _HOSTLESS_STATES:
        return None
    if context.retired is not None and (snapshot.generation, snapshot.seq) <= context.retired:
        return None
    payload = snapshot.payload
    ids = payload.get("open_question_ids")
    open_ids = (
        tuple(i for i in ids if isinstance(i, str) and i not in context.answered and not context.is_stale(i))
        if isinstance(ids, list)
        else ()
    )
    input_message_id = payload.get("input_message_id")
    if context.background_task_events:
        bg = reconcile_background_state(
            generation=context.generation,
            task_events=context.background_task_events,
            snapshot=snapshot,
            retired=context.retired,
        )
    else:
        bg = background_state_from_table(
            generation=context.generation,
            active_task_ids=context.active_background_task_ids,
            pending_delivery_ids=context.pending_delivery_ids,
            snapshot=snapshot,
            retired=context.retired,
        )
    return AgentView(
        state=str(payload.get("state", "")),
        turn=str(payload.get("turn", "")),
        input_message_id=input_message_id if isinstance(input_message_id, str) else None,
        open_question_ids=open_ids,
        active_background_task_ids=bg.active_task_ids,
        pending_delivery_ids=bg.pending_delivery_ids,
        background_turn_delivery_id=bg.background_turn_delivery_id,
        active_background_tasks=bg.active_background_tasks,
        active_background_tasks_overflow=bg.active_background_tasks_overflow,
        pending_deliveries_overflow=bg.pending_deliveries_overflow,
    )


# The kinds that close a refusal window: a gateway refusal stays "in the turn" until the agent's turn ends or the user
# writes again.
REFUSAL_WINDOW_CLOSERS: tuple[str, ...] = (AGENT_TURN_END, BACKGROUND_TURN_ENDED, USER_MESSAGE)

BACKEND_SOURCES: dict[str, str] = {
    USER_MESSAGE: "user",
    USER_ANSWER: "user",
    SESSION_STATUS: "platform",
    LLM_REFUSED: "gateway",
    MESSAGE_REFUSED: "platform",  # the backend's own failure of an input (``pending_reset.fail_held``)
    QUOTA_WARNING: "platform",
}

VISIBLE_KINDS: frozenset[str] = frozenset(
    {
        USER_MESSAGE,
        USER_ANSWER,
        AGENT_UPDATE,
        AGENT_TURN_END,
        AGENT_QUESTION,
        SETUP_LOG,
        SETUP_DONE,
        SETUP_PHASE,
        SESSION_PHASE,
        MESSAGE_REFUSED,
        APPROVAL_REQUESTED,
        APPROVAL_DECIDED,
        GATEWAY_DECISION,
        GATEWAY_SUMMARY,
        AGENT_START,
        BACKGROUND_TASK_STARTED,
        BACKGROUND_TASK_EVENT,
        BACKGROUND_TASK_ENDED,
        BACKGROUND_TURN_STARTED,
        BACKGROUND_TURN_ENDED,
        SESSION_STATUS,
        LLM_REFUSED,
        QUOTA_WARNING,
    }
)

# The setup.* kinds: the host does not redact their payloads, so the backend does, on ingest and again at read.
SETUP_KINDS: frozenset[str] = frozenset({SETUP_LOG, SETUP_DONE, SETUP_PHASE})

_STATUS_NAMES: dict[str, str] = {
    SessionState.SUSPENDING.value: "falling_asleep",
    SessionState.SUSPENDED.value: "sleeping",
    SessionState.RESUMING.value: "waking",
    SessionState.WORK.value: "working",
}

STATUS_RECOVERING = "recovering"
RECOVERED_REASON = "recovered"
# The status ``reason`` of a session stopped for its monthly compute (the stop reason ``limit``).
LIMIT_REASON = "limit"
REVOKED_REASON = "revoked"
STATUS_STOPPED = "stopped"


@dataclass(frozen=True)
class RevokedShape:
    """How a revoked session reads to every view: stopped, reason ``revoked``, since the revoke."""

    status: str
    stop_reason: str
    since: datetime


def revoked_shape(session: Any) -> RevokedShape | None:
    """The one projection of a revoked session, whatever its raw ``state`` still says (a revoke is a flag write; the
    stop follows). ``None`` for a session that is not revoked."""
    if not session.revoked:
        return None
    return RevokedShape(STATUS_STOPPED, REVOKED_REASON, session.revoked_at or session.state_since)


class FailureReason(StrEnum):
    """Why a session is ``failed``: the one stored and shown set, so no writer holds a literal of its own."""

    START_TIMEOUT = "start_timeout"
    AGENT_FAILED = "agent_failed"
    SETUP_FAILED = "setup_failed"
    SANDBOX_FAILED = "sandbox_failed"
    UNRECOVERABLE = "unrecoverable"
    FILES_UNSUPPORTED = "files_unsupported"


# The fixed user-facing text of each reason (a failed setup is shown with its bounded setup result instead).
FAILURE_MESSAGES: dict[FailureReason, str] = {
    FailureReason.START_TIMEOUT: "the session did not start in time",
    FailureReason.AGENT_FAILED: "the agent did not start or stopped working",
    FailureReason.SETUP_FAILED: "the session setup failed",
    FailureReason.SANDBOX_FAILED: "the sandbox could not be started or resumed",
    FailureReason.UNRECOVERABLE: "the session failed",
    FailureReason.FILES_UNSUPPORTED: (
        "this session's runtime does not take files from the chat; start a new session to send them"
    ),
}


ADMIN_STATUS_VALUES: tuple[str, ...] = (
    "starting",
    "working",
    "falling_asleep",
    "sleeping",
    "waking",
    "recovering",
    "stopping",
    "stopped",
    "failed",
)

_STATUS_TO_SIMPLE_STATE: dict[str, str] = {
    "starting": SessionState.STARTING.value,
    "working": SessionState.WORK.value,
    "falling_asleep": SessionState.SUSPENDING.value,
    "sleeping": SessionState.SUSPENDED.value,
    "stopping": SessionState.STOPPING.value,
    "stopped": SessionState.STOPPED.value,
    "failed": SessionState.FAILED.value,
}


def status_of(
    state: str,
    recovery_snapshot_time: datetime | None = None,
    recovered_at: datetime | None = None,
) -> str:
    """The user-facing status of a session ``state``: the renamed ones above, every other state as named.

    A ``resuming`` row with a recovery snapshot time and no ``recovered_at`` is ``recovering`` (the lost path's
    restore is in flight), any other ``resuming`` row is ``waking``.
    """
    value = SessionState(state).value
    if value == SessionState.RESUMING.value and recovery_snapshot_time is not None and recovered_at is None:
        return STATUS_RECOVERING
    return _STATUS_NAMES.get(value, value)


def status_sql_predicate(status: str) -> sa.ColumnElement[bool]:
    """SQLAlchemy boolean expression matching ``status_of`` for each of ``ADMIN_STATUS_VALUES``.

    ``revoked`` is orthogonal to ``status`` and is never checked here. Raises ``ValueError`` for unknown statuses.
    """
    if status in _STATUS_TO_SIMPLE_STATE:
        return CodeMinionsSession.state == _STATUS_TO_SIMPLE_STATE[status]
    if status == STATUS_RECOVERING:
        return sa.and_(
            CodeMinionsSession.state == SessionState.RESUMING.value,
            CodeMinionsSession.recovery_snapshot_time.is_not(None),
            CodeMinionsSession.recovered_at.is_(None),
        )
    if status == _STATUS_NAMES[SessionState.RESUMING.value]:
        return sa.and_(
            CodeMinionsSession.state == SessionState.RESUMING.value,
            sa.or_(
                CodeMinionsSession.recovery_snapshot_time.is_(None),
                CodeMinionsSession.recovered_at.is_not(None),
            ),
        )
    raise ValueError(f"Unknown session status: {status!r}")


def redacted_setup_payload(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    """*payload* of a setup.* event with every string redacted (a copy; an older stored row may still be raw), any
    other kind's payload as is. A payload too deep to redact shows nothing rather than raw text."""
    if kind not in SETUP_KINDS:
        return payload
    try:
        return redact_values(payload)
    except RecursionError:  # redact_values only recurses; no other error can come from it
        return {}


_PREVIEW_KEY = "request"


def redacted_preview(preview: dict[str, Any]) -> dict[str, Any] | None:
    """A stored request preview with every string redacted (a copy; an older row may hold it raw); None when it is
    too deep to redact, so it is not shown at all."""
    try:
        return redact_values(preview)
    except RecursionError:  # redact_values only recurses; no other error can come from it
        return None


def user_payload(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    """*payload* as the owner sees it: a setup.* payload redacted, a ``gateway.decision`` preview redacted (dropped
    when it cannot be), any other payload as stored. The stored row is never changed."""
    payload = redacted_setup_payload(kind, payload)
    if kind != GATEWAY_DECISION or _PREVIEW_KEY not in payload:
        return payload
    shown = dict(payload)
    preview = shown.pop(_PREVIEW_KEY)
    masked = redacted_preview(preview) if isinstance(preview, dict) else None
    if masked is not None:
        shown[_PREVIEW_KEY] = masked
    return shown


def admin_payload(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    """*payload* as an admin sees it: a ``gateway.decision`` without its request preview, any other as stored."""
    if kind != GATEWAY_DECISION or _PREVIEW_KEY not in payload:
        return payload
    return {key: value for key, value in payload.items() if key != _PREVIEW_KEY}


def _iso(moment: datetime) -> str:
    return (moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)).isoformat()


def _revoked_event(new_state: SessionState) -> dict[str, Any] | None:
    """The revoke's own ``stopped`` event when ``new_state`` is ``stopped`` or ``failed``, else None."""
    if new_state in (SessionState.STOPPED, SessionState.FAILED):
        return {"status": status_of(SessionState.STOPPED), "reason": REVOKED_REASON}
    return None


def _stopped_fields(
    new_state: SessionState,
    continue_until: datetime | None,
    stop_reason: str | None,
    limit_scope: str | None = None,
) -> dict[str, Any]:
    """The ``continue_until`` window and the ``limit`` reason (with ``limit_scope`` when known) a ``stopped`` status
    carries; else empty."""
    if new_state != SessionState.STOPPED:
        return {}
    fields: dict[str, Any] = {}
    if continue_until is not None:
        fields["continue_until"] = _iso(continue_until)
    if stop_reason == LIMIT_REASON:
        fields["reason"] = LIMIT_REASON
        if limit_scope is not None:
            fields["limit_scope"] = limit_scope
    return fields


def status_event_for(  # noqa: PLR0913  # collaborators injected explicitly
    old: str,
    new: str,
    recovery_snapshot_time: datetime | None,
    recovered_at: datetime | None,
    failure_reason: FailureReason | str | None,
    continue_until: datetime | None = None,
    revoked: bool = False,
    stop_reason: str | None = None,
    limit_scope: str | None = None,
) -> dict[str, Any] | None:
    """The ``session.status`` payload of the transition ``old -> new``, or None when the state did not change.

    The recovery arguments and ``failure_reason`` are what the write itself carried (None when it set none), so a
    snapshot time left on the row by an older recovery never makes a plain wake ``recovering``. Fields: ``status``;
    ``reason`` (the failure reason on ``failed``, ``recovered`` on the lost path's return to ``work``);
    ``snapshot_time`` (``recovering`` and that return); ``continue_until`` (``stopped`` only).

    A ``revoked`` session ends as ``{"status": "stopped", "reason": "revoked"}`` with no window, when ``new`` is
    ``stopped`` or ``failed`` and even when the state did not change (the revoke's own event); a revoked session's
    move into any other state emits nothing, so no ``stopping`` follows the revoke's ``stopped``. A ``stopped`` that
    carries ``stop_reason`` ``limit`` also has ``reason`` ``limit`` (the chat tells the owner why) and ``limit_scope``
    when known.
    """
    old_state, new_state = SessionState(old), SessionState(new)
    if revoked:
        return _revoked_event(new_state)
    if old_state == new_state:
        return None
    if new_state == SessionState.RESUMING and old_state == SessionState.WORK:
        status = status_of(new_state, recovery_snapshot_time, recovered_at)
    else:
        status = status_of(new_state)
    event: dict[str, Any] = {"status": status}
    if new_state == SessionState.FAILED and failure_reason is not None:
        event["reason"] = FailureReason(failure_reason).value
    if status == STATUS_RECOVERING:
        event["snapshot_time"] = _iso(recovery_snapshot_time)  # type: ignore[arg-type]
    if old_state == SessionState.RESUMING and new_state == SessionState.WORK and recovered_at is not None:
        event["reason"] = RECOVERED_REASON
        if recovery_snapshot_time is not None:
            event["snapshot_time"] = _iso(recovery_snapshot_time)
    event.update(_stopped_fields(new_state, continue_until, stop_reason, limit_scope))
    return event
