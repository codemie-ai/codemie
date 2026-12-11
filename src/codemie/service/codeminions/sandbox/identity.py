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

"""Port: who a sandbox is, as a provider vouches for it.

A provider supplies a verifier that turns the identity the gateway verified for a caller token into a
`SandboxIdentity`, or a `Deny`. The verifier also says where the token travels on the request. Nothing here
names a provider.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from codemie.service.integration_gateway.types import Deny, VerifiedIdentity


@dataclass(frozen=True)
class SandboxIdentity:
    provider: str
    scope: str
    name: str
    uid: str


class SandboxIdentityVerifier(Protocol):
    token_header: str  # default "authorization"
    token_scheme: str  # default "Bearer"; "" means the header holds the raw token

    def identify(self, identity: VerifiedIdentity) -> SandboxIdentity | Deny:
        """The sandbox this verified identity is, or a Deny for an identity that is not one of this provider's."""
        ...
