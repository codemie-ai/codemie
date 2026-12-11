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

"""Provider-neutral value objects of the sandbox port."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import Enum


class SandboxState(Enum):
    """The sandbox lifecycle states CodeMie reasons about; anything else a provider reports is ``UNKNOWN``."""

    RUNNING = "running"
    SUSPENDED = "suspended"
    # A crashed sandbox cannot continue: it reads like one that is gone.
    CRASHED = "crashed"
    UNKNOWN = "unknown"


class Readiness(str, Enum):
    PENDING = "PENDING"
    READY = "READY"
    FAILED = "FAILED"


@dataclass(frozen=True)
class Actor:
    name: str
    uid: str
    state: SandboxState
    create_time: datetime | None
    template: str
    source_snapshot: str | None
    # The provider's own name for the state: opaque, for logs only, never compared.
    provider_state: str = ""


@dataclass(frozen=True)
class Snapshot:
    name: str
    uid: str
    readiness: Readiness
    template_name: str
    template_uid: str
    create_time: datetime | None


@dataclass(frozen=True)
class ChannelAddress:
    """Where and how to reach an actor; headers are an immutable tuple of pairs."""

    base_url: str
    authority: str
    headers: tuple[tuple[str, str], ...] = ()

    def headers_map(self) -> Mapping[str, str]:
        return dict(self.headers)


@dataclass(frozen=True)
class Diff:
    """Provider state versus CodeMie's records, in both directions."""

    orphan_actors: tuple[Actor, ...]
    orphan_snapshots: tuple[Snapshot, ...]
    missing_actors: frozenset[str]
    missing_snapshots: frozenset[str]
    # Known actors the provider lists in SandboxState.CRASHED; they are neither missing nor orphans.
    crashed_actors: frozenset[str] = frozenset()
