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

"""Provider selection: the setting value maps to a provider handle (AC6, AC6b)."""

from __future__ import annotations

import pytest

from codemie.service.codeminions.sandbox.providers import resolve
from codemie.service.codeminions.sandbox.substrate.provider import SUBSTRATE


@pytest.mark.parametrize("name", ["", "substrate"])
def test_empty_and_substrate_resolve_to_the_substrate_handle(name):
    assert resolve(name) is SUBSTRATE


@pytest.mark.parametrize("name", [" substrate ", "Substrate", "SUBSTRATE"])
def test_case_and_padding_do_not_matter(name):
    assert resolve(name) is SUBSTRATE


@pytest.mark.parametrize("name", ["kata", "e2b", "none", "substrate2"])
def test_any_other_value_resolves_to_none(name):
    assert resolve(name) is None
