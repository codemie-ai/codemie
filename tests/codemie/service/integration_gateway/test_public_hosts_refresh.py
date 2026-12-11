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

"""AR-3: a public host group removed from the customer config file closes without a restart, within REFRESH_SECONDS,
for the lane choice (the union of every group) and for the caller's allow alike; the form's list follows too."""

from __future__ import annotations

import importlib
import os

import pytest
import yaml

from codemie.configs.public_hosts import REFRESH_SECONDS, PublicHostGroupsReader, parse_public_host_groups
from codemie.service.codeminions_chat.public_host_groups import configured_groups
from codemie.service.integration_gateway.lanes import LaneName
from codemie.service.integration_gateway.public_hosts import customer_public_hosts
from codemie.service.integration_gateway.types import Allow, Deny, DenyReason
from tests.codemie.service.integration_gateway.test_lanes import LaneSetup, _registry

# The caller (FakeKind) holds "npm"; REGISTRY_AT is on registry.example.
NPM = {"id": "npm", "label": "npm", "hosts": ["registry.example"]}
MIRROR = {"id": "mirror", "label": "mirror", "hosts": ["registry.example"]}
OTHER = {"id": "other", "label": "other", "hosts": ["other.example"]}


class _Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def config_file(tmp_path, monkeypatch):
    """The customer config file the process reads, with a test clock; yields (write, clock)."""
    path = tmp_path / "customer-config.yaml"
    clock = _Clock()
    version = [0]

    def write(*groups: dict) -> None:
        path.write_text(yaml.dump({"components": [], "public_host_groups": list(groups)}))
        version[0] += 1
        os.utime(path, ns=(version[0], version[0]))

    write(NPM, OTHER)
    reader = PublicHostGroupsReader(path, parse_public_host_groups([NPM, OTHER]), clock=clock)
    # By module object: `codemie.configs.customer_config` as a dotted path names the instance the package re-exports.
    monkeypatch.setattr(importlib.import_module("codemie.configs.customer_config"), "public_host_groups_reader", reader)
    return write, clock


def _gateway() -> LaneSetup:
    s = LaneSetup()
    s.decider._public_hosts = customer_public_hosts  # the wiring the gateway app uses (`build_gateway_app`)
    return s


def _reason(result) -> DenyReason:
    assert isinstance(result, Deny)
    return result.reason


@pytest.mark.asyncio
async def test_a_removed_caller_group_is_public_host_not_allowed_after_the_bound(config_file):
    write, clock = config_file
    s = _gateway()
    assert isinstance((await s.decider.decide(_registry()))[0], Allow)
    write(MIRROR, OTHER)  # the admin removes "npm"; the host stays public through a group the caller lacks
    clock.now += REFRESH_SECONDS - 1
    assert isinstance((await s.decider.decide(_registry()))[0], Allow)  # inside the bound
    clock.now += 1
    result, _ = await s.decider.decide(_registry())
    assert _reason(result) is DenyReason.PUBLIC_HOST_NOT_ALLOWED
    assert s.kind.lanes == [LaneName.FAST] * 3


@pytest.mark.asyncio
async def test_a_host_no_group_holds_any_more_leaves_the_fast_lane_after_the_bound(config_file):
    write, clock = config_file
    s = _gateway()
    await s.decider.decide(_registry())
    write(OTHER)  # registry.example is in no group: an integration address now
    clock.now += REFRESH_SECONDS
    result, _ = await s.decider.decide(_registry())
    assert _reason(result) is DenyReason.NO_INTEGRATION
    assert s.kind.lanes == [LaneName.FAST, LaneName.INTEGRATION]


@pytest.mark.asyncio
async def test_a_broken_edit_keeps_the_last_good_groups_on_the_gateway(config_file):
    write, clock = config_file
    s = _gateway()
    write({"id": "npm", "label": "npm", "hosts": ["Not A Host"]})
    clock.now += REFRESH_SECONDS
    assert isinstance((await s.decider.decide(_registry()))[0], Allow)
    assert s.kind.lanes == [LaneName.FAST]


def test_the_form_lists_the_refreshed_groups(config_file):
    write, clock = config_file
    write(OTHER)
    clock.now += REFRESH_SECONDS
    assert [group.id for group in configured_groups()] == ["other"]
