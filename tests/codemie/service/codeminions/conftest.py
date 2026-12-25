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

"""Shared CodeMinions test settings: the egress URLs ``session.start`` is built from (start refuses without them),
the provider settings isolated from the developer's environment (``provider_env.py``), the autouse loop guard
(AC8, ``loop_guard.py``), and the synthetic contract fixtures ``contract_versions`` and ``synthetic_contract``
(``contract_fixture.py``)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from codemie.configs import config
from codemie.configs.customer_config import CustomerConfig
from tests.codemie.service.codeminions.contract_fixture import contract_versions, synthetic_contract
from tests.codemie.service.codeminions.loop_guard import LoopGuard, watch_loop
from tests.codemie.service.codeminions.provider_env import clean_provider_env

__all__ = ["contract_versions", "synthetic_contract"]

GATEWAY_BASE = "https://gateway.example.invalid"
LLM_BASE = "https://llm.example.invalid"


@pytest.fixture(autouse=True)
def codeminions_feature_enabled(monkeypatch):
    """Enable ``features:codeminions`` by default for codeminions service unit tests.

    Tests exercising disabled-mode behavior patch ``feature.codeminions_enabled`` or
    ``CustomerConfig.is_feature_enabled`` explicitly.
    """
    orig = CustomerConfig.is_feature_enabled

    def _is_feature_enabled(self: CustomerConfig, feature_key: str) -> bool:
        if feature_key == "codeminions":
            return True
        return orig(self, feature_key)

    monkeypatch.setattr(CustomerConfig, "is_feature_enabled", _is_feature_enabled)


@pytest.fixture(autouse=True)
def egress_settings(monkeypatch):
    monkeypatch.setattr(config, "CODEMINIONS_GATEWAY_BASE_URL", GATEWAY_BASE)
    monkeypatch.setattr(config, "CODEMINIONS_LLM_BASE_URL", LLM_BASE)


@pytest.fixture(autouse=True)
def provider_env(monkeypatch):
    """No provider setting leaks in from the developer's environment or env files; tests set them with setenv."""
    clean_provider_env(monkeypatch)


@pytest.fixture(autouse=True)
def loop_guard() -> Iterator[LoopGuard]:
    """Every CodeMinions test runs watched (AC8): fails it at teardown when a CodeMinions coroutine blocked the loop.

    Yields the recorder (``loop_guard.hits``).
    """
    with watch_loop() as guard:
        yield guard
    guard.assert_clean()
