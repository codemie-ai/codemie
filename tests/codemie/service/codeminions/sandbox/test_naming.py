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

"""Tests for sandbox naming, values and typed errors."""

from __future__ import annotations

import dataclasses
from datetime import datetime, timezone

import pytest

from codemie.service.codeminions.sandbox.errors import (
    AlreadyExists,
    InvalidState,
    NotFound,
    OutcomeUnknown,
    ProviderAuth,
    ProviderError,
    ProviderUnavailable,
    SandboxError,
    SnapshotNotUsable,
)
from codemie.service.codeminions.sandbox.naming import is_codemie_name, new_name
from codemie.service.codeminions.sandbox.values import (
    Actor,
    ChannelAddress,
    Diff,
    Readiness,
    Snapshot,
)


# Fixed literals: parametrize ids must be identical across pytest-xdist workers.
_UUID4 = "3f2b8c1e-4d5a-4e6f-9a7b-1c2d3e4f5a6b"
_UUID1 = "6ba7b810-9dad-11d1-80b4-00c04fd430c8"


def test_new_name_is_unique_and_matches_shape():
    names = {new_name() for _ in range(1000)}

    assert len(names) == 1000
    assert all(is_codemie_name(n) for n in names)
    assert all(n.startswith("cm-") for n in names)


@pytest.mark.parametrize(
    "name",
    [
        "cm-x",
        "",
        "cm-" + _UUID4.upper(),
        _UUID4,
        "xx-" + _UUID4,
        "cm-" + _UUID1,
        "cm-" + _UUID4 + "\n",
        " cm-" + _UUID4,
        "cm-" + _UUID4 + "-extra",
    ],
)
def test_is_codemie_name_rejects(name):
    assert not is_codemie_name(name)


def test_values_are_frozen():
    actor = Actor("n", "u", "RUNNING", datetime.now(timezone.utc), "tpl", None)
    snap = Snapshot("s", "u", Readiness.READY, "tpl", "tu", None)
    addr = ChannelAddress("http://h", "auth", (("k", "v"),))
    diff = Diff((actor,), (snap,), frozenset({"a"}), frozenset())

    for value in (actor, snap, addr, diff):
        with pytest.raises(dataclasses.FrozenInstanceError):
            value.name = "x" if hasattr(value, "name") else None  # type: ignore[attr-defined]
    assert hash(addr) == hash(ChannelAddress("http://h", "auth", (("k", "v"),)))
    assert {r.name for r in Readiness} == {"PENDING", "READY", "FAILED"}


def test_errors_carry_attributes():
    assert SnapshotNotUsable("not ready").reason == "not ready"
    assert OutcomeUnknown("cm-1").name == "cm-1"
    assert ProviderUnavailable("down").reason == "down"
    for cls in (NotFound, AlreadyExists, InvalidState, ProviderAuth, ProviderError):
        assert issubclass(cls, SandboxError)
    for exc in (SnapshotNotUsable("r"), OutcomeUnknown("n"), ProviderUnavailable("r")):
        assert isinstance(exc, SandboxError)
