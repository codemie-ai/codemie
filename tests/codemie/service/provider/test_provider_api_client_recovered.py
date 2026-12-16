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

"""A recovered run with no user token stops at the provider call. Other runs keep today's behaviour."""

from unittest.mock import patch

import pytest

from codemie.core.exceptions import USER_TOKEN_REQUIRED_CAUSE, UserTokenRequiredException
from codemie.rest_api.models.provider import ProviderConfiguration
from codemie.rest_api.security.user import User
from codemie.rest_api.security.user_context import (
    clear_current_auth_token,
    clear_current_client_access_token,
    reset_recovered_run,
    set_current_client_access_token,
    set_recovered_run,
)
from codemie.service.provider.provider_api_client import ProviderAPIClient

SECRET = "secret-test-token"


@pytest.fixture(autouse=True)
def clean_context():
    clear_current_auth_token()
    clear_current_client_access_token()
    with patch("codemie.service.provider.provider_api_client.config") as mock_config:
        mock_config.is_local = False
        yield
    clear_current_auth_token()
    clear_current_client_access_token()


@pytest.fixture
def recovered():
    token = set_recovered_run(True)
    yield
    reset_recovered_run(token)


def _client(user: User) -> ProviderAPIClient:
    return ProviderAPIClient(
        user=user,
        url="https://provider.example.com/",
        provider_security_config=ProviderConfiguration(),
        log_prefix="[test]",
    )


def test_recovered_run_without_any_token_raises_the_token_stop(recovered):
    with pytest.raises(UserTokenRequiredException) as exc_info:
        _client(User(id="u"))._get_auth_credentials()

    assert exc_info.value.payload == {
        "error": "authentication_required",
        "cause": USER_TOKEN_REQUIRED_CAUSE,
        "step_kind": "provider_tool",
    }


def test_recovered_run_with_only_a_client_token_raises_the_token_stop(recovered):
    set_current_client_access_token(SECRET)

    with pytest.raises(UserTokenRequiredException) as exc_info:
        _client(User(id="u"))._get_auth_credentials()

    assert SECRET not in str(exc_info.value.payload)
    assert SECRET not in str(exc_info.value)


def test_recovered_run_with_a_user_token_goes_on(recovered):
    credentials, _principal = _client(User(id="u", auth_token=SECRET))._get_auth_credentials()

    assert credentials == {"access_token": SECRET}


def test_flag_off_keeps_the_value_error():
    with pytest.raises(ValueError, match="No authentication credential"):
        _client(User(id="u"))._get_auth_credentials()


def test_flag_off_keeps_a_client_token():
    credentials, _principal = _client(User(id="u", client_access_token=SECRET))._get_auth_credentials()

    assert credentials == {"access_token": SECRET}
