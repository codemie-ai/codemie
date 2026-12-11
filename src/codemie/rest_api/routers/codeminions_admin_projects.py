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

"""Admin enablement of CodeMinions per project (spec "Enablement", AC11-AC13).

Dependency order: flag gate (404), authenticate, admin check (403). ``updated_by`` is the admin's user id.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, field_validator

from codemie.rest_api.routers.codeminions_projects import projects_service
from codemie.rest_api.security.authentication import admin_access_only, authenticate
from codemie.rest_api.security.codeminions_gate import require_codeminions_enabled
from codemie.service.codeminions.projects import CodeMinionsProjects

router = APIRouter(
    tags=["CodeMinions"],
    prefix="/v1/admin/codeminions/projects",
    dependencies=[
        Depends(require_codeminions_enabled),
        Depends(authenticate),
        Depends(admin_access_only),
    ],
)


class SetEnabledRequest(BaseModel):
    enabled: bool


class AdminProjectEnablement(BaseModel):
    project: str
    enabled: bool
    updated_by: str
    updated_at: datetime

    @field_validator("updated_at")
    @classmethod
    def _as_utc(cls, value: datetime) -> datetime:
        """The column stores UTC without a zone; send it as UTC so the JSON ends in ``Z``."""
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


@router.get("")
def list_projects(
    service: Annotated[CodeMinionsProjects, Depends(projects_service)],
) -> list[AdminProjectEnablement]:
    return [AdminProjectEnablement.model_validate(row, from_attributes=True) for row in service.list_all()]


@router.put("/{project}")
def set_project_enabled(
    project: str,
    body: SetEnabledRequest,
    request: Request,
    service: Annotated[CodeMinionsProjects, Depends(projects_service)],
) -> AdminProjectEnablement:
    row = service.set_enabled(project, body.enabled, request.state.user.id)
    return AdminProjectEnablement.model_validate(row, from_attributes=True)
