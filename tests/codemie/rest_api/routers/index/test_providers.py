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

"""Tests for provider router cron schedule param wiring (EPMCDME-13593)."""

import pytest
from unittest.mock import MagicMock, patch
from fastapi import Request, status
from fastapi.testclient import TestClient

from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.main import app
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User


PROVIDERS_MODULE = "codemie.rest_api.routers.index.providers"

USER = User(id="user-1", username="testuser", name="Test User", is_admin=True, project_names=["demo"])


@pytest.fixture(autouse=True)
def _auth_override():
    """Override authentication for all tests, setting request.state.user."""

    def mock_authenticate(request: Request = None):
        if request is not None:
            request.state.user = USER
        return USER

    app.dependency_overrides[authenticate] = mock_authenticate
    yield
    app.dependency_overrides = {}


@pytest.fixture
def client():
    return TestClient(app)


def _mock_index_info():
    mock = MagicMock()
    mock.id = "test-id"
    mock.project_name = "demo"
    mock.repo_name = "test-repo"
    mock.provider_fields = MagicMock()
    mock.provider_fields.provider_id = "provider-1"
    return mock


class TestUpdateProviderCron:
    """PUT /v1/index/provider/{id} — cron schedule wiring."""

    def test_with_cron_calls_scheduler(self, client):
        """Providing cron_expression on update must call _update_datasource_scheduler."""
        mock_index = _mock_index_info()
        with (
            patch(f"{PROVIDERS_MODULE}.IndexInfo.find_by_id", return_value=mock_index),
            patch(f"{PROVIDERS_MODULE}.Ability.can", return_value=True),
            patch(f"{PROVIDERS_MODULE}.Provider.get_by_id", return_value=MagicMock()),
            patch(f"{PROVIDERS_MODULE}.ProviderDatasourceUpdateService") as mock_svc,
            patch(f"{PROVIDERS_MODULE}.validate_cron_expression"),
            patch(f"{PROVIDERS_MODULE}._update_datasource_scheduler") as mock_scheduler,
        ):
            mock_svc.return_value.updated_message = "updated"
            mock_svc.return_value.run.return_value = None
            response = client.put(
                "/v1/index/provider/test-id",
                json={"description": "d", "cron_expression": "0 2 * * *"},
            )

        assert response.status_code == 200, response.text
        mock_scheduler.assert_called_once()

    def test_without_cron_does_not_call_scheduler(self, client):
        """Omitting cron_expression on update must not call _update_datasource_scheduler."""
        mock_index = _mock_index_info()
        with (
            patch(f"{PROVIDERS_MODULE}.IndexInfo.find_by_id", return_value=mock_index),
            patch(f"{PROVIDERS_MODULE}.Ability.can", return_value=True),
            patch(f"{PROVIDERS_MODULE}.Provider.get_by_id", return_value=MagicMock()),
            patch(f"{PROVIDERS_MODULE}.ProviderDatasourceUpdateService") as mock_svc,
            patch(f"{PROVIDERS_MODULE}._update_datasource_scheduler") as mock_scheduler,
        ):
            mock_svc.return_value.updated_message = "updated"
            mock_svc.return_value.run.return_value = None
            response = client.put(
                "/v1/index/provider/test-id",
                json={"description": "d"},
            )

        assert response.status_code == 200, response.text
        mock_scheduler.assert_not_called()


class TestReindexProviderCron:
    """PUT /v1/index/provider/{id}/reindex — cron schedule wiring."""

    def test_with_cron_calls_scheduler(self, client):
        """Providing cron_expression on reindex must call _update_datasource_scheduler."""
        mock_index = _mock_index_info()
        with (
            patch(f"{PROVIDERS_MODULE}.IndexInfo.find_by_id", return_value=mock_index),
            patch(f"{PROVIDERS_MODULE}.Ability.can", return_value=True),
            patch(f"{PROVIDERS_MODULE}.ProviderDatasourceReindexService") as mock_svc,
            patch(f"{PROVIDERS_MODULE}.validate_cron_expression"),
            patch(f"{PROVIDERS_MODULE}._update_datasource_scheduler") as mock_scheduler,
        ):
            mock_svc.return_value.started_message = "started"
            response = client.put(
                "/v1/index/provider/test-id/reindex",
                json={"cron_expression": "0 2 * * *"},
            )

        assert response.status_code == 200, response.text
        mock_scheduler.assert_called_once()

    def test_without_cron_does_not_call_scheduler(self, client):
        """Omitting cron_expression on reindex must not call _update_datasource_scheduler."""
        mock_index = _mock_index_info()
        with (
            patch(f"{PROVIDERS_MODULE}.IndexInfo.find_by_id", return_value=mock_index),
            patch(f"{PROVIDERS_MODULE}.Ability.can", return_value=True),
            patch(f"{PROVIDERS_MODULE}.ProviderDatasourceReindexService") as mock_svc,
            patch(f"{PROVIDERS_MODULE}._update_datasource_scheduler") as mock_scheduler,
        ):
            mock_svc.return_value.started_message = "started"
            response = client.put(
                "/v1/index/provider/test-id/reindex",
                json={},
            )

        assert response.status_code == 200, response.text
        mock_scheduler.assert_not_called()


class TestReindexProviderPermission:
    """PUT /v1/index/provider/{id}/reindex — permission check (EPMCDME-13593 review finding)."""

    def test_forbidden_when_user_lacks_write_permission(self, client):
        """A user without WRITE ability on the datasource must get 403, not a dispatched reindex."""
        mock_index = _mock_index_info()
        with (
            patch(f"{PROVIDERS_MODULE}.IndexInfo.find_by_id", return_value=mock_index),
            patch(f"{PROVIDERS_MODULE}.Ability.can", return_value=False),
            patch(f"{PROVIDERS_MODULE}.ProviderDatasourceReindexService") as mock_svc,
            patch(f"{PROVIDERS_MODULE}._update_datasource_scheduler") as mock_scheduler,
        ):
            response = client.put(
                "/v1/index/provider/test-id/reindex",
                json={},
            )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.text
        mock_svc.assert_not_called()
        mock_scheduler.assert_not_called()

    def test_allowed_when_user_has_write_permission(self, client):
        """A user with WRITE ability on the datasource can still trigger a reindex."""
        mock_index = _mock_index_info()
        with (
            patch(f"{PROVIDERS_MODULE}.IndexInfo.find_by_id", return_value=mock_index),
            patch(f"{PROVIDERS_MODULE}.Ability.can", return_value=True) as mock_can,
            patch(f"{PROVIDERS_MODULE}.ProviderDatasourceReindexService") as mock_svc,
        ):
            mock_svc.return_value.started_message = "started"
            response = client.put(
                "/v1/index/provider/test-id/reindex",
                json={},
            )

        assert response.status_code == 200, response.text
        mock_can.assert_called_once()


class TestProviderTimezoneValidation:
    """Provider create/update/reindex routes must validate the timezone before persisting it."""

    def test_create_with_timezone_calls_validate(self, client):
        with (
            patch(f"{PROVIDERS_MODULE}._index_unique_check"),
            patch(f"{PROVIDERS_MODULE}.Provider.get_by_fields", return_value=MagicMock()),
            patch(f"{PROVIDERS_MODULE}.ProviderDatasourceCreationService") as mock_svc,
            patch(f"{PROVIDERS_MODULE}.validate_timezone_string") as mock_validate_tz,
        ):
            mock_svc.return_value.started_message = "started"
            response = client.post(
                "/v1/index/provider",
                params={"toolkit_id": "tk-1", "provider_name": "test-provider"},
                json={"name": "ds1", "project_name": "demo", "timezone": "Europe/Warsaw"},
            )

        assert response.status_code == 200, response.text
        mock_validate_tz.assert_called_once_with("Europe/Warsaw")

    def test_create_with_invalid_timezone_returns_4xx(self, client):
        with (
            patch(f"{PROVIDERS_MODULE}._index_unique_check"),
            patch(f"{PROVIDERS_MODULE}.Provider.get_by_fields", return_value=MagicMock()),
            patch(
                f"{PROVIDERS_MODULE}.validate_timezone_string",
                side_effect=ExtendedHTTPException(
                    code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    message="Invalid timezone",
                    details="'Not/AZone' is not a recognised IANA timezone name.",
                    help="Provide a valid IANA timezone name.",
                ),
            ),
        ):
            response = client.post(
                "/v1/index/provider",
                params={"toolkit_id": "tk-1", "provider_name": "test-provider"},
                json={"name": "ds1", "project_name": "demo", "timezone": "Not/AZone"},
            )

        assert response.status_code >= 400, response.text

    def test_update_with_timezone_calls_validate(self, client):
        mock_index = _mock_index_info()
        with (
            patch(f"{PROVIDERS_MODULE}.IndexInfo.find_by_id", return_value=mock_index),
            patch(f"{PROVIDERS_MODULE}.Ability.can", return_value=True),
            patch(f"{PROVIDERS_MODULE}.Provider.get_by_id", return_value=MagicMock()),
            patch(f"{PROVIDERS_MODULE}.ProviderDatasourceUpdateService") as mock_svc,
            patch(f"{PROVIDERS_MODULE}.validate_timezone_string") as mock_validate_tz,
        ):
            mock_svc.return_value.updated_message = "updated"
            mock_svc.return_value.run.return_value = None
            response = client.put(
                "/v1/index/provider/test-id",
                json={"description": "d", "timezone": "America/New_York"},
            )

        assert response.status_code == 200, response.text
        mock_validate_tz.assert_called_once_with("America/New_York")

    def test_reindex_with_timezone_calls_validate(self, client):
        mock_index = _mock_index_info()
        with (
            patch(f"{PROVIDERS_MODULE}.IndexInfo.find_by_id", return_value=mock_index),
            patch(f"{PROVIDERS_MODULE}.Ability.can", return_value=True),
            patch(f"{PROVIDERS_MODULE}.ProviderDatasourceReindexService") as mock_svc,
            patch(f"{PROVIDERS_MODULE}.validate_timezone_string") as mock_validate_tz,
        ):
            mock_svc.return_value.started_message = "started"
            response = client.put(
                "/v1/index/provider/test-id/reindex",
                json={"timezone": "UTC"},
            )

        assert response.status_code == 200, response.text
        mock_validate_tz.assert_called_once_with("UTC")


class TestCreateProviderCron:
    """POST /v1/index/provider — cron schedule validation wiring."""

    def test_with_valid_cron_calls_validate(self, client):
        """Providing cron_expression on create must call validate_cron_expression."""
        with (
            patch(f"{PROVIDERS_MODULE}._index_unique_check"),
            patch(f"{PROVIDERS_MODULE}.Provider.get_by_fields", return_value=MagicMock()),
            patch(f"{PROVIDERS_MODULE}.ProviderDatasourceCreationService") as mock_svc,
            patch(f"{PROVIDERS_MODULE}.validate_cron_expression") as mock_validate,
        ):
            mock_svc.return_value.started_message = "started"
            response = client.post(
                "/v1/index/provider",
                params={"toolkit_id": "tk-1", "provider_name": "test-provider"},
                json={"name": "ds1", "project_name": "demo", "cron_expression": "0 2 * * *"},
            )

        assert response.status_code == 200, response.text
        mock_validate.assert_called_once_with("0 2 * * *")

    def test_with_invalid_cron_returns_4xx(self, client):
        """Providing an invalid cron_expression on create must return a 4xx response."""
        with (
            patch(f"{PROVIDERS_MODULE}._index_unique_check"),
            patch(f"{PROVIDERS_MODULE}.Provider.get_by_fields", return_value=MagicMock()),
            patch(
                f"{PROVIDERS_MODULE}.validate_cron_expression",
                side_effect=ExtendedHTTPException(
                    code=status.HTTP_400_BAD_REQUEST,
                    message="Invalid cron expression: */1 * * * *",
                    details="Schedule runs more frequently than once per hour",
                    help="Use a less frequent schedule",
                ),
            ),
        ):
            response = client.post(
                "/v1/index/provider",
                params={"toolkit_id": "tk-1", "provider_name": "test-provider"},
                json={"name": "ds1", "project_name": "demo", "cron_expression": "*/1 * * * *"},
            )

        assert response.status_code >= 400, response.text
