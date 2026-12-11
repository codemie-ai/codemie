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

"""CodeMinions enablement of one project, for its members (spec "Enablement", AC10)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from codemie.rest_api.security.authentication import authenticate, project_access_check
from codemie.rest_api.security.codeminions_gate import require_codeminions_enabled
from codemie.service.codeminions import projects as projects_module
from codemie.service.codeminions.projects import CodeMinionsProjects

router = APIRouter(
    tags=["CodeMinions"],
    prefix="/v1/codeminions/projects",
    dependencies=[Depends(require_codeminions_enabled), Depends(authenticate)],
)


class ProjectEnablement(BaseModel):
    project: str
    enabled: bool


def projects_service() -> CodeMinionsProjects:
    """Overridable in tests through ``app.dependency_overrides``."""
    return projects_module._default


@router.get("/{project}")
def get_project_enablement(
    project: str,
    request: Request,
    service: Annotated[CodeMinionsProjects, Depends(projects_service)],
) -> ProjectEnablement:
    project_access_check(request.state.user, project)
    return ProjectEnablement(project=project, enabled=service.is_project_enabled(project))
