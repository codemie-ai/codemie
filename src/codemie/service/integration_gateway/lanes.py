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

"""Lanes: the two load bounds a decision runs under, picked from the request address alone.

A request whose `host[:port]` is a public host (any customer-config `public_host_groups` group) runs on the fast
lane; every other one on the integration lane. Each lane has its own slots, its own wait for a slot and its own audit
sink.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from codemie.service.integration_gateway.seams import AuditSink


class LaneName(StrEnum):
    INTEGRATION = "integration"
    FAST = "fast"


@dataclass(frozen=True)
class Lane:
    """One load bound: `slots` decisions at once; a full lane waits up to `wait_seconds` (0: refuses at once)."""

    name: LaneName
    slots: asyncio.Semaphore
    wait_seconds: float
    audit: AuditSink
