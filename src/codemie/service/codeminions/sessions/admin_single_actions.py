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

"""Single-session admin actions (stop & revoke) using the public session service facade."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

from codemie.rest_api.models.codeminions import CodeMinionsSession, SessionState, utcnow
from codemie.rest_api.models.codeminions_admin import AdminOutcome, AdminSessionActionResponse
from codemie.service.codeminions.channel.outbox import STOP_KIND
from codemie.service.codeminions.sandbox.errors import ProviderUnavailable, SandboxError
from codemie.service.codeminions.sessions.admin_audit import emit_codeminions_admin_audit
from codemie.service.codeminions.sessions.errors import CodeMinionsUnavailable, SessionConflict, SessionNotFound
from codemie.service.codeminions.sessions.refusals import Failed, Stopped, StopRequested, step_live
from codemie.service.codeminions.sessions.service import (
    STOP_REASON_ADMIN,
    STOP_REASON_REVOKED,
    CodeMinionsSessionService,
)
from codemie.service.codeminions.sessions.session_eligibility import (
    TERMINAL_STATES,
    check_action_eligibility,
    is_shutdown_confirmed,
)
from codemie.service.codeminions.sessions.user_kinds import status_of

if TYPE_CHECKING:
    from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
    from codemie.rest_api.security.codeminions_admin_access import AdminAccessContext
    from codemie.service.codeminions.sessions.admin_queries import AdminQueryService

_ACTION_SESSION_REVOKE = "session.revoke"
_REASON_PROVIDER_UNAVAILABLE = "provider_unavailable"
_REASON_ACTOR_DELETE_FAILED = "actor_delete_failed"
_REASON_STOP_IN_PROGRESS = "stop_in_progress"
SINGLE_REVOKE_STOP_TIMEOUT_S = 5.0


def session_status_of(session: CodeMinionsSession) -> str:
    return status_of(session.state, session.recovery_snapshot_time, session.recovered_at)


@dataclass(frozen=True)
class TargetOutcome:
    outcome: AdminOutcome
    reason: str | None
    shutdown_confirmed: bool
    retryable: bool
    status: str | None
    revoked: bool | None


class AdminSingleActions:
    """Single-session stop and revoke actions plus shared per-target execution helpers."""

    def __init__(
        self,
        *,
        sessions: CodeMinionsSessionRepository,
        session_service: CodeMinionsSessionService,
        queries: AdminQueryService,
    ) -> None:
        self._sessions = sessions
        self._session_service = session_service
        self._queries = queries

    async def stop(
        self,
        access: AdminAccessContext,
        session_id: str,
        reason: str | None = None,
    ) -> AdminSessionActionResponse:
        """Stop a single session within ``access`` write scope."""
        session = await asyncio.to_thread(self._sessions.get, session_id)
        if session is None or not access.can_write_project(session.project):
            emit_codeminions_admin_audit(
                actor_user_id=access.user_id,
                actor_email=access.actor_email,
                actor_display_name=access.actor_display_name,
                action=STOP_KIND,
                target_type="session",
                target_id=session_id,
                outcome="denied",
                reason="not_accessible",
            )
            raise SessionNotFound(f"Session {session_id} not found")

        outcome = await self.stop_target(
            session_id,
            feature_enabled=access.feature_enabled,
            raise_on_unavailable=True,
        )
        item = await asyncio.to_thread(self._queries.get_session, access, session_id)
        resp = AdminSessionActionResponse(
            action="stop",
            outcome=outcome.outcome,
            reason=outcome.reason,
            shutdown_confirmed=outcome.shutdown_confirmed,
            retryable=outcome.retryable,
            session=item,
        )
        emit_codeminions_admin_audit(
            actor_user_id=access.user_id,
            actor_email=access.actor_email,
            actor_display_name=access.actor_display_name,
            action=STOP_KIND,
            target_type="session",
            target_id=session_id,
            project=session.project,
            outcome=resp.outcome,
            reason=resp.reason or reason,
        )
        return resp

    async def revoke(
        self,
        access: AdminAccessContext,
        session_id: str,
        reason: str | None = None,
    ) -> AdminSessionActionResponse:
        """Durably revoke a single session, close pending approvals, and run a bounded hard-stop."""
        session = await asyncio.to_thread(self._sessions.get, session_id)
        if session is None or not access.can_write_project(session.project):
            emit_codeminions_admin_audit(
                actor_user_id=access.user_id,
                actor_email=access.actor_email,
                actor_display_name=access.actor_display_name,
                action=_ACTION_SESSION_REVOKE,
                target_type="session",
                target_id=session_id,
                outcome="denied",
                reason="not_accessible",
            )
            raise SessionNotFound(f"Session {session_id} not found")

        open_binding = await asyncio.to_thread(self._sessions.open_binding, session_id)
        has_binding = open_binding is not None
        is_elig, skip_reason = check_action_eligibility(
            "revoke",
            state=session.state,
            revoked=bool(session.revoked),
            has_open_session_binding=has_binding,
            continue_until=session.continue_until,
            now=utcnow(),
        )
        if not is_elig:
            item = await asyncio.to_thread(self._queries.get_session, access, session_id)
            resp = AdminSessionActionResponse(
                action="revoke",
                outcome="skipped",
                reason=skip_reason,
                shutdown_confirmed=is_shutdown_confirmed(session.state, has_binding),
                retryable=False,
                session=item,
            )
            emit_codeminions_admin_audit(
                actor_user_id=access.user_id,
                actor_email=access.actor_email,
                actor_display_name=access.actor_display_name,
                action=_ACTION_SESSION_REVOKE,
                target_type="session",
                target_id=session_id,
                project=session.project,
                outcome=resp.outcome,
                reason=resp.reason or reason,
            )
            return resp

        await self._session_service.revoke(session_id)

        current, has_binding = await asyncio.to_thread(self.read_session_and_binding, session_id)
        if current is not None and is_shutdown_confirmed(current.state, has_binding):
            outcome = TargetOutcome(
                outcome="completed",
                reason=None,
                shutdown_confirmed=True,
                retryable=False,
                status=session_status_of(current),
                revoked=True,
            )
        else:
            outcome = await self.shutdown_revoked_target(session_id, timeout_s=SINGLE_REVOKE_STOP_TIMEOUT_S)

        item = await asyncio.to_thread(self._queries.get_session, access, session_id)
        resp = AdminSessionActionResponse(
            action="revoke",
            outcome=outcome.outcome,
            reason=outcome.reason,
            shutdown_confirmed=outcome.shutdown_confirmed,
            retryable=outcome.retryable,
            session=item,
        )
        emit_codeminions_admin_audit(
            actor_user_id=access.user_id,
            actor_email=access.actor_email,
            actor_display_name=access.actor_display_name,
            action=_ACTION_SESSION_REVOKE,
            target_type="session",
            target_id=session_id,
            project=session.project,
            outcome=resp.outcome,
            reason=resp.reason or reason,
        )
        return resp

    def read_session_and_binding(self, session_id: str) -> tuple[CodeMinionsSession | None, bool]:
        session = self._sessions.get(session_id)
        if session is None:
            return None, False
        has_binding = self._sessions.open_binding(session_id) is not None
        return session, has_binding

    async def stop_target(
        self,
        session_id: str,
        *,
        feature_enabled: bool,
        raise_on_unavailable: bool,
    ) -> TargetOutcome:
        session, has_binding = await asyncio.to_thread(self.read_session_and_binding, session_id)
        if session is None:
            return TargetOutcome("skipped", "not_accessible", False, False, None, None)

        terminal_skip = self._check_stop_preconditions(session, has_binding)
        if terminal_skip is not None:
            return terminal_skip

        if session.state == SessionState.STOPPING.value and (
            session.step_kind is not None or session.snapshot_in_progress is not None
        ):
            settled, session, has_binding = await self._settle_live_stopping(
                session_id,
                session,
                feature_enabled=feature_enabled,
                raise_on_unavailable=raise_on_unavailable,
            )
            if settled is not None:
                return settled

        if (
            session.state == SessionState.STOPPING.value
            and session.step_kind is None
            and session.snapshot_in_progress is None
        ) or (session.state in TERMINAL_STATES and has_binding):
            return await self._retry_actor_delete(
                session_id,
                session,
                raise_on_unavailable=raise_on_unavailable,
            )

        return await self._invoke_service_stop(
            session_id,
            session,
            feature_enabled=feature_enabled,
            raise_on_unavailable=raise_on_unavailable,
        )

    @staticmethod
    def _check_stop_preconditions(session: CodeMinionsSession, has_binding: bool) -> TargetOutcome | None:
        if session.revoked:
            confirmed = is_shutdown_confirmed(session.state, has_binding)
            return TargetOutcome(
                "skipped", "already_revoked", confirmed, not confirmed, session_status_of(session), True
            )
        if is_shutdown_confirmed(session.state, has_binding):
            return TargetOutcome("skipped", "already_stopped", True, False, session_status_of(session), False)
        return None

    async def _settle_live_stopping(
        self,
        session_id: str,
        session: CodeMinionsSession,
        *,
        feature_enabled: bool,
        raise_on_unavailable: bool,
    ) -> tuple[TargetOutcome | None, CodeMinionsSession, bool]:
        try:
            await self._session_service.settle_for_admin_stop(session_id, allow_wake=feature_enabled)
        except (CodeMinionsUnavailable, ProviderUnavailable) as exc:
            if raise_on_unavailable:
                if isinstance(exc, CodeMinionsUnavailable):
                    raise
                raise CodeMinionsUnavailable(str(exc)) from exc
            return (
                TargetOutcome("failed", _REASON_PROVIDER_UNAVAILABLE, False, True, session_status_of(session), False),
                session,
                True,
            )
        except SandboxError:
            return (
                TargetOutcome("failed", _REASON_ACTOR_DELETE_FAILED, False, True, session_status_of(session), False),
                session,
                True,
            )
        refreshed, has_binding = await asyncio.to_thread(self.read_session_and_binding, session_id)
        if refreshed is None:
            return TargetOutcome("skipped", "not_accessible", False, False, None, None), session, False
        if is_shutdown_confirmed(refreshed.state, has_binding):
            return (
                TargetOutcome("completed", None, True, False, session_status_of(refreshed), bool(refreshed.revoked)),
                refreshed,
                has_binding,
            )
        if refreshed.state == SessionState.STOPPING.value and (
            refreshed.step_kind is not None or refreshed.snapshot_in_progress is not None
        ):
            return (
                TargetOutcome(
                    "pending",
                    _REASON_STOP_IN_PROGRESS,
                    False,
                    True,
                    session_status_of(refreshed),
                    bool(refreshed.revoked),
                ),
                refreshed,
                has_binding,
            )
        return None, refreshed, has_binding

    async def _retry_actor_delete(
        self,
        session_id: str,
        session: CodeMinionsSession,
        *,
        raise_on_unavailable: bool,
    ) -> TargetOutcome:
        try:
            await self._session_service.retry_actor_delete(session_id, state=session.state)
        except (CodeMinionsUnavailable, ProviderUnavailable) as exc:
            if raise_on_unavailable:
                if isinstance(exc, CodeMinionsUnavailable):
                    raise
                raise CodeMinionsUnavailable(str(exc)) from exc
            return TargetOutcome(
                "failed", _REASON_PROVIDER_UNAVAILABLE, False, True, session_status_of(session), bool(session.revoked)
            )
        except SandboxError:
            return TargetOutcome(
                "failed", _REASON_ACTOR_DELETE_FAILED, False, True, session_status_of(session), bool(session.revoked)
            )
        after, after_binding = await asyncio.to_thread(self.read_session_and_binding, session_id)
        if after is not None and is_shutdown_confirmed(after.state, after_binding):
            return TargetOutcome("completed", None, True, False, session_status_of(after), bool(after.revoked))
        return TargetOutcome(
            "failed",
            _REASON_ACTOR_DELETE_FAILED,
            False,
            True,
            session_status_of(after) if after is not None else None,
            bool(after.revoked) if after is not None else None,
        )

    async def _invoke_service_stop(
        self,
        session_id: str,
        session: CodeMinionsSession,
        *,
        feature_enabled: bool,
        raise_on_unavailable: bool,
    ) -> TargetOutcome:
        after_step = step_live(session) or session.step_message_id is not None
        try:
            await self._session_service.stop_for_admin(
                session_id,
                stop_reason=STOP_REASON_ADMIN,
                after_step=after_step,
                allow_wake=feature_enabled,
                replace_limit=True,
            )
        except CodeMinionsUnavailable:
            if raise_on_unavailable:
                raise
            return TargetOutcome(
                "failed", _REASON_PROVIDER_UNAVAILABLE, False, True, session_status_of(session), bool(session.revoked)
            )
        except StopRequested:
            return await self._outcome_from_db(
                session_id, pending_reason="stop_queued_after_step", allow_complete=False
            )
        except SessionConflict as exc:
            if isinstance(exc, (Stopped, Failed)):
                return await self._stopped_or_failed_outcome(session_id)
            return await self._outcome_from_db(session_id, pending_reason=_REASON_STOP_IN_PROGRESS, allow_complete=True)

        return await self._outcome_from_db(session_id, pending_reason=_REASON_STOP_IN_PROGRESS, allow_complete=True)

    async def _stopped_or_failed_outcome(self, session_id: str) -> TargetOutcome:
        after, after_binding = await asyncio.to_thread(self.read_session_and_binding, session_id)
        confirmed = after is not None and is_shutdown_confirmed(after.state, after_binding)
        status = session_status_of(after) if after is not None else None
        revoked = bool(after.revoked) if after is not None else None
        return TargetOutcome(
            "skipped" if confirmed else "pending",
            "already_stopped" if confirmed else _REASON_STOP_IN_PROGRESS,
            confirmed,
            not confirmed,
            status,
            revoked,
        )

    async def _outcome_from_db(
        self,
        session_id: str,
        *,
        pending_reason: str,
        allow_complete: bool,
    ) -> TargetOutcome:
        after, after_binding = await asyncio.to_thread(self.read_session_and_binding, session_id)
        if allow_complete and after is not None and is_shutdown_confirmed(after.state, after_binding):
            return TargetOutcome("completed", None, True, False, session_status_of(after), bool(after.revoked))
        return TargetOutcome(
            "pending",
            pending_reason,
            False,
            True,
            session_status_of(after) if after is not None else None,
            bool(after.revoked) if after is not None else None,
        )

    async def _revoked_shutdown_outcome(
        self,
        session_id: str,
        *,
        unconfirmed_outcome: AdminOutcome,
        unconfirmed_reason: str,
    ) -> TargetOutcome:
        after, after_binding = await asyncio.to_thread(self.read_session_and_binding, session_id)
        confirmed = after is not None and is_shutdown_confirmed(after.state, after_binding)
        return TargetOutcome(
            outcome="completed" if confirmed else unconfirmed_outcome,
            reason=None if confirmed else unconfirmed_reason,
            shutdown_confirmed=confirmed,
            retryable=not confirmed,
            status=session_status_of(after) if after is not None else None,
            revoked=True,
        )

    async def shutdown_revoked_target(
        self,
        session_id: str,
        *,
        timeout_s: float | None = None,
    ) -> TargetOutcome:
        """Run hard-stop (no snapshot, no wake/replace) for an already-revoked session."""
        coro = self._session_service.stop_for_admin(
            session_id,
            stop_reason=STOP_REASON_REVOKED,
            after_step=False,
            allow_wake=False,
        )
        try:
            await (asyncio.wait_for(coro, timeout=timeout_s) if timeout_s is not None else coro)
        except CodeMinionsUnavailable:
            return await self._revoked_shutdown_outcome(
                session_id, unconfirmed_outcome="failed", unconfirmed_reason=_REASON_PROVIDER_UNAVAILABLE
            )
        except TimeoutError:
            return await self._revoked_shutdown_outcome(
                session_id, unconfirmed_outcome="pending", unconfirmed_reason="shutdown_timeout"
            )
        except SessionConflict:
            return await self._revoked_shutdown_outcome(
                session_id, unconfirmed_outcome="pending", unconfirmed_reason=_REASON_STOP_IN_PROGRESS
            )
        return await self._revoked_shutdown_outcome(
            session_id, unconfirmed_outcome="failed", unconfirmed_reason=_REASON_ACTOR_DELETE_FAILED
        )
