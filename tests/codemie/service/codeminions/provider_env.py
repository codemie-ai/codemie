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

"""Isolate the sandbox provider's settings from the developer's environment and env files.

The provider reads ``CODEMINIONS_SUBSTRATE_*`` and ``CODEMINIONS_ROUTER_*`` from the process environment and the
same env files as ``Config``; tests set them with ``monkeypatch.setenv`` on top of a clean slate.
"""

from __future__ import annotations

import pytest

from codemie.service.codeminions.sandbox.substrate.settings import SubstrateEnv


def clean_provider_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unset every provider variable and stop the provider from reading env files for this test."""
    for name in SubstrateEnv.model_fields:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setitem(SubstrateEnv.model_config, "env_file", None)


def set_provider_env(monkeypatch: pytest.MonkeyPatch, values: dict[str, object]) -> None:
    """Set provider variables as the environment would hold them (strings)."""
    for name, value in values.items():
        monkeypatch.setenv(name, str(value))
