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

"""Substrate's sandbox identity: the actor claim of the verified caller token.

Logs never carry claims or tokens; a refusal says only that the claim is invalid.
"""

from __future__ import annotations

from codemie.service.codeminions.sandbox.identity import SandboxIdentity
from codemie.service.codeminions.sandbox.substrate.settings import SubstrateSettings
from codemie.service.integration_gateway.types import Deny, DenyReason, VerifiedIdentity

__all__ = ["SubstrateIdentityVerifier"]

_ACTOR_CLAIM = "actor.ate.dev"
_INVALID = Deny(DenyReason.INVALID_CALLER, "invalid actor claim")


class SubstrateIdentityVerifier:
    # a header name, not a secret
    token_header = "authorization"  # noqa: S105
    # an auth scheme, not a secret
    token_scheme = "Bearer"  # noqa: S105

    def identify(self, identity: VerifiedIdentity) -> SandboxIdentity | Deny:
        claim = identity.claims.get(_ACTOR_CLAIM)
        if not isinstance(claim, dict):
            return _INVALID
        name, uid, atespace = claim.get("actorName"), claim.get("actorUID"), claim.get("atespace")
        if not (isinstance(name, str) and name and isinstance(uid, str) and uid):
            return _INVALID
        expected = SubstrateSettings.load().atespace
        if not expected or atespace != expected:
            return _INVALID
        return SandboxIdentity("substrate", atespace, name, uid)
