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


"""Push binding entry kept for the existing tests: the logic lives in the git smart-HTTP protocol handler."""

from __future__ import annotations

from codemie.service.integration_gateway.approvals import PROBE, GitPushBinding, ProbeType
from codemie.service.integration_gateway.protocol import ProtocolRequest, RawFacts
from codemie.service.integration_gateway.protocol_git import GIT_SMART_HTTP, MAX_PUSH_REFS
from codemie.service.integration_gateway.types import Deny

__all__ = ["MAX_PUSH_REFS", "PROBE", "push_binding"]


def push_binding(
    integration: str, url: str, body_prefix: bytes, body_complete: bool
) -> GitPushBinding | Deny | ProbeType:
    """Bind a push to its exact `{ref: new sha}` set; `PROBE` for a body of exactly a flush (nothing is written)."""
    # kept for the existing tests; remove in F25
    request = ProtocolRequest(
        "POST", "", url, integration, raw=RawFacts(body_complete=body_complete), body_prefix=body_prefix
    )
    return GIT_SMART_HTTP.bind_push(request)
