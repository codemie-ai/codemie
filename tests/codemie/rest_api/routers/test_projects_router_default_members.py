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

"""Unit tests for POST /v1/projects/{projectName}/assignments/default."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute

from codemie.configs import config
from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.models import Application
from codemie.rest_api.models.project import BulkSetDefaultRequest, BulkSetDefaultResponse
from codemie.rest_api.routers.projects import router as projects_router
from codemie.rest_api.routers.projects._common import _authorize_project_access
from codemie.rest_api.routers.projects.membership import bulk_set_default_project
from codemie.rest_api.security.user import User

PATH = "/v1/projects/{projectName}/assignments/default"


def _route() -> APIRoute:
    app = FastAPI()
    app.include_router(projects_router)
    routes = [r for r in app.routes if isinstance(r, APIRoute) and r.path == PATH and "POST" in r.methods]
    assert len(routes) == 1
    return routes[0]


def _dependency_names(route: APIRoute) -> set[str]:
    names: set[str] = set()

    def walk(dependant):
        for dependency in dependant.dependencies:
            names.add(getattr(dependency.call, "__name__", type(dependency.call).__name__))
            walk(dependency)

    walk(route.dependant)
    return names


def test_route_registered_post_with_authorize_dependency():
    route = _route()
    assert route.response_model is BulkSetDefaultResponse
    assert "_authorize_project_access" in {getattr(d.call, "__name__", "") for d in route.dependant.dependencies}
    assert "authenticate" in _dependency_names(route)  # reached through the authorize dependency


def test_route_has_no_idp_lock_dependency():
    assert "require_no_idp_lock" not in _dependency_names(_route())


@pytest.mark.asyncio
async def test_returns_project_and_updated():
    actor = MagicMock()
    project = MagicMock()
    request = SimpleNamespace(state=SimpleNamespace(user=actor))
    service = MagicMock()
    service.bulk_set_default_project = AsyncMock(return_value=2)

    with patch("codemie.service.project.project_assignment_service.project_assignment_service", service):
        response = await bulk_set_default_project(
            request=request,
            body=BulkSetDefaultRequest(user_ids=["u1", "u2"]),
            project_name="demo",
            authorized_project=project,
        )

    service.bulk_set_default_project.assert_awaited_once_with(project, ["u1", "u2"], actor)
    assert response.model_dump() == {"project": "demo", "updated": 2}


@pytest.mark.parametrize("project_exists", [True, False])
def test_unauthorized_caller_gets_404_project_not_found_and_service_not_called(project_exists):
    request = MagicMock()
    request.method = "POST"
    request.url.path = "/v1/projects/demo/assignments/default"
    with patch.object(config, "ENV", "dev"):
        user = User(id="outsider", username="outsider", is_admin=False)
    project = (
        Application(
            id="demo",
            name="demo",
            project_type=Application.ProjectType.SHARED,
            created_by="someone-else",
            date=datetime.now(),
            update_date=datetime.now(),
        )
        if project_exists
        else None
    )
    service = MagicMock()
    service.bulk_set_default_project = AsyncMock()

    with (
        patch("codemie.rest_api.routers.projects._common.get_session"),
        patch("codemie.rest_api.routers.projects._common.application_repository") as repo,
        patch("codemie.service.project.project_assignment_service.project_assignment_service", service),
        pytest.raises(ExtendedHTTPException) as exc_info,
    ):
        repo.get_by_name.return_value = project
        _authorize_project_access(request=request, project_name="demo", user=user)

    assert exc_info.value.code == 404
    assert exc_info.value.message == "Project not found"
    service.bulk_set_default_project.assert_not_called()
