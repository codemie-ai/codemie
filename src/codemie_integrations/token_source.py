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

"""The ``TokenSource`` port: live OAuth access tokens for an Api's ``credential()``. The backend implements it."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from codemie_integrations.values import ConsentRequired


@runtime_checkable
class TokenSource(Protocol):
    """Gives an OAuth-backed Api a live access token, refreshing it without a person when it can.

    Synchronous: ``credential()`` runs off the event loop. Missing or revoked consent is ``ConsentRequired``; the core
    never starts a consent flow. Token-store failures raise, and each adapter maps them as it does today.
    """

    def access_token(self, *, provider: str, integration_id: str, user_id: str) -> str | ConsentRequired:
        """The token ``user_id`` holds for the setting ``integration_id`` of ``provider`` (``gitlab``, ``jira``)."""
        ...
