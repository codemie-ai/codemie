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

import io
import zipfile
from types import SimpleNamespace

import pytest

from fastapi import status, FastAPI, Request
from fastapi.testclient import TestClient
from elasticsearch.exceptions import NotFoundError
from unittest.mock import patch, MagicMock
from typing import Callable, Generator

from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.main import app
from codemie.datasource.exceptions import ConnectionException, InvalidCustomFieldException
from codemie.rest_api.models.index import (
    RESPONSE_WITHHELD_FIELDS,
    IndexInfo,
    IndexInfoProviderFields,
    IndexKnowledgeBaseJIRARequest,
    IndexListItem,
    SharePointIndexInfo,
)
from codemie.core.models import BaseResponse, CreatedByUser
from codemie.rest_api.routers.index import router
from codemie.rest_api.routers.index.queries import health_check_datasource
from codemie.service.datasource.file_datasource_service import _validate_json_file as validate_json_file
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service.datasource.zip_utils import ZipExtractionError

DEMO = "demo"

app_client = TestClient(app)
app_for_client = FastAPI()
app_for_client.include_router(router)
client = TestClient(app_for_client)


def test_health_check_forwards_authenticated_user():
    user = MagicMock(id="user-1")
    raw_request = Request({"type": "http", "state": {"user": user}})
    health_check_request = MagicMock()

    with patch("codemie.rest_api.routers.index.queries.IndexHealthCheckService.health_check_datasource") as check:
        response = health_check_datasource(raw_request, health_check_request)

    assert response is check.return_value
    check.assert_called_once_with(request=health_check_request, user=user)


@pytest.fixture
def anyio_backend():
    return 'asyncio'


@pytest.fixture
def authenticated_user():
    # Create a single user instance to ensure equality checks pass
    user = User(id='test_user', username='test_user', name='test_user')

    def mock_authenticate(request: Request = None):
        if request:
            request.state.user = user
        return user

    # Override for app level client
    app.dependency_overrides[authenticate] = mock_authenticate

    # Override for router level client
    client.app.dependency_overrides[authenticate] = mock_authenticate

    yield mock_authenticate

    app.dependency_overrides = {}
    client.app.dependency_overrides = {}


@pytest.fixture
def auth_headers(authenticated_user) -> dict:
    return {"user-id": authenticated_user().id}


@pytest.fixture
def mock_jira_request():
    return IndexKnowledgeBaseJIRARequest(
        project_name="test_project",
        name="test_index",
        description="test_description",
        project_space_visible=True,
        jql="test_jql",
    )


@patch('codemie.rest_api.routers.index.kb_atlassian._index_unique_check')
@patch('codemie.rest_api.routers.index.kb_atlassian.SettingsService.get_jira_creds')
@patch('codemie.rest_api.routers.index.kb_atlassian.JiraDatasourceProcessor')
@pytest.mark.asyncio
async def test_index_knowledge_base_jira(mock_worker, mock_creds, mock_unique_check, mock_jira_request, auth_headers):
    mock_worker_instance = MagicMock()
    mock_worker_instance.started_message = "OK"
    mock_worker.return_value = mock_worker_instance

    mock_unique_check.return_value = True

    response = app_client.post("/v1/index/knowledge_base/jira", json=mock_jira_request.dict(), headers=auth_headers)

    assert response.status_code == 200
    assert response.json() == {
        "message": f"Indexing of datasource {mock_jira_request.name} has been started in the background"
    }


@patch('codemie.rest_api.routers.index.kb_xwiki._index_unique_check')
@patch('codemie.rest_api.routers.index.kb_xwiki.SettingsService.get_xwiki_creds')
@pytest.mark.asyncio
async def test_index_knowledge_base_xwiki_without_integration_returns_400(mock_creds, mock_unique_check, auth_headers):
    """No integration must fail here, not later. The processor passes the credentials straight to
    XWikiLoader, which reads config.url - so a None reaches the background task as an AttributeError
    once the endpoint has already answered 200, and the datasource just never indexes."""
    mock_unique_check.return_value = True
    mock_creds.return_value = None

    response = app_client.post(
        "/v1/index/knowledge_base/xwiki",
        json={
            "project_name": "test_project",
            "name": "test_xwiki_index",
            "description": "test_description",
            "space": "KB",
        },
        headers=auth_headers,
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "No xWiki integration is configured" in response.text


@patch('codemie.rest_api.routers.index.kb_atlassian.SettingsService.get_jira_creds')
@patch('codemie.rest_api.routers.index.kb_atlassian.KnowledgeBaseIndexInfo.filter_by_project_and_repo')
@pytest.mark.asyncio
async def test_update_index_knowledge_base_jira(mock_filter, mock_creds, mock_jira_request, auth_headers):
    mock_filter.return_value = [MagicMock()]

    response = client.put("/v1/index/knowledge_base/jira", json=mock_jira_request.dict(), headers=auth_headers)

    assert response.status_code == 200
    assert response.json() == {"message": "Edit successful"}


@patch('codemie.rest_api.routers.index.kb_atlassian.SettingsService.get_jira_creds')
@patch('codemie.rest_api.routers.index.kb_atlassian.JiraDatasourceProcessor')
@patch('codemie.rest_api.routers.index.kb_atlassian.KnowledgeBaseIndexInfo.filter_by_project_and_repo')
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_effective_guardrails")
@pytest.mark.asyncio
async def test_full_reindex_knowledge_base_jira(
    mock_get_guardrails, mock_filter, mock_worker, mock_creds, mock_jira_request, auth_headers
):
    mock_filter.return_value = [MagicMock()]

    mock_worker_instance = MagicMock()
    mock_worker_instance.started_message = "Started"
    mock_worker.return_value = mock_worker_instance

    mock_get_guardrails.return_value = []  # No guardrails configured

    response = app_client.put(
        "/v1/index/knowledge_base/jira?full_reindex=true", json=mock_jira_request.dict(), headers=auth_headers
    )

    assert response.status_code == 200
    assert response.json() == {
        "message": f"Indexing of datasource {mock_jira_request.name} has been started in the background"
    }


@pytest.mark.asyncio
@patch('codemie.core.ability.Ability.can')
@patch('codemie.rest_api.models.index.IndexInfo.get_by_id')
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.remove_guardrail_assignments_for_entity")
@patch("codemie.rest_api.routers.index.queries.AgentMonitoringService.send_count_metric")
async def test_index_deletion(mock_send_metric, mock_remove_guardrails, mock_get_index_info, mock_can, auth_headers):
    mock_remove_guardrails.return_value = None
    mock_send_metric.return_value = None

    mock_index_info = MagicMock()
    mock_index_info.repo_name = "test_index"
    mock_index_info.id = 1
    mock_index_info.error = None
    mock_index_info.completed = True
    mock_index_info.is_fetching = None

    mock_can.return_value = True

    mock_get_index_info.return_value = mock_index_info

    expected_message = f"'Index {mock_index_info.repo_name} was deleted successfully"

    response = client.delete(f"/v1/index/{mock_index_info.id}", headers=auth_headers)

    assert response.status_code == 200
    assert response.json() == {"message": expected_message}


@pytest.mark.asyncio
@patch('codemie.core.ability.Ability.can')
@patch('codemie.rest_api.models.index.IndexInfo.get_by_id')
async def test_index_deletion_not_found(mock_get_index_info, mock_can, auth_headers):
    mock_index_info = MagicMock()
    mock_index_info.repo_name = "test_index"
    mock_index_info.id = 1
    mock_index_info.error = None
    mock_index_info.completed = True
    mock_index_info.is_fetching = None
    mock_index_info.delete.side_effect = NotFoundError(body="Index not found", meta={}, message="Index not found")

    mock_get_index_info.return_value = mock_index_info

    mock_can.return_value = True

    with pytest.raises(ExtendedHTTPException) as e:
        client.delete(f"/v1/index/{mock_index_info.id}", headers=auth_headers)

    assert e.value.code == 404
    assert e.value.message == "Index not found"
    assert e.value.details == f"Index {mock_index_info.repo_name} could not be found in the system."


@pytest.mark.asyncio
@patch('codemie.core.ability.Ability.can')
@patch('codemie.rest_api.models.index.IndexInfo.get_by_id')
async def test_index_deletion_no_permissions(mock_get_index_info, mock_can, auth_headers):
    mock_can.return_value = False

    mock_index_info = MagicMock()
    mock_index_info.repo_name = "test_index"
    mock_get_index_info.return_value = mock_index_info

    with pytest.raises(ExtendedHTTPException) as e:
        client.delete("/v1/index/1", headers=auth_headers)

    assert e.value.code == 403
    assert e.value.message == "Access denied"
    assert e.value.details == "You do not have the necessary permissions to delete this entity."


@pytest.mark.asyncio
@patch('codemie.service.index.index_service.IndexStatusService.get_users')
async def test_index_users(mock_get_users, auth_headers):
    mock_get_users.return_value = {"users": [CreatedByUser(id="user1", username="User One", name="User One")]}

    response = client.get("/v1/index/users", headers=auth_headers)
    assert response.status_code == 200
    assert response.json() == {"users": [{"id": "user1", "username": "User One", "name": "User One"}]}


@pytest.fixture
def mock_app_repo() -> Generator[MagicMock, None, None]:
    mock_application = MagicMock()
    mock_application.name = "demo"
    with (
        patch("codemie.rest_api.routers.index.code_repositories.Application.get_by_id", return_value=mock_application),
        patch("codemie.rest_api.routers.index.code_repositories.ensure_application_exists"),
    ):
        yield mock_application


@pytest.fixture
def mock_create_processor() -> Generator[MagicMock, None, None]:
    mock_processor_instance = MagicMock()
    with patch("codemie.datasource.code.code_datasource_processor.CodeDatasourceProcessor") as mocked_processor_cls:
        mocked_processor_cls.create_processor.return_value = mock_processor_instance
        mock_processor_instance.process = MagicMock()
        mock_processor_instance.reprocess = MagicMock()
        yield mocked_processor_cls


@patch('codemie.rest_api.routers.index._common.GitBatchLoader.test_public_access')
@patch('codemie.rest_api.routers.index._common.SettingsService.get_git_creds')
@patch('codemie.core.ability.Ability.can')
@patch('codemie.rest_api.routers.index.code_repositories.IndexInfo.filter_by_project_and_repo')
@patch('codemie.rest_api.routers.index._repository_support.GitRepo.get_by_app_id')
@patch('codemie.rest_api.routers.index.code_repositories.index_code_datasource_in_background')
@patch('codemie.rest_api.routers.index.code_repositories.update_code_datasource_in_background')
@pytest.mark.parametrize(
    "client_method, endpoint_format, existing_indexes, expected_response",
    [
        (app_client.post, "/v1/application/{app_name}/index", [], 'Indexing'),
        (app_client.put, "/v1/application/{app_name}/index/{repo_name}", [MagicMock()], 'Incremental reindexing'),
    ],
    ids=("post", "put"),
)
@pytest.mark.parametrize(
    "link",
    ["   https://github.com/test/demo   ", "https://github.com/test/demo   ", "   https://github.com/test/demo"],
    ids=("both_sides_spaces", "trailing_spaces", "leading_spaces"),
)
@pytest.mark.asyncio
async def test_index_application_link_with_spaces(
    mock_update_background_processing,
    mock_background_processing,
    mock_get_git_repo,
    mock_filter,
    mock_can,
    mock_get_creds,
    mock_test_public_access,
    client_method: Callable,
    endpoint_format: str,
    existing_indexes: list,
    expected_response: str,
    link: str,
    auth_headers: dict,
    mock_app_repo: MagicMock,
    mocker,
) -> None:
    # The create path checks name uniqueness through the case-insensitive lookup
    mocker.patch(
        'codemie.rest_api.routers.index._common.IndexInfo.filter_by_project_and_repo_ignore_case', return_value=[]
    )
    # Mock git credentials validation
    mock_get_creds.return_value = MagicMock(token="test_token")
    # No git integration is selected in the payload, so the router probes public access
    mock_test_public_access.return_value = None
    expected_response = f"{expected_response} of datasource demo has been started in the background"
    expected_created_status_code = status.HTTP_201_CREATED
    for idx in existing_indexes:
        idx.index_type = "git"
    mock_filter.return_value = existing_indexes
    m_git_repo = MagicMock()
    m_git_repo.name = DEMO
    mock_get_git_repo.return_value = [m_git_repo]
    mock_can.return_value = True
    git_repo = {
        "name": DEMO,
        "description": "example_2test",
        "link": link,
        "branch": "main",
        "token": "test_token",
        "embeddingsModel": "ada-002",
        "summarizationModel": "gpt-35-turbo",
        "projectSpaceVisible": True,
        "reindexOnEdit": "",
        "indexType": "code",
    }
    trimmed_link = "https://github.com/test/demo"
    endpoint = endpoint_format.format(app_name=DEMO, repo_name=DEMO)

    response = client_method(
        endpoint, json=git_repo, headers={**auth_headers, "X-Request-ID": "7ecd6b14-6294-429a-b51a-cab32b344984"}
    )

    assert response.status_code == expected_created_status_code
    assert expected_response == response.json()["message"]
    if client_method == app_client.post:
        mock_background_processing.assert_called_once()
        assert mock_background_processing.call_args_list[0][1]["git_repo"].link == trimmed_link
    elif client_method == app_client.put:
        mock_update_background_processing.assert_called_once()
        assert mock_update_background_processing.call_args_list[0][1]["git_repo"].link == trimmed_link


@patch('codemie.rest_api.routers.index._common.SettingsService.get_git_creds')
@patch('codemie.core.ability.Ability.can')
@patch('codemie.rest_api.routers.index.code_repositories.IndexInfo.filter_by_project_and_repo')
@patch('codemie.rest_api.routers.index._repository_support.GitRepo.get_by_app_id')
@pytest.mark.parametrize(
    "field_name, field_value, index_field_name",
    [
        ("description", "updated test file patterns", "description"),
        ("link", "https://updated-link.com", "link"),
        ("branch", "develop", "branch"),
        ("docsGeneration", True, "docs_generation"),
        ("projectSpaceVisible", False, "project_space_visible"),
        ("embeddingsModel", "none", "embeddings_model"),
        ("setting_id", "updated-d33b38e4-f057-4e61-983d-564930ca8bad", "setting_id"),
        ("prompt", None, "prompt"),
        ("filesFilter", "**/updated_src/**/*.vue\n**/!updated_src/pages/", "files_filter"),
    ],
)
@pytest.mark.asyncio
async def test_update_index_application(
    mock_get_git_repo: MagicMock,
    mock_filter: MagicMock,
    mock_can: MagicMock,
    mock_get_creds: MagicMock,
    mock_create_processor: MagicMock,
    field_name: str,
    field_value: str,
    index_field_name: str,
    auth_headers: dict,
    mock_app_repo: MagicMock,
    authenticated_user: Callable,
) -> None:
    # Mock git credentials validation
    mock_get_creds.return_value = MagicMock(token="test_token")
    expected_index_update_args = {
        "user": authenticated_user(),
        "reset_error": False,
        "project_name": None,
        "guardrail_assignments": None,
        **{index_field_name: field_value},
    }
    expected_created_status_code = status.HTTP_201_CREATED
    m_index_info = MagicMock()
    m_index_info.index_type = "git"
    mock_filter.return_value = [m_index_info]
    m_git_repo = MagicMock()
    m_git_repo.name = DEMO
    mock_get_git_repo.return_value = [m_git_repo]

    mock_can.return_value = True
    git_repo = {"name": DEMO, field_name: field_value}

    response = app_client.put(
        f"/v1/application/{DEMO}/index/{DEMO}",
        json=git_repo,
        headers={**auth_headers, "X-Request-ID": "7ecd6b14-6294-429a-b51a-cab32b344984"},
    )

    assert response.status_code == expected_created_status_code
    m_index_info.update_index.assert_called_once_with(**expected_index_update_args)


@patch('codemie.rest_api.routers.index._common.SettingsService.get_git_creds')
@patch('codemie.core.ability.Ability.can')
@patch('codemie.rest_api.routers.index.code_repositories.IndexInfo.filter_by_project_and_repo')
@patch('codemie.rest_api.routers.index._repository_support.GitRepo.get_by_app_id')
@pytest.mark.parametrize(
    "absent_repo_field, repo_attr",
    [
        ("branch", "branch"),
        ("link", "link"),
        ("setting_id", "setting_id"),
        ("embeddingsModel", "embeddings_model"),
        ("docsGeneration", "docs_generation"),
        ("projectSpaceVisible", "project_space_visible"),
        ("filesFilter", "files_filter"),
    ],
)
@pytest.mark.asyncio
async def test_update_index_omitted_fields_not_assigned_to_repository(
    mock_get_git_repo: MagicMock,
    mock_filter: MagicMock,
    mock_can: MagicMock,
    mock_get_creds: MagicMock,
    absent_repo_field: str,
    repo_attr: str,
    auth_headers: dict,
    mock_app_repo: MagicMock,
    mock_create_processor: MagicMock,
    authenticated_user: Callable,
) -> None:
    """When a repo field is absent from the PUT payload, it must NOT be written to the repository.

    Uses a MagicMock with a patched __setattr__ on the *instance* (not the class)
    so we can track which repository attributes the handler explicitly assigns.
    """
    mock_get_creds.return_value = MagicMock(token="test_token")
    mock_can.return_value = True

    m_index_info = MagicMock()
    mock_filter.return_value = [m_index_info]

    m_git_repo = MagicMock()
    m_git_repo.name = DEMO
    mock_get_git_repo.return_value = [m_git_repo]

    # Record which repo attributes are explicitly set by the handler.
    # We attach the tracking set to the mock instance itself and intercept
    # setattr via a subclass created per-test (not mutating the shared MagicMock
    # class) so other tests remain unaffected.
    assigned_by_handler: set = set()
    _sentinel = object()

    original_setattr = m_git_repo.__class__.__setattr__

    class _TrackingMock(m_git_repo.__class__):
        def __setattr__(self, name, value):
            if self is m_git_repo:
                assigned_by_handler.add(name)
            original_setattr(self, name, value)

    m_git_repo.__class__ = _TrackingMock
    # Reset tracking: the name assignment above was captured; clear it.
    assigned_by_handler.clear()

    # Send a payload that includes `name` (required to enter the handler) but
    # deliberately omits the field under test.
    payload = {"name": DEMO}
    assert absent_repo_field not in payload, "test setup: field must be absent from payload"

    response = app_client.put(
        f"/v1/application/{DEMO}/index/{DEMO}",
        json=payload,
        headers={**auth_headers, "X-Request-ID": "7ecd6b14-6294-429a-b51a-cab32b344984"},
    )

    # Restore class so other tests that share the MagicMock class are not affected.
    m_git_repo.__class__ = MagicMock

    assert response.status_code == status.HTTP_201_CREATED
    assert repo_attr not in assigned_by_handler, (
        f"repository.{repo_attr} should NOT be assigned when '{absent_repo_field}' "
        f"is absent from the request payload, but it was set to "
        f"{getattr(m_git_repo, repo_attr, '<unset>')!r}"
    )


@patch('codemie.rest_api.routers.index._common.SettingsService.get_git_creds')
@patch('codemie.core.ability.Ability.can')
@patch('codemie.rest_api.routers.index.code_repositories.IndexInfo.filter_by_project_and_repo')
@patch('codemie.rest_api.routers.index._repository_support.GitRepo.get_by_app_id')
@pytest.mark.parametrize(
    "absent_index_field",
    [
        "prompt",
        "docsGeneration",
        "filesFilter",
        "projectSpaceVisible",
        "embeddingsModel",
        "description",
    ],
)
@pytest.mark.asyncio
async def test_update_index_omitted_fields_not_passed_to_update_index(
    mock_get_git_repo: MagicMock,
    mock_filter: MagicMock,
    mock_can: MagicMock,
    mock_get_creds: MagicMock,
    absent_index_field: str,
    auth_headers: dict,
    mock_app_repo: MagicMock,
    mock_create_processor: MagicMock,
    authenticated_user: Callable,
) -> None:
    """When an index field is absent from the PUT payload, it must NOT be passed to update_index.

    Ensures the partial-update fix covers IndexInfo as well as GitRepo.
    """
    mock_get_creds.return_value = MagicMock(token="test_token")
    mock_can.return_value = True

    m_index_info = MagicMock()
    mock_filter.return_value = [m_index_info]

    m_git_repo = MagicMock()
    m_git_repo.name = DEMO
    mock_get_git_repo.return_value = [m_git_repo]

    payload = {"name": DEMO}
    assert absent_index_field not in payload

    response = app_client.put(
        f"/v1/application/{DEMO}/index/{DEMO}",
        json=payload,
        headers={**auth_headers, "X-Request-ID": "7ecd6b14-6294-429a-b51a-cab32b344984"},
    )

    assert response.status_code == status.HTTP_201_CREATED

    call_kwargs = m_index_info.update_index.call_args[1]
    from codemie.rest_api.routers.index._repository_support import _INDEX_FIELD_MAP

    index_kwarg = _INDEX_FIELD_MAP.get(absent_index_field)
    assert index_kwarg not in call_kwargs, (
        f"update_index should NOT receive '{index_kwarg}' when '{absent_index_field}' "
        f"is absent from the request payload"
    )


def _put_git_update_with_saved_integration(
    payload: dict,
    mock_get_git_repo: MagicMock,
    mock_filter: MagicMock,
    mock_can: MagicMock,
    mock_get_creds: MagicMock,
    auth_headers: dict,
) -> tuple[IndexInfo, MagicMock]:
    mock_get_creds.return_value = MagicMock(token="test_token")
    mock_can.return_value = True

    index = IndexInfo(project_name=DEMO, repo_name=DEMO, index_type="code", id="git-index", setting_id="old")
    mock_filter.return_value = [index]

    m_git_repo = MagicMock()
    m_git_repo.name = DEMO
    m_git_repo.setting_id = "old"
    mock_get_git_repo.return_value = [m_git_repo]

    with patch("codemie.rest_api.models.base.BaseModelWithSQLSupport.update"):
        response = app_client.put(
            f"/v1/application/{DEMO}/index/{DEMO}",
            json=payload,
            headers={**auth_headers, "X-Request-ID": "7ecd6b14-6294-429a-b51a-cab32b344984"},
        )

    assert response.status_code == status.HTTP_201_CREATED
    return index, m_git_repo


@patch('codemie.rest_api.routers.index._common.GitBatchLoader.test_public_access')
@patch('codemie.rest_api.routers.index._common.SettingsService.get_git_creds')
@patch('codemie.core.ability.Ability.can')
@patch('codemie.rest_api.routers.index.code_repositories.IndexInfo.filter_by_project_and_repo')
@patch('codemie.rest_api.routers.index._repository_support.GitRepo.get_by_app_id')
@pytest.mark.asyncio
async def test_update_index_empty_setting_id_clears_index_and_repo(
    mock_get_git_repo: MagicMock,
    mock_filter: MagicMock,
    mock_can: MagicMock,
    mock_get_creds: MagicMock,
    mock_public_access: MagicMock,
    auth_headers: dict,
    mock_app_repo: MagicMock,
    mock_create_processor: MagicMock,
    authenticated_user: Callable,
) -> None:
    index, m_git_repo = _put_git_update_with_saved_integration(
        {"name": DEMO, "setting_id": ""}, mock_get_git_repo, mock_filter, mock_can, mock_get_creds, auth_headers
    )

    assert index.setting_id is None
    assert not m_git_repo.setting_id
    mock_public_access.assert_called_once()
    mock_get_creds.assert_not_called()


@patch('codemie.rest_api.routers.index._common.SettingsService.get_git_creds')
@patch('codemie.core.ability.Ability.can')
@patch('codemie.rest_api.routers.index.code_repositories.IndexInfo.filter_by_project_and_repo')
@patch('codemie.rest_api.routers.index._repository_support.GitRepo.get_by_app_id')
@pytest.mark.asyncio
async def test_update_index_null_setting_id_keeps_integration(
    mock_get_git_repo: MagicMock,
    mock_filter: MagicMock,
    mock_can: MagicMock,
    mock_get_creds: MagicMock,
    auth_headers: dict,
    mock_app_repo: MagicMock,
    mock_create_processor: MagicMock,
    authenticated_user: Callable,
) -> None:
    index, m_git_repo = _put_git_update_with_saved_integration(
        {"name": DEMO, "setting_id": None}, mock_get_git_repo, mock_filter, mock_can, mock_get_creds, auth_headers
    )

    assert index.setting_id == "old"
    assert m_git_repo.setting_id == "old"


def test_valid_json():
    filename = "valid.json"
    content = b'[{"content": "example", "metadata": "data"}]'

    try:
        validate_json_file(filename, content)
    except ExtendedHTTPException:
        pytest.fail("validate_json_file() raised ExtendedHTTPException unexpectedly!")


def test_missing_content_key():
    filename = "missing_content.json"
    content = b'[{"metadata": "data"}]'

    with pytest.raises(ExtendedHTTPException) as excinfo:
        validate_json_file(filename, content)

    assert excinfo.value.code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert "missing 'content' key" in excinfo.value.details


def test_missing_metadata_key():
    filename = "missing_metadata.json"
    content = b'[{"content": "example"}]'

    with pytest.raises(ExtendedHTTPException) as excinfo:
        validate_json_file(filename, content)

    assert excinfo.value.code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert "missing 'metadata' key" in excinfo.value.details


def test_invalid_json_format():
    filename = "invalid.json"
    content = b'{"content": "example", "metadata": "data"}'  # Not a list format

    with pytest.raises(ExtendedHTTPException) as excinfo:
        validate_json_file(filename, content)

    assert excinfo.value.code == status.HTTP_422_UNPROCESSABLE_ENTITY


def test_empty_json_list():
    filename = "empty.json"
    content = b'[]'

    try:
        validate_json_file(filename, content)
    except ExtendedHTTPException:
        pytest.fail("validate_json_file() raised ExtendedHTTPException unexpectedly!")


GET_INDEX_INFO_ID_PATH = "/v1/index/find_id?name=test&index_type=test"


@patch('codemie.core.ability.Ability.can')
@patch("codemie.rest_api.models.index.IndexInfo.find_by_name_and_type")
def test_get_index_info_id_success(mock_find_by_name_and_type, mock_can, auth_headers):
    mock_find_by_name_and_type.return_value = MagicMock(id="test")
    mock_can.return_value = True

    response = app_client.get(
        GET_INDEX_INFO_ID_PATH,
        headers=auth_headers,
    )

    assert response.json()["id"] == "test"
    assert response.status_code == 200


@patch('codemie.core.ability.Ability.can')
@patch("codemie.rest_api.models.index.IndexInfo.find_by_name_and_type")
def test_get_index_info_id_not_found(mock_find_by_name_and_type, mock_can, auth_headers):
    mock_find_by_name_and_type.return_value = None
    mock_can.return_value = True

    response = app_client.get(
        GET_INDEX_INFO_ID_PATH,
        headers=auth_headers,
    )

    assert response.status_code == 404
    assert response.json()['error']['message'] == "Datasource not found"


@patch('codemie.core.ability.Ability.can')
@patch("codemie.rest_api.models.index.IndexInfo.find_by_name_and_type")
def test_get_index_info_id_denied(mock_find_by_name_and_type, mock_can, auth_headers):
    mock_find_by_name_and_type.return_value = MagicMock()
    mock_can.return_value = False

    response = app_client.get(
        GET_INDEX_INFO_ID_PATH,
        headers=auth_headers,
    )

    assert response.status_code == 403
    assert response.json()['error']['message'] == "Access denied"


@patch('codemie.rest_api.routers.index.queries._get_elasticsearch_stats')
@patch('codemie.core.ability.Ability.can')
@patch("codemie.rest_api.models.index.IndexInfo.find_by_id")
def test_get_index_elasticsearch_stats_success(mock_find_by_id, mock_can, mock_get_stats, auth_headers):
    """Test successful retrieval of Elasticsearch statistics"""
    from codemie.rest_api.models.index import ElasticsearchStatsResponse

    mock_index = MagicMock()
    mock_index.id = "test_index_id"
    mock_index.index_type = "datasource"
    mock_find_by_id.return_value = mock_index
    mock_can.return_value = True
    mock_get_stats.return_value = ElasticsearchStatsResponse(
        index_name='test_project_test_index', size_in_bytes=1048576
    )

    response = app_client.get(
        "/v1/index/test_index_id/elasticsearch",
        headers=auth_headers,
    )

    assert response.status_code == 200
    assert response.json() == {'index_name': 'test_project_test_index', 'size_in_bytes': 1048576}
    mock_find_by_id.assert_called_once_with("test_index_id")
    mock_can.assert_called_once()
    mock_get_stats.assert_called_once_with(mock_index)


@patch("codemie.rest_api.models.index.IndexInfo.find_by_id")
def test_get_index_elasticsearch_stats_not_found(mock_find_by_id, auth_headers):
    """Test when index is not found"""
    mock_find_by_id.return_value = None

    response = app_client.get(
        "/v1/index/nonexistent_id/elasticsearch",
        headers=auth_headers,
    )

    assert response.status_code == 404
    assert "cannot find datasource" in response.json()['error']['message'].lower()


@patch('codemie.core.ability.Ability.can')
@patch("codemie.rest_api.models.index.IndexInfo.find_by_id")
def test_get_index_elasticsearch_stats_access_denied(mock_find_by_id, mock_can, auth_headers):
    """Test access denied when user doesn't have permissions"""
    mock_index = MagicMock()
    mock_index.index_type = "datasource"
    mock_find_by_id.return_value = mock_index
    mock_can.return_value = False

    response = app_client.get(
        "/v1/index/test_index_id/elasticsearch",
        headers=auth_headers,
    )

    assert response.status_code == 403
    assert response.json()['error']['message'] == "Access denied"


@patch('codemie.rest_api.routers.index.queries._get_elasticsearch_stats')
@patch('codemie.core.ability.Ability.can')
@patch("codemie.rest_api.models.index.IndexInfo.find_by_id")
def test_get_index_elasticsearch_stats_not_available(mock_find_by_id, mock_can, mock_get_stats, auth_headers):
    """Test when Elasticsearch statistics are not available"""
    mock_index = MagicMock()
    mock_index.index_type = "datasource"
    mock_find_by_id.return_value = mock_index
    mock_can.return_value = True
    mock_get_stats.return_value = None

    response = app_client.get(
        "/v1/index/test_index_id/elasticsearch",
        headers=auth_headers,
    )

    assert response.status_code == 404
    assert "not available" in response.json()['error']['message'].lower()


# ---------------------------------------------------------------------------
# Tests for _parse_jwt_exp (JWT expiry extraction helper)
# ---------------------------------------------------------------------------


class TestParseJwtExp:
    """Tests for the _parse_jwt_exp helper in index router."""

    def test_valid_jwt_returns_exp(self):
        """Returns exp claim from a real JWT payload."""
        import base64
        import json
        from codemie.rest_api.routers.index.kb_sharepoint import _parse_jwt_exp

        header = base64.b64encode(b'{"alg":"RS256"}').decode()
        payload = base64.b64encode(json.dumps({"exp": 9999999999}).encode()).decode()
        token = f"{header}.{payload}.sig"

        result = _parse_jwt_exp(token)

        assert result == 9999999999

    def test_jwt_without_exp_falls_back_to_now_plus_hour(self):
        """Falls back to approx. current time + 3600 when exp is missing."""
        import base64
        import json
        import time
        from codemie.rest_api.routers.index.kb_sharepoint import _parse_jwt_exp

        header = base64.b64encode(b'{"alg":"RS256"}').decode()
        payload = base64.b64encode(json.dumps({"sub": "user"}).encode()).decode()
        token = f"{header}.{payload}.sig"

        before = int(time.time()) + 3600
        result = _parse_jwt_exp(token)
        after = int(time.time()) + 3600

        assert before <= result <= after + 5  # 5 second tolerance

    def test_invalid_token_falls_back(self):
        """Malformed token falls back to now + 3600."""
        import time
        from codemie.rest_api.routers.index.kb_sharepoint import _parse_jwt_exp

        result = _parse_jwt_exp("not-a-jwt")

        assert result >= int(time.time()) + 3590  # within tolerance

    def test_empty_token_falls_back(self):
        """Empty token string falls back to now + 3600."""
        import time
        from codemie.rest_api.routers.index.kb_sharepoint import _parse_jwt_exp

        result = _parse_jwt_exp("")

        assert result >= int(time.time()) + 3590


class TestSharePointFullReindexRunToken:
    """EPMCDME-13219: a full SharePoint reindex rotates the run token after the checks, before schedule()."""

    @staticmethod
    def _call(kb_index, request_kwargs=None):
        from codemie.rest_api.models.index import UpdateKnowledgeBaseSharePointRequest
        from codemie.rest_api.routers.index.kb_sharepoint import update_knowledge_base_sharepoint

        request = UpdateKnowledgeBaseSharePointRequest(name="sp", project_name="proj", **(request_kwargs or {}))
        raw_request = MagicMock()
        raw_request.state.user = MagicMock(id="u1")
        raw_request.state.uuid = "req-1"
        return update_knowledge_base_sharepoint(request, raw_request, MagicMock(), full_reindex=True)

    @staticmethod
    def _kb_index():
        kb_index = MagicMock()
        kb_index.id = "idx-sp"
        kb_index.setting_id = "sid"
        kb_index.sharepoint = MagicMock(auth_type="integration", files_filter="")
        return kb_index

    def test_full_reindex_rotates_before_schedule_after_checks(self):
        from codemie.rest_api.routers.index import kb_sharepoint

        kb_index = self._kb_index()
        order = MagicMock()
        with (
            patch.object(kb_sharepoint.KnowledgeBaseIndexInfo, "filter_by_project_and_repo", return_value=[kb_index]),
            patch.object(kb_sharepoint, "_validate_project_change"),
            patch.object(kb_sharepoint.SettingsService, "get_sharepoint_creds", return_value=MagicMock()),
            patch.object(kb_sharepoint.IndexInfo, "rotate_run_token", return_value="tok-new") as rotate,
            patch.object(kb_sharepoint, "SharePointDatasourceProcessor") as processor_cls,
        ):
            order.attach_mock(rotate, "rotate")
            order.attach_mock(processor_cls.return_value.schedule, "schedule")
            self._call(kb_index)

        rotate.assert_called_once_with("idx-sp")
        assert processor_cls.call_args.kwargs["run_token"] == "tok-new"
        assert [c[0] for c in order.mock_calls] == ["rotate", "schedule"]

    def test_full_reindex_missing_config_writes_no_token(self):
        from codemie.rest_api.routers.index import kb_sharepoint

        kb_index = self._kb_index()
        kb_index.sharepoint = None
        with (
            patch.object(kb_sharepoint.KnowledgeBaseIndexInfo, "filter_by_project_and_repo", return_value=[kb_index]),
            patch.object(kb_sharepoint, "_validate_project_change"),
            patch.object(kb_sharepoint.IndexInfo, "rotate_run_token") as rotate,
            pytest.raises(ExtendedHTTPException),
        ):
            self._call(kb_index)

        rotate.assert_not_called()

    def test_full_reindex_oauth_without_token_writes_no_token(self):
        from codemie.rest_api.routers.index import kb_sharepoint

        kb_index = self._kb_index()
        with (
            patch.object(kb_sharepoint.KnowledgeBaseIndexInfo, "filter_by_project_and_repo", return_value=[kb_index]),
            patch.object(kb_sharepoint, "_validate_project_change"),
            patch.object(kb_sharepoint.IndexInfo, "rotate_run_token") as rotate,
            pytest.raises(ExtendedHTTPException),
        ):
            self._call(kb_index, {"auth_type": "oauth_codemie"})

        rotate.assert_not_called()

    def test_full_reindex_missing_credentials_writes_no_token(self):
        from codemie.rest_api.routers.index import kb_sharepoint

        kb_index = self._kb_index()
        with (
            patch.object(kb_sharepoint.KnowledgeBaseIndexInfo, "filter_by_project_and_repo", return_value=[kb_index]),
            patch.object(kb_sharepoint, "_validate_project_change"),
            patch.object(kb_sharepoint.SettingsService, "get_sharepoint_creds", side_effect=ValueError("missing")),
            patch.object(kb_sharepoint.IndexInfo, "rotate_run_token") as rotate,
            pytest.raises(ValueError),
        ):
            self._call(kb_index)

        rotate.assert_not_called()


@patch('codemie.rest_api.routers.index.kb_atlassian.SettingsService.get_jira_creds')
@patch('codemie.rest_api.routers.index.kb_atlassian.JiraDatasourceProcessor')
@patch('codemie.rest_api.routers.index.kb_atlassian.KnowledgeBaseIndexInfo.filter_by_project_and_repo')
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_effective_guardrails")
@pytest.mark.asyncio
async def test_reindex_jira_uses_stored_setting_id_when_request_setting_id_is_none(
    mock_get_guardrails, mock_filter, mock_worker, mock_creds, auth_headers
):
    kb_index_mock = MagicMock()
    kb_index_mock.setting_id = "stored-jira-id"
    mock_filter.return_value = [kb_index_mock]
    mock_worker.return_value = MagicMock()
    mock_get_guardrails.return_value = []

    response = app_client.put(
        "/v1/index/knowledge_base/jira?full_reindex=true",
        json={"name": "test_index", "project_name": "test_project", "jql": "project=TEST", "description": ""},
        headers=auth_headers,
    )

    assert response.status_code == 200
    mock_creds.assert_called_once_with(
        user_id="test_user",
        project_name="test_project",
        setting_id="stored-jira-id",
    )


@patch('codemie.rest_api.routers.index.kb_atlassian.SettingsService.get_confluence_creds')
@patch('codemie.rest_api.routers.index.kb_atlassian.ConfluenceDatasourceProcessor')
@patch('codemie.rest_api.routers.index.kb_atlassian.KnowledgeBaseIndexInfo.filter_by_project_and_repo')
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_effective_guardrails")
@pytest.mark.asyncio
async def test_reindex_confluence_uses_stored_setting_id_when_request_setting_id_is_none(
    mock_get_guardrails, mock_filter, mock_worker, mock_creds, auth_headers
):
    kb_index_mock = MagicMock()
    kb_index_mock.setting_id = "stored-conf-id"
    mock_filter.return_value = [kb_index_mock]
    mock_worker.return_value = MagicMock()
    mock_get_guardrails.return_value = []

    response = app_client.put(
        "/v1/index/knowledge_base/confluence?full_reindex=true",
        json={"name": "test_index", "project_name": "test_project"},
        headers=auth_headers,
    )

    assert response.status_code == 200
    mock_creds.assert_called_once_with(
        user_id="test_user",
        project_name="test_project",
        setting_id="stored-conf-id",
    )


@patch('codemie.rest_api.routers.index.kb_atlassian.SettingsService.get_confluence_creds')
@patch('codemie.rest_api.routers.index.kb_atlassian.ConfluenceDatasourceProcessor')
@patch('codemie.rest_api.routers.index.kb_atlassian.KnowledgeBaseIndexInfo.filter_by_project_and_repo')
def test_update_confluence_persists_selected_embedding_model_with_full_reindex(
    mock_filter, mock_worker, mock_creds, auth_headers
):
    kb_index_mock = MagicMock()
    kb_index_mock.embeddings_model = "text-embedding-ada-002"
    mock_filter.return_value = [kb_index_mock]
    mock_worker.return_value = MagicMock()

    response = app_client.put(
        "/v1/index/knowledge_base/confluence?full_reindex=true",
        json={
            "name": "test_index",
            "project_name": "test_project",
            "embedding_model": "text-embedding-3-large",
        },
        headers=auth_headers,
    )

    assert response.status_code == 200
    kb_index_mock.update_index.assert_called_once()
    assert kb_index_mock.update_index.call_args.kwargs["embeddings_model"] == "text-embedding-3-large"


@patch('codemie.rest_api.routers.index.kb_atlassian.KnowledgeBaseIndexInfo.filter_by_project_and_repo')
def test_update_confluence_changed_embedding_model_without_full_reindex_is_rejected(mock_filter, auth_headers):
    kb_index_mock = MagicMock()
    kb_index_mock.embeddings_model = "text-embedding-ada-002"
    mock_filter.return_value = [kb_index_mock]

    response = app_client.put(
        "/v1/index/knowledge_base/confluence",
        json={
            "name": "test_index",
            "project_name": "test_project",
            "embedding_model": "text-embedding-3-large",
        },
        headers=auth_headers,
    )

    assert response.status_code == 422
    kb_index_mock.update_index.assert_not_called()


@patch('codemie.rest_api.routers.index.kb_atlassian.KnowledgeBaseIndexInfo.filter_by_project_and_repo')
def test_update_confluence_unchanged_embedding_model_without_full_reindex_is_accepted(mock_filter, auth_headers):
    kb_index_mock = MagicMock()
    kb_index_mock.embeddings_model = "text-embedding-3-large"
    mock_filter.return_value = [kb_index_mock]

    response = app_client.put(
        "/v1/index/knowledge_base/confluence",
        json={
            "name": "test_index",
            "project_name": "test_project",
            "embedding_model": "text-embedding-3-large",
        },
        headers=auth_headers,
    )

    assert response.status_code == 200


@patch('codemie.rest_api.routers.index._common.llm_service')
@patch('codemie.rest_api.routers.index.kb_atlassian.KnowledgeBaseIndexInfo.filter_by_project_and_repo')
def test_update_confluence_null_stored_model_is_compared_as_default(mock_filter, mock_llm_service, auth_headers):
    kb_index_mock = MagicMock()
    kb_index_mock.embeddings_model = None
    mock_filter.return_value = [kb_index_mock]
    mock_llm_service.default_embedding_model = "text-embedding-ada-002"
    body = {"name": "test_index", "project_name": "test_project"}

    same = app_client.put(
        "/v1/index/knowledge_base/confluence",
        json={**body, "embedding_model": "text-embedding-ada-002"},
        headers=auth_headers,
    )
    different = app_client.put(
        "/v1/index/knowledge_base/confluence",
        json={**body, "embedding_model": "text-embedding-3-large"},
        headers=auth_headers,
    )

    assert same.status_code == 200
    assert different.status_code == 422


@patch('codemie.rest_api.routers.index.kb_atlassian.KnowledgeBaseIndexInfo.filter_by_project_and_repo')
def test_update_confluence_omitting_embedding_model_leaves_value_unchanged(mock_filter, auth_headers):
    kb_index_mock = MagicMock()
    mock_filter.return_value = [kb_index_mock]

    response = app_client.put(
        "/v1/index/knowledge_base/confluence",
        json={"name": "test_index", "project_name": "test_project"},
        headers=auth_headers,
    )

    assert response.status_code == 200
    kb_index_mock.update_index.assert_not_called()


@patch('codemie.rest_api.routers.index.kb_atlassian.KnowledgeBaseIndexInfo.filter_by_project_and_repo')
def test_update_confluence_empty_embedding_model_is_treated_as_absent(mock_filter, auth_headers):
    kb_index_mock = MagicMock()
    mock_filter.return_value = [kb_index_mock]

    response = app_client.put(
        "/v1/index/knowledge_base/confluence",
        json={"name": "test_index", "project_name": "test_project", "embedding_model": ""},
        headers=auth_headers,
    )

    assert response.status_code == 200
    kb_index_mock.update_index.assert_not_called()


@patch('codemie.rest_api.routers.index.kb_atlassian.SettingsService.get_xray_creds')
@patch('codemie.rest_api.routers.index.kb_atlassian.XrayDatasourceProcessor')
@patch('codemie.rest_api.routers.index.kb_atlassian.KnowledgeBaseIndexInfo.filter_by_project_and_repo')
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_effective_guardrails")
@pytest.mark.asyncio
async def test_reindex_xray_uses_stored_setting_id_when_request_setting_id_is_none(
    mock_get_guardrails, mock_filter, mock_worker, mock_creds, auth_headers
):
    kb_index_mock = MagicMock()
    kb_index_mock.setting_id = "stored-xray-id"
    mock_filter.return_value = [kb_index_mock]
    mock_worker.return_value = MagicMock()
    mock_get_guardrails.return_value = []

    response = app_client.put(
        "/v1/index/knowledge_base/xray?full_reindex=true",
        json={"name": "test_index", "project_name": "test_project", "jql": "project=TEST"},
        headers=auth_headers,
    )

    assert response.status_code == 200
    mock_creds.assert_called_once_with(
        user_id="test_user",
        project_name="test_project",
        setting_id="stored-xray-id",
    )


@patch('codemie.rest_api.routers.index.kb_azure_devops.SettingsService.get_azure_devops_creds')
@patch('codemie.rest_api.routers.index.kb_azure_devops.AzureDevOpsWikiDatasourceProcessor')
@patch('codemie.rest_api.routers.index.kb_azure_devops.KnowledgeBaseIndexInfo.filter_by_project_and_repo')
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_effective_guardrails")
@pytest.mark.asyncio
async def test_reindex_azure_devops_wiki_uses_stored_setting_id_when_request_setting_id_is_none(
    mock_get_guardrails, mock_filter, mock_worker, mock_creds, auth_headers
):
    kb_index_mock = MagicMock()
    kb_index_mock.setting_id = "stored-ado-id"
    mock_filter.return_value = [kb_index_mock]
    mock_worker.return_value = MagicMock()
    mock_get_guardrails.return_value = []

    response = app_client.put(
        "/v1/index/knowledge_base/azure_devops_wiki?full_reindex=true",
        json={"name": "test_index", "project_name": "test_project"},
        headers=auth_headers,
    )

    assert response.status_code == 200
    mock_creds.assert_called_once_with(
        user_id="test_user",
        project_name="test_project",
        setting_id="stored-ado-id",
    )


@patch('codemie.rest_api.routers.index.kb_azure_devops.SettingsService.get_azure_devops_creds')
@patch('codemie.rest_api.routers.index.kb_azure_devops.AzureDevOpsWorkItemDatasourceProcessor')
@patch('codemie.rest_api.routers.index.kb_azure_devops.KnowledgeBaseIndexInfo.filter_by_project_and_repo')
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_effective_guardrails")
@pytest.mark.asyncio
async def test_reindex_azure_devops_work_item_uses_stored_setting_id_when_request_setting_id_is_none(
    mock_get_guardrails, mock_filter, mock_worker, mock_creds, auth_headers
):
    kb_index_mock = MagicMock()
    kb_index_mock.setting_id = "stored-ado-wi-id"
    mock_filter.return_value = [kb_index_mock]
    mock_worker.return_value = MagicMock()
    mock_get_guardrails.return_value = []

    response = app_client.put(
        "/v1/index/knowledge_base/azure_devops_work_item?full_reindex=true",
        json={"name": "test_index", "project_name": "test_project"},
        headers=auth_headers,
    )

    assert response.status_code == 200
    mock_creds.assert_called_once_with(
        user_id="test_user",
        project_name="test_project",
        setting_id="stored-ado-wi-id",
    )


@patch('codemie.rest_api.routers.index.kb_atlassian.SettingsService.get_jira_creds')
@patch('codemie.rest_api.routers.index.kb_atlassian.JiraDatasourceProcessor')
@patch('codemie.rest_api.routers.index.kb_atlassian.KnowledgeBaseIndexInfo.filter_by_project_and_repo')
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_effective_guardrails")
@pytest.mark.asyncio
async def test_reindex_jira_explicit_setting_id_takes_precedence_over_stored(
    mock_get_guardrails, mock_filter, mock_worker, mock_creds, auth_headers
):
    kb_index_mock = MagicMock()
    kb_index_mock.setting_id = "stored-id"
    mock_filter.return_value = [kb_index_mock]
    mock_worker.return_value = MagicMock()
    mock_get_guardrails.return_value = []

    response = app_client.put(
        "/v1/index/knowledge_base/jira?full_reindex=true",
        json={
            "name": "test_index",
            "project_name": "test_project",
            "jql": "project=TEST",
            "description": "",
            "setting_id": "explicit-id",
        },
        headers=auth_headers,
    )

    assert response.status_code == 200
    mock_creds.assert_called_once_with(
        user_id="test_user",
        project_name="test_project",
        setting_id="explicit-id",
    )


# ---------------------------------------------------------------------------
# Azure DevOps Work Item PUT endpoint — wiql_query fallback logic
# ---------------------------------------------------------------------------

_ADO_WORK_ITEM_PUT_URL = "/v1/index/knowledge_base/azure_devops_work_item"
_ADO_UPDATE_REQUEST = {
    "name": "work-item-ds",
    "project_name": "test-project",
    "wiql_query": "",
}
_STORED_WIQL = "SELECT [System.Id] FROM WorkItems WHERE [System.State] = 'Active'"
_DEFAULT_WIQL = "SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project"


def _make_kb_index(wiql_query: str) -> MagicMock:
    kb = MagicMock()
    kb.azure_devops_work_item = MagicMock()
    kb.azure_devops_work_item.wiql_query = wiql_query
    kb.project_space_visible = False
    return kb


@patch("codemie.rest_api.routers.index.kb_azure_devops.AzureDevOpsWorkItemDatasourceProcessor")
@patch("codemie.rest_api.routers.index.kb_azure_devops.SettingsService.get_azure_devops_creds")
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_effective_guardrails")
@patch("codemie.rest_api.routers.index.kb_azure_devops.KnowledgeBaseIndexInfo.filter_by_project_and_repo")
@pytest.mark.asyncio
async def test_put_reindex_uses_stored_wiql_when_request_is_empty(
    mock_filter, mock_guardrails, mock_creds, mock_processor_cls, auth_headers
):
    kb_index = _make_kb_index(_STORED_WIQL)
    mock_filter.return_value = [kb_index]
    mock_guardrails.return_value = []

    mock_processor = MagicMock()
    mock_processor.started_message = "Indexing started"
    mock_processor_cls.return_value = mock_processor

    response = app_client.put(
        f"{_ADO_WORK_ITEM_PUT_URL}?full_reindex=true",
        json=_ADO_UPDATE_REQUEST,
        headers={**auth_headers, "X-Request-ID": "test-uuid"},
    )

    assert response.status_code == 200
    _, kwargs = mock_processor_cls.call_args
    assert kwargs["wiql_query"] == _STORED_WIQL


@patch("codemie.rest_api.routers.index.kb_azure_devops.AzureDevOpsWorkItemDatasourceProcessor")
@patch("codemie.rest_api.routers.index.kb_azure_devops.SettingsService.get_azure_devops_creds")
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_effective_guardrails")
@patch("codemie.rest_api.routers.index.kb_azure_devops.KnowledgeBaseIndexInfo.filter_by_project_and_repo")
@pytest.mark.asyncio
async def test_put_reindex_uses_request_wiql_when_provided(
    mock_filter, mock_guardrails, mock_creds, mock_processor_cls, auth_headers
):
    kb_index = _make_kb_index(_STORED_WIQL)
    mock_filter.return_value = [kb_index]
    mock_guardrails.return_value = []

    mock_processor = MagicMock()
    mock_processor.started_message = "Indexing started"
    mock_processor_cls.return_value = mock_processor

    custom_wiql = "SELECT [System.Id] FROM WorkItems WHERE [System.AreaPath] = 'Team'"
    request_with_custom_wiql = {**_ADO_UPDATE_REQUEST, "wiql_query": custom_wiql}

    response = app_client.put(
        f"{_ADO_WORK_ITEM_PUT_URL}?full_reindex=true",
        json=request_with_custom_wiql,
        headers={**auth_headers, "X-Request-ID": "test-uuid"},
    )

    assert response.status_code == 200
    _, kwargs = mock_processor_cls.call_args
    assert kwargs["wiql_query"] == custom_wiql


@patch("codemie.rest_api.routers.index.kb_azure_devops.AzureDevOpsWorkItemDatasourceProcessor")
@patch("codemie.rest_api.routers.index.kb_azure_devops.SettingsService.get_azure_devops_creds")
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_effective_guardrails")
@patch("codemie.rest_api.routers.index.kb_azure_devops.KnowledgeBaseIndexInfo.filter_by_project_and_repo")
@pytest.mark.asyncio
async def test_put_reindex_uses_none_when_no_stored_wiql(
    mock_filter, mock_guardrails, mock_creds, mock_processor_cls, auth_headers
):
    kb_index = MagicMock()
    kb_index.azure_devops_work_item = None
    kb_index.project_space_visible = False
    mock_filter.return_value = [kb_index]
    mock_guardrails.return_value = []

    mock_processor = MagicMock()
    mock_processor.started_message = "Indexing started"
    mock_processor_cls.return_value = mock_processor

    response = app_client.put(
        f"{_ADO_WORK_ITEM_PUT_URL}?full_reindex=true",
        json=_ADO_UPDATE_REQUEST,
        headers={**auth_headers, "X-Request-ID": "test-uuid"},
    )

    assert response.status_code == 200
    _, kwargs = mock_processor_cls.call_args
    # None — processor's own default will apply
    assert kwargs["wiql_query"] is None


# ---------------------------------------------------------------------------
# Constants shared by file-datasource tests
# ---------------------------------------------------------------------------

_FILE_DS_NAME = "file-ds"
_FILE_DS_PROJECT = "test_project"
_FILE_DS_DESCRIPTION = "test description"
_FILE_POST_URL = "/v1/index/knowledge_base/file"
_FILE_PUT_URL = "/v1/index/knowledge_base/file"


# ---------------------------------------------------------------------------
# Tests for POST /index/knowledge_base/file
# ---------------------------------------------------------------------------


@patch('codemie.rest_api.routers.index.kb_files._kb_demo_user_check')
@patch('codemie.rest_api.routers.index.kb_files._index_unique_check')
@patch('codemie.rest_api.routers.index.kb_files.FileRepositoryFactory.get_current_repository')
@patch('codemie.rest_api.routers.index.kb_files.FileDatasourceProcessor')
def test_post_file_datasource_success(
    mock_processor_cls, mock_file_repo_factory, mock_unique_check, mock_demo_check, auth_headers
):
    """Happy path: files uploaded, processor scheduled, 200 with started message."""
    mock_file_object = MagicMock()
    mock_file_object.name = "uploaded_test.txt"
    mock_file_object.owner = "test_user"
    mock_file_repo_factory.return_value.write_file.return_value = mock_file_object

    mock_processor = MagicMock()
    mock_processor.started_message = f"Indexing of {_FILE_DS_NAME} has started in the background"
    mock_processor_cls.return_value = mock_processor

    response = app_client.post(
        _FILE_POST_URL,
        params={"name": _FILE_DS_NAME, "project_name": _FILE_DS_PROJECT, "description": _FILE_DS_DESCRIPTION},
        files=[("files", ("test.txt", b"hello world", "text/plain"))],
        headers=auth_headers,
    )

    assert response.status_code == 200
    assert response.json() == {"message": f"Indexing of {_FILE_DS_NAME} has started in the background"}
    mock_unique_check.assert_called_once_with(_FILE_DS_PROJECT, _FILE_DS_NAME)
    mock_processor.schedule.assert_called_once()


@patch('codemie.rest_api.routers.index.kb_files._index_unique_check')
def test_post_file_datasource_duplicate_raises_409(mock_unique_check, auth_headers):
    """_index_unique_check raises 409 when the datasource already exists."""
    mock_unique_check.side_effect = ExtendedHTTPException(
        code=status.HTTP_409_CONFLICT,
        message="Index already exists",
        details=f"An index with name '{_FILE_DS_NAME}' already exists.",
        help="Choose a different name.",
    )

    response = app_client.post(
        _FILE_POST_URL,
        params={"name": _FILE_DS_NAME, "project_name": _FILE_DS_PROJECT, "description": _FILE_DS_DESCRIPTION},
        files=[("files", ("test.txt", b"hello", "text/plain"))],
        headers=auth_headers,
    )

    assert response.status_code == 409
    assert response.json()['error']['message'] == "Index already exists"


@patch('codemie.rest_api.routers.index.kb_files._kb_demo_user_check')
@patch('codemie.rest_api.routers.index.kb_files._index_unique_check')
def test_post_file_datasource_demo_user_blocked_raises_403(mock_unique_check, mock_demo_check, auth_headers):
    """_kb_demo_user_check raises 403 for demo users who reached the repository limit."""
    mock_demo_check.side_effect = ExtendedHTTPException(
        code=status.HTTP_403_FORBIDDEN,
        message="Repository limit reached",
        details="Demo users can index only one repository.",
        help="Upgrade your account.",
    )

    response = app_client.post(
        _FILE_POST_URL,
        params={"name": _FILE_DS_NAME, "project_name": _FILE_DS_PROJECT, "description": _FILE_DS_DESCRIPTION},
        files=[("files", ("test.txt", b"hello", "text/plain"))],
        headers=auth_headers,
    )

    assert response.status_code == 403
    assert response.json()['error']['message'] == "Repository limit reached"


@patch('codemie.rest_api.routers.index.kb_files._kb_demo_user_check')
@patch('codemie.rest_api.routers.index.kb_files._index_unique_check')
def test_post_file_datasource_invalid_guardrail_assignments_raises_400(
    mock_unique_check, mock_demo_check, auth_headers
):
    """Invalid JSON in guardrail_assignments query param → 400 response."""
    response = app_client.post(
        _FILE_POST_URL,
        params={
            "name": _FILE_DS_NAME,
            "project_name": _FILE_DS_PROJECT,
            "description": _FILE_DS_DESCRIPTION,
            "guardrail_assignments": "not-valid-json",
        },
        files=[("files", ("test.txt", b"hello", "text/plain"))],
        headers=auth_headers,
    )

    assert response.status_code == 400
    assert response.json()['error']['message'] == "Invalid guardrail_assignments parameter"


@patch('codemie.rest_api.routers.index.kb_files._kb_demo_user_check')
@patch('codemie.rest_api.routers.index.kb_files._index_unique_check')
@patch('codemie.rest_api.routers.index.kb_files.FileRepositoryFactory.get_current_repository')
@patch('codemie.rest_api.routers.index.kb_files.FileDatasourceProcessor')
def test_post_file_datasource_multiple_files_all_forwarded(
    mock_processor_cls, mock_file_repo_factory, mock_unique_check, mock_demo_check, auth_headers
):
    """Multiple files are all uploaded and forwarded to the processor via process_files_batch."""
    written_objects = {}

    def fake_write_file(name, mime_type, owner, content):
        obj = MagicMock()
        obj.name = name
        obj.owner = owner
        written_objects[name] = obj
        return obj

    mock_file_repo_factory.return_value.write_file.side_effect = fake_write_file

    mock_processor = MagicMock()
    mock_processor.started_message = f"Indexing of {_FILE_DS_NAME} has started in the background"
    mock_processor_cls.return_value = mock_processor

    response = app_client.post(
        _FILE_POST_URL,
        params={"name": _FILE_DS_NAME, "project_name": _FILE_DS_PROJECT, "description": _FILE_DS_DESCRIPTION},
        files=[
            ("files", ("a.txt", b"file a", "text/plain")),
            ("files", ("b.txt", b"file b", "text/plain")),
            ("files", ("c.txt", b"file c", "text/plain")),
        ],
        headers=auth_headers,
    )

    assert response.status_code == 200
    _, kwargs = mock_processor_cls.call_args
    assert kwargs["uploaded_files"] == ["a.txt", "b.txt", "c.txt"]
    assert len(kwargs["files_paths"]) == 3


@patch('codemie.rest_api.routers.index.kb_files._kb_demo_user_check')
@patch('codemie.rest_api.routers.index.kb_files._index_unique_check')
@patch('codemie.rest_api.routers.index.kb_files.FileDatasourceService.process_files_batch')
def test_post_file_datasource_zip_extraction_error_raises_422(
    mock_process_batch, mock_unique_check, mock_demo_check, auth_headers
):
    """A ZipExtractionError from process_files_batch still surfaces as HTTP 422."""
    mock_process_batch.side_effect = ZipExtractionError(
        message="ZIP archive contained no extractable files",
        detail="The archive was empty.",
        help_text="Ensure the archive contains at least one supported file and try again.",
    )

    response = app_client.post(
        _FILE_POST_URL,
        params={"name": _FILE_DS_NAME, "project_name": _FILE_DS_PROJECT, "description": _FILE_DS_DESCRIPTION},
        files=[("files", ("empty.zip", b"PK\x05\x06" + b"\x00" * 18, "application/zip"))],
        headers=auth_headers,
    )

    assert response.status_code == 422
    assert response.json()['error']['message'] == "ZIP archive contained no extractable files"


# ---------------------------------------------------------------------------
# Tests for PUT /index/knowledge_base/file
# ---------------------------------------------------------------------------


@patch('codemie.rest_api.routers.index.kb_files.UpdateFileDatasourceUseCase')
def test_put_file_datasource_metadata_only_returns_edit_successful(mock_use_case_cls, auth_headers):
    """No file changes: use case returns 'Edit successful'."""
    mock_use_case_cls.return_value.execute.return_value = BaseResponse(message="Edit successful")

    response = app_client.put(
        _FILE_PUT_URL,
        params={"name": _FILE_DS_NAME, "project_name": _FILE_DS_PROJECT},
        headers=auth_headers,
    )

    assert response.status_code == 200
    assert response.json() == {"message": "Edit successful"}
    mock_use_case_cls.return_value.execute.assert_called_once()


@patch('codemie.rest_api.routers.index.kb_files.UpdateFileDatasourceUseCase')
def test_put_file_datasource_file_changes_returns_started_message(mock_use_case_cls, auth_headers):
    """File changes present: use case returns the processor started message."""
    started_msg = f"Indexing of {_FILE_DS_NAME} has started in the background"
    mock_use_case_cls.return_value.execute.return_value = BaseResponse(message=started_msg)

    response = app_client.put(
        _FILE_PUT_URL,
        params={"name": _FILE_DS_NAME, "project_name": _FILE_DS_PROJECT},
        files=[("files", ("new.txt", b"new content", "text/plain"))],
        headers=auth_headers,
    )

    assert response.status_code == 200
    assert response.json() == {"message": started_msg}


@patch('codemie.rest_api.routers.index.kb_files.UpdateFileDatasourceUseCase')
def test_put_file_datasource_not_found_returns_404(mock_use_case_cls, auth_headers):
    """Index not found: use case raises 404 and the handler returns 404."""
    mock_use_case_cls.return_value.execute.side_effect = ExtendedHTTPException(
        code=status.HTTP_404_NOT_FOUND,
        message="Index not found",
        details="The index could not be found.",
        help="Verify the index name.",
    )

    response = app_client.put(
        _FILE_PUT_URL,
        params={"name": _FILE_DS_NAME, "project_name": _FILE_DS_PROJECT},
        headers=auth_headers,
    )

    assert response.status_code == 404
    assert response.json()['error']['message'] == "Index not found"


@patch('codemie.rest_api.routers.index.kb_files.UpdateFileDatasourceUseCase')
def test_put_file_datasource_blocked_while_indexing_returns_409(mock_use_case_cls, auth_headers):
    """Indexing in progress: use case raises 409 and the handler returns 409."""
    mock_use_case_cls.return_value.execute.side_effect = ExtendedHTTPException(
        code=status.HTTP_409_CONFLICT,
        message="Indexing or fetching is in progress.",
        details="Updates are not allowed while indexing is in progress.",
        help="Retry once indexing has finished.",
    )

    response = app_client.put(
        _FILE_PUT_URL,
        params={"name": _FILE_DS_NAME, "project_name": _FILE_DS_PROJECT},
        headers=auth_headers,
    )

    assert response.status_code == 409
    assert response.json()['error']['message'] == "Indexing or fetching is in progress."


# ===================== _update_datasource_scheduler timezone tests =====================


@patch("codemie.service.settings.scheduler_settings_service.SchedulerSettingsService.handle_schedule")
def test_update_datasource_scheduler_passes_timezone(mock_handle):
    from codemie.rest_api.routers.index._common import _update_datasource_scheduler
    from codemie.rest_api.models.index import IndexInfo

    index_info = MagicMock(spec=IndexInfo)
    index_info.project_name = "proj"
    index_info.id = "abc-123"
    index_info.repo_name = "my-repo"

    _update_datasource_scheduler("user-1", index_info, "0 9 * * *", timezone="America/New_York")

    mock_handle.assert_called_once()
    _, kwargs = mock_handle.call_args
    assert kwargs["timezone"] == "America/New_York"


@patch("codemie.service.settings.scheduler_settings_service.SchedulerSettingsService.handle_schedule")
def test_update_datasource_scheduler_no_timezone_passes_none(mock_handle):
    from codemie.rest_api.routers.index._common import _update_datasource_scheduler
    from codemie.rest_api.models.index import IndexInfo

    index_info = MagicMock(spec=IndexInfo)
    index_info.project_name = "proj"
    index_info.id = "abc-123"
    index_info.repo_name = "my-repo"

    _update_datasource_scheduler("user-1", index_info, "0 9 * * *")

    mock_handle.assert_called_once()
    _, kwargs = mock_handle.call_args
    assert kwargs["timezone"] is None


@pytest.mark.parametrize("shared,expected_type", [(True, "PROJECT"), (False, "USER")])
@patch("codemie.service.settings.scheduler_settings_service.SchedulerSettingsService.handle_schedule")
def test_update_datasource_scheduler_passes_setting_type_from_sharing(mock_handle, shared, expected_type):
    from codemie.rest_api.models.settings import SettingType
    from codemie.rest_api.routers.index._common import _update_datasource_scheduler
    from codemie.rest_api.models.index import IndexInfo

    index_info = MagicMock(spec=IndexInfo)
    index_info.project_name = "proj"
    index_info.id = "abc-123"
    index_info.repo_name = "my-repo"
    index_info.project_space_visible = shared

    _update_datasource_scheduler("user-1", index_info, "0 9 * * *")

    _, kwargs = mock_handle.call_args
    assert kwargs["setting_type"] == SettingType[expected_type]
    assert kwargs["project_name"] == "proj"


@pytest.fixture
def mock_jira_request_with_custom_fields():
    return IndexKnowledgeBaseJIRARequest(
        project_name="test_project",
        name="test_index",
        description="test_description",
        project_space_visible=True,
        jql="test_jql",
        custom_fields=["customfield_10001"],
    )


@patch('codemie.rest_api.routers.index.kb_atlassian._index_unique_check')
@patch('codemie.rest_api.routers.index.kb_atlassian.SettingsService.get_jira_creds')
@patch('codemie.rest_api.routers.index.kb_atlassian.JiraDatasourceProcessor')
@pytest.mark.asyncio
async def test_create_jira_forwards_custom_fields(
    mock_worker, mock_creds, mock_unique_check, mock_jira_request_with_custom_fields, auth_headers
):
    """Dropping the kwarg would index a datasource without the configured fields, still returning 200."""
    mock_worker.return_value = MagicMock(started_message="OK")
    mock_unique_check.return_value = True

    response = app_client.post(
        "/v1/index/knowledge_base/jira",
        json=mock_jira_request_with_custom_fields.dict(),
        headers=auth_headers,
    )

    assert response.status_code == 200
    assert mock_worker.call_args.kwargs["custom_fields"] == ["customfield_10001"]
    mock_worker.return_value.check_jira_query.assert_called_once()
    assert mock_worker.return_value.check_jira_query.call_args.kwargs["custom_fields"] == ["customfield_10001"]


@patch('codemie.rest_api.routers.index.kb_atlassian.SettingsService.get_jira_creds')
@patch('codemie.rest_api.routers.index.kb_atlassian.JiraDatasourceProcessor')
@patch('codemie.rest_api.routers.index.kb_atlassian.KnowledgeBaseIndexInfo.filter_by_project_and_repo')
@pytest.mark.asyncio
async def test_update_jira_validates_and_persists_custom_fields(
    mock_filter, mock_worker, mock_creds, mock_jira_request_with_custom_fields, auth_headers
):
    """The edit flow must validate strictly, as the create flow does, before persisting."""
    kb_index = MagicMock()
    mock_filter.return_value = [kb_index]

    response = app_client.put(
        "/v1/index/knowledge_base/jira",
        json=mock_jira_request_with_custom_fields.dict(),
        headers=auth_headers,
    )

    assert response.status_code == 200
    assert mock_worker.check_jira_query.call_args.kwargs["custom_fields"] == ["customfield_10001"]
    assert kb_index.update_index.call_args.kwargs["custom_fields"] == ["customfield_10001"]


@patch('codemie.rest_api.routers.index.kb_atlassian.SettingsService.get_jira_creds')
@patch('codemie.rest_api.routers.index.kb_atlassian.JiraDatasourceProcessor')
@patch('codemie.rest_api.routers.index.kb_atlassian.KnowledgeBaseIndexInfo.filter_by_project_and_repo')
@pytest.mark.asyncio
async def test_update_jira_rejects_unknown_custom_field(
    mock_filter, mock_worker, mock_creds, mock_jira_request_with_custom_fields, auth_headers
):
    kb_index = MagicMock()
    mock_filter.return_value = [kb_index]
    mock_worker.check_jira_query.side_effect = InvalidCustomFieldException(["No Such Field"])

    response = app_client.put(
        "/v1/index/knowledge_base/jira",
        json=mock_jira_request_with_custom_fields.dict(),
        headers=auth_headers,
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert "No Such Field" in response.text
    kb_index.update_index.assert_not_called()


@patch('codemie.rest_api.routers.index.queries.SettingsService.get_jira_creds')
@patch('codemie.rest_api.routers.index.queries.JiraDatasourceProcessor.get_available_fields')
@pytest.mark.asyncio
async def test_get_jira_fields_returns_serialized_list(mock_fields, mock_creds, auth_headers):
    mock_fields.return_value = [
        {"id": "customfield_10001", "name": "Story Points", "custom": True, "type": "number"},
        {"id": "labels", "name": "Labels", "custom": False, "type": None},
    ]

    response = app_client.get(
        "/v1/index/jira/fields?project_name=test_project&setting_id=setting-1", headers=auth_headers
    )

    assert response.status_code == 200
    assert response.json() == [
        {"id": "customfield_10001", "name": "Story Points", "custom": True, "type": "number"},
        {"id": "labels", "name": "Labels", "custom": False, "type": None},
    ]
    assert mock_creds.call_args.kwargs["setting_id"] == "setting-1"
    assert mock_creds.call_args.kwargs["project_name"] == "test_project"


@patch('codemie.rest_api.routers.index.queries.SettingsService.get_jira_creds')
@patch('codemie.rest_api.routers.index.queries.JiraDatasourceProcessor.get_available_fields')
@pytest.mark.asyncio
async def test_get_jira_fields_unreachable_instance_returns_422(mock_fields, mock_creds, auth_headers):
    """The VPN-specific branch must survive; without it the generic fallback hides the cause."""
    mock_fields.side_effect = ConnectionException(datasource_type="Jira", error_details="timed out")

    response = app_client.get("/v1/index/jira/fields?project_name=test_project", headers=auth_headers)

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert "VPN" in response.text


CREDENTIAL_OWNERS = pytest.param("test_user", id="owner"), pytest.param("other_user", id="project_member")


def _credential_row(owner_id: str) -> IndexInfo:
    return IndexInfo(
        id="cred-1",
        project_name="demo",
        repo_name="sp",
        index_type="knowledge_base_sharepoint",
        full_name="cred-1-demo-sp",
        created_by={"id": owner_id, "username": owner_id, "name": owner_id},
        processed_files=[],
        sharepoint=SharePointIndexInfo(
            site_url="https://t.sharepoint.com/sites/s",
            auth_type="oauth_codemie",
            oauth_client_id="c",
            access_token="tok",
            expires_at=123,
        ),
        provider_fields=IndexInfoProviderFields(
            provider_id="prov",
            toolkit_id="tk",
            base_params={"otp": "param", "datasource_id": "d"},
            otp="secret",
        ),
    )


def _plain_row(owner_id: str) -> IndexInfo:
    return IndexInfo(
        id="plain-1",
        project_name="demo",
        repo_name="plain",
        index_type="code",
        full_name="plain-1-demo-plain",
        created_by={"id": owner_id, "username": owner_id, "name": owner_id},
        processed_files=[],
        sharepoint=None,
        provider_fields=None,
    )


def _assert_sharepoint_stripped(item: dict) -> None:
    for key in RESPONSE_WITHHELD_FIELDS["sharepoint"]:
        assert key not in item["sharepoint"]
    assert item["sharepoint"]["site_url"] == "https://t.sharepoint.com/sites/s"
    assert item["sharepoint"]["auth_type"] == "oauth_codemie"
    assert item["sharepoint"]["oauth_client_id"] == "c"


def _assert_provider_fields_stripped(item: dict) -> None:
    for key in RESPONSE_WITHHELD_FIELDS["provider_fields"]:
        assert key not in item["provider_fields"]
    assert item["provider_fields"]["provider_id"] == "prov"
    assert item["provider_fields"]["base_params"] == {"otp": "param", "datasource_id": "d"}


def _assert_source_untouched(row: IndexInfo) -> None:
    assert row.sharepoint.access_token == "tok"
    assert row.sharepoint.expires_at == 123
    assert row.provider_fields.otp == "secret"


@pytest.mark.parametrize("owner_id", CREDENTIAL_OWNERS)
@patch(
    "codemie.service.settings.scheduler_settings_service.SchedulerSettingsService.get_scheduler_settings_for_datasources",
    return_value={},
)
@patch("codemie.rest_api.routers.index.queries.GuardrailService.get_entity_guardrail_assignments", return_value=[])
@patch("codemie.rest_api.routers.index.queries.Ability")
@patch("codemie.rest_api.routers.index.queries._validate_remote_entities_and_raise")
@patch("codemie.rest_api.routers.index.queries._get_index_by_id_or_raise")
def test_get_index_info_strips_credentials(
    mock_get_index, _mock_validate, mock_ability, _mock_guardrails, _mock_scheduler, owner_id, auth_headers
):
    row = _credential_row(owner_id)
    mock_get_index.return_value = row
    mock_ability.return_value.can.return_value = True
    mock_ability.return_value.list.return_value = []

    response = client.get("/v1/index/cred-1", headers=auth_headers)

    assert response.status_code == 200
    body = response.json()
    _assert_sharepoint_stripped(body)
    _assert_provider_fields_stripped(body)
    _assert_source_untouched(row)


LIST_PAGINATION = {"page": 0, "per_page": 10, "total": 2, "pages": 1}


@pytest.mark.parametrize("owner_id", CREDENTIAL_OWNERS)
@patch("codemie.rest_api.routers.index.queries.IndexStatusService.get_index_info_list")
def test_index_list_strips_credentials(mock_list, owner_id, auth_headers):
    row = _credential_row(owner_id)
    mock_list.return_value = {
        "data": [IndexListItem(**row.model_dump()), IndexListItem(**_plain_row(owner_id).model_dump())],
        "pagination": LIST_PAGINATION,
    }

    response = client.get("/v1/index", headers=auth_headers)

    assert response.status_code == 200
    body = response.json()
    assert body["pagination"] == LIST_PAGINATION
    item, plain = body["data"]
    _assert_sharepoint_stripped(item)
    assert "provider_fields" not in item
    assert plain["sharepoint"] is None
    assert "provider_fields" not in plain
    _assert_source_untouched(row)


@pytest.mark.parametrize("owner_id", CREDENTIAL_OWNERS)
@patch("codemie.rest_api.routers.index.queries.IndexStatusService.get_index_info_list")
def test_index_list_full_response_strips_credentials(mock_list, owner_id, auth_headers):
    row = _credential_row(owner_id)
    mock_list.return_value = {"data": [row, _plain_row(owner_id)], "pagination": LIST_PAGINATION}

    response = client.get("/v1/index?full_response=true", headers=auth_headers)

    assert response.status_code == 200
    item, plain = response.json()["data"]
    _assert_sharepoint_stripped(item)
    _assert_provider_fields_stripped(item)
    assert plain["sharepoint"] is None
    assert plain["provider_fields"] is None
    _assert_source_untouched(row)


@pytest.mark.parametrize("owner_id", CREDENTIAL_OWNERS)
@patch("codemie.rest_api.routers.index.queries.KnowledgeBaseIndexInfo.get_all")
@patch("codemie.rest_api.routers.index.queries.KnowledgeBaseIndexInfo.filter_by_names_or_user")
def test_knowledge_bases_strips_credentials(mock_filter, mock_get_all, owner_id, auth_headers):
    sharepoint_row = _credential_row(owner_id)
    sharepoint_row.provider_fields = None
    provider_row = _credential_row(owner_id)
    provider_row.id = "prov-1"
    provider_row.sharepoint = None
    rows = [sharepoint_row, provider_row, _plain_row(owner_id)]
    mock_get_all.return_value = rows
    mock_filter.return_value = rows

    response = client.get("/v1/knowledge_bases", headers=auth_headers)

    assert response.status_code == 200
    sharepoint_item, provider_item, plain = response.json()
    _assert_sharepoint_stripped(sharepoint_item)
    assert sharepoint_item["provider_fields"] is None
    _assert_provider_fields_stripped(provider_item)
    assert provider_item["sharepoint"] is None
    assert plain["sharepoint"] is None
    assert plain["provider_fields"] is None
    assert sharepoint_row.sharepoint.access_token == "tok"
    assert sharepoint_row.sharepoint.expires_at == 123
    assert provider_row.provider_fields.otp == "secret"


KNOWLEDGE_BASE_ROLES = (
    pytest.param({"is_admin": True}, True, id="admin"),
    pytest.param({"is_maintainer": True}, True, id="maintainer"),
    pytest.param({}, False, id="user"),
)


@pytest.mark.parametrize(("role", "lists_all"), KNOWLEDGE_BASE_ROLES)
@patch("codemie.rest_api.security.user.config.ENV", "production")
@patch("codemie.rest_api.routers.index.queries.KnowledgeBaseIndexInfo.get_all")
@patch("codemie.rest_api.routers.index.queries.KnowledgeBaseIndexInfo.filter_by_names_or_user")
def test_knowledge_bases_strips_credentials_for_every_role(mock_filter, mock_get_all, role, lists_all):
    user = User(id="test_user", username="test_user", name="test_user", **role)

    def mock_authenticate(request: Request = None):
        if request:
            request.state.user = user
        return user

    row = _credential_row("other_user")
    mock_get_all.return_value = [row]
    mock_filter.return_value = [row]
    client.app.dependency_overrides[authenticate] = mock_authenticate
    try:
        response = client.get("/v1/knowledge_bases", headers={"user-id": user.id})
    finally:
        client.app.dependency_overrides = {}

    assert response.status_code == 200
    (item,) = response.json()
    _assert_sharepoint_stripped(item)
    _assert_provider_fields_stripped(item)
    _assert_source_untouched(row)
    assert mock_get_all.called is lists_all
    assert mock_filter.called is not lists_all


def test_knowledge_bases_schema_does_not_advertise_withheld_fields():
    response_schema = app_for_client.openapi()["paths"]["/v1/knowledge_bases"]["get"]["responses"]["200"]

    assert "IndexInfo" not in str(response_schema)


# ---------------------------------------------------------------------------
# ZIP uploads holding unsupported entries: POST and PUT /index/knowledge_base/file
# ---------------------------------------------------------------------------


def _zip_bytes(*members: tuple[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in members:
            zf.writestr(name, content)
    return buf.getvalue()


def _write_file_stub(name, **kwargs):
    stored = MagicMock()
    stored.name = name
    stored.owner = "test_user"
    return stored


_ZIP_REJECTION_MESSAGE = "ZIP archive contains unsupported files"
_FILE_REPO_FACTORY = "codemie.service.datasource.file_datasource_service.FileRepositoryFactory.get_current_repository"


@pytest.fixture
def post_zip_env():
    """Real service and real ZIP parsing; only storage, the processor and the unique/demo checks are mocked."""
    with (
        patch('codemie.rest_api.routers.index.kb_files._kb_demo_user_check'),
        patch('codemie.rest_api.routers.index.kb_files._index_unique_check'),
        patch(_FILE_REPO_FACTORY) as repo_factory,
        patch('codemie.rest_api.routers.index.kb_files.FileDatasourceProcessor') as processor_cls,
    ):
        repo_factory.return_value.write_file.side_effect = _write_file_stub
        processor_cls.return_value.started_message = "Indexing has started"
        yield SimpleNamespace(repo=repo_factory.return_value, processor_cls=processor_cls)


def _post_files(files, auth_headers):
    return app_client.post(
        _FILE_POST_URL,
        params={"name": _FILE_DS_NAME, "project_name": _FILE_DS_PROJECT, "description": _FILE_DS_DESCRIPTION},
        files=[("files", (name, content, "application/octet-stream")) for name, content in files],
        headers=auth_headers,
    )


class TestPostFileDatasourceZipWithUnsupportedEntries:
    def _assert_rejected(self, response, post_zip_env, expected_detail_part):
        assert response.status_code == 422
        error = response.json()["error"]
        assert error["message"] == _ZIP_REJECTION_MESSAGE
        assert isinstance(error["details"], str)
        assert expected_detail_part in error["details"]
        post_zip_env.processor_cls.assert_not_called()
        post_zip_env.repo.write_file.assert_not_called()
        return error

    def test_mp4_entry_is_rejected_with_the_listed_path(self, post_zip_env, auth_headers):
        response = _post_files([("videos.zip", _zip_bytes(("a/clip.mp4", b"v")))], auth_headers)

        self._assert_rejected(response, post_zip_env, "videos.zip: a/clip.mp4")

    def test_capital_letter_extension_is_rejected(self, post_zip_env, auth_headers):
        response = _post_files([("videos.zip", _zip_bytes(("CLIP.MP4", b"v")))], auth_headers)

        self._assert_rejected(response, post_zip_env, "videos.zip: CLIP.MP4")

    def test_backslash_path_is_shown_with_doubled_backslash(self, post_zip_env, auth_headers):
        response = _post_files([("videos.zip", _zip_bytes(("subdir\\clip.mp4", b"v")))], auth_headers)

        self._assert_rejected(response, post_zip_env, "videos.zip: subdir\\\\clip.mp4")

    def test_newline_in_entry_name_is_escaped_in_body_and_log(self, post_zip_env, auth_headers):
        with patch("codemie.rest_api.main.logger") as main_logger:
            response = _post_files([("videos.zip", _zip_bytes(("a\nb.mp4", b"v")))], auth_headers)

        error = self._assert_rejected(response, post_zip_env, "videos.zip: a\\x0ab.mp4")
        assert "\n" not in error["details"]
        logged = main_logger.warning.call_args.args[0]
        assert "\n" not in logged
        assert "a\\x0ab.mp4" in logged

    def test_several_offenders_and_repeated_basename_are_listed_in_one_string(self, post_zip_env, auth_headers):
        zip_bytes = _zip_bytes(("a/clip.mp4", b"v"), ("b/clip.mp4", b"v"), ("c/song.mp4", b"v"))

        response = _post_files([("videos.zip", zip_bytes)], auth_headers)

        self._assert_rejected(
            response, post_zip_env, "videos.zip: a/clip.mp4, videos.zip: b/clip.mp4, videos.zip: c/song.mp4"
        )

    def test_valid_file_plus_rejecting_zip_stores_nothing(self, post_zip_env, auth_headers):
        response = _post_files(
            [("valid.pdf", b"pdf"), ("videos.zip", _zip_bytes(("a/clip.mp4", b"v")))],
            auth_headers,
        )

        self._assert_rejected(response, post_zip_env, "videos.zip: a/clip.mp4")

    def test_valid_zip_is_accepted_and_entry_is_written(self, post_zip_env, auth_headers):
        response = _post_files([("bundle.zip", _zip_bytes(("doc.pdf", b"pdf content")))], auth_headers)

        assert response.status_code == 200
        assert response.json() == {"message": "Indexing has started"}
        post_zip_env.repo.write_file.assert_called_once()
        assert post_zip_env.repo.write_file.call_args.kwargs["name"] == "doc.pdf"


@pytest.fixture
def put_zip_env():
    """Real service and real ZIP parsing; the stored record, ability check, processor and storage are mocked."""
    index = MagicMock()
    index.uploaded_files = []
    index.created_by.id = "test_user"
    with (
        patch('codemie.rest_api.routers.index.kb_files.FileDatasourceService.find_or_raise', return_value=index),
        patch("codemie.use_cases.datasource.update_file_datasource_use_case.Ability"),
        patch(_FILE_REPO_FACTORY) as repo_factory,
        patch(
            "codemie.use_cases.datasource.update_file_datasource_use_case.FileDatasourceUpdateProcessor"
        ) as processor_cls,
    ):
        repo_factory.return_value.write_file.side_effect = _write_file_stub
        processor_cls.return_value.started_message = "Indexing has started"
        yield SimpleNamespace(index=index, repo=repo_factory.return_value, processor_cls=processor_cls)


def _put_files(files, auth_headers):
    return app_client.put(
        _FILE_PUT_URL,
        params={"name": _FILE_DS_NAME, "project_name": _FILE_DS_PROJECT},
        files=[("files", (name, content, "application/octet-stream")) for name, content in files],
        headers=auth_headers,
    )


class TestPutFileDatasourceZipWithUnsupportedEntries:
    def test_mp4_entry_is_rejected_and_nothing_is_changed(self, put_zip_env, auth_headers):
        response = _put_files([("videos.zip", _zip_bytes(("a/clip.mp4", b"v")))], auth_headers)

        assert response.status_code == 422
        error = response.json()["error"]
        assert error["message"] == _ZIP_REJECTION_MESSAGE
        assert isinstance(error["details"], str)
        assert "videos.zip: a/clip.mp4" in error["details"]
        put_zip_env.processor_cls.assert_not_called()
        put_zip_env.index.update.assert_not_called()
        put_zip_env.repo.write_file.assert_not_called()

    def test_valid_zip_is_accepted_and_entry_is_written(self, put_zip_env, auth_headers):
        response = _put_files([("bundle.zip", _zip_bytes(("doc.pdf", b"pdf content")))], auth_headers)

        assert response.status_code == 200
        assert response.json() == {"message": "Indexing has started"}
        assert put_zip_env.repo.write_file.call_args.kwargs["name"] == "doc.pdf"
