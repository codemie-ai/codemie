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

"""GET /v1/mcp-configs accepts sort_by and sort_order and passes them to the service (EPMCDME-15540)."""

from unittest.mock import patch

import pytest
from fastapi import Request, status
from httpx import ASGITransport, AsyncClient

from codemie.rest_api.main import app
from codemie.rest_api.models.mcp_config import MCPConfigListResponse
from codemie.rest_api.routers import mcp_config as mcp_config_router
from codemie.rest_api.security.user import User
from codemie.service.mcp_config_service import MCPConfigService

LIST_URL = "/v1/mcp-configs"


@pytest.fixture
def regular_user() -> User:
    user = User(id="user-1", username="user", name="User")
    # Under ENV=local the User validator grants admin at construction; force a non-admin afterwards.
    user.is_admin = False
    user.is_maintainer = False
    return user


@pytest.fixture(autouse=True)
def _reset_overrides():
    yield
    app.dependency_overrides = {}


def _authenticate_as(user: User) -> None:
    async def _override(request: Request) -> User:
        request.state.user = user
        return user

    app.dependency_overrides[mcp_config_router.authenticate] = _override


def _empty_list() -> MCPConfigListResponse:
    return MCPConfigListResponse(total=0, configs=[], page=0, per_page=20)


async def _get(url: str):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        return await client.get(url, headers={"Authorization": "Bearer testtoken"})


@pytest.mark.asyncio
async def test_sort_by_name_desc_reaches_service(regular_user):
    _authenticate_as(regular_user)

    with patch.object(MCPConfigService, "list_configs", return_value=_empty_list()) as list_configs:
        response = await _get(f"{LIST_URL}?sort_by=name&sort_order=desc")

    assert response.status_code == status.HTTP_200_OK
    assert list_configs.call_args.kwargs["sort_by"] == "name"
    assert list_configs.call_args.kwargs["sort_order"] == "desc"


@pytest.mark.asyncio
async def test_no_sort_params_reach_service_as_default(regular_user):
    _authenticate_as(regular_user)

    with patch.object(MCPConfigService, "list_configs", return_value=_empty_list()) as list_configs:
        response = await _get(LIST_URL)

    assert response.status_code == status.HTTP_200_OK
    assert list_configs.call_args.kwargs["sort_by"] is None
    assert list_configs.call_args.kwargs["sort_order"] == "asc"


@pytest.mark.asyncio
async def test_usage_count_sort_is_rejected_with_422(regular_user):
    _authenticate_as(regular_user)

    with patch.object(MCPConfigService, "list_configs", return_value=_empty_list()) as list_configs:
        response = await _get(f"{LIST_URL}?sort_by=usage_count")

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    list_configs.assert_not_called()


@pytest.mark.asyncio
async def test_unknown_sort_order_is_rejected_with_422(regular_user):
    _authenticate_as(regular_user)

    with patch.object(MCPConfigService, "list_configs", return_value=_empty_list()) as list_configs:
        response = await _get(f"{LIST_URL}?sort_by=name&sort_order=up")

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    list_configs.assert_not_called()
