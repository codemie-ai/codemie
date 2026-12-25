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

"""Facade composing single-session and bulk CodeMinions admin actions."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from sqlalchemy import Engine

from codemie.rest_api.models.codeminions_admin import (
    AdminAction,
    AdminSessionActionResponse,
    AdminSessionFilters,
    BulkOperationListResponse,
    BulkOperationResponse,
    BulkPreviewResponse,
    BulkScope,
)
from codemie.service.codeminions.sessions.admin_bulk_actions import (
    BULK_OPERATION_TTL_HOURS,
    AdminBulkActions,
)
from codemie.service.codeminions.sessions.admin_single_actions import (
    SINGLE_REVOKE_STOP_TIMEOUT_S,
    AdminSingleActions,
)
from codemie.service.codeminions.sessions.batch_runner import BoundedBatchRunner

if TYPE_CHECKING:
    from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
    from codemie.repository.codeminions_bulk_repository import CodeMinionsBulkRepository
    from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
    from codemie.rest_api.security.codeminions_admin_access import AdminAccessContext
    from codemie.service.codeminions.runtime import CodeMinionsRuntime
    from codemie.service.codeminions.sessions.admin_queries import AdminQueryService
    from codemie.service.codeminions.sessions.service import CodeMinionsSessionService

__all__ = [
    "BULK_OPERATION_TTL_HOURS",
    "SINGLE_REVOKE_STOP_TIMEOUT_S",
    "AdminBulkActions",
    "AdminSessionActions",
    "AdminSingleActions",
]


class AdminSessionActions:
    """Thin facade delegating single-session and bulk actions to focused coordinators."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        engine: Engine,
        sessions: CodeMinionsSessionRepository,
        session_service: CodeMinionsSessionService,
        bulk_repo: CodeMinionsBulkRepository,
        queries: AdminQueryService,
        batch_runner: BoundedBatchRunner | None = None,
        approvals: CodeMinionsApprovalRepository | None = None,
        runtime: CodeMinionsRuntime | None = None,  # noqa: ARG002 - kept for wiring signature compatibility
    ) -> None:
        self._single = AdminSingleActions(
            sessions=sessions,
            session_service=session_service,
            queries=queries,
        )
        self._bulk = AdminBulkActions(
            engine=engine,
            sessions=sessions,
            bulk_repo=bulk_repo,
            single=self._single,
            batch_runner=batch_runner,
            approvals=approvals,
        )

    async def stop(
        self,
        access: AdminAccessContext,
        session_id: str,
        reason: str | None = None,
    ) -> AdminSessionActionResponse:
        return await self._single.stop(access, session_id, reason=reason)

    async def revoke(
        self,
        access: AdminAccessContext,
        session_id: str,
        reason: str | None = None,
    ) -> AdminSessionActionResponse:
        return await self._single.revoke(access, session_id, reason=reason)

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
        return await self._bulk.preview_bulk(
            access,
            action=action,
            scope=scope,
            session_ids=session_ids,
            excluded_session_ids=excluded_session_ids,
            filters=filters,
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
        return await self._bulk.execute_bulk(
            access,
            operation_id=operation_id,
            reason=reason,
            page=page,
            per_page=per_page,
        )

    async def list_bulk_operations(
        self,
        access: AdminAccessContext,
        *,
        active_only: bool = True,
        limit: int = 10,
    ) -> BulkOperationListResponse:
        return await self._bulk.list_bulk_operations(access, active_only=active_only, limit=limit)

    async def get_bulk_status(
        self,
        access: AdminAccessContext,
        *,
        operation_id: str,
        page: int = 0,
        per_page: int = 100,
        outcome: str | None = None,
    ) -> BulkOperationResponse:
        return await self._bulk.get_bulk_status(
            access,
            operation_id=operation_id,
            page=page,
            per_page=per_page,
            outcome=outcome,
        )

    async def retry_bulk(
        self,
        access: AdminAccessContext,
        *,
        operation_id: str,
        reason: str | None = None,
        page: int = 0,
        per_page: int = 100,
    ) -> BulkOperationResponse:
        return await self._bulk.retry_bulk(
            access,
            operation_id=operation_id,
            reason=reason,
            page=page,
            per_page=per_page,
        )
