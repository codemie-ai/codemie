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

"""``speaking_version``: the binding's stored contract version, else the build's current; an unserved one is typed."""

from __future__ import annotations

import pytest

from codemie.clients.codeminions_contract import contract as contract_module
from codemie.rest_api.models.codeminions import CodeMinionsBinding
from codemie.service.codeminions.channel.answers import speaking_version
from codemie.service.codeminions.channel.errors import ChannelError, ContractNotServed
from tests.codemie.service.codeminions.contract_fixture import N


def _binding(version: int | None) -> CodeMinionsBinding:
    return CodeMinionsBinding(session_id="s", actor_name="a", contract_version=version)


def test_no_binding_speaks_current(synthetic_contract):
    assert speaking_version(None) == contract_module.current() == N


def test_a_binding_without_a_version_speaks_current(synthetic_contract):
    assert speaking_version(_binding(None)) == N


@pytest.mark.parametrize("stored", [N - 1, N, N + 1])
def test_a_stored_served_version_is_returned(synthetic_contract, stored):
    assert speaking_version(_binding(stored)) == stored


def test_a_version_above_current_is_newer(contract_versions):
    contract_versions(current=N, versions=[N - 1, N])

    with pytest.raises(ContractNotServed) as raised:
        speaking_version(_binding(N + 1))

    assert isinstance(raised.value, ChannelError)
    assert (raised.value.version, raised.value.newer) == (N + 1, True)


def test_a_version_below_the_oldest_listed_is_retired(contract_versions):
    contract_versions(current=N + 1, versions=[N, N + 1])

    with pytest.raises(ContractNotServed) as raised:
        speaking_version(_binding(N - 1))

    assert (raised.value.version, raised.value.newer) == (N - 1, False)
