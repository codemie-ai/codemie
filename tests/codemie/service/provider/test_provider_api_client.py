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

import pytest
from unittest.mock import patch

from codemie.rest_api.models.provider import ProviderConfiguration
from codemie.rest_api.security.user import User
from codemie.rest_api.security.user_context import (
    clear_current_auth_token,
    clear_current_client_access_token,
    set_current_client_access_token,
)
from codemie.service.provider.provider_api_client import (
    PRINCIPAL_TYPE_HEADER,
    ProviderAPIClient,
)
from codemie.service.security.principal_token_resolver import PrincipalType


@pytest.fixture(autouse=True)
def clean_context():
    clear_current_auth_token()
    clear_current_client_access_token()
    yield
    clear_current_auth_token()
    clear_current_client_access_token()


@pytest.fixture(autouse=True)
def non_local_env():
    with patch("codemie.service.provider.provider_api_client.config") as mock_config:
        mock_config.is_local = False
        yield mock_config


def make_client(user: User, allow_scheduler_fallback: bool = False) -> ProviderAPIClient:
    return ProviderAPIClient(
        user=user,
        url="https://provider.example.com/",
        provider_security_config=ProviderConfiguration(),
        log_prefix="[test]",
        allow_scheduler_fallback=allow_scheduler_fallback,
    )


def make_user(auth_token=None, client_access_token=None) -> User:
    return User(id="user-1", username="tester", auth_token=auth_token, client_access_token=client_access_token)


def test_user_token_yields_user_principal():
    client = make_client(make_user(auth_token="user-token"))

    credentials, principal_type = client._get_auth_credentials()

    assert credentials == {"access_token": "user-token"}
    assert principal_type is PrincipalType.USER


def test_client_token_yields_client_principal():
    client = make_client(make_user(client_access_token="client-token"))

    credentials, principal_type = client._get_auth_credentials()

    assert credentials == {"access_token": "client-token"}
    assert principal_type is PrincipalType.CLIENT


def test_client_token_from_context_when_user_has_none():
    set_current_client_access_token("context-client-token")
    client = make_client(make_user())

    credentials, principal_type = client._get_auth_credentials()

    assert credentials == {"access_token": "context-client-token"}
    assert principal_type is PrincipalType.CLIENT


@pytest.fixture
def scheduler_client():
    with patch("codemie.service.provider.provider_api_client.SchedulerTokenProvider") as mock_provider:
        mock_provider.is_configured.return_value = True
        mock_provider.get_token.return_value = "svc-token-abc"
        yield mock_provider


def test_can_authenticate_false_without_any_credential(non_local_env):
    assert ProviderAPIClient.can_authenticate(make_user()) is False


def test_can_authenticate_true_with_scheduler_client(non_local_env, scheduler_client):
    assert ProviderAPIClient.can_authenticate(make_user()) is True


def test_can_authenticate_false_when_scheduler_token_request_fails(non_local_env, scheduler_client):
    scheduler_client.get_token.side_effect = ValueError("Scheduler token request failed with HTTP 503")
    assert ProviderAPIClient.can_authenticate(make_user()) is False


def test_can_authenticate_true_with_user_token(non_local_env):
    assert ProviderAPIClient.can_authenticate(make_user(auth_token="user-token")) is True


def test_scheduler_client_token_used_when_no_request_context(non_local_env, scheduler_client):
    """Only opted-in callers (allow_scheduler_fallback=True) get the scheduler token."""
    client = make_client(make_user(), allow_scheduler_fallback=True)  # no auth_token; no request context

    credentials, principal_type = client._get_auth_credentials()

    assert credentials == {"access_token": "svc-token-abc"}
    assert principal_type is PrincipalType.CLIENT


def test_scheduler_client_token_not_used_when_user_token_present(non_local_env, scheduler_client):
    client = make_client(make_user(auth_token="user-token"), allow_scheduler_fallback=True)

    credentials, principal_type = client._get_auth_credentials()

    assert credentials == {"access_token": "user-token"}
    assert principal_type is PrincipalType.USER


def test_scheduler_client_token_not_used_without_opt_in(non_local_env, scheduler_client):
    """The scheduler credential must not silently authenticate unrelated provider operations
    (create/update/delete, generic tool invocation, datasource import). Without
    allow_scheduler_fallback=True, a missing token must still fail closed even when the
    scheduler client is configured."""
    client = make_client(make_user())  # allow_scheduler_fallback defaults to False

    with pytest.raises(ValueError) as exc:
        client._get_auth_credentials()

    assert "svc-token-abc" not in str(exc.value)
    scheduler_client.get_token.assert_not_called()


def test_missing_token_raises_actionable_error():
    client = make_client(make_user())

    with pytest.raises(ValueError) as exc:
        client._get_auth_credentials()

    message = str(exc.value)
    assert "x-auth-request-access-token" in message
    assert "x-userinfo" in message
    assert "identity claims only" in message


def test_missing_token_error_contains_no_token_value():
    client = make_client(make_user())

    with pytest.raises(ValueError) as exc:
        client._get_auth_credentials()

    assert "Bearer " not in str(exc.value)


def test_local_mode_uses_mock_bearer(non_local_env):
    non_local_env.is_local = True
    client = make_client(make_user())

    credentials, principal_type = client._get_auth_credentials()

    assert credentials == {"access_token": ProviderAPIClient.LOCAL_MOCK_BEARER}
    assert principal_type is PrincipalType.USER


def test_unknown_auth_type_raises():
    client = make_client(make_user(auth_token="user-token"))
    client.provider_security_config = ProviderConfiguration.model_construct(auth_type="basic")

    with pytest.raises(ValueError, match="Unknown auth type"):
        client._get_auth_credentials()


def test_build_sets_user_principal_header():
    client = make_client(make_user(auth_token="user-token"))

    api = client.build()

    headers = api.api_client.default_headers
    assert headers[PRINCIPAL_TYPE_HEADER] == "user"


def test_build_sets_client_principal_header():
    client = make_client(make_user(client_access_token="client-token"))

    api = client.build()

    headers = api.api_client.default_headers
    assert headers[PRINCIPAL_TYPE_HEADER] == "client"


def test_no_token_value_in_logs(caplog):
    client = make_client(make_user(auth_token="super-secret-token"))

    with caplog.at_level("DEBUG"):
        client._get_auth_credentials()

    assert "super-secret-token" not in caplog.text
