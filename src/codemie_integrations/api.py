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

"""The ``IntegrationApi`` protocol: one implementation per integration type, built from its config model."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from codemie_integrations.token_source import TokenSource
from codemie_integrations.values import (
    ApiRequest,
    ConsentRequired,
    CredentialFacts,
    CredentialNeeds,
    CredentialPlan,
    Operation,
    Origin,
    Refusal,
    Route,
    Upstream,
)


@runtime_checkable
class IntegrationApi(Protocol):
    """What the tools and the gateway ask of an integration. No I/O except through ``TokenSource``."""

    def upstream(self) -> Upstream:
        """The primary origin and base path from the config, plus named extras (GitHub's API origin)."""
        ...

    def route(self, origin: Origin, path: str) -> Route | None:
        """``api`` or ``git`` when this Api serves ``path`` at ``origin``; None when it does not."""
        ...

    def classify(self, req: ApiRequest) -> Operation:
        """What the request does: read, write or push."""
        ...

    def credential_needs(self) -> CredentialNeeds:
        """The request facts ``credential()`` needs: nothing for a token."""
        ...

    def credential_kinds(self) -> frozenset[str]:
        """The kinds the plan will hold (``CredentialPlan.kinds()``), known before any secret is read."""
        ...

    def credential(self, facts: CredentialFacts, tokens: TokenSource) -> CredentialPlan | ConsentRequired | Refusal:
        """The credential for a request; secrets go through ``require_secret``, so the no-secret marker refuses."""
        ...
