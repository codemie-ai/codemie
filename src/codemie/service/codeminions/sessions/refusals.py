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

"""Typed refusals of the CodeMinions user session API: one class per refusal with a class-level ``reason`` that the
user router copies into the response details, and ``refusal`` which picks the one that fits a session."""

from __future__ import annotations

from typing import Literal

from codemie.rest_api.models.codeminions import CodeMinionsBinding, CodeMinionsSession, SessionState, utcnow
from codemie.service.codeminions.sessions.errors import CodeMinionsSessionError, SessionConflict, SessionNotFound

Operation = Literal["message", "stop", "continue"] | str

_LIVE_STATES = frozenset({SessionState.SUSPENDING, SessionState.RESUMING, SessionState.STOPPING})
# States in which a step is live without a ``step_kind`` (the pause or the resume runs on the state alone).
_STEP_STATES = frozenset({SessionState.SUSPENDING, SessionState.RESUMING})


def step_live(session: CodeMinionsSession) -> bool:
    """A step of the session is live: a ``step_kind`` (a checkpoint or the ``session.stop`` step), or ``suspending``
    or ``resuming``. A recorded stop intent waits while it is (``StopRequested``)."""
    return session.step_kind is not None or session.state in _STEP_STATES


def stop_requested(session: CodeMinionsSession) -> bool:
    """A Stop is recorded for after the session's live step: an intent is stored and a step is live."""
    return session.stop_requested_reason is not None and step_live(session)


class Busy(SessionConflict):
    """A snapshot step is live, the session is suspending, resuming or stopping, or it has not started yet (409)."""

    reason = "busy"


class AlreadyStopping(Busy):
    """The session is already stopping (409 ``busy``, as before). A chat Stop counts it as done."""


class StopRequested(Busy):
    """A Stop asked for with ``after_step`` while a step is live (suspending, resuming, a checkpoint): its reason is
    recorded on the session and the stop runs once no step is live. A typed result, not a refusal, for the chat Stop
    (``MinionTurnSender.stop`` answers success); any other caller that maps it sees the 409 ``busy`` of before."""


class Stopped(SessionConflict):
    """The session is stopped (409)."""

    reason = "stopped"


class StaleAfterReset(SessionConflict):
    """The input belongs to a chat that was cleared since it was admitted, or the question
    it names was asked before the Clear (409). Not a ``QuestionClosed``: nothing falls back to a message."""

    reason = "stale_after_reset"


class SessionRevoked(SessionConflict):
    """The session is revoked, so it takes no message and cannot be continued (409). A stop is never refused so."""

    reason = "session_revoked"


class Failed(SessionConflict):
    """The session has failed (409)."""

    reason = "failed"


class NotStopped(SessionConflict):
    """The session is not stopped, so it cannot be continued (409)."""

    reason = "not_stopped"


class QuestionClosed(SessionConflict):
    """The question was answered, expired or closed (409)."""

    reason = "question_closed"


class QuestionUnknown(SessionNotFound):
    """The session has no question with that id (404)."""

    reason = "question_unknown"


class ApprovalNotStorable(SessionConflict):
    """A protected-action approval is never stored for later: it needs a fresh approval once the session runs (409)."""

    reason = "approval_not_storable"


class ChatHasSession(SessionConflict):
    """The chat already has a session (409)."""

    reason = "chat_has_session"


class RetentionOver(CodeMinionsSessionError):
    """The session's continue window has passed (410)."""

    reason = "retention_over"


class TooManySessions(CodeMinionsSessionError):
    """The user has the most live sessions allowed (422)."""

    reason = "user_session_ceiling"


class ProjectConcurrency(CodeMinionsSessionError):
    """The project has the most concurrent sandboxes allowed (422)."""

    reason = "project_concurrency_limit"


class MemberConcurrency(CodeMinionsSessionError):
    """The member has the most concurrent sandboxes allowed in the project (422)."""

    reason = "member_concurrency_limit"


class ProjectQuota(CodeMinionsSessionError):
    """The project has used its compute for the UTC month (422)."""

    reason = "project_monthly_quota"


class MemberQuota(CodeMinionsSessionError):
    """The member has used their compute in the project for the UTC month (422)."""

    reason = "member_monthly_quota"


class AdmissionBusy(CodeMinionsSessionError):
    """The admission lock of the project could not be taken in time; nothing was decided, try again (503)."""

    reason = "admission_busy"


class ProjectNotEnabled(CodeMinionsSessionError):
    """CodeMinions is not enabled for the project (403)."""

    reason = "project_not_enabled"


def _revoked_stop_allowed(session: CodeMinionsSession, binding: CodeMinionsBinding | None) -> bool:
    return session.state in (SessionState.STOPPING, SessionState.SUSPENDING) or (
        session.state == SessionState.STOPPED and binding is not None
    )


def _starting_unclaimed_message(
    session: CodeMinionsSession, binding: CodeMinionsBinding | None, operation: Operation
) -> bool:
    return (
        operation == "message"
        and session.state == SessionState.STARTING
        and (binding is None or binding.claimed_at is None)
    )


def refusal(  # noqa: PLR0911  # one early return per distinct outcome
    session: CodeMinionsSession, binding: CodeMinionsBinding | None, operation: Operation
) -> SessionConflict | RetentionOver | None:
    """The typed refusal of ``operation`` on ``session`` as it stands, or ``None`` when nothing in the session's
    step or state blocks it. ``binding`` is the open binding, read only for a message: a ``starting`` session whose
    binding is not claimed yet is busy for a message and not for a stop. A continue has its own two refusals
    (``_continue_refusal``). A revoked session refuses a message and a continue with ``session_revoked``, first of
    all; a stop is never refused for it."""
    sid = session.id
    if session.revoked and operation in ("message", "continue"):
        return SessionRevoked(f"Session {sid} is revoked")
    if operation == "continue":
        return _continue_refusal(session)
    if session.revoked and operation == "stop" and _revoked_stop_allowed(session, binding):
        return None
    if session.state == SessionState.STOPPING:
        return AlreadyStopping(f"Session {sid} has a snapshot in progress")
    if session.step_kind is not None or session.state in _LIVE_STATES:
        return Busy(f"Session {sid} has a snapshot in progress")
    if _starting_unclaimed_message(session, binding, operation):
        return Busy(f"Session {sid} has not started yet")
    if session.state == SessionState.FAILED:
        return Failed(f"Session {sid} failed")
    if session.state == SessionState.STOPPED:
        return Stopped(f"Session {sid} is stopped")
    return None


def _continue_refusal(session: CodeMinionsSession) -> SessionConflict | RetentionOver | None:
    """A continue's refusal: ``not_stopped`` in every state but ``stopped`` (failed, transitioning, with a live step
    and live ones alike), ``busy`` for a stopped session with a step still live, and ``retention_over`` once its
    ``continue_until`` has passed."""
    sid = session.id
    if session.state != SessionState.STOPPED:
        return NotStopped(f"Session {sid} is not stopped")
    if session.step_kind is not None:
        return Busy(f"Session {sid} has a snapshot in progress")
    if session.continue_until is None or session.continue_until <= utcnow():
        return RetentionOver(f"Session {sid} can no longer be continued")
    return None
