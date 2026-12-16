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

"""A recovered run with no user token stops at the broker exchange. Other runs keep today's behaviour."""

import asyncio
from unittest.mock import patch

import pytest

from codemie.core.exceptions import USER_TOKEN_REQUIRED_CAUSE, UserTokenRequiredException
from codemie.rest_api.security.user_context import reset_recovered_run, set_recovered_run
from codemie.service.security.principal_token_resolver import PrincipalType
from codemie.service.security.token_providers.broker_token_exchange_provider import BrokerTokenExchangeProvider

RESOLVE = "codemie.service.security.token_providers.broker_token_exchange_provider.resolve_current_bearer_token"
SECRET = "secret-test-token"


@pytest.fixture
def recovered():
    token = set_recovered_run(True)
    yield
    reset_recovered_run(token)


@pytest.fixture
def provider():
    with patch("codemie.service.security.token_providers.broker_token_exchange_provider.config") as cfg:
        cfg.BROKER_TOKEN_URLS = ""
        cfg.BROKER_TOKEN_REALMS = ""
        cfg.BROKER_TOKEN_BROKERS = ""
        yield BrokerTokenExchangeProvider()


def test_recovered_run_without_a_token_raises_the_token_stop(recovered, provider):
    with patch(RESOLVE, return_value=(None, None)):
        with pytest.raises(UserTokenRequiredException) as exc_info:
            asyncio.run(provider._aget_token())

    assert exc_info.value.payload == {
        "error": "authentication_required",
        "cause": USER_TOKEN_REQUIRED_CAUSE,
        "step_kind": "broker_exchange",
    }


def test_recovered_run_with_only_a_client_token_raises_the_token_stop(recovered, provider):
    with patch(RESOLVE, return_value=(SECRET, PrincipalType.CLIENT)):
        with pytest.raises(UserTokenRequiredException) as exc_info:
            asyncio.run(provider._aget_token())

    assert SECRET not in str(exc_info.value.payload)


def test_recovered_run_with_a_user_token_goes_on(recovered, provider):
    with patch(RESOLVE, return_value=(SECRET, PrincipalType.USER)):
        assert asyncio.run(provider._aget_token()) == SECRET


def test_flag_off_without_a_token_returns_none(provider):
    with patch(RESOLVE, return_value=(None, None)):
        assert asyncio.run(provider._aget_token()) is None


def test_flag_off_with_a_client_token_passes_it_through(provider):
    with patch(RESOLVE, return_value=(SECRET, PrincipalType.CLIENT)):
        assert asyncio.run(provider._aget_token()) == SECRET
