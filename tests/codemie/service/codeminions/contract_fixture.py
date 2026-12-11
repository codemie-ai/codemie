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

"""A synthetic contract index for tests of contract versions: only v1 is vendored, so other versions are made up.

Usage: both fixtures are registered by ``tests/codemie/service/codeminions/conftest.py``, so any test under that
directory requests them by name (elsewhere, import them into the test module's namespace)::

    from tests.codemie.service.codeminions.contract_fixture import N

    def test_speaks_n(synthetic_contract):          # current() == N, the index lists N-1, N, N+1
        assert contract_module.current() == N

    def test_declares_its_own(contract_versions):  # declare what is current and what is listed
        contract_versions(current=5, versions=[4, 5])

``contract_versions(current=..., versions=...)`` patches ``contract._index`` with an index whose ``current`` and
``versions`` are the ones given; every listed version is a copy of the vendored v1 entry and its schema directory
points at the vendored v1 schemas (``contract.ROOT`` is moved to a tmp dir), so ``load``, validation and
``ChannelClient`` all work at a synthetic version. ``answers.contract_for`` is cleared before and after the test so
no contract of the synthetic index outlives it. It may be called again within a test to change the index.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Iterable

import pytest

from codemie.clients.codeminions_contract import contract as contract_module
from codemie.service.codeminions.channel.answers import contract_for

# The synthetic current version of `synthetic_contract`; N - 1 and N + 1 are listed too.
N = 2

_VENDORED_ROOT = contract_module.ROOT


def _vendored_index() -> dict:
    return json.loads((_VENDORED_ROOT / "index.json").read_text())


@pytest.fixture
def contract_versions(monkeypatch, tmp_path) -> Callable[..., None]:
    """A function ``(current, versions)`` that serves a synthetic contract index for the rest of the test."""
    vendored = _vendored_index()
    template = vendored["versions"][str(vendored["current"])]
    template_dir = _VENDORED_ROOT / "schemas" / f"v{vendored['current']}"
    schemas = tmp_path / "schemas"
    schemas.mkdir()

    def serve(*, current: int, versions: Iterable[int]) -> None:
        listed = sorted(set(versions))
        index = {**vendored, "current": current, "versions": {str(v): copy.deepcopy(template) for v in listed}}
        for version in listed:
            link = schemas / f"v{version}"
            if not link.exists():
                link.symlink_to(template_dir, target_is_directory=True)
        monkeypatch.setattr(contract_module, "_index", lambda: index)
        monkeypatch.setattr(contract_module, "ROOT", tmp_path)
        contract_for.cache_clear()

    contract_for.cache_clear()
    yield serve
    contract_for.cache_clear()


@pytest.fixture
def synthetic_contract(contract_versions) -> int:
    """``current()`` is ``N`` and the index lists ``N - 1``, ``N`` and ``N + 1``; returns ``N``."""
    contract_versions(current=N, versions=[N - 1, N, N + 1])
    return N
