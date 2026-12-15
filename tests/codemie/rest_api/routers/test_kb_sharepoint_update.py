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


"""Recovery save for a SharePoint datasource stuck in Fetching (EPMCDME-13219)."""

from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from codemie.datasource.exceptions import (
    InvalidQueryException,
    MissingIntegrationException,
    SharePointAuthException,
    SharePointUnavailableException,
    UnauthorizedException,
)
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.main import app
from codemie.rest_api.models.index import SharePointIndexInfo
from codemie.rest_api.routers.index._common import (
    EDIT_SUCCESSFUL,
    INCORRECT_DATASOURCE_SETUP_MESSAGE,
    SHAREPOINT_FETCH_RESTARTED,
)
from codemie.rest_api.routers.index.kb_sharepoint import _is_recovery_save
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User

MODULE = "codemie.rest_api.routers.index.kb_sharepoint"
PROJECT = "demo"
URL = "/v1/index/knowledge_base/sharepoint"
SITE = "https://t.sharepoint.com/sites/a"
USER = User(id="user-1", username="tester", name="Tester", is_admin=True, is_maintainer=True, project_names=[PROJECT])
BASE = {"project_name": PROJECT, "name": "kb-1"}
STARTED = datetime(2026, 1, 1, 12, 0, 0)


@pytest.fixture(autouse=True)
def _auth():
    def _authenticate(request: Request = None):
        if request is not None:
            request.state.user = USER
        return USER

    app.dependency_overrides[authenticate] = _authenticate
    yield
    app.dependency_overrides = {}


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def headers():
    return {"user-id": USER.id}


def _kb_index(*, fetching=True, auth_type="integration", fetch_started_at=STARTED):
    kb = MagicMock()
    kb.id = "idx-1"
    kb.is_fetching = fetching
    kb.setting_id = "setting-1"
    kb.fetch_started_at = fetch_started_at
    kb.description = "d"
    kb.project_space_visible = True
    kb.sharepoint = SharePointIndexInfo(site_url=SITE, auth_type=auth_type)
    return kb


@pytest.fixture
def env():
    """Patch the router's collaborators; yields a namespace of the mocks."""
    kb = _kb_index()
    with (
        patch(f"{MODULE}.KnowledgeBaseIndexInfo.filter_by_project_and_repo", return_value=[kb]),
        patch(f"{MODULE}._validate_project_change"),
        # The route now needs WRITE ability on the data source; these mocks are not Owned rows
        patch(f"{MODULE}.Ability") as ability,
        patch(f"{MODULE}._update_datasource_scheduler") as scheduler,
        patch(f"{MODULE}.SettingsService") as settings,
        patch(f"{MODULE}.IndexInfo") as index_info,
        patch(f"{MODULE}.SharePointDatasourceProcessor") as processor,
    ):
        ability.return_value.can.return_value = True
        index_info.rotate_run_token.return_value = "new-token"
        settings.retrieve_setting.return_value = MagicMock(update_date=STARTED - timedelta(hours=1))
        yield MagicMock(
            kb=kb, ability=ability, scheduler=scheduler, settings=settings, index_info=index_info, processor=processor
        )


def _put(client, headers, body, **params):
    return client.put(URL, json={**BASE, **body}, headers=headers, params=params)


def _site_change():
    return {"site_url": "https://t.sharepoint.com/sites/b"}


def test_recovery_save_passing_precheck_saves_rotates_and_schedules(client, headers, env):
    response = _put(client, headers, {**_site_change(), "cron_expression": "0 0 * * *"})

    assert response.status_code == 200
    assert response.json()["message"] == SHAREPOINT_FETCH_RESTARTED
    env.kb.update_index.assert_called_once()
    env.index_info.rotate_run_token.assert_called_once_with("idx-1", set_fetch_start=True)
    assert env.processor.call_args.kwargs["run_token"] == "new-token"
    env.processor.return_value.schedule.assert_called_once()
    assert env.processor.return_value.schedule.call_args.args[1] == env.processor.return_value.reprocess
    env.scheduler.assert_called_once()


def test_recovery_save_failing_precheck_returns_422_sets_error_and_keeps_config(client, headers, env):
    text = "Cannot sign in to SharePoint site x because the client ID or client secret is invalid. Save & Reindex."
    env.processor.check_sharepoint_connection.side_effect = SharePointAuthException(text)

    response = _put(client, headers, _site_change())

    assert response.status_code == 422
    body = response.json()
    assert body["error"]["message"] == INCORRECT_DATASOURCE_SETUP_MESSAGE
    assert body["error"]["details"] == text
    env.index_info.rotate_run_token.assert_called_once_with("idx-1", error_text=text, unchanged_row=env.kb)
    env.kb.update_index.assert_not_called()
    env.processor.return_value.schedule.assert_not_called()


def test_extended_http_exception_uses_details(client, headers, env):
    env.processor.check_sharepoint_connection.side_effect = ExtendedHTTPException(
        code=422, message="m", details="typed details"
    )

    response = _put(client, headers, _site_change())

    assert response.json()["error"]["details"] == "typed details"
    env.index_info.rotate_run_token.assert_called_once_with("idx-1", error_text="typed details", unchanged_row=env.kb)


def test_get_sharepoint_creds_value_error_is_failed_precheck(client, headers, env):
    env.settings.get_sharepoint_creds.side_effect = ValueError("SharePoint credentials not found for user user-1")

    response = _put(client, headers, _site_change())

    assert response.status_code == 422
    details = response.json()["error"]["details"]
    assert "user-1" not in details
    assert "integration" in details.lower()
    env.index_info.rotate_run_token.assert_called_once_with("idx-1", error_text=details, unchanged_row=env.kb)
    env.kb.update_index.assert_not_called()


def test_oauth_recovery_without_token_is_422_and_row_in_error(client, headers, env):
    env.kb.sharepoint = SharePointIndexInfo(site_url=SITE, auth_type="oauth_codemie")

    response = _put(client, headers, {"max_file_size_mb": 10})

    assert response.status_code == 422
    details = response.json()["error"]["details"]
    assert "Microsoft" in details and "Save & Reindex" in details
    assert "auth_type" not in details and "oauth_codemie" not in details
    env.index_info.rotate_run_token.assert_called_once_with("idx-1", error_text=details, unchanged_row=env.kb)
    env.kb.update_index.assert_not_called()


def test_oauth_recovery_site_lookup_401_is_422_with_typed_text(client, headers, env):
    env.kb.sharepoint = SharePointIndexInfo(site_url=SITE, auth_type="oauth_codemie")
    text = "Cannot sign in to SharePoint site x because the Microsoft sign-in token is missing. Save & Reindex."
    env.processor.check_sharepoint_connection.side_effect = SharePointAuthException(text)

    # "tok" is not a JWT, so the read-only scope check (covered in test_kb_sharepoint.py) is out of scope here
    with patch(f"{MODULE}._parse_jwt_exp", return_value=1), patch(f"{MODULE}.validate_sharepoint_token_scope"):
        response = _put(client, headers, {"access_token": "tok"})

    assert response.status_code == 422
    assert response.json()["error"]["details"] == text
    env.index_info.rotate_run_token.assert_called_once_with("idx-1", error_text=text, unchanged_row=env.kb)
    env.kb.update_index.assert_not_called()


def _jwt(scp: str) -> str:
    import base64
    import json

    def part(data: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")

    return f"{part({'alg': 'none'})}.{part({'scp': scp})}.sig"


def test_outsider_is_rejected_before_the_recovery_precheck_touches_the_row(client, headers, env):
    """A stuck-Fetching row must not be marked Error, nor have its run token rotated, by a caller without WRITE."""
    env.ability.return_value.can.return_value = False

    response = _put(client, headers, _site_change())

    assert response.status_code == 403
    env.processor.check_sharepoint_connection.assert_not_called()
    env.index_info.rotate_run_token.assert_not_called()
    env.kb.update_index.assert_not_called()


def test_write_scope_token_is_rejected_before_the_recovery_precheck_touches_the_row(client, headers, env):
    env.kb.sharepoint = SharePointIndexInfo(
        site_url=SITE, auth_type="oauth_codemie", read_only=True, read_only_verified=True
    )

    response = _put(client, headers, {"access_token": _jwt("Sites.ReadWrite.All Files.ReadWrite.All")})

    assert response.status_code == 422
    assert "write scopes" in response.json()["error"]["details"]
    env.processor.check_sharepoint_connection.assert_not_called()
    env.index_info.rotate_run_token.assert_not_called()
    env.kb.update_index.assert_not_called()


@pytest.mark.parametrize("fetch_started_at", [STARTED, None])
def test_recovery_triggered_by_integration_update_date_and_null_fetch_start(client, headers, env, fetch_started_at):
    env.kb.fetch_started_at = fetch_started_at
    env.settings.retrieve_setting.return_value = MagicMock(update_date=STARTED + timedelta(minutes=5))

    response = _put(client, headers, {"description": "only metadata"})

    assert response.json()["message"] == SHAREPOINT_FETCH_RESTARTED
    env.index_info.rotate_run_token.assert_called_once_with("idx-1", set_fetch_start=True)


def test_integration_older_than_fetch_start_is_plain_edit(client, headers, env):
    response = _put(client, headers, {"description": "only metadata"})

    assert response.json()["message"] == EDIT_SUCCESSFUL
    env.index_info.rotate_run_token.assert_not_called()


def test_setting_lookup_failure_on_fetching_row_is_failed_precheck(client, headers, env):
    env.settings.retrieve_setting.side_effect = RuntimeError("db down")
    env.settings.get_sharepoint_creds.side_effect = RuntimeError("db down")

    response = _put(client, headers, {"description": "only metadata"})

    assert response.status_code == 422
    assert "db down" not in response.json()["error"]["details"]
    env.kb.update_index.assert_not_called()
    env.index_info.rotate_run_token.assert_not_called()


def test_oauth_ignores_integration_update_date(client, headers, env):
    env.kb.sharepoint = SharePointIndexInfo(site_url=SITE, auth_type="oauth_codemie")
    env.settings.retrieve_setting.return_value = MagicMock(update_date=STARTED + timedelta(days=1))

    response = _put(client, headers, {"description": "only metadata"})

    assert response.json()["message"] == EDIT_SUCCESSFUL
    env.index_info.rotate_run_token.assert_not_called()


def test_full_reindex_true_never_takes_recovery_branch(client, headers, env):
    response = _put(client, headers, _site_change(), full_reindex="true")

    assert response.status_code == 200
    assert "started in the background" in response.json()["message"]
    env.index_info.rotate_run_token.assert_called_once_with("idx-1")
    env.processor.check_sharepoint_connection.assert_not_called()


@pytest.mark.parametrize("fetching", [False, MagicMock()])
def test_non_fetching_or_irrelevant_edit_keeps_edit_successful(client, headers, env, fetching):
    env.kb.is_fetching = fetching
    env.processor.check_sharepoint_connection.side_effect = SharePointAuthException("bad")

    response = _put(client, headers, _site_change())

    assert response.status_code == 200
    assert response.json()["message"] == EDIT_SUCCESSFUL
    env.index_info.rotate_run_token.assert_not_called()
    env.processor.return_value.schedule.assert_not_called()


def test_irrelevant_edit_on_fetching_row_keeps_edit_successful(client, headers, env):
    response = _put(client, headers, {"description": "new text"})

    assert response.json()["message"] == EDIT_SUCCESSFUL
    env.index_info.rotate_run_token.assert_not_called()


def test_is_recovery_save_unit_fetch_field_changes():
    kb = _kb_index()
    request = MagicMock(
        full_reindex=False,
        site_url=None,
        setting_id=None,
        auth_type=None,
        access_token="new",
        oauth_client_id=None,
        oauth_tenant_id=None,
        include_pages=None,
        include_documents=None,
        include_lists=None,
        files_filter=None,
        max_file_size_mb=None,
    )
    assert _is_recovery_save(kb, request, None) is True
    request.access_token = None
    request.files_filter = "*.pdf"
    assert _is_recovery_save(kb, request, MagicMock(update_date=STARTED)) is True


def test_is_recovery_save_integration_without_update_date_is_not_recovery():
    kb = _kb_index()
    request = MagicMock(
        full_reindex=False,
        site_url=None,
        setting_id=None,
        auth_type=None,
        access_token=None,
        oauth_client_id=None,
        oauth_tenant_id=None,
        include_pages=None,
        include_documents=None,
        include_lists=None,
        files_filter=None,
        max_file_size_mb=None,
    )
    assert _is_recovery_save(kb, request, MagicMock(update_date=None)) is False


# EPMCDME-13219 review fixes


LEAKS = ("Cannot retrieve data", "503", "AADSTS", "timed out", "expression cannot be parsed")


@pytest.mark.parametrize(
    "error",
    [
        SharePointUnavailableException(),
        ExtendedHTTPException(code=503, message="Down", details="try later"),
        RuntimeError("AADSTS7000215 unexpected"),
    ],
    ids=["unreachable", "upstream-5xx", "unexpected"],
)
def test_temporary_precheck_failure_leaves_the_fetch_running(client, headers, env, error):
    env.processor.check_sharepoint_connection.side_effect = error

    response = _put(client, headers, _site_change())

    assert response.status_code == 422
    details = response.json()["error"]["details"]
    assert _site_change()["site_url"] in details
    assert "Nothing was saved" in details and "Try saving again" in details
    # The row stays Fetching, where that button is not offered
    assert "Save & Reindex" not in details
    assert not any(leaked in details for leaked in LEAKS)
    env.index_info.rotate_run_token.assert_not_called()
    env.kb.update_index.assert_not_called()
    env.scheduler.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [UnauthorizedException("SharePoint"), InvalidQueryException("SharePoint Site URL", "Site URL is required")],
    ids=["unmapped-4xx", "blank-site-url"],
)
def test_rejected_precheck_sets_error_and_names_the_site_url(client, headers, env, error):
    env.processor.check_sharepoint_connection.side_effect = error

    response = _put(client, headers, _site_change())

    assert response.status_code == 422
    details = response.json()["error"]["details"]
    assert _site_change()["site_url"] in details
    assert "Check the site URL" in details and '"Save & Reindex"' in details
    assert not any(leaked in details for leaked in LEAKS)
    env.index_info.rotate_run_token.assert_called_once_with("idx-1", error_text=details, unchanged_row=env.kb)
    env.kb.update_index.assert_not_called()


def test_incomplete_integration_precheck_says_complete_credentials(client, headers, env):
    env.processor.check_sharepoint_connection.side_effect = MissingIntegrationException("SharePoint")

    response = _put(client, headers, _site_change())

    assert response.status_code == 422
    details = response.json()["error"]["details"]
    assert "complete the integration credentials" in details.lower()
    assert '"Save & Reindex"' in details
    assert "is not completed." not in details
    env.index_info.rotate_run_token.assert_called_once_with("idx-1", error_text=details, unchanged_row=env.kb)


def test_failed_precheck_on_row_no_longer_fetching_still_422(client, headers, env):
    """The guarded error rotation matched nothing (the old job finished meanwhile): 422 anyway."""
    env.index_info.rotate_run_token.return_value = None
    env.processor.check_sharepoint_connection.side_effect = UnauthorizedException("SharePoint")

    response = _put(client, headers, _site_change())

    assert response.status_code == 422
    env.kb.update_index.assert_not_called()


def _record_state_preservation(kb):
    events = []
    ctx = kb.preserving_run_state.return_value
    ctx.__enter__.side_effect = lambda *a: events.append("enter")
    ctx.__exit__.side_effect = lambda *a: events.append("exit")
    kb.update_index.side_effect = lambda **kw: events.append("update")
    return events


def test_plain_save_writes_config_without_run_state(client, headers, env):
    events = _record_state_preservation(env.kb)

    response = _put(client, headers, {"description": "only metadata"})

    assert response.json()["message"] == EDIT_SUCCESSFUL
    assert events == ["enter", "update", "exit"]


@pytest.mark.parametrize("params, body", [({"full_reindex": True}, {}), ({}, _site_change())])
def test_reindex_and_recovery_save_keep_full_update(client, headers, env, params, body):
    events = _record_state_preservation(env.kb)

    _put(client, headers, body, **params)

    assert events == ["update"]
    env.kb.preserving_run_state.assert_not_called()
