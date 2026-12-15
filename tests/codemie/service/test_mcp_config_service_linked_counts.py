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

"""Linked assistants/skills counts on MCP config responses (EPMCDME-16490, ported from EPMCDME-15629).

Counts are global, filled only when the caller passes `include_counts=True` (each handler does so only
for admins / maintainers), and null on a failed count query instead of zero.
"""

from __future__ import annotations

import inspect
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest
from fastapi import Request, status
from httpx import ASGITransport, AsyncClient

from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.main import app
from codemie.rest_api.models.mcp_config import (
    MCPConfig,
    MCPConfigCloneRequest,
    MCPConfigCreateRequest,
    MCPConfigResponse,
    MCPConfigUpdateRequest,
    MCPServerConfigData,
)
from codemie.rest_api.routers import mcp_config as mcp_config_router
from codemie.rest_api.security.user import User
from codemie.service.mcp_config_service import MCPConfigService

_SERVICE = "codemie.service.mcp_config_service"
_ASSISTANT_COUNT = "codemie.service.assistant.assistant_repository.AssistantRepository.count_linked_by_mcp_config"
_SKILL_COUNT = "codemie.repository.skill_repository.SkillRepository.count_linked_by_mcp_config"
_WORKFLOW_COUNT = f"{_SERVICE}._count_workflow_links"


def _config(config_id: str, name: str) -> MagicMock:
    config = MagicMock()
    config.id = config_id
    config.name = name
    config.description = None
    config.categories = []
    return config


def _fake_list_source(configs):
    """Patches standing in for the SQL list: name order, id tie-break and paging done in memory."""
    repo = MagicMock()
    repo.count_configs.return_value = len(configs)
    repo.query_configs.side_effect = lambda _session, _filters, page, per_page, **_kw: sorted(
        configs, key=lambda c: (c.name, c.id)
    )[page * per_page : (page + 1) * per_page]
    return (
        patch(f"{_SERVICE}.get_session"),
        patch(f"{_SERVICE}.mcp_config_repository", repo),
    )


def _response(config: MagicMock) -> MCPConfigResponse:
    return MCPConfigResponse(
        id=config.id,
        name=config.name,
        description=None,
        server_home_url=None,
        source_url=None,
        logo_url=None,
        categories=[],
        config=None,
        required_env_vars=[],
        user_id="owner",
        is_public=True,
        is_system=False,
        created_by=None,
        is_active=True,
        date=None,
        update_date=None,
    )


def _list(configs, user, assistant_counts, skill_counts, include_counts=True, workflow_counts=None, **kwargs):
    get_session, repo = _fake_list_source(list(configs))
    with (
        get_session,
        repo,
        patch(f"{_SERVICE}.Session"),
        patch.object(MCPConfigService, "_to_response", side_effect=_response),
        patch(_ASSISTANT_COUNT) as a_cnt,
        patch(_SKILL_COUNT) as s_cnt,
        patch(_WORKFLOW_COUNT, return_value=workflow_counts or {}),
    ):
        a_cnt.return_value = assistant_counts
        s_cnt.return_value = skill_counts
        result = MCPConfigService.list_configs(user=user, include_counts=include_counts, **kwargs)
    return result, a_cnt, s_cnt


# --- service -----------------------------------------------------------------------------------


def test_list_configs_fills_counts_with_one_call_per_asset_type():
    user = MagicMock()
    configs = [_config("c1", "alpha"), _config("c2", "beta"), _config("c3", "gamma")]

    result, a_cnt, s_cnt = _list(configs, user, {"c1": 2, "c2": 0, "c3": 1}, {"c1": 4, "c2": 1, "c3": 0})

    by_id = {c.id: c for c in result.configs}
    assert (by_id["c1"].linked_assistants_count, by_id["c1"].linked_skills_count) == (2, 4)
    assert (by_id["c2"].linked_assistants_count, by_id["c2"].linked_skills_count) == (0, 1)
    assert (by_id["c3"].linked_assistants_count, by_id["c3"].linked_skills_count) == (1, 0)
    a_cnt.assert_called_once()
    s_cnt.assert_called_once()
    assert a_cnt.call_args[0][1] == ["c1", "c2", "c3"]
    assert s_cnt.call_args[0][1] == ["c1", "c2", "c3"]


def test_list_configs_defaults_to_zero_when_helper_omits_config():
    result, _, _ = _list([_config("c1", "alpha")], MagicMock(), {}, {})

    assert result.configs[0].linked_assistants_count == 0
    assert result.configs[0].linked_skills_count == 0


def test_list_configs_counts_only_current_page_and_keeps_order_and_total():
    configs = [_config("c1", "alpha"), _config("c2", "beta"), _config("c3", "gamma")]

    result, a_cnt, _ = _list(configs, MagicMock(), {}, {}, page=1, per_page=2)

    assert result.total == 3
    assert [c.id for c in result.configs] == ["c3"]
    assert a_cnt.call_args[0][1] == ["c3"]


def test_list_configs_orders_by_name():
    configs = [_config("c1", "beta"), _config("c2", "alpha"), _config("c3", "zeta")]

    result, _, _ = _list(configs, MagicMock(), {}, {})

    assert [c.id for c in result.configs] == ["c2", "c1", "c3"]


def test_list_configs_empty_page_skips_count_queries():
    result, a_cnt, s_cnt = _list([], MagicMock(), {}, {})

    assert result.configs == []
    a_cnt.assert_not_called()
    s_cnt.assert_not_called()


def test_list_configs_without_counts_leaves_them_null_and_runs_no_query():
    result, a_cnt, s_cnt = _list([_config("c1", "alpha")], MagicMock(), {"c1": 3}, {"c1": 3}, include_counts=False)

    assert result.configs[0].linked_assistants_count is None
    assert result.configs[0].linked_skills_count is None
    a_cnt.assert_not_called()
    s_cnt.assert_not_called()


@pytest.mark.parametrize("method", ["list_configs", "get_by_id"])
def test_count_parameter_is_required_without_default(method):
    parameter = inspect.signature(getattr(MCPConfigService, method)).parameters["include_counts"]

    assert parameter.default is inspect.Parameter.empty
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY


def test_list_configs_fails_when_count_parameter_is_absent():
    with pytest.raises(TypeError):
        MCPConfigService.list_configs(user=MagicMock())


def test_get_by_id_fills_counts_when_asked():
    config = _config("c1", "alpha")
    with (
        patch(f"{_SERVICE}.MCPConfig") as mcp_config_cls,
        patch(f"{_SERVICE}.Session"),
        patch.object(MCPConfigService, "_to_response", side_effect=_response),
        patch(_ASSISTANT_COUNT, return_value={"c1": 5}),
        patch(_SKILL_COUNT, return_value={"c1": 2}),
    ):
        mcp_config_cls.find_by_id.return_value = config
        counted = MCPConfigService.get_by_id("c1", user=MagicMock(), include_counts=True)
        plain = MCPConfigService.get_by_id("c1", user=MagicMock(), include_counts=False)

    assert (counted.linked_assistants_count, counted.linked_skills_count) == (5, 2)
    assert (plain.linked_assistants_count, plain.linked_skills_count) == (None, None)


def test_failing_workflow_count_gives_null_for_workflows_only():
    responses = [_response(_config("c1", "alpha"))]

    with (
        patch(f"{_SERVICE}.Session"),
        patch(_ASSISTANT_COUNT, return_value={"c1": 2}),
        patch(_SKILL_COUNT, return_value={"c1": 4}),
        patch(_WORKFLOW_COUNT, side_effect=RuntimeError("workflow query failed")),
        patch(f"{_SERVICE}.logger") as mock_logger,
    ):
        MCPConfigService._apply_linked_counts(responses)

    assert (responses[0].linked_assistants_count, responses[0].linked_skills_count) == (2, 4)
    assert responses[0].linked_workflows_count is None
    mock_logger.warning.assert_called_once()


def test_list_configs_fills_the_workflow_count():
    result, _, _ = _list([_config("c1", "alpha")], MagicMock(), {}, {}, workflow_counts={"c1": 7})

    assert result.configs[0].linked_workflows_count == 7


def test_failing_count_query_gives_null_for_that_type_and_logs():
    responses = [_response(_config("c1", "alpha")), _response(_config("c2", "beta"))]

    with (
        patch(f"{_SERVICE}.Session"),
        patch(_ASSISTANT_COUNT, side_effect=RuntimeError("assistant query failed")),
        patch(_SKILL_COUNT, return_value={"c1": 4, "c2": 1}),
        patch(f"{_SERVICE}.logger") as mock_logger,
    ):
        MCPConfigService._apply_linked_counts(responses)

    by_id = {r.id: r for r in responses}
    assert by_id["c1"].linked_assistants_count is None
    assert by_id["c2"].linked_assistants_count is None
    assert (by_id["c1"].linked_skills_count, by_id["c2"].linked_skills_count) == (4, 1)
    mock_logger.warning.assert_called_once()


def test_failing_session_gives_null_for_every_type():
    responses = [_response(_config("c1", "alpha"))]

    with patch(f"{_SERVICE}.Session", side_effect=RuntimeError("no database")), patch(f"{_SERVICE}.logger"):
        MCPConfigService._apply_linked_counts(responses)

    assert (responses[0].linked_assistants_count, responses[0].linked_skills_count) == (None, None)
    assert responses[0].linked_workflows_count is None


def test_each_count_runs_in_its_own_savepoint():
    session = MagicMock()
    with (
        patch(f"{_SERVICE}.Session") as session_cls,
        patch(_ASSISTANT_COUNT, return_value={}),
        patch(_SKILL_COUNT, return_value={}),
        patch(_WORKFLOW_COUNT, return_value={}),
    ):
        session_cls.return_value.__enter__.return_value = session
        MCPConfigService._apply_linked_counts([_response(_config("c1", "alpha"))])

    assert session_cls.call_count == 1
    assert session.begin_nested.call_count == 3


# --- write operations: create / update / clone return the counts too --------------------------------


def _stored_config(config_id: str = "c1", **overrides) -> MCPConfig:
    payload = {
        "id": config_id,
        "name": "Server",
        "categories": [],
        "config": MCPServerConfigData(url="https://mcp.example.com/sse"),
        "required_env_vars": [],
        "user_id": "owner",
        "is_public": True,
        "is_system": True,
        "is_active": True,
    }
    payload.update(overrides)
    return MCPConfig(**payload)


def _assign_id(row: MCPConfig) -> MagicMock:
    """Stand-in for `save()`, which is what gives a newly created row its id."""
    row.id = row.id or "new-1"
    return MagicMock(id=row.id)


def _counting_all_by_ids():
    """Patch the three counters so every asked id gets assistants=3, skills=1, workflows=2."""
    return (
        patch(f"{_SERVICE}.Session"),
        patch(_ASSISTANT_COUNT, side_effect=lambda _s, ids: dict.fromkeys(ids, 3)),
        patch(_SKILL_COUNT, side_effect=lambda _s, ids: dict.fromkeys(ids, 1)),
        patch(_WORKFLOW_COUNT, side_effect=lambda _s, ids: dict.fromkeys(ids, 2)),
        patch(f"{_SERVICE}.validate_auth_config_on_save", return_value=[]),
    )


def _write(operation: str):
    """Run create / update / clone_from_form against a stored row, with all counters returning counts."""
    user = MagicMock(id="admin-1")
    user.name, user.username = "Admin", "admin"
    stack = _counting_all_by_ids()
    with (
        stack[0],
        stack[1] as a_cnt,
        stack[2],
        stack[3],
        stack[4],
        patch.object(MCPConfig, "find_by_id", return_value=_stored_config()),
        patch.object(MCPConfig, "get_by_fields", return_value=None),
        patch.object(MCPConfig, "save", autospec=True, side_effect=_assign_id),
        patch.object(MCPConfig, "update"),
    ):
        if operation == "create":
            request = MCPConfigCreateRequest(name="Server", config=MCPServerConfigData(url="https://h.example.com"))
            response = MCPConfigService.create(request, user)
        elif operation == "update":
            response = MCPConfigService.update("c1", MCPConfigUpdateRequest(description="new"))
        else:
            request = MCPConfigCloneRequest(name="Copy", config=MCPServerConfigData(url="https://h.example.com"))
            response = MCPConfigService.clone_from_form("c1", request, user)
    return response, a_cnt


@pytest.mark.parametrize("operation", ["create", "update", "clone"])
def test_write_operation_returns_the_counts(operation):
    response, a_cnt = _write(operation)

    assert (response.linked_assistants_count, response.linked_skills_count, response.linked_workflows_count) == (
        3,
        1,
        2,
    )
    a_cnt.assert_called_once()
    assert a_cnt.call_args[0][1] == [response.id]


def test_registry_names_each_asset_type_with_its_row_table():
    assert [(s.asset_type, s.row_table, s.response_field) for s in MCPConfigService.LINKED_ASSET_TYPES] == [
        ("assistants", "assistant_mcp_servers", "linked_assistants_count"),
        ("skills", "skill_mcp_servers", "linked_skills_count"),
        ("workflows", "workflow_mcp_servers", "linked_workflows_count"),
    ]


def test_service_has_no_usage_bookkeeping_any_more():
    for name in ("increment_usage", "decrement_usage", "adjust_usage"):
        assert not hasattr(MCPConfigService, name)


# --- handlers: counts only for admins / maintainers ------------------------------------------------


@pytest.fixture
def admin() -> User:
    return User(id="admin-1", username="admin", name="Admin", is_maintainer=True)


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


async def _call(method: str, url: str, **kwargs):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        return await client.request(method, url, headers={"Authorization": "Bearer t"}, **kwargs)


async def _call_with_counts(method: str, url: str):
    get_session, repo = _fake_list_source([_config("c1", "alpha")])
    with (
        patch(f"{_SERVICE}.MCPConfig") as mcp_config_cls,
        get_session,
        repo,
        patch(f"{_SERVICE}.Session"),
        patch.object(MCPConfigService, "_to_response", side_effect=_response),
        patch(_ASSISTANT_COUNT, return_value={"c1": 3}) as a_cnt,
        patch(_SKILL_COUNT, return_value={"c1": 1}) as s_cnt,
        patch(_WORKFLOW_COUNT, return_value={"c1": 2}),
    ):
        mcp_config_cls.find_by_id.return_value = _config("c1", "alpha")
        response = await _call(method, url)
    return response, a_cnt, s_cnt


def _config_body(response) -> dict:
    body = response.json()
    return body["configs"][0] if "configs" in body else body


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["/v1/mcp-configs", "/v1/mcp-configs/c1"])
async def test_non_admin_gets_null_counts_and_no_count_query(regular_user, url):
    _authenticate_as(regular_user)

    response, a_cnt, s_cnt = await _call_with_counts("GET", url)

    assert response.status_code == status.HTTP_200_OK
    body = _config_body(response)
    assert (body["linked_assistants_count"], body["linked_skills_count"], body["linked_workflows_count"]) == (
        None,
        None,
        None,
    )
    assert "usage_count" not in body
    a_cnt.assert_not_called()
    s_cnt.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["/v1/mcp-configs", "/v1/mcp-configs/c1"])
async def test_admin_gets_counts_and_list_and_details_agree(admin, url):
    _authenticate_as(admin)

    response, _, _ = await _call_with_counts("GET", url)

    assert response.status_code == status.HTTP_200_OK
    body = _config_body(response)
    assert (body["linked_assistants_count"], body["linked_skills_count"], body["linked_workflows_count"]) == (3, 1, 2)
    assert "usage_count" not in body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,url,expected_status,payload",
    [
        ("POST", "/v1/mcp-configs", status.HTTP_201_CREATED, {"name": "n", "config": {"url": "https://h.example.com"}}),
        ("PUT", "/v1/mcp-configs/c1", status.HTTP_200_OK, {"description": "new"}),
        (
            "POST",
            "/v1/mcp-configs/c1/clone",
            status.HTTP_201_CREATED,
            {"name": "n", "config": {"url": "https://h.example.com"}},
        ),
    ],
)
async def test_admin_write_handlers_return_counts_of_zero_not_null(admin, method, url, expected_status, payload):
    """Regression: PUT /v1/mcp-configs/{id} answered null counts while a following GET answered 0."""
    _authenticate_as(admin)
    patches = (
        patch(f"{_SERVICE}.Session"),
        patch(_ASSISTANT_COUNT, side_effect=lambda _s, ids: {}),
        patch(_SKILL_COUNT, side_effect=lambda _s, ids: {}),
        patch(_WORKFLOW_COUNT, side_effect=lambda _s, ids: {}),
        patch(f"{_SERVICE}.validate_auth_config_on_save", return_value=[]),
        patch.object(MCPConfig, "find_by_id", return_value=_stored_config()),
        patch.object(MCPConfig, "get_by_fields", return_value=None),
        patch.object(MCPConfig, "save", autospec=True, side_effect=_assign_id),
        patch.object(MCPConfig, "update"),
    )
    with ExitStack() as contexts:
        for entry in patches:
            contexts.enter_context(entry)
        response = await _call(method, url, json=payload)

    assert response.status_code == expected_status
    body = response.json()
    assert (body["linked_assistants_count"], body["linked_skills_count"], body["linked_workflows_count"]) == (0, 0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,url,service_method",
    [
        ("POST", "/v1/mcp-configs", "create"),
        ("PUT", "/v1/mcp-configs/c1", "update"),
        ("POST", "/v1/mcp-configs/c1/clone", "clone_from_form"),
    ],
)
async def test_non_admin_cannot_reach_the_admin_handlers_returning_a_config(regular_user, method, url, service_method):
    _authenticate_as(regular_user)
    payload = {"name": "n", "config": {"url": "https://h.example.com/sse"}}

    with patch.object(MCPConfigService, service_method) as service_call:
        response = await _call(method, url, json=payload)

    assert response.status_code == status.HTTP_403_FORBIDDEN
    service_call.assert_not_called()


def test_list_handler_forwards_user_and_admin_flag():
    user = MagicMock(is_admin_or_maintainer=False)

    with patch.object(mcp_config_router.MCPConfigService, "list_configs") as list_configs:
        mcp_config_router.list_mcp_configs(
            user=user,
            page=0,
            per_page=20,
            category=None,
            search=None,
            is_public=None,
            active_only=True,
            sort_by_usage="desc",
        )

    assert list_configs.call_args.kwargs["user"] is user
    assert list_configs.call_args.kwargs["include_counts"] is False
    assert list_configs.call_args.kwargs["sort_by_usage"] == "desc"


# --- sort (mock) ------------------------------------------------------------------------------------


def test_list_sorts_by_sum_of_counts_before_pagination_with_name_tie_break():
    configs = [_config("c1", "alpha"), _config("c2", "beta"), _config("c3", "gamma"), _config("c4", "delta")]
    counts = ({"c1": 1, "c2": 0, "c3": 2, "c4": 1}, {"c1": 0, "c2": 0, "c3": 1, "c4": 0})

    desc, a_cnt, _ = _list(configs, MagicMock(), *counts, sort_by_usage="desc", per_page=2)
    asc, _, _ = _list(configs, MagicMock(), *counts, sort_by_usage="asc", per_page=2, page=1)

    assert [c.id for c in desc.configs] == ["c3", "c1"]
    assert desc.total == 4
    assert [c.id for c in asc.configs] == ["c4", "c3"]  # asc order c2, c1, c4, c3: second page
    a_cnt.assert_called_once()  # the sort count is reused for the page, not repeated
    assert sorted(a_cnt.call_args[0][1]) == ["c1", "c2", "c3", "c4"]


def test_list_falls_back_to_name_order_when_a_count_fails():
    configs = [_config("c1", "beta"), _config("c2", "alpha")]
    counts = {"linked_assistants_count": None, "linked_skills_count": {"c1": 9}}
    get_session, repo = _fake_list_source(configs)
    with (
        get_session,
        repo,
        patch.object(MCPConfigService, "_to_response", side_effect=_response),
        patch.object(MCPConfigService, "_linked_counts", return_value=counts),
        patch(f"{_SERVICE}.logger"),
    ):
        result = MCPConfigService.list_configs(user=MagicMock(), include_counts=True, sort_by_usage="desc")

    assert [c.id for c in result.configs] == ["c2", "c1"]


def test_list_sort_request_without_counts_is_name_order_and_runs_no_query():
    configs = [_config("c1", "beta"), _config("c2", "alpha")]

    result, a_cnt, s_cnt = _list(configs, MagicMock(), {"c1": 5}, {}, include_counts=False, sort_by_usage="desc")

    assert [c.id for c in result.configs] == ["c2", "c1"]
    a_cnt.assert_not_called()
    s_cnt.assert_not_called()


@pytest.mark.asyncio
async def test_list_endpoint_rejects_an_unknown_sort_value(admin):
    _authenticate_as(admin)

    response = await _call("GET", "/v1/mcp-configs?sort_by_usage=sideways")

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY


@pytest.mark.asyncio
async def test_list_endpoint_passes_sort_to_the_service(admin):
    _authenticate_as(admin)

    with patch.object(MCPConfigService, "list_configs") as list_configs:
        list_configs.return_value = {"total": 0, "configs": [], "page": 0, "per_page": 20}
        response = await _call("GET", "/v1/mcp-configs?sort_by_usage=asc")

    assert response.status_code == status.HTTP_200_OK
    assert list_configs.call_args.kwargs["sort_by_usage"] == "asc"
    assert list_configs.call_args.kwargs["include_counts"] is True


# --- delete handler -----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_handler_answers_409_with_per_type_counts(admin):
    _authenticate_as(admin)
    conflict = ExtendedHTTPException(
        code=status.HTTP_409_CONFLICT,
        message="Cannot delete MCP configuration in use",
        details={"linked_assistants_count": 2, "linked_skills_count": 1},
        help="Remove it first",
    )

    with patch.object(MCPConfigService, "delete", side_effect=conflict):
        response = await _call("DELETE", "/v1/mcp-configs/c1")

    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json()["error"]["details"] == {"linked_assistants_count": 2, "linked_skills_count": 1}


@pytest.mark.asyncio
async def test_delete_handler_non_admin_is_403_and_service_not_called(regular_user):
    _authenticate_as(regular_user)

    with patch.object(MCPConfigService, "delete") as delete:
        response = await _call("DELETE", "/v1/mcp-configs/c1")

    assert response.status_code == status.HTTP_403_FORBIDDEN
    delete.assert_not_called()


@pytest.mark.asyncio
async def test_delete_handler_admin_delegates_to_the_service(admin):
    _authenticate_as(admin)

    with patch.object(MCPConfigService, "delete", return_value={"status": "deleted", "id": "c1"}) as delete:
        response = await _call("DELETE", "/v1/mcp-configs/c1")

    assert response.status_code == status.HTTP_200_OK
    delete.assert_called_once_with("c1")


def test_registry_carries_the_row_model_and_asset_column_for_the_delete_cleanup():
    from codemie.rest_api.models.mcp_server_rows import AssistantMcpServer, SkillMcpServer, WorkflowMcpServer

    models = {a.asset_type: (a.row_model, a.asset_fk) for a in MCPConfigService.LINKED_ASSET_TYPES}

    assert models == {
        "assistants": (AssistantMcpServer, "assistant_id"),
        "skills": (SkillMcpServer, "skill_id"),
        "workflows": (WorkflowMcpServer, "workflow_id"),
    }
