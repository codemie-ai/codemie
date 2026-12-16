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

"""A recovered run with no user token stops where an MCP header needs it. Other runs keep today's behaviour."""

from unittest.mock import MagicMock, patch

import pytest

from codemie.core.exceptions import USER_TOKEN_REQUIRED_CAUSE, UserTokenRequiredException
from codemie.rest_api.security.user import User
from codemie.rest_api.security.user_context import reset_recovered_run, set_recovered_run
from codemie.service.mcp.toolkit_service import MCPToolkitService
from codemie.service.security.principal_token_resolver import PrincipalType

SECRET = "secret-test-token"
HEADERS = {"Authorization": "Bearer {{user.token}}"}
FACTORY = "codemie.service.mcp.toolkit_service.token_exchange_service"
CURRENT_USER = "codemie.service.mcp.toolkit_service.get_current_user"


@pytest.fixture
def recovered():
    token = set_recovered_run(True)
    yield
    reset_recovered_run(token)


@pytest.fixture
def user():
    return MagicMock(spec=User, id="user-1")


def _fill() -> dict:
    env_vars: dict = {"user": {}}
    MCPToolkitService._add_user_token_if_needed(HEADERS, env_vars, None)
    return env_vars


def test_recovered_run_without_a_current_user_raises_the_token_stop(recovered):
    with patch(CURRENT_USER, return_value=None):
        with pytest.raises(UserTokenRequiredException) as exc_info:
            _fill()

    assert exc_info.value.payload == {
        "error": "authentication_required",
        "cause": USER_TOKEN_REQUIRED_CAUSE,
        "step_kind": "mcp_forward",
    }


def test_recovered_run_without_a_token_raises_the_token_stop(recovered, user):
    with patch(CURRENT_USER, return_value=user), patch(FACTORY) as factory:
        factory.get_token_with_principal_type_for_current_user.return_value = (None, None)
        with pytest.raises(UserTokenRequiredException):
            _fill()


def test_recovered_run_with_only_a_client_token_raises_the_token_stop(recovered, user):
    with patch(CURRENT_USER, return_value=user), patch(FACTORY) as factory:
        factory.get_token_with_principal_type_for_current_user.return_value = (SECRET, PrincipalType.CLIENT)
        with pytest.raises(UserTokenRequiredException) as exc_info:
            _fill()

    assert SECRET not in str(exc_info.value.payload)


def test_recovered_run_with_only_a_client_token_raises_on_the_oidc_path(recovered, user):
    with (
        patch(CURRENT_USER, return_value=user),
        patch("codemie.service.mcp.toolkit_service.config") as cfg,
        patch("codemie.service.security.oidc_token_exchange_service.oidc_token_exchange_service") as oidc,
        patch(
            "codemie.service.mcp.toolkit_service.resolve_current_bearer_token",
            return_value=(SECRET, PrincipalType.CLIENT),
        ),
    ):
        cfg.TOKEN_EXCHANGE_URL = "https://idp.example.com/token"
        oidc.get_exchanged_token.return_value = "exchanged"
        with pytest.raises(UserTokenRequiredException):
            MCPToolkitService._add_user_token_if_needed(HEADERS, {"user": {}}, "audience")


def test_recovered_run_with_a_user_token_fills_the_placeholder(recovered, user):
    with patch(CURRENT_USER, return_value=user), patch(FACTORY) as factory:
        factory.get_token_with_principal_type_for_current_user.return_value = (SECRET, PrincipalType.USER)
        assert _fill()["user"]["token"] == SECRET


def test_flag_off_without_a_current_user_only_warns():
    with patch(CURRENT_USER, return_value=None):
        assert _fill() == {"user": {}}


def test_flag_off_without_a_token_only_warns(user):
    with patch(CURRENT_USER, return_value=user), patch(FACTORY) as factory:
        factory.get_token_for_current_user.return_value = None
        assert _fill() == {"user": {}}


def test_recovered_run_with_a_server_without_a_placeholder_is_not_stopped(recovered):
    env_vars: dict = {"user": {}}
    with patch(CURRENT_USER, return_value=None):
        MCPToolkitService._add_user_token_if_needed({"X-Static": "value"}, env_vars, None)

    assert env_vars == {"user": {}}


def test_binding_hash_function_is_not_a_detection_point(recovered):
    """It runs for every MCP server whatever its auth mode: it must keep returning None without a token."""
    with patch(CURRENT_USER, return_value=None):
        assert MCPToolkitService._get_current_session_binding_hash() is None
