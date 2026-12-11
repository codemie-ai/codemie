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

"""Substrate implementation of the sandbox port.

Reads map gRPC statuses with ``_read_error``; mutations with ``_mutation_error`` (never retried, an ambiguous status
raises ``OutcomeUnknown`` carrying the name to reconcile by). Both share ``_note_probe_trigger`` so a status that
signals trouble reaching the provider asks for a re-probe in one place.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import replace
from datetime import datetime, UTC
from typing import TYPE_CHECKING, Any

import grpc
from google.protobuf.message import Message

from codemie.service.codeminions.sandbox.substrate.ateapi.v1 import ateapi_pb2 as pb
from codemie.service.codeminions.sandbox.substrate.ateapi.v1 import ateapi_pb2_grpc as pb_grpc
from codemie.configs.logger import logger
from codemie.service.codeminions.sandbox.substrate.channel import ChannelManager
from codemie.service.codeminions.sandbox.errors import (
    AlreadyExists,
    InvalidState,
    NotFound,
    OutcomeUnknown,
    ProviderAuth,
    ProviderError,
    SandboxError,
    SnapshotNotUsable,
)
from codemie.service.codeminions.sandbox.naming import is_codemie_name
from codemie.service.codeminions.sandbox.substrate.settings import SubstrateSettings
from codemie.service.codeminions.sandbox.values import (
    Actor,
    ChannelAddress,
    Diff,
    Readiness,
    SandboxState,
    Snapshot,
)

# Statuses that mean "the provider may be unreachable or our credentials stopped working": the availability
# verdict should be re-probed after such a call. The call itself still raises its own typed error.
_PROBE_DUE_CODES = frozenset(
    {grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED, grpc.StatusCode.UNAUTHENTICATED}
)
_AUTH_CODES = frozenset({grpc.StatusCode.PERMISSION_DENIED, grpc.StatusCode.UNAUTHENTICATED})

_TARGET_ACTOR_HEADER = "ate-target-actor"

if TYPE_CHECKING:
    from codemie.service.codeminions.sessions.egress import EgressPolicy, EgressRule


def _to_datetime(has_value: bool, stamp: Any) -> datetime | None:
    """Protobuf Timestamp to an aware UTC datetime; None when the field is unset."""
    if not has_value:
        return None
    return stamp.ToDatetime(tzinfo=UTC)


_STATE_BY_NAME = {
    "ACTOR_STATE_RUNNING": SandboxState.RUNNING,
    "ACTOR_STATE_SUSPENDED": SandboxState.SUSPENDED,
    "ACTOR_STATE_CRASHED": SandboxState.CRASHED,
}


def _state_name(state: int) -> str:
    """ActorState enum name; a number this vendored proto does not know (a newer v1.0.x) gets a stable placeholder."""
    if state in pb.ActorState.values():
        return pb.ActorState.Name(state)
    return f"ACTOR_STATE_UNKNOWN_{state}"


def _actor_value(actor: pb.Actor) -> Actor:
    """Map a protobuf Actor: state is the neutral member (names this adapter does not map read UNKNOWN),
    provider_state the ActorState enum name, source_snapshot the source tag name or None."""
    meta = actor.metadata
    provider_state = _state_name(actor.status.state)
    return Actor(
        name=meta.name,
        uid=meta.uid,
        state=_STATE_BY_NAME.get(provider_state, SandboxState.UNKNOWN),
        provider_state=provider_state,
        create_time=_to_datetime(meta.HasField("create_time"), meta.create_time),
        template=actor.actor_template.name,
        source_snapshot=actor.source_tag.name if actor.HasField("source_tag") and actor.source_tag.name else None,
    )


def _readiness(tag: pb.Tag) -> Readiness:
    """Tag readiness from the durable storage state of its snapshot.

    COMPLETED is READY; PENDING, UNSPECIFIED or no snapshot recorded yet is PENDING. The Substrate proto has no
    failed storage state, so FAILED is never produced from a read today.
    """
    durable = tag.status.snapshot.durable_snapshot
    if tag.status.snapshot.HasField("durable_snapshot") and durable.state == pb.SNAPSHOT_STORAGE_STATE_COMPLETED:
        return Readiness.READY
    return Readiness.PENDING


def _snapshot_value(tag: pb.Tag, template_name: str) -> Snapshot:
    meta = tag.metadata
    return Snapshot(
        name=meta.name,
        uid=meta.uid,
        readiness=_readiness(tag),
        template_name=template_name,
        template_uid=tag.status.actor_template_uid,
        create_time=_to_datetime(meta.HasField("create_time"), meta.create_time),
    )


class SubstrateAdapter:
    """Sandbox port over the Substrate Control API."""

    def __init__(self, settings: SubstrateSettings, channels: ChannelManager, on_probe_due: Callable[[], None]):
        self._settings = settings
        self._channels = channels
        self._on_probe_due = on_probe_due

    # --- plumbing shared by reads and (later) mutations -------------------------------------------------------

    async def _stub(self) -> pb_grpc.ControlStub:
        """A stub on the current channel; fetched per call so a rotated CA or bundle is picked up."""
        return pb_grpc.ControlStub(await self._channels.get())

    def _note_probe_trigger(self, code: grpc.StatusCode, *, deadline_counts: bool = True) -> None:
        """Ask for a re-probe on a trouble status; a mutation's deadline says nothing about reachability."""
        if code == grpc.StatusCode.DEADLINE_EXCEEDED and not deadline_counts:
            return
        if code in _PROBE_DUE_CODES:
            self._on_probe_due()

    @staticmethod
    def _describe(operation: str, error: grpc.aio.AioRpcError) -> str:
        return f"{operation} failed: {error.code().name}: {error.details() or ''}".strip()

    def _read_error(self, operation: str, error: grpc.aio.AioRpcError) -> SandboxError:
        """Read mapping: NOT_FOUND, auth statuses, everything else; also flags a re-probe when due."""
        code = error.code()
        self._note_probe_trigger(code)
        logger.warning(f"Substrate read failed: operation={operation}, code={code.name}")
        message = self._describe(operation, error)
        if code == grpc.StatusCode.NOT_FOUND:
            return NotFound(message)
        if code in _AUTH_CODES:
            return ProviderAuth(message)
        return ProviderError(message)

    async def _read(self, operation: str, method: str, request: Message) -> Any:
        stub = await self._stub()
        try:
            return await getattr(stub, method)(request, timeout=self._settings.read_deadline_s)
        except grpc.aio.AioRpcError as error:
            raise self._read_error(operation, error) from error

    async def _list_all(self, operation: str, method: str, request_type: type[Message], items: str) -> list[Any]:
        """Follow ``next_page_token`` until the last page; always sends the atespace setting.

        A token the provider already returned would loop forever, so it raises ``ProviderError`` instead.
        """
        collected: list[Any] = []
        seen: set[str] = set()
        token = ""
        while True:
            request = request_type(atespace=self._settings.atespace, options=pb.ListOptions(page_token=token))
            response = await self._read(operation, method, request)
            collected.extend(getattr(response, items))
            token = response.next_page_token
            if not token:
                return collected
            if token in seen:
                logger.warning(f"Substrate list repeated a page token: operation={operation}")
                raise ProviderError(f"{operation} failed: provider repeated a page token")
            seen.add(token)

    def _ref(self, name: str) -> pb.ObjectRef:
        return pb.ObjectRef(atespace=self._settings.atespace, name=name)

    # --- reads --------------------------------------------------------------------------------------------------

    async def get(self, name: str) -> Actor:
        actor = await self._read("get actor", "GetActor", pb.GetActorRequest(actor=self._ref(name)))
        return _actor_value(actor)

    async def list(self) -> list[Actor]:
        actors = await self._list_all("list actors", "ListActors", pb.ListActorsRequest, "actors")
        return [_actor_value(actor) for actor in actors]

    async def get_snapshot(self, name: str) -> Snapshot:
        tag = await self._read("get snapshot", "GetTag", pb.GetTagRequest(tag=self._ref(name)))
        return _snapshot_value(tag, await self._template_name_of(tag))

    async def list_snapshots(self) -> list[Snapshot]:
        tags = await self._list_all("list snapshots", "ListTags", pb.ListTagsRequest, "tags")
        if not tags:
            return []
        templates = {actor.name: actor.template for actor in await self.list()}
        return [_snapshot_value(tag, templates.get(tag.source_actor.name, "")) for tag in tags]

    async def _template_name_of(self, tag: pb.Tag) -> str:
        """A Tag carries only the template uid; the name comes from its source actor, empty if that is gone."""
        try:
            return (await self.get(tag.source_actor.name)).template
        except NotFound:
            return ""

    # --- mutations ----------------------------------------------------------------------------------------------

    @staticmethod
    def _require_codemie_name(name: str) -> None:
        """Programming error, not a provider outcome: only names this service minted may be created or deleted."""
        if not is_codemie_name(name):
            raise ValueError(f"name {name!r} does not follow the CodeMie naming rule (cm-<uuid4>)")

    def _mutation_error(
        self, operation: str, name: str, error: grpc.aio.AioRpcError, *, from_snapshot: bool = False
    ) -> SandboxError:
        """Mutation mapping; any status not listed may have taken effect, so it is ``OutcomeUnknown``."""
        code = error.code()
        self._note_probe_trigger(code, deadline_counts=False)
        logger.warning(f"Substrate mutation failed: operation={operation}, name={name}, code={code.name}")
        message = self._describe(operation, error)
        if code == grpc.StatusCode.NOT_FOUND:
            return NotFound(message)
        if code == grpc.StatusCode.ALREADY_EXISTS:
            return AlreadyExists(message)
        if code == grpc.StatusCode.FAILED_PRECONDITION:
            return SnapshotNotUsable(error.details() or message) if from_snapshot else InvalidState(message)
        if code == grpc.StatusCode.INVALID_ARGUMENT:
            return ProviderError(message)
        if code in _AUTH_CODES:
            return ProviderAuth(message)
        return OutcomeUnknown(name)

    async def _mutate(
        self, operation: str, name: str, method: str, request: Message, *, from_snapshot: bool = False
    ) -> Any:
        stub = await self._stub()
        try:
            return await getattr(stub, method)(request, timeout=self._settings.mutation_deadline_s)
        except grpc.aio.AioRpcError as error:
            raise self._mutation_error(operation, name, error, from_snapshot=from_snapshot) from error

    async def create(self, name: str, template: str | None = None, snapshot: str | None = None) -> Actor:
        """Create an actor from the template, or from a READY snapshot.

        With a snapshot the template is the caller's (the one recorded with the snapshot); a Tag does not carry it.
        A sandbox created from a snapshot is returned SUSPENDED whatever the reply names (provider_state keeps that).
        """
        self._require_codemie_name(name)
        if snapshot is not None:
            source = await self.get_snapshot(snapshot)
            if source.readiness is not Readiness.READY:
                raise InvalidState(f"snapshot {snapshot} is {source.readiness.value}, not READY")
        actor = pb.Actor(
            metadata=pb.ResourceMetadata(atespace=self._settings.atespace, name=name),
            actor_template=self._ref(template or self._settings.template),
        )
        if snapshot is not None:
            actor.source_tag.CopyFrom(self._ref(snapshot))
        created = await self._mutate(
            "create actor", name, "CreateActor", pb.CreateActorRequest(actor=actor), from_snapshot=snapshot is not None
        )
        value = _actor_value(created)
        # The port contract: a sandbox created from a snapshot is SUSPENDED (Substrate reports it as RUNNING).
        return replace(value, state=SandboxState.SUSPENDED) if snapshot is not None else value

    async def suspend(self, name: str, durable: bool = False) -> Actor:
        options = pb.SuspendOptions(mode=pb.DURABILITY_MODE_SYNCHRONOUS) if durable else pb.SuspendOptions()
        response = await self._mutate(
            "suspend actor", name, "SuspendActor", pb.SuspendActorRequest(actor=self._ref(name), options=options)
        )
        return _actor_value(response.actor)

    async def resume(self, name: str) -> Actor:
        response = await self._mutate("resume actor", name, "ResumeActor", pb.ResumeActorRequest(actor=self._ref(name)))
        return _actor_value(response.actor)

    async def snapshot(self, name: str, actor: Actor) -> Snapshot:
        """Tag a suspended actor; the snapshot's template is the actor's, which a Tag read cannot recover later."""
        self._require_codemie_name(name)
        tag = pb.Tag(
            metadata=pb.ResourceMetadata(atespace=self._settings.atespace, name=name),
            scope=pb.TAG_SCOPE_ATESPACE,
            source_actor=self._ref(actor.name),
        )
        created = await self._mutate("create snapshot", name, "CreateTag", pb.CreateTagRequest(tag=tag))
        return _snapshot_value(created, actor.template)

    async def ensure_egress_policy(self, actor_name: str, policy: EgressPolicy) -> None:
        """Make the actor's ``default`` egress policy equal ``policy``: Create, and on AlreadyExists Get + Update.

        A stale version (``InvalidState``) on Update re-reads and retries once; a second one propagates.
        """
        self._require_codemie_name(actor_name)
        desired = self._egress_policy_message(policy)
        try:
            await self._mutate(
                "create egress policy",
                actor_name,
                "CreateActorEgressPolicy",
                pb.CreateActorEgressPolicyRequest(actor=self._ref(actor_name), egress_policy=desired),
            )
            return
        except AlreadyExists:
            pass
        try:
            await self._replace_egress_policy(actor_name, desired)
        except InvalidState:
            await self._replace_egress_policy(actor_name, desired)

    async def _replace_egress_policy(self, actor_name: str, desired: pb.EgressPolicy) -> None:
        current = await self._mutate(
            "get egress policy",
            actor_name,
            "GetActorEgressPolicy",
            pb.GetActorEgressPolicyRequest(actor=self._ref(actor_name), name=_EGRESS_POLICY_NAME),
        )
        replacement = pb.EgressPolicy()
        replacement.CopyFrom(desired)
        replacement.metadata.uid = current.metadata.uid
        replacement.metadata.version = current.metadata.version
        await self._mutate(
            "update egress policy",
            actor_name,
            "UpdateActorEgressPolicy",
            pb.UpdateActorEgressPolicyRequest(actor=self._ref(actor_name), egress_policy=replacement),
        )

    def _egress_policy_message(self, policy: EgressPolicy) -> pb.EgressPolicy:
        message = pb.EgressPolicy(
            metadata=pb.ResourceMetadata(atespace=self._settings.atespace, name=_EGRESS_POLICY_NAME)
        )
        message.rules.extend(_egress_rule_message(rule, policy.expiration_seconds) for rule in policy.rules)
        return message

    async def delete(self, name: str, uid: str | None = None) -> None:
        self._require_codemie_name(name)
        request = pb.DeleteActorRequest(actor=self._ref(name), options=pb.DeleteOptions(uid=uid or ""))
        await self._mutate("delete actor", name, "DeleteActor", request)

    async def delete_snapshot(self, name: str, uid: str | None = None) -> None:
        self._require_codemie_name(name)
        request = pb.DeleteTagRequest(tag=self._ref(name), options=pb.DeleteOptions(uid=uid or ""))
        await self._mutate("delete snapshot", name, "DeleteTag", request)

    # --- reconciliation and addressing ------------------------------------------------------------------------

    async def diff(self, known_actors: Collection[str], known_snapshots: Collection[str]) -> Diff:
        """Compare provider state with CodeMie's records; reads only, never acts on the result.

        Names that do not follow the CodeMie rule are ignored on both sides of the provider listing. Orphans are
        listed rule-matching values CodeMie does not know, sorted by name; missing are known names not listed.
        """
        actors = {a.name: a for a in await self.list() if is_codemie_name(a.name)}
        snapshots = {s.name: s for s in await self.list_snapshots() if is_codemie_name(s.name)}
        known_a, known_s = set(known_actors), set(known_snapshots)
        return Diff(
            orphan_actors=tuple(actors[n] for n in sorted(actors.keys() - known_a)),
            orphan_snapshots=tuple(snapshots[n] for n in sorted(snapshots.keys() - known_s)),
            missing_actors=frozenset(known_a - actors.keys()),
            missing_snapshots=frozenset(known_s - snapshots.keys()),
            crashed_actors=frozenset(n for n in known_a & actors.keys() if actors[n].state is SandboxState.CRASHED),
        )

    def channel_address(self, name: str, uid: str | None = None) -> ChannelAddress:
        """Where to reach actor ``name`` through the router; no RPC. ``uid`` plays no part in the address.

        The router routes on the ``ate-target-actor`` header and never parses the authority, while atunnel rejects
        requests lacking the header, so a caller (slice 3) must send both the Host/authority and the header.
        """
        del uid  # part of the provider contract; the router address does not depend on it
        atespace = self._settings.atespace
        return ChannelAddress(
            base_url=self._settings.router_base_url,
            authority=f"{name}.{atespace}.actors.resources.substrate.ate.dev",
            headers=((_TARGET_ACTOR_HEADER, f"{atespace}/{name}"),),
        )


_EGRESS_POLICY_NAME = "default"


def _egress_rule_message(rule: EgressRule, expiration_seconds: int) -> pb.EgressRule:
    effects = pb.HttpRuleEffects(
        replace_headers=[
            pb.CredentialHeader(
                header=rule.header,
                prefix=rule.prefix,
                actor_jwt=pb.ActorJwtSource(audiences=[rule.audience], expiration_seconds=expiration_seconds),
            )
        ]
    )
    ports = pb.Ports(numbers=[rule.port])
    if rule.scheme == "https":
        return pb.EgressRule(https=pb.HttpsRule(hostnames=[rule.host], ports=ports, effects=effects))
    return pb.EgressRule(http=pb.HttpRule(hostnames=[rule.host], ports=ports, effects=effects))
