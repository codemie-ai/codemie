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

"""The sandbox port: what CodeMie needs from a sandbox provider.

Callers mint names with ``new_name()``. Every operation may raise
``ProviderUnavailable``, ``ProviderAuth``, ``ProviderError`` and, where the
outcome of a write is unclear, ``OutcomeUnknown``.

Platform requirements (product spec P1-R1..R11) and what meets each:

- P1-R1 VM-level isolation: a provider duty; the port has no operation for it.
- P1-R2 Lifecycle API in a scoped identity: ``create``, ``get``, ``list``, ``delete`` and the typed errors; the
  provider's ``scope`` bounds what ``list`` and ``diff`` see.
- P1-R3 Suspend and resume with memory: ``suspend`` and ``resume``; ``Capabilities.suspend_with_memory`` states it.
  ``suspend(durable=True)`` means persisted before return. Memory is kept only when
  ``Capabilities.suspend_with_memory`` holds; otherwise a resume restarts the host (Host moved).
- P1-R4 Snapshot, and fork with a new identity: ``snapshot`` and ``create(snapshot=...)``, which names the new
  sandbox itself. Fork of a running sandbox is not used by this backend.
- P1-R5 Platform-signed identity: a provider duty; the backend only reads the result at the channel.
- P1-R6 Ingress that only CodeMie can address: ``channel_address`` plus the provider's channel transport.
- P1-R7 Egress lockdown with an injected identity token: ``ensure_egress_policy``.
- P1-R8 Refusals visible with the sandbox's identity: a provider duty, reported through its logs and alerts.
- P1-R9 Images by digest: a provider duty; ``create(template=...)`` passes the provider's own reference.
- P1-R10 Nothing secret inside the sandbox: a provider duty; no port operation or ``self_check`` verifies it.
- P1-R11 Snapshot durability and retention: ``list_snapshots``, ``delete_snapshot`` and ``diff``; a snapshot is
  kept until CodeMie deletes it. Retention is a provider duty.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from codemie.service.codeminions.sandbox.values import Actor, ChannelAddress, Diff, Snapshot

if TYPE_CHECKING:
    from codemie.service.codeminions.sessions.egress import EgressPolicy


class SandboxPort(Protocol):
    async def create(self, name: str, template: str | None = None, snapshot: str | None = None) -> Actor:
        """Create an actor. ``template=None`` uses the template setting; from a snapshot, pass its recorded template.

        With ``snapshot``, returns a SUSPENDED sandbox; the caller sets egress, then resumes.

        Raises AlreadyExists, SnapshotNotUsable, OutcomeUnknown.
        """
        ...

    async def get(self, name: str) -> Actor:
        """Raises NotFound."""
        ...

    async def list(self) -> list[Actor]:
        """List every actor in the scope."""
        ...

    async def suspend(self, name: str, durable: bool = False) -> Actor:
        """Raises NotFound, InvalidState, OutcomeUnknown."""
        ...

    async def resume(self, name: str) -> Actor:
        """Raises NotFound, InvalidState, OutcomeUnknown."""
        ...

    async def snapshot(self, name: str, actor: Actor) -> Snapshot:
        """Tag the suspended actor as snapshot ``name``.

        Raises NotFound, AlreadyExists, InvalidState, OutcomeUnknown.
        """
        ...

    async def delete(self, name: str, uid: str | None = None) -> None:
        """Delete an actor, optionally only if its uid matches. Raises NotFound, OutcomeUnknown."""
        ...

    async def ensure_egress_policy(self, actor_name: str, policy: EgressPolicy) -> None:
        """Make the actor's egress policy equal ``policy``: create it, or replace the one already there.

        Raises NotFound, InvalidState, OutcomeUnknown.
        """
        ...

    async def get_snapshot(self, name: str) -> Snapshot:
        """Raises NotFound."""
        ...

    async def list_snapshots(self) -> list[Snapshot]:
        """List every snapshot in the scope."""
        ...

    async def delete_snapshot(self, name: str, uid: str | None = None) -> None:
        """Delete a snapshot, optionally only if its uid matches. Raises NotFound, OutcomeUnknown."""
        ...

    async def diff(self, known_actors: set[str], known_snapshots: set[str]) -> Diff:
        """Compare provider state with the names CodeMie knows."""
        ...

    def channel_address(self, name: str, uid: str | None = None) -> ChannelAddress:
        """Address for talking to the running sandbox ``name`` (no RPC); a provider may ignore ``uid``."""
        ...
