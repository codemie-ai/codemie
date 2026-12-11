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

"""The Substrate provider's self-check holds the confinement check (AC12)."""

from __future__ import annotations

import grpc
import pytest
import pytest_asyncio
from pydantic import ValidationError

from codemie.configs import config
from codemie.service.codeminions.channel.client import ChannelTiming
from codemie.service.codeminions.sandbox.substrate.ateapi.v1 import ateapi_pb2
from codemie.service.codeminions.sandbox.substrate.provider import CONFINEMENT_REASON, SUBSTRATE
from codemie.service.codeminions.sandbox.substrate.transport import RouterTransport
from codemie.service.codeminions.sandbox.substrate.settings import SENTINEL_ATESPACE
from tests.codemie.service.codeminions.provider_env import set_provider_env
from tests.codemie.service.codeminions.sandbox.substrate.conftest import TEST_SERVER_NAME, FakeStatus

ATESPACE = "cm-test"


def _list_actors(confined: bool):
    def answer(request, context):
        if request.atespace == SENTINEL_ATESPACE and not confined:
            return FakeStatus(grpc.StatusCode.PERMISSION_DENIED, "no role")
        return ateapi_pb2.ListActorsResponse()

    return answer


def _substrate_env(substrate_fake, substrate_pki) -> dict[str, object]:
    return {
        "CODEMINIONS_SUBSTRATE_ENDPOINT": substrate_fake.address,
        "CODEMINIONS_SUBSTRATE_ATESPACE": ATESPACE,
        "CODEMINIONS_SUBSTRATE_CA_PATH": substrate_pki.ca_path,
        "CODEMINIONS_SUBSTRATE_BUNDLE_PATH": substrate_pki.bundle_path,
        "CODEMINIONS_SUBSTRATE_TLS_SERVER_NAME": TEST_SERVER_NAME,
        "CODEMINIONS_SUBSTRATE_VERSION": "v1.0.0",
    }


@pytest_asyncio.fixture
async def instance(substrate_fake, substrate_pki, monkeypatch):
    set_provider_env(monkeypatch, _substrate_env(substrate_fake, substrate_pki))
    built = SUBSTRATE.build(config, lambda: None)
    assert not isinstance(built, str)
    try:
        yield built
    finally:
        await built.close()


@pytest.mark.asyncio
async def test_sentinel_permission_denied_passes(substrate_fake, instance):
    substrate_fake.set_default("ListActors", _list_actors(confined=False))

    assert await instance.self_check() is None
    assert [c.request.atespace for c in substrate_fake.calls_to("ListActors")] == [ATESPACE, SENTINEL_ATESPACE]


@pytest.mark.asyncio
async def test_sentinel_listing_that_succeeds_returns_the_confinement_reason(substrate_fake, instance):
    substrate_fake.set_default("ListActors", _list_actors(confined=True))

    assert await instance.self_check() == CONFINEMENT_REASON
    assert CONFINEMENT_REASON == (
        "client identity holds roles outside the atespace setting CODEMINIONS_SUBSTRATE_ATESPACE"
    )


def test_instance_reports_its_scope_and_capabilities(instance):
    assert instance.scope == ATESPACE
    assert instance.capabilities().suspend_with_memory is True
    assert instance.reprobe_interval_s == 30


def test_empty_endpoint_is_a_static_reason_and_not_configured():
    assert SUBSTRATE.configured(config) is False
    assert SUBSTRATE.build(config, lambda: None) == "CODEMINIONS_SUBSTRATE_ENDPOINT is not set"


def test_malformed_setting_is_configured_and_build_raises(monkeypatch):
    set_provider_env(monkeypatch, {"CODEMINIONS_ROUTER_POOL_SIZE": "many"})

    assert SUBSTRATE.configured(config) is True
    with pytest.raises(ValidationError):
        SUBSTRATE.build(config, lambda: None)
    # The router variables are parsed with the Substrate ones, so the reason names both families.
    assert SUBSTRATE.reasons.construction == (
        "CODEMINIONS_SUBSTRATE_*/CODEMINIONS_ROUTER_* settings could not be applied"
    )


@pytest.mark.asyncio
async def test_transport_is_a_router_transport_carrying_the_router_env_timing(
    substrate_fake, substrate_pki, monkeypatch
):
    env = _substrate_env(substrate_fake, substrate_pki)
    env.update(
        {
            "CODEMINIONS_ROUTER_WAIT_MARGIN_S": 4,
            "CODEMINIONS_ROUTER_REQUEST_TIMEOUT_S": 6,
            "CODEMINIONS_ROUTER_POOL_SIZE": 7,
            "CODEMINIONS_ROUTER_POOL_TIMEOUT_S": 2,
        }
    )
    set_provider_env(monkeypatch, env)
    built = SUBSTRATE.build(config, lambda: None)
    assert not isinstance(built, str)
    try:
        transport = built.transport()
        try:
            assert isinstance(transport, RouterTransport)
            assert transport.timing == ChannelTiming(
                wait_margin_s=4, request_timeout_s=6, pool_timeout_s=2, pool_size=7
            )
        finally:
            await transport.close()
    finally:
        await built.close()
