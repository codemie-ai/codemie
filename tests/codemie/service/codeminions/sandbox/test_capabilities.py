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

from __future__ import annotations

import dataclasses

import pytest

from codemie.service.codeminions.sandbox.capabilities import Capabilities


def test_capabilities_is_frozen():
    caps = Capabilities(suspend_with_memory=False, snapshot_kind="tag")
    with pytest.raises(dataclasses.FrozenInstanceError):
        caps.snapshot_kind = "other"  # type: ignore[misc]


def test_capabilities_fields_are_exactly_the_two_declared():
    assert [f.name for f in dataclasses.fields(Capabilities)] == ["suspend_with_memory", "snapshot_kind"]
