# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional
from uuid import UUID

from pydantic import BaseModel, Field, SerializerFunctionWrapHandler, model_serializer, model_validator

from codemie.service.budget.budget_enums import BudgetCategory


class ProjectCounters(BaseModel):
    """Resource counters for a project — reusable across different response shapes."""

    assistants_count: int = 0
    workflows_count: int = 0
    integrations_count: int = 0
    datasources_count: int = 0
    skills_count: int = 0


class ProjectSpendingSummary(BaseModel):
    """Compact spending summary for project list responses."""

    current_spending: Optional[float] = None
    budget_limit: Optional[float] = None
    total_percent: Optional[float] = None
    # The same annotation triple every money row on these paths carries: a figure cannot say by
    # itself that it is truncated or dimension-incomplete. Defaulted so every other client keeps
    # deserialising, and `spend_missing_amount` stays None while `spend_partial` is set when the
    # missing amount itself is unknown - that is a state, not a gap.
    spend_unavailable: bool = False
    spend_partial: bool = False
    spend_missing_amount: Optional[float] = None


class ProjectAssignedBudgetSummary(BaseModel):
    """Compact assigned project budget summary for project list responses."""

    budget_id: str
    name: str
    budget_category: BudgetCategory
    soft_budget: float
    max_budget: float
    budget_duration: str
    budget_reset_at: Optional[str] = None
    provider_sync_status: Optional[str] = None
    member_count: int
    allocated_member_budget_total: float
    current_spending: Optional[float] = None
    # A figure cannot say by itself that it is truncated or dimension-incomplete, so it travels with
    # both annotations the spend port returns beside it. Defaulted so every other client keeps
    # deserialising, and `spend_unavailable` defaults to False because a caller that never had a port
    # answer must not brand its figure suspect. `spend_missing_amount` stays None while
    # `spend_partial` is set when the missing amount itself is unknown - that is a state, not a gap.
    spend_unavailable: bool = False
    spend_partial: bool = False
    spend_missing_amount: Optional[float] = None


class ProjectSpendingDetail(BaseModel):
    """Full spending detail for project detail responses."""

    current_spending: Optional[float] = None
    budget_reset_at: Optional[datetime] = None
    time_until_reset: Optional[str] = None
    budget_limit: Optional[float] = None
    total: Optional[float] = None
    # The same annotation triple every money row on these paths carries: a figure cannot say by
    # itself that it is truncated or dimension-incomplete. Defaulted so every other client keeps
    # deserialising, and `spend_missing_amount` stays None while `spend_partial` is set when the
    # missing amount itself is unknown - that is a state, not a gap.
    spend_unavailable: bool = False
    spend_partial: bool = False
    spend_missing_amount: Optional[float] = None


class SpendingWidgetColumn(BaseModel):
    id: str
    label: str
    type: str
    format: Optional[str] = None
    description: str = ""


class SpendingWidgetRow(BaseModel):
    budget_id: str
    budget_category: Optional[str] = None
    # False for a category removed during a budget period that is still open: its spend still
    # counts toward the project, but it has no budget to take a limit or percentage from (EPMCDME-15048).
    is_assigned: bool = True
    current_spending: Optional[float] = None
    budget_reset_at: Optional[datetime] = None
    time_until_reset: Optional[str] = None
    budget_limit: Optional[float] = None
    total: Optional[float] = None
    # The same annotation triple every money row on these paths carries: a figure cannot say by
    # itself that it is truncated or dimension-incomplete. Defaulted so every other client keeps
    # deserialising, and `spend_missing_amount` stays None while `spend_partial` is set when the
    # missing amount itself is unknown - that is a state, not a gap.
    spend_unavailable: bool = False
    spend_partial: bool = False
    spend_missing_amount: Optional[float] = None


class SpendingWidgetData(BaseModel):
    columns: list[SpendingWidgetColumn]
    rows: list[SpendingWidgetRow]


class ProjectSpendingWidget(BaseModel):
    data: SpendingWidgetData


class _CliAnalyticsViewMixin(BaseModel):
    """cli_analytics_enabled is exposed only to authorized viewers (EPMCDME-16025).

    Routers set a value only for them; for everyone else it stays None and the key is dropped from the
    serialized response, so a Pydantic default can never leak to a viewer without access.
    """

    cli_analytics_enabled: Optional[bool] = None

    @model_serializer(mode="wrap")
    # No return annotation on purpose: a declared one would replace the OpenAPI response schema.
    def _omit_cli_analytics_when_hidden(self, handler: SerializerFunctionWrapHandler):
        data = handler(self)
        if data.get("cli_analytics_enabled") is None:
            data.pop("cli_analytics_enabled", None)
        return data


class ProjectListItem(_CliAnalyticsViewMixin):
    """Project list response item with member counts (Story 16)"""

    name: str
    display_name: Optional[str] = None
    description: Optional[str] = None
    project_type: str
    created_by: Optional[str] = None
    user_count: int
    admin_count: int
    created_at: Optional[datetime] = None
    counters: Optional[ProjectCounters] = None
    cost_center_id: Optional[UUID] = None
    cost_center_name: Optional[str] = None
    spending: Optional[ProjectSpendingSummary] = None
    budgets: Optional[list[ProjectAssignedBudgetSummary]] = None
    chargeback_enabled: bool = False
    chargeback_attribution: str = "project"


class PaginationInfo(BaseModel):
    """Pagination metadata for list responses"""

    total: int
    page: int
    per_page: int


class PaginatedProjectListResponse(BaseModel):
    """Paginated project list response (Story 16)"""

    data: list[ProjectListItem]
    pagination: PaginationInfo


class ProjectMember(BaseModel):
    """Project member with role (Story 16)"""

    user_id: str
    is_project_admin: bool
    date: Optional[datetime] = None


class ProjectDetailResponse(_CliAnalyticsViewMixin):
    """Project detail response with member list (Story 16)"""

    name: str
    project_instance_id: UUID
    display_name: Optional[str] = None
    description: Optional[str] = None
    project_type: str
    created_by: Optional[str] = None
    user_count: int
    admin_count: int
    created_at: Optional[datetime] = None
    cost_center_id: Optional[UUID] = None
    cost_center_name: Optional[str] = None
    enforce_member_spend_limits: bool = False
    chargeback_enabled: bool = False
    chargeback_attribution: str = "project"
    allowed_models: Optional[list[str]] = None
    default_model: Optional[str] = None
    members: list[ProjectMember]
    spending: Optional[ProjectSpendingDetail] = None
    spending_widget: Optional[ProjectSpendingWidget] = None


class ProjectCreateRequest(BaseModel):
    name: str
    display_name: Optional[str] = None
    description: Optional[str] = None
    cost_center_id: Optional[UUID] = None
    cli_analytics_enabled: Optional[bool] = None


class ProjectCreateResponse(_CliAnalyticsViewMixin):
    name: str
    display_name: Optional[str] = None
    description: Optional[str] = None
    project_type: str
    created_by: str
    created_at: datetime
    cost_center_id: Optional[UUID] = None
    cost_center_name: Optional[str] = None
    enforce_member_spend_limits: bool = False
    chargeback_enabled: bool = False
    chargeback_attribution: str = "project"
    allowed_models: Optional[list[str]] = None


class ProjectOwnershipUpdateRequest(BaseModel):
    user_id: str


class ProjectOwnershipUpdateResponse(BaseModel):
    name: str
    created_by: str
    message: str


class ProjectUpdateRequest(BaseModel):
    name: Optional[str] = None
    display_name: Optional[str] = None
    clear_display_name: bool = False
    description: Optional[str] = None
    clear_description: bool = False
    cost_center_id: Optional[UUID] = None
    clear_cost_center: bool = False
    enforce_member_spend_limits: Optional[bool] = None
    chargeback_enabled: Optional[bool] = None
    chargeback_attribution: Optional[str] = None
    cli_analytics_enabled: Optional[bool] = None

    @model_validator(mode="after")
    def validate_non_empty(self):
        if (
            "cli_analytics_enabled" not in self.model_fields_set
            and self.name is None
            and self.display_name is None
            and self.description is None
            and self.cost_center_id is None
            and self.enforce_member_spend_limits is None
            and self.chargeback_enabled is None
            and self.chargeback_attribution is None
            and not self.clear_cost_center
            and not self.clear_display_name
            and not self.clear_description
        ):
            raise ValueError("At least one mutable field must be provided")
        if self.cost_center_id is not None and self.clear_cost_center:
            raise ValueError("Provide either cost_center_id or clear_cost_center")
        if self.display_name is not None and self.clear_display_name:
            raise ValueError("Provide either display_name or clear_display_name")
        if self.description is not None and self.clear_description:
            raise ValueError("Provide either description or clear_description")
        return self


class AllowedModelsUpdateRequest(BaseModel):
    allowed_models: Optional[list[str]] = None
    default_model: Optional[str] = None


class AllowedModelsUpdateResponse(BaseModel):
    name: str
    display_name: Optional[str] = None
    description: str
    project_type: str
    created_by: str
    created_at: datetime
    cost_center_id: Optional[UUID] = None
    cost_center_name: Optional[str] = None
    allowed_models: Optional[list[str]] = None
    default_model: Optional[str] = None


class ProjectAssignmentRequest(BaseModel):
    user_id: str
    is_project_admin: bool


class ProjectAssignmentUpdateRequest(BaseModel):
    is_project_admin: bool


class ProjectAssignmentResponse(BaseModel):
    message: str
    user_id: str
    project_name: str
    is_project_admin: Optional[bool] = None


class BulkAssignmentUserItem(BaseModel):
    """Single user entry in bulk assignment request."""

    user_id: str
    is_project_admin: bool


class BulkAssignmentRequest(BaseModel):
    """Bulk assignment request body - assigns new users and/or updates existing roles."""

    users: list[BulkAssignmentUserItem] = Field(
        ...,
        min_length=1,
        max_length=1000,
        description="List of users to assign/update (1-1000)",
    )
    set_as_default: bool = Field(
        default=False,
        description="Also make this project the default project of every listed user (admin/maintainer only)",
    )


class BulkSetDefaultRequest(BaseModel):
    """Request body - members whose default project becomes the path project."""

    user_ids: list[str] = Field(
        ...,
        min_length=1,
        max_length=100,
        description="User IDs to set the project as default for (1-100)",
    )


class BulkSetDefaultResponse(BaseModel):
    """Response for bulk set-default: the project and how many members were set."""

    project: str
    updated: int


class ProjectUpdateResponse(BaseModel):
    """Response after successful project update."""

    name: str
    description: Optional[str] = None
    project_type: str
    message: str


class ProjectDeleteResponse(BaseModel):
    """Response after successful project deletion."""

    message: str
    name: str


class BulkAssignmentResultItem(BaseModel):
    """Per-user result in bulk assignment response."""

    user_id: str
    action: Literal["assigned", "updated", "removed"]
    is_project_admin: Optional[bool] = None
    is_default: bool = False


class BulkAssignmentResponse(BaseModel):
    """Response for bulk assignment operations."""

    message: str
    project_name: str
    total: int
    results: list[BulkAssignmentResultItem]


class CsvImportRowResult(BaseModel):
    """Per-row result from a CSV import validation."""

    email: str
    role: str
    error: str | None


class CsvImportValidationResponse(BaseModel):
    """Response for CSV import dry-run validation."""

    users: list[CsvImportRowResult]
