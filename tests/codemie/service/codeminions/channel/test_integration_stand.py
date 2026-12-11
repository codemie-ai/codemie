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

"""Opt-in integration check of the E2 channel client against a real stand (AC11).

Skipped unless all of these are set; nothing is contacted otherwise:
  CODEMINIONS_ROUTER_BASE_URL, CODEMINIONS_ROUTER_CA_PATH, CODEMINIONS_ROUTER_BUNDLE_PATH,
  CODEMINIONS_ROUTER_TLS_SERVER_NAME, CODEMINIONS_STAND_ACTOR  (<atespace>/<name> of a stand actor)
  (optional: CODEMINIONS_STAND_AUTHORITY, otherwise derived from the actor like the Substrate adapter does)

Run it explicitly:
  CODEMINIONS_ROUTER_BASE_URL=... CODEMINIONS_ROUTER_CA_PATH=... CODEMINIONS_ROUTER_BUNDLE_PATH=... \\
  CODEMINIONS_ROUTER_TLS_SERVER_NAME=... CODEMINIONS_STAND_ACTOR=<atespace>/<name> \\
  poetry run pytest tests/codemie/service/codeminions/channel/test_integration_stand.py -n 0 -q -rs

The test calls only health() with a dummy token. It never calls hello and changes nothing on the stand; the
router answers 200, or rejects the dummy token, which the client reports as HostMoved caused by ChannelUnauthorized.
"""

from __future__ import annotations

import os

import pytest

from codemie.clients.codeminions_contract import contract as contract_module
from codemie.service.codeminions.channel.client import ChannelClient
from codemie.service.codeminions.channel.errors import ChannelUnauthorized, HostMoved
from codemie.service.codeminions.sandbox.substrate.transport import RouterSettings, RouterTransport
from codemie.service.codeminions.sandbox.substrate.settings import SubstrateSettings
from codemie.service.codeminions.sandbox.values import ChannelAddress
from tests.codemie.service.codeminions.provider_env import set_provider_env

_REQUIRED = (
    "CODEMINIONS_ROUTER_BASE_URL",
    "CODEMINIONS_ROUTER_CA_PATH",
    "CODEMINIONS_ROUTER_BUNDLE_PATH",
    "CODEMINIONS_ROUTER_TLS_SERVER_NAME",
    "CODEMINIONS_STAND_ACTOR",
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not all(os.environ.get(name) for name in _REQUIRED),
        reason="set CODEMINIONS_ROUTER_BASE_URL/CA_PATH/BUNDLE_PATH/TLS_SERVER_NAME and CODEMINIONS_STAND_ACTOR "
        "to run against a real stand",
    ),
]


# Read at import: the autouse provider_env fixture clears the provider variables before each test.
_STAND_ENV = {name: os.environ.get(name, "") for name in _REQUIRED if name != "CODEMINIONS_STAND_ACTOR"}


def _address() -> ChannelAddress:
    actor = os.environ["CODEMINIONS_STAND_ACTOR"]
    atespace, _, name = actor.partition("/")
    authority = os.environ.get("CODEMINIONS_STAND_AUTHORITY") or f"{name}.{atespace}.actors.resources.substrate.ate.dev"
    return ChannelAddress(
        base_url="",
        authority=authority,
        headers=(("ate-target-actor", actor),),
    )


async def test_stand_health_reachable(monkeypatch):
    set_provider_env(monkeypatch, _STAND_ENV)
    settings = RouterSettings.load()
    transport = RouterTransport(settings, SubstrateSettings.load())
    try:
        client = ChannelClient(transport)
        try:
            body = await client.health(
                _address(), "dummy-token", "it-health-session", None, version=contract_module.current()
            )
        except HostMoved as moved:
            assert isinstance(moved.cause, ChannelUnauthorized)
        else:
            assert isinstance(body, dict)
    finally:
        await transport.close()
