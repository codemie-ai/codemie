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

"""Pydantic request/response models for CodeMinions admin APIs."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field

ReadScope = Literal["global", "project"]
WriteScope = Literal["global", "project", "none"]
AdminAction = Literal["stop", "revoke"]
AdminOutcome = Literal["completed", "pending", "skipped", "failed"]
BulkScope = Literal["selected", "filtered", "all"]


def _ensure_utc(value: datetime | None) -> datetime | None:
    """Attach UTC to naive DB timestamps and convert aware timestamps to UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


UtcDatetime = Annotated[datetime, AfterValidator(_ensure_utc)]
OptionalUtcDatetime = Annotated[datetime | None, AfterValidator(_ensure_utc)]


# ---------------------------------------------------------------------------
# Access models
# ---------------------------------------------------------------------------


class AdminAccessProject(BaseModel):
    name: str
    display_name: str | None = None
    can_write: bool


class AdminAccessCodeminion(BaseModel):
    id: str
    name: str | None = None


class AdminAccessResponse(BaseModel):
    feature_enabled: bool
    show_nav_entry: bool
    read_scope: ReadScope
    write_scope: WriteScope
    can_read: bool
    can_write: bool
    can_bulk_all: bool
    can_view_unassigned: bool
    can_manage_unassigned: bool
    projects: list[AdminAccessProject]
    codeminions: list[AdminAccessCodeminion]


# ---------------------------------------------------------------------------
# Shared filter models
# ---------------------------------------------------------------------------


class AdminSessionFilters(BaseModel):
    project: str | None = None
    unassigned: bool | None = None
    codeminion: str | None = None
    initiator: str | None = None
    session_id: str | None = None
    started_from: OptionalUtcDatetime = None
    started_to: OptionalUtcDatetime = None
    statuses: list[str] | None = None
    revoked: bool | None = None


# ---------------------------------------------------------------------------
# Session models (sensitive fields intentionally omitted)
# ---------------------------------------------------------------------------


class AdminSessionItem(BaseModel):
    id: str
    project: str | None = None
    project_name: str | None = None
    assistant_id: str | None = None
    codeminion_name: str | None = None
    initiator_id: str
    initiator_name: str | None = None
    initiator_email: str | None = None
    status: str
    state: str
    revoked: bool
    revoked_at: OptionalUtcDatetime = None
    stop_reason: str | None = None
    shutdown_confirmed: bool
    created_at: UtcDatetime
    updated_at: UtcDatetime
    continue_until: OptionalUtcDatetime = None
    latest_snapshot_state: str | None = None
    latest_snapshot_reason: str | None = None
    can_stop: bool
    can_revoke: bool


class AdminSessionListResponse(BaseModel):
    items: list[AdminSessionItem]
    total: int
    page: int = Field(default=0, ge=0)
    per_page: int = Field(default=20, ge=1, le=100)
    total_pages: int = Field(default=0, ge=0)
    feature_enabled: bool


class AdminSessionActionRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


class AdminSessionActionResponse(BaseModel):
    action: AdminAction
    outcome: AdminOutcome
    reason: str | None = None
    shutdown_confirmed: bool
    retryable: bool
    session: AdminSessionItem | None = None


# ---------------------------------------------------------------------------
# Bulk models
# ---------------------------------------------------------------------------


class BulkPreviewRequest(BaseModel):
    action: AdminAction
    scope: BulkScope
    session_ids: list[str] | None = Field(default=None, max_length=1000)
    excluded_session_ids: list[str] = Field(default_factory=list, max_length=1000)
    filters: AdminSessionFilters | None = None


class BulkPreviewResponse(BaseModel):
    operation_id: str
    action: AdminAction
    scope: BulkScope
    feature_enabled: bool
    eligible_count: int
    ineligible_count: int


class BulkExecuteRequest(BaseModel):
    operation_id: str
    reason: str | None = Field(default=None, max_length=500)


class BulkRetryRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


class BulkCounts(BaseModel):
    completed: int = 0
    pending: int = 0
    skipped: int = 0
    failed: int = 0


class BulkResultItem(BaseModel):
    session_id: str
    outcome: AdminOutcome
    reason: str | None = None
    shutdown_confirmed: bool
    retryable: bool
    status: str | None = None
    revoked: bool | None = None


class BulkOperationResponse(BaseModel):
    operation_id: str
    action: AdminAction
    scope: BulkScope
    feature_enabled: bool
    counts: BulkCounts
    results: list[BulkResultItem]
    total_results: int
    page: int = Field(default=0, ge=0)
    per_page: int = Field(default=100, ge=1, le=100)
    total_pages: int = Field(default=0, ge=0)


class BulkOperationSummary(BaseModel):
    operation_id: str
    action: AdminAction
    scope: BulkScope
    status: str
    created_at: UtcDatetime
    executed_at: OptionalUtcDatetime = None
    counts: BulkCounts


class BulkOperationListResponse(BaseModel):
    items: list[BulkOperationSummary]


# ---------------------------------------------------------------------------
# Snapshot models
# ---------------------------------------------------------------------------


class AdminSnapshotItem(BaseModel):
    id: str
    session_id: str
    project: str | None = None
    project_name: str | None = None
    assistant_id: str | None = None
    codeminion_name: str | None = None
    initiator_id: str
    initiator_name: str | None = None
    initiator_email: str | None = None
    taken_at: UtcDatetime
    reason: str
    state: str
    tag_name: str
    uid: str | None = None
    template_name: str | None = None
    can_delete: bool


class AdminSnapshotListResponse(BaseModel):
    items: list[AdminSnapshotItem]
    total: int
    page: int = Field(default=0, ge=0)
    per_page: int = Field(default=20, ge=1, le=100)
    total_pages: int = Field(default=0, ge=0)
    feature_enabled: bool
