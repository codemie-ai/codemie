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

"""Bulk admin session actions: preview, decoupled Phase-1/Phase-2 execute, status, active list, and retry."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import Engine
from sqlmodel import Session, select

from codemie.configs.logger import logger
from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
from codemie.rest_api.models.codeminions import (
    BulkItemOutcome,
    BulkOperationStatus,
    CodeMinionsBulkOperation,
    CodeMinionsBulkOperationItem,
    CodeMinionsSession,
    utcnow,
)
from codemie.rest_api.models.codeminions_admin import (
    AdminAction,
    AdminSessionFilters,
    BulkCounts,
    BulkOperationListResponse,
    BulkOperationResponse,
    BulkOperationSummary,
    BulkPreviewResponse,
    BulkResultItem,
    BulkScope,
)
from codemie.service.codeminions.sessions.admin_audit import emit_codeminions_admin_audit
from codemie.service.codeminions.sessions.admin_queries import apply_session_filters, total_pages_for
from codemie.service.codeminions.sessions.admin_single_actions import (
    AdminSingleActions,
    TargetOutcome,
    session_status_of,
)
from codemie.service.codeminions.sessions.batch_runner import BatchItemResult, BoundedBatchRunner
from codemie.service.codeminions.sessions.errors import (
    BULK_CONFLICT_ALREADY_EXECUTED,
    BULK_CONFLICT_EXPIRED,
    BULK_CONFLICT_IN_PROGRESS,
    BULK_CONFLICT_NOT_EXECUTED,
    AdminForbidden,
    BulkOperationConflict,
    BulkOperationNotFound,
    CodeMinionsUnavailable,
)
from codemie.service.codeminions.sessions.session_eligibility import (
    check_action_eligibility,
    eligible_for_revoke_expr,
    eligible_for_stop_expr,
    is_shutdown_confirmed,
)

if TYPE_CHECKING:
    from codemie.repository.codeminions_bulk_repository import CodeMinionsBulkRepository
    from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
    from codemie.rest_api.security.codeminions_admin_access import AdminAccessContext

_SQL_CHUNK_SIZE = 500
_PHASE2_CHUNK_SIZE = 50
_BULK_ALL_GLOBAL_REQUIRED = "Bulk scope 'all' requires global administrator privileges"
_TARGET_TYPE_BULK = "bulk_operation"
_REASON_STOP_IN_PROGRESS = "stop_in_progress"
BULK_OPERATION_TTL_HOURS = 24
PREVIEW_TTL = timedelta(minutes=30)
DEFAULT_LEASE_TTL_S = 90.0
DEFAULT_INLINE_WAIT_S = 5.0


def _write_scoped_access(access: AdminAccessContext) -> AdminAccessContext:
    """Narrow ``access`` so its read scope matches its write scope (Hybrid previews only administered projects)."""
    if access.write_scope == "global":
        return access
    if access.write_scope == "project":
        return cast(
            "AdminAccessContext",
            replace(
                access,
                read_scope="project",
                can_read=access.can_write,
                can_view_unassigned=access.can_manage_unassigned,
            ),
        )
    return cast(
        "AdminAccessContext",
        replace(
            access,
            read_scope="project",
            admin_projects=frozenset(),
            can_read=False,
            can_view_unassigned=False,
        ),
    )


def _execute_conflict(op: CodeMinionsBulkOperation | None, now: datetime) -> tuple[str, str]:
    """Classify why ``claim_execution`` failed into a typed 409 code and sanitized message."""
    if op is not None and op.status == BulkOperationStatus.EXECUTING:
        return BULK_CONFLICT_IN_PROGRESS, "Bulk operation is already in progress"
    if op is not None and op.status == BulkOperationStatus.EXECUTED:
        return BULK_CONFLICT_ALREADY_EXECUTED, "Bulk operation has already been executed"
    if op is not None and op.expires_at is not None and op.expires_at <= now:
        return BULK_CONFLICT_EXPIRED, "Bulk operation preview has expired"
    return BULK_CONFLICT_ALREADY_EXECUTED, "Bulk operation cannot be executed"


def _retry_conflict(op: CodeMinionsBulkOperation | None, now: datetime) -> tuple[str, str]:
    """Classify why ``claim_retry`` failed into a typed 409 code and sanitized message."""
    if op is not None and op.status == BulkOperationStatus.PREVIEWED:
        return BULK_CONFLICT_NOT_EXECUTED, "Bulk operation has not been executed yet"
    if op is not None and op.status == BulkOperationStatus.EXECUTING:
        return BULK_CONFLICT_IN_PROGRESS, "Bulk operation is currently in progress"
    if op is not None and op.expires_at is not None and op.expires_at <= now:
        return BULK_CONFLICT_EXPIRED, "Bulk operation has expired and can no longer be retried"
    return BULK_CONFLICT_NOT_EXECUTED, "Bulk operation cannot be retried"


class AdminBulkActions:
    """Coordinates bulk preview, execute, status, active list, and retry operations."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        engine: Engine,
        sessions: CodeMinionsSessionRepository,
        bulk_repo: CodeMinionsBulkRepository,
        single: AdminSingleActions,
        batch_runner: BoundedBatchRunner | None = None,
        approvals: CodeMinionsApprovalRepository | None = None,
        inline_wait_s: float = DEFAULT_INLINE_WAIT_S,
        lease_ttl_s: float = DEFAULT_LEASE_TTL_S,
    ) -> None:
        self._engine = engine
        self._sessions = sessions
        self._bulk_repo = bulk_repo
        self._single = single
        self._batch_runner = batch_runner or BoundedBatchRunner()
        self._approvals = approvals or CodeMinionsApprovalRepository(engine=engine)
        self._inline_wait_s = inline_wait_s
        self._lease_ttl_s = lease_ttl_s
        self._bg_tasks: set[asyncio.Task[None]] = set()

    async def drain_background_tasks(self) -> None:
        """Await any in-flight Phase-2 background tasks (useful in tests and graceful shutdown)."""
        if self._bg_tasks:
            await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)

    async def preview_bulk(
        self,
        access: AdminAccessContext,
        *,
        action: AdminAction,
        scope: BulkScope,
        session_ids: Sequence[str] | None = None,
        excluded_session_ids: Sequence[str] | None = None,
        filters: AdminSessionFilters | None = None,
    ) -> BulkPreviewResponse:
        """Freeze eligible write-scoped targets for a bulk stop/revoke operation."""
        if scope != "filtered" and excluded_session_ids:
            raise ValueError("excluded_session_ids is only supported when scope is 'filtered'")

        if scope == "all" and not access.can_bulk_all:
            emit_codeminions_admin_audit(
                actor_user_id=access.user_id,
                actor_email=access.actor_email,
                actor_display_name=access.actor_display_name,
                action=f"bulk.{action}.preview",
                target_type=_TARGET_TYPE_BULK,
                outcome="denied",
                reason="global_admin_required",
            )
            raise AdminForbidden(_BULK_ALL_GLOBAL_REQUIRED)

        now = utcnow()
        frozen_items, eligible_count, ineligible_count = await asyncio.to_thread(
            self._collect_preview_targets,
            access,
            action=action,
            scope=scope,
            session_ids=session_ids,
            excluded_session_ids=excluded_session_ids,
            filters=filters,
            now=now,
        )

        await asyncio.to_thread(self._bulk_repo.supersede_previewed, access.user_id, action, scope)
        op = await asyncio.to_thread(
            self._bulk_repo.create_operation,
            actor_user_id=access.user_id,
            action=action,
            scope=scope,
            eligible_count=eligible_count,
            ineligible_count=ineligible_count,
            items=frozen_items,
            expires_at=now + PREVIEW_TTL,
            now=now,
        )
        emit_codeminions_admin_audit(
            actor_user_id=access.user_id,
            actor_email=access.actor_email,
            actor_display_name=access.actor_display_name,
            action=f"bulk.{action}.preview",
            target_type=_TARGET_TYPE_BULK,
            target_id=op.id,
            outcome="completed",
            details={
                "scope": scope,
                "eligible_count": eligible_count,
                "ineligible_count": ineligible_count,
            },
        )
        return BulkPreviewResponse(
            operation_id=op.id,
            action=action,
            scope=scope,
            feature_enabled=access.feature_enabled,
            eligible_count=eligible_count,
            ineligible_count=ineligible_count,
        )

    async def execute_bulk(
        self,
        access: AdminAccessContext,
        *,
        operation_id: str,
        reason: str | None = None,
        page: int = 0,
        per_page: int = 100,
    ) -> BulkOperationResponse:
        """Execute a previewed bulk operation with durable Phase 1 and background Phase 2."""
        op = await asyncio.to_thread(self._bulk_repo.get_operation, operation_id)
        if op is None or op.actor_user_id != access.user_id:
            emit_codeminions_admin_audit(
                actor_user_id=access.user_id,
                actor_email=access.actor_email,
                actor_display_name=access.actor_display_name,
                action="bulk.execute",
                target_type=_TARGET_TYPE_BULK,
                target_id=operation_id,
                outcome="denied",
                reason="not_accessible",
            )
            raise BulkOperationNotFound(f"Bulk operation {operation_id} not found")

        if op.scope == "all" and not access.can_bulk_all:
            emit_codeminions_admin_audit(
                actor_user_id=access.user_id,
                actor_email=access.actor_email,
                actor_display_name=access.actor_display_name,
                action=f"bulk.{op.action}.execute",
                target_type=_TARGET_TYPE_BULK,
                target_id=operation_id,
                outcome="denied",
                reason="global_admin_required",
            )
            raise AdminForbidden(_BULK_ALL_GLOBAL_REQUIRED)

        claimed = await asyncio.to_thread(
            self._bulk_repo.claim_execution,
            operation_id,
            access.user_id,
            reason=reason,
            lease_ttl_s=self._lease_ttl_s,
            execution_ttl_hours=BULK_OPERATION_TTL_HOURS,
        )
        if not claimed:
            current = await asyncio.to_thread(self._bulk_repo.get_operation, operation_id) or op
            conflict_code, conflict_message = _execute_conflict(current, utcnow())
            emit_codeminions_admin_audit(
                actor_user_id=access.user_id,
                actor_email=access.actor_email,
                actor_display_name=access.actor_display_name,
                action=f"bulk.{op.action}.execute",
                target_type=_TARGET_TYPE_BULK,
                target_id=operation_id,
                outcome="denied",
                reason=conflict_code,
            )
            raise BulkOperationConflict(conflict_message, code=conflict_code)

        items = await asyncio.to_thread(self._load_all_items, operation_id)
        await self._run_phase1_and_spawn_phase2(access, op, items)

        op = await asyncio.to_thread(self._bulk_repo.get_operation, operation_id) or op
        response = await asyncio.to_thread(
            self._build_bulk_response,
            access,
            op,
            page=page,
            per_page=per_page,
            outcome=None,
        )
        emit_codeminions_admin_audit(
            actor_user_id=access.user_id,
            actor_email=access.actor_email,
            actor_display_name=access.actor_display_name,
            action=f"bulk.{op.action}.execute",
            target_type=_TARGET_TYPE_BULK,
            target_id=operation_id,
            outcome="completed",
            reason=reason,
            details={"counts": response.counts.model_dump()},
        )
        return response

    async def get_bulk_status(
        self,
        access: AdminAccessContext,
        *,
        operation_id: str,
        page: int = 0,
        per_page: int = 100,
        outcome: str | None = None,
    ) -> BulkOperationResponse:
        """Return paginated status for a bulk operation with zero-disclosure SQL scoping."""
        op = await asyncio.to_thread(self._bulk_repo.get_operation, operation_id)
        if op is None or op.actor_user_id != access.user_id:
            raise BulkOperationNotFound(f"Bulk operation {operation_id} not found")

        if op.scope == "all" and not access.can_bulk_all:
            emit_codeminions_admin_audit(
                actor_user_id=access.user_id,
                actor_email=access.actor_email,
                actor_display_name=access.actor_display_name,
                action=f"bulk.{op.action}.status",
                target_type=_TARGET_TYPE_BULK,
                target_id=operation_id,
                outcome="denied",
                reason="global_admin_required",
            )
            raise AdminForbidden(_BULK_ALL_GLOBAL_REQUIRED)

        return await asyncio.to_thread(
            self._build_bulk_response,
            access,
            op,
            page=page,
            per_page=per_page,
            outcome=outcome,
        )

    async def list_bulk_operations(
        self,
        access: AdminAccessContext,
        *,
        active_only: bool = True,
        limit: int = 10,
    ) -> BulkOperationListResponse:
        """List the caller's non-expired non-previewed bulk operations for reconnect/resume UI."""
        allowed_projects = None if access.write_scope == "global" else access.admin_projects
        ops = await asyncio.to_thread(
            self._bulk_repo.list_active_for_actor,
            access.user_id,
            active_only=active_only,
            include_all_scope=access.can_bulk_all,
            allowed_projects=allowed_projects,
            limit=limit,
        )
        summaries: list[BulkOperationSummary] = []
        for op in ops:
            counts = await asyncio.to_thread(
                self._bulk_repo.get_counts,
                op.id,
                allowed_projects=allowed_projects,
            )
            summaries.append(
                BulkOperationSummary(
                    operation_id=op.id,
                    action=cast("AdminAction", op.action),
                    scope=cast("BulkScope", op.scope),
                    status=op.status,
                    created_at=op.created_at,
                    executed_at=op.executed_at,
                    counts=BulkCounts(**counts),
                )
            )
        return BulkOperationListResponse(items=summaries)

    async def retry_bulk(
        self,
        access: AdminAccessContext,
        *,
        operation_id: str,
        reason: str | None = None,
        page: int = 0,
        per_page: int = 100,
    ) -> BulkOperationResponse:
        """Retry only unfinished retryable items of an executed or stale-lease bulk operation."""
        op = await asyncio.to_thread(self._bulk_repo.get_operation, operation_id)
        if op is None or op.actor_user_id != access.user_id:
            emit_codeminions_admin_audit(
                actor_user_id=access.user_id,
                actor_email=access.actor_email,
                actor_display_name=access.actor_display_name,
                action="bulk.retry",
                target_type=_TARGET_TYPE_BULK,
                target_id=operation_id,
                outcome="denied",
                reason="not_accessible",
            )
            raise BulkOperationNotFound(f"Bulk operation {operation_id} not found")

        if op.scope == "all" and not access.can_bulk_all:
            emit_codeminions_admin_audit(
                actor_user_id=access.user_id,
                actor_email=access.actor_email,
                actor_display_name=access.actor_display_name,
                action=f"bulk.{op.action}.retry",
                target_type=_TARGET_TYPE_BULK,
                target_id=operation_id,
                outcome="denied",
                reason="global_admin_required",
            )
            raise AdminForbidden(_BULK_ALL_GLOBAL_REQUIRED)

        claimed = await asyncio.to_thread(
            self._bulk_repo.claim_retry,
            operation_id,
            access.user_id,
            reason=reason,
            lease_ttl_s=self._lease_ttl_s,
        )
        if not claimed:
            current = await asyncio.to_thread(self._bulk_repo.get_operation, operation_id) or op
            conflict_code, conflict_message = _retry_conflict(current, utcnow())
            emit_codeminions_admin_audit(
                actor_user_id=access.user_id,
                actor_email=access.actor_email,
                actor_display_name=access.actor_display_name,
                action=f"bulk.{op.action}.retry",
                target_type=_TARGET_TYPE_BULK,
                target_id=operation_id,
                outcome="denied",
                reason=conflict_code,
            )
            raise BulkOperationConflict(conflict_message, code=conflict_code)

        await asyncio.to_thread(self._bulk_repo.promote_confirmed_pending_items, operation_id)
        allowed_projects = None if access.write_scope == "global" else access.admin_projects
        retry_items = await asyncio.to_thread(
            self._bulk_repo.retryable_items,
            operation_id,
            allowed_projects=allowed_projects,
        )
        await self._run_phase1_and_spawn_phase2(access, op, retry_items)

        op = await asyncio.to_thread(self._bulk_repo.get_operation, operation_id) or op
        response = await asyncio.to_thread(
            self._build_bulk_response,
            access,
            op,
            page=page,
            per_page=per_page,
            outcome=None,
        )
        emit_codeminions_admin_audit(
            actor_user_id=access.user_id,
            actor_email=access.actor_email,
            actor_display_name=access.actor_display_name,
            action=f"bulk.{op.action}.retry",
            target_type=_TARGET_TYPE_BULK,
            target_id=operation_id,
            outcome="completed",
            reason=reason,
            details={"retried": len(retry_items), "counts": response.counts.model_dump()},
        )
        return response

    # -----------------------------------------------------------------------
    # Preview helpers
    # -----------------------------------------------------------------------

    @staticmethod
    def _preview_item_dict(row: Any) -> dict[str, Any]:
        return {
            "session_id": row.id,
            "eligible": True,
            "outcome": None,
            "reason": None,
            "shutdown_confirmed": False,
            "retryable": False,
            "status_snapshot": session_status_of(row),
            "revoked_snapshot": bool(row.revoked),
        }

    def _collect_preview_targets(  # noqa: PLR0913
        self,
        access: AdminAccessContext,
        *,
        action: AdminAction,
        scope: BulkScope,
        session_ids: Sequence[str] | None,
        excluded_session_ids: Sequence[str] | None = None,
        filters: AdminSessionFilters | None,
        now: datetime,
    ) -> tuple[list[dict[str, Any]], int, int]:
        if scope == "selected":
            return self._collect_selected_preview(access, action=action, session_ids=session_ids, now=now)
        if scope == "all":
            return self._collect_all_preview(action=action, now=now)
        return self._collect_filtered_preview(
            _write_scoped_access(access),
            action=action,
            excluded_session_ids=excluded_session_ids,
            filters=filters,
            now=now,
        )

    def _collect_selected_preview(
        self,
        access: AdminAccessContext,
        *,
        action: AdminAction,
        session_ids: Sequence[str] | None,
        now: datetime,
    ) -> tuple[list[dict[str, Any]], int, int]:
        unique_ids = list(dict.fromkeys(session_ids or []))
        if not unique_ids:
            return [], 0, 0
        sessions_map, open_bindings = self._batch_load_sessions_and_bindings(unique_ids)
        eligible_items: list[dict[str, Any]] = []
        ineligible_count = 0
        for sid in unique_ids:
            row = sessions_map.get(sid)
            if row is None or not access.can_write_project(row.project):
                ineligible_count += 1
                continue
            is_elig, _ = check_action_eligibility(
                action,
                state=row.state,
                revoked=bool(row.revoked),
                has_open_session_binding=sid in open_bindings,
                continue_until=row.continue_until,
                now=now,
            )
            if is_elig:
                eligible_items.append(self._preview_item_dict(row))
            else:
                ineligible_count += 1
        return eligible_items, len(eligible_items), ineligible_count

    def _collect_all_preview(
        self,
        *,
        action: AdminAction,
        now: datetime,
    ) -> tuple[list[dict[str, Any]], int, int]:
        cols = (
            CodeMinionsSession.id,
            CodeMinionsSession.state,
            CodeMinionsSession.revoked,
            CodeMinionsSession.recovery_snapshot_time,
            CodeMinionsSession.recovered_at,
            CodeMinionsSession.continue_until,
            CodeMinionsSession.project,
        )
        predicate = eligible_for_stop_expr() if action == "stop" else eligible_for_revoke_expr(now)
        stmt = select(*cols).where(predicate).order_by(CodeMinionsSession.id)
        with Session(self._engine) as db:
            rows = list(db.exec(stmt).all())
        eligible_items = [self._preview_item_dict(row) for row in rows]
        return eligible_items, len(eligible_items), 0

    def _collect_filtered_preview(  # noqa: PLR0913
        self,
        write_access: AdminAccessContext,
        *,
        action: AdminAction,
        excluded_session_ids: Sequence[str] | None,
        filters: AdminSessionFilters | None,
        now: datetime,
    ) -> tuple[list[dict[str, Any]], int, int]:
        f = filters or AdminSessionFilters()
        base_stmt = select(
            CodeMinionsSession.id,
            CodeMinionsSession.state,
            CodeMinionsSession.revoked,
            CodeMinionsSession.recovery_snapshot_time,
            CodeMinionsSession.recovered_at,
            CodeMinionsSession.continue_until,
            CodeMinionsSession.project,
        ).order_by(CodeMinionsSession.id)
        stmt = apply_session_filters(
            base_stmt,
            write_access,
            project=f.project,
            unassigned=f.unassigned,
            initiator=f.initiator,
            codeminion=f.codeminion,
            statuses=f.statuses,
            revoked=f.revoked,
            started_from=f.started_from,
            started_to=f.started_to,
            session_id=f.session_id,
        )
        if stmt is None:
            return [], 0, 0

        with Session(self._engine) as db:
            rows = list(db.exec(stmt).all())
        if excluded_session_ids:
            excluded_set = frozenset(excluded_session_ids)
            rows = [r for r in rows if r.id not in excluded_set]
        open_bindings = self._sessions.open_session_binding_ids([r.id for r in rows])
        eligible_items: list[dict[str, Any]] = []
        ineligible_count = 0
        for row in rows:
            is_elig, _ = check_action_eligibility(
                action,
                state=row.state,
                revoked=bool(row.revoked),
                has_open_session_binding=row.id in open_bindings,
                continue_until=row.continue_until,
                now=now,
            )
            if is_elig:
                eligible_items.append(self._preview_item_dict(row))
            else:
                ineligible_count += 1
        return eligible_items, len(eligible_items), ineligible_count

    # -----------------------------------------------------------------------
    # Decoupled Phase-1 (durable SQL) + Phase-2 (tracked background task)
    # -----------------------------------------------------------------------

    async def _run_phase1_and_spawn_phase2(
        self,
        access: AdminAccessContext,
        op: CodeMinionsBulkOperation,
        items: Sequence[CodeMinionsBulkOperationItem],
    ) -> None:
        try:
            phase2_targets = await self._execute_phase1(access, op, items)
        except BaseException:
            await asyncio.shield(asyncio.to_thread(self._bulk_repo.finish_execution, op.id))
            raise

        if not phase2_targets:
            await asyncio.to_thread(self._bulk_repo.finish_execution, op.id)
            return

        task = asyncio.create_task(
            self._run_phase2_background(access, op, phase2_targets),
            name=f"codeminions-bulk-phase2-{op.id}",
        )
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        # Wait up to a short inline grace period WITHOUT cancelling the background task.
        done, _pending = await asyncio.wait({task}, timeout=self._inline_wait_s)
        if done:
            # Propagate unexpected errors only if they occurred during inline wait (background logs otherwise).
            with contextlib.suppress(asyncio.CancelledError):
                exc = task.exception()
                if exc is not None:
                    raise exc

    async def _execute_phase1(
        self,
        access: AdminAccessContext,
        op: CodeMinionsBulkOperation,
        items: Sequence[CodeMinionsBulkOperationItem],
    ) -> list[str]:
        """Durably commit Phase 1 (skipped items, batch revoke + approval close, initial pending markers)."""
        if not items:
            return []

        now = utcnow()
        session_ids = [item.session_id for item in items]
        sessions_map, open_bindings = await asyncio.to_thread(self._batch_load_sessions_and_bindings, session_ids)
        updates, executable = self._partition_executable_items(
            access, cast("AdminAction", op.action), items, sessions_map, open_bindings, now
        )

        phase2_targets: list[str] = []
        if executable and op.action in ("revoke", "stop"):
            if op.action == "revoke":
                exec_ids = [r.id for r in executable]
                await asyncio.to_thread(self._batch_revoke_sql, exec_ids)
            exec_updates, phase2_targets = self._plan_phase1_executable_updates(op.action, executable, open_bindings)
            updates.extend(exec_updates)

        if updates:
            await asyncio.to_thread(self._bulk_repo.update_items, op.id, updates)
        return phase2_targets

    @staticmethod
    def _plan_phase1_executable_updates(
        action: str,
        executable: Sequence[CodeMinionsSession],
        open_bindings: set[str],
    ) -> tuple[list[dict[str, Any]], list[str]]:
        updates: list[dict[str, Any]] = []
        phase2_targets: list[str] = []
        is_revoke = action == "revoke"
        for r in executable:
            if is_revoke and is_shutdown_confirmed(r.state, r.id in open_bindings):
                updates.append(
                    {
                        "session_id": r.id,
                        "outcome": BulkItemOutcome.COMPLETED,
                        "reason": None,
                        "shutdown_confirmed": True,
                        "retryable": False,
                        "status_snapshot": session_status_of(r),
                        "revoked_snapshot": True,
                    }
                )
            else:
                phase2_targets.append(r.id)
                updates.append(
                    {
                        "session_id": r.id,
                        "outcome": BulkItemOutcome.PENDING,
                        "reason": _REASON_STOP_IN_PROGRESS,
                        "shutdown_confirmed": False,
                        "retryable": True,
                        "status_snapshot": session_status_of(r),
                        "revoked_snapshot": True if is_revoke else bool(r.revoked),
                    }
                )
        return updates, phase2_targets

    async def _run_phase2_background(
        self,
        access: AdminAccessContext,
        op: CodeMinionsBulkOperation,
        targets: Sequence[str],
    ) -> None:
        """Run Phase-2 sandbox shutdowns in chunks, renewing the operation lease and persisting per chunk."""
        revoked_default = op.action == "revoke"
        try:
            for start in range(0, len(targets), _PHASE2_CHUNK_SIZE):
                chunk = targets[start : start + _PHASE2_CHUNK_SIZE]
                await asyncio.to_thread(
                    self._bulk_repo.renew_lease,
                    op.id,
                    lease_expires_at=utcnow() + timedelta(seconds=self._lease_ttl_s),
                )
                batch_results = await self._run_phase2_chunk(access, op.action, chunk)
                updates = await self._chunk_results_to_updates(batch_results, revoked_default=revoked_default)
                if updates:
                    await asyncio.to_thread(self._bulk_repo.update_items, op.id, updates)
        except Exception as exc:
            logger.error(f"CodeMinions bulk Phase-2 task failed: operation_id={op.id} error={type(exc).__name__}")
            raise
        finally:
            await asyncio.shield(asyncio.to_thread(self._bulk_repo.finish_execution, op.id))

    async def _run_phase2_chunk(
        self,
        access: AdminAccessContext,
        action: str,
        chunk: Sequence[str],
    ) -> list[BatchItemResult[str, TargetOutcome]]:
        if action == "revoke":
            return await self._batch_runner.run(chunk, lambda sid: self._single.shutdown_revoked_target(sid))
        return await self._batch_runner.run(
            chunk,
            lambda sid: self._single.stop_target(
                sid,
                feature_enabled=access.feature_enabled,
                raise_on_unavailable=False,
            ),
        )

    async def _chunk_results_to_updates(
        self,
        batch_results: Sequence[BatchItemResult[str, TargetOutcome]],
        *,
        revoked_default: bool,
    ) -> list[dict[str, Any]]:
        recheck_ids = [r.target for r in batch_results if r.status != "ok" or r.value is None]
        sessions_map: dict[str, CodeMinionsSession] = {}
        open_bindings: set[str] = set()
        if recheck_ids:
            sessions_map, open_bindings = await asyncio.to_thread(self._batch_load_sessions_and_bindings, recheck_ids)

        updates: list[dict[str, Any]] = []
        for res in batch_results:
            sid = res.target
            if res.status == "ok" and res.value is not None:
                updates.append(self._build_ok_update(sid, res.value))
                continue
            after = sessions_map.get(sid)
            confirmed = after is not None and is_shutdown_confirmed(after.state, sid in open_bindings)
            updates.append(
                self._build_rechecked_update(res, after, confirmed=confirmed, revoked_default=revoked_default)
            )
        return updates

    @staticmethod
    def _build_ok_update(session_id: str, value: TargetOutcome) -> dict[str, Any]:
        return {
            "session_id": session_id,
            "outcome": value.outcome,
            "reason": value.reason,
            "shutdown_confirmed": value.shutdown_confirmed,
            "retryable": value.retryable,
            "status_snapshot": value.status,
            "revoked_snapshot": value.revoked,
        }

    @staticmethod
    def _unconfirmed_failure_details(res: BatchItemResult[str, TargetOutcome]) -> tuple[str, str]:
        if res.status == "timeout":
            return BulkItemOutcome.PENDING, "shutdown_timeout"
        if isinstance(res.error, CodeMinionsUnavailable):
            return BulkItemOutcome.FAILED, "provider_unavailable"
        return BulkItemOutcome.FAILED, "actor_delete_failed"

    @classmethod
    def _build_rechecked_update(
        cls,
        res: BatchItemResult[str, TargetOutcome],
        after: CodeMinionsSession | None,
        *,
        confirmed: bool,
        revoked_default: bool,
    ) -> dict[str, Any]:
        status_snapshot = session_status_of(after) if after is not None else None
        revoked_snapshot = bool(after.revoked) if after is not None else revoked_default
        if confirmed:
            outcome: str = BulkItemOutcome.COMPLETED
            reason: str | None = None
        elif res.status == "unreached":
            outcome = BulkItemOutcome.PENDING
            reason = _REASON_STOP_IN_PROGRESS
        else:
            outcome, reason = cls._unconfirmed_failure_details(res)
        return {
            "session_id": res.target,
            "outcome": outcome,
            "reason": reason,
            "shutdown_confirmed": confirmed,
            "retryable": not confirmed,
            "status_snapshot": status_snapshot,
            "revoked_snapshot": revoked_snapshot,
        }

    @staticmethod
    def _partition_executable_items(  # noqa: PLR0913
        access: AdminAccessContext,
        action: AdminAction,
        items: Sequence[CodeMinionsBulkOperationItem],
        sessions_map: dict[str, CodeMinionsSession],
        open_bindings: set[str],
        now: datetime,
    ) -> tuple[list[dict[str, Any]], list[CodeMinionsSession]]:
        updates: list[dict[str, Any]] = []
        executable: list[CodeMinionsSession] = []
        for item in items:
            sid = item.session_id
            row = sessions_map.get(sid)
            if row is None or not access.can_write_project(row.project):
                updates.append(
                    {
                        "session_id": sid,
                        "outcome": BulkItemOutcome.SKIPPED,
                        "reason": "not_accessible",
                        "shutdown_confirmed": False,
                        "retryable": False,
                        "status_snapshot": None,
                        "revoked_snapshot": None,
                    }
                )
                continue

            has_binding = sid in open_bindings
            is_elig, skip_reason = check_action_eligibility(
                action,
                state=row.state,
                revoked=bool(row.revoked),
                has_open_session_binding=has_binding,
                continue_until=row.continue_until,
                now=now,
            )
            if not is_elig:
                updates.append(
                    {
                        "session_id": sid,
                        "outcome": BulkItemOutcome.SKIPPED,
                        "reason": skip_reason,
                        "shutdown_confirmed": is_shutdown_confirmed(row.state, has_binding),
                        "retryable": False,
                        "status_snapshot": session_status_of(row),
                        "revoked_snapshot": bool(row.revoked),
                    }
                )
                continue

            executable.append(row)
        return updates, executable

    def _batch_revoke_sql(self, session_ids: Sequence[str]) -> None:
        """Phase 1 of bulk revoke: mark targets revoked and cancel pending approvals via repository batch methods."""
        self._sessions.revoke_many(session_ids)
        self._approvals.close_pending_many(session_ids, decided_by="session-revoked")

    # -----------------------------------------------------------------------
    # Status / response helpers (zero-disclosure SQL scoping + O(1) promotion)
    # -----------------------------------------------------------------------

    @staticmethod
    def _to_bulk_result_item(item: CodeMinionsBulkOperationItem) -> BulkResultItem:
        return BulkResultItem(
            session_id=item.session_id,
            outcome=cast("Any", item.outcome or BulkItemOutcome.PENDING),
            reason=item.reason,
            shutdown_confirmed=bool(item.shutdown_confirmed),
            retryable=bool(item.retryable),
            status=item.status_snapshot,
            revoked=item.revoked_snapshot,
        )

    def _build_bulk_response(
        self,
        access: AdminAccessContext,
        op: CodeMinionsBulkOperation,
        *,
        page: int,
        per_page: int,
        outcome: str | None,
    ) -> BulkOperationResponse:
        if op.status == BulkOperationStatus.PREVIEWED:
            return BulkOperationResponse(
                operation_id=op.id,
                action=cast("AdminAction", op.action),
                scope=cast("BulkScope", op.scope),
                feature_enabled=access.feature_enabled,
                counts=BulkCounts(),
                results=[],
                total_results=0,
                page=page,
                per_page=per_page,
                total_pages=0,
            )

        self._bulk_repo.promote_confirmed_pending_items(op.id)
        allowed_projects = None if access.write_scope == "global" else access.admin_projects
        counts = self._bulk_repo.get_counts(op.id, allowed_projects=allowed_projects)
        raw_items, total_results = self._bulk_repo.list_items(
            op.id,
            page=page,
            per_page=per_page,
            outcome=outcome,
            allowed_projects=allowed_projects,
        )
        page_items = [self._to_bulk_result_item(item) for item in raw_items]
        return BulkOperationResponse(
            operation_id=op.id,
            action=cast("AdminAction", op.action),
            scope=cast("BulkScope", op.scope),
            feature_enabled=access.feature_enabled,
            counts=BulkCounts(**counts),
            results=page_items,
            total_results=total_results,
            page=page,
            per_page=per_page,
            total_pages=total_pages_for(total_results, per_page),
        )

    def _load_all_items(self, operation_id: str) -> list[CodeMinionsBulkOperationItem]:
        with Session(self._engine) as db:
            stmt = (
                select(CodeMinionsBulkOperationItem)
                .where(CodeMinionsBulkOperationItem.operation_id == operation_id)
                .order_by(CodeMinionsBulkOperationItem.session_id, CodeMinionsBulkOperationItem.id)
            )
            return list(db.exec(stmt).all())

    def _batch_load_sessions_and_bindings(
        self, session_ids: Sequence[str]
    ) -> tuple[dict[str, CodeMinionsSession], set[str]]:
        if not session_ids:
            return {}, set()
        sessions_map: dict[str, CodeMinionsSession] = {}
        with Session(self._engine) as db:
            for start in range(0, len(session_ids), _SQL_CHUNK_SIZE):
                chunk = list(session_ids[start : start + _SQL_CHUNK_SIZE])
                rows = db.exec(select(CodeMinionsSession).where(CodeMinionsSession.id.in_(chunk))).all()
                for row in rows:
                    sessions_map[row.id] = row
            open_bindings = self._sessions.open_session_binding_ids(session_ids, db=db)
        return sessions_map, open_bindings
