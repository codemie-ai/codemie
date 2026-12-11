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

"""SubstrateAdapter mutations against the in-process fake Control server."""

from __future__ import annotations

import grpc
import pytest
import pytest_asyncio

from codemie.service.codeminions.sandbox.substrate.ateapi.v1 import ateapi_pb2 as pb
from codemie.service.codeminions.sandbox.substrate.adapter import SubstrateAdapter
from codemie.service.codeminions.sandbox.substrate.channel import ChannelManager
from codemie.service.codeminions.sandbox.errors import (
    AlreadyExists,
    InvalidState,
    NotFound,
    OutcomeUnknown,
    ProviderAuth,
    ProviderError,
    SnapshotNotUsable,
)
from codemie.service.codeminions.sessions.egress import EgressPolicy, EgressRule
from codemie.service.codeminions.sandbox.values import Actor, Readiness, SandboxState
from tests.codemie.service.codeminions.sandbox.substrate.conftest import DEADLINE_SLACK_S, FakeStatus

ATESPACE = "cm-test"
NAME = "cm-11111111-1111-4111-8111-111111111111"
SNAP = "cm-22222222-2222-4222-8222-222222222222"
OTHER = "not-ours"


def _actor_msg(name: str = NAME, state=pb.ACTOR_STATE_RUNNING) -> pb.Actor:
    return pb.Actor(
        metadata=pb.ResourceMetadata(atespace=ATESPACE, name=name, uid=f"uid-{name}"),
        actor_template=pb.ObjectRef(atespace=ATESPACE, name="tpl-a"),
        status=pb.ActorStatus(state=state),
    )


def _tag_msg(name: str = SNAP, durable=pb.SNAPSHOT_STORAGE_STATE_COMPLETED) -> pb.Tag:
    tag = pb.Tag(
        metadata=pb.ResourceMetadata(atespace=ATESPACE, name=name, uid=f"uid-{name}"),
        scope=pb.TAG_SCOPE_ATESPACE,
        source_actor=pb.ObjectRef(atespace=ATESPACE, name=NAME),
    )
    if durable is not None:
        tag.status.snapshot.durable_snapshot.state = durable
    return tag


def _actor_value(name: str = NAME) -> Actor:
    return Actor(
        name=name,
        uid=f"uid-{name}",
        state=SandboxState.RUNNING,
        provider_state="ACTOR_STATE_RUNNING",
        create_time=None,
        template="tpl-a",
        source_snapshot=None,
    )


@pytest_asyncio.fixture
async def probes():
    return []


@pytest_asyncio.fixture
async def adapter(substrate_settings, probes):
    channels = ChannelManager(substrate_settings, on_probe_due=lambda: None)
    instance = SubstrateAdapter(substrate_settings, channels, on_probe_due=lambda: probes.append(1))
    yield instance
    await channels.close()


# --- create ---------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_sends_name_and_template_in_atespace_setting(adapter, substrate_fake):
    substrate_fake.respond("CreateActor", _actor_msg())

    actor = await adapter.create(NAME)

    assert actor.name == NAME
    request = substrate_fake.calls_to("CreateActor")[0].request
    assert request.actor.metadata.name == NAME
    assert request.actor.metadata.atespace == ATESPACE
    assert (request.actor.actor_template.atespace, request.actor.actor_template.name) == (ATESPACE, "cm-template")
    assert not request.actor.HasField("source_tag")


@pytest.mark.asyncio
async def test_create_uses_template_argument(adapter, substrate_fake):
    substrate_fake.respond("CreateActor", _actor_msg())

    await adapter.create(NAME, template="tpl-x")

    request = substrate_fake.calls_to("CreateActor")[0].request
    assert request.actor.actor_template.name == "tpl-x"


@pytest.mark.asyncio
async def test_create_from_ready_snapshot_sends_source_tag_and_caller_template(adapter, substrate_fake):
    substrate_fake.respond("GetTag", _tag_msg())
    substrate_fake.respond("GetActor", _actor_msg())
    substrate_fake.respond("CreateActor", _actor_msg())

    await adapter.create(NAME, template="tpl-recorded", snapshot=SNAP)

    request = substrate_fake.calls_to("CreateActor")[0].request
    assert (request.actor.source_tag.atespace, request.actor.source_tag.name) == (ATESPACE, SNAP)
    assert request.actor.actor_template.name == "tpl-recorded"


@pytest.mark.asyncio
async def test_create_from_snapshot_reports_suspended_after_one_rpc(adapter, substrate_fake):
    substrate_fake.respond("GetTag", _tag_msg())
    substrate_fake.respond("GetActor", _actor_msg())
    substrate_fake.respond("CreateActor", _actor_msg(state=pb.ACTOR_STATE_RUNNING))

    actor = await adapter.create(NAME, template="tpl-recorded", snapshot=SNAP)

    assert actor.state is SandboxState.SUSPENDED
    assert actor.provider_state == "ACTOR_STATE_RUNNING"
    assert len(substrate_fake.calls_to("CreateActor")) == 1


@pytest.mark.asyncio
async def test_create_without_snapshot_returns_the_reply_state(adapter, substrate_fake):
    substrate_fake.respond("CreateActor", _actor_msg(state=pb.ACTOR_STATE_RUNNING))

    actor = await adapter.create(NAME)

    assert actor.state is SandboxState.RUNNING
    assert len(substrate_fake.calls_to("CreateActor")) == 1


@pytest.mark.asyncio
async def test_create_from_snapshot_without_template_falls_back_to_setting(adapter, substrate_fake):
    substrate_fake.respond("GetTag", _tag_msg())
    substrate_fake.respond("GetActor", _actor_msg())
    substrate_fake.respond("CreateActor", _actor_msg())

    await adapter.create(NAME, snapshot=SNAP)

    assert substrate_fake.calls_to("CreateActor")[0].request.actor.actor_template.name == "cm-template"


@pytest.mark.asyncio
@pytest.mark.parametrize("durable", [None, pb.SNAPSHOT_STORAGE_STATE_PENDING])
async def test_create_from_pending_snapshot_is_invalid_state_without_create(adapter, substrate_fake, durable):
    substrate_fake.respond("GetTag", _tag_msg(durable=durable))
    substrate_fake.respond("GetActor", _actor_msg())

    with pytest.raises(InvalidState):
        await adapter.create(NAME, snapshot=SNAP)

    assert substrate_fake.calls_to("CreateActor") == []


@pytest.mark.asyncio
async def test_create_from_failed_snapshot_is_invalid_state_without_create(adapter, substrate_fake, monkeypatch):
    async def failed(self, name):
        from codemie.service.codeminions.sandbox.values import Snapshot

        return Snapshot(name, "u", Readiness.FAILED, "t", "tu", None)

    monkeypatch.setattr(SubstrateAdapter, "get_snapshot", failed)

    with pytest.raises(InvalidState):
        await adapter.create(NAME, snapshot=SNAP)

    assert substrate_fake.calls_to("CreateActor") == []


@pytest.mark.asyncio
async def test_create_from_missing_snapshot_is_not_found_without_create(adapter, substrate_fake):
    substrate_fake.respond("GetTag", FakeStatus(grpc.StatusCode.NOT_FOUND, "no tag"))

    with pytest.raises(NotFound):
        await adapter.create(NAME, snapshot=SNAP)

    assert substrate_fake.calls_to("CreateActor") == []


@pytest.mark.asyncio
async def test_create_failed_precondition_with_snapshot_carries_reason(adapter, substrate_fake):
    substrate_fake.respond("GetTag", _tag_msg())
    substrate_fake.respond("GetActor", _actor_msg())
    substrate_fake.respond("CreateActor", FakeStatus(grpc.StatusCode.FAILED_PRECONDITION, "template drifted"))

    with pytest.raises(SnapshotNotUsable) as raised:
        await adapter.create(NAME, snapshot=SNAP)

    assert raised.value.reason == "template drifted"


@pytest.mark.asyncio
async def test_create_failed_precondition_without_snapshot_is_invalid_state(adapter, substrate_fake):
    substrate_fake.respond("CreateActor", FakeStatus(grpc.StatusCode.FAILED_PRECONDITION, "nope"))

    with pytest.raises(InvalidState):
        await adapter.create(NAME)


@pytest.mark.asyncio
async def test_create_rejects_non_rule_name_without_rpc(adapter, substrate_fake):
    with pytest.raises(ValueError, match="cm-"):
        await adapter.create(OTHER)

    assert substrate_fake.calls == []


# --- suspend / resume ------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_suspend_durable_sends_synchronous_durability(adapter, substrate_fake):
    substrate_fake.respond("SuspendActor", pb.SuspendActorResponse(actor=_actor_msg(state=pb.ACTOR_STATE_SUSPENDED)))

    actor = await adapter.suspend(NAME, durable=True)

    assert actor.state is SandboxState.SUSPENDED
    assert actor.provider_state == "ACTOR_STATE_SUSPENDED"
    request = substrate_fake.calls_to("SuspendActor")[0].request
    assert request.actor.name == NAME
    assert request.options.mode == pb.DURABILITY_MODE_SYNCHRONOUS


@pytest.mark.asyncio
async def test_mutation_uses_mutation_deadline(adapter, substrate_fake, substrate_settings):
    seen = []

    def record(request, context):
        seen.append(context.time_remaining())
        return pb.SuspendActorResponse(actor=_actor_msg())

    substrate_fake.respond("SuspendActor", record)

    await adapter.suspend(NAME)

    assert seen[0] is not None
    assert (
        substrate_settings.read_deadline_s + DEADLINE_SLACK_S
        < seen[0]
        <= (substrate_settings.mutation_deadline_s + DEADLINE_SLACK_S)
    )


@pytest.mark.asyncio
async def test_suspend_default_does_not_request_durability(adapter, substrate_fake):
    substrate_fake.respond("SuspendActor", pb.SuspendActorResponse(actor=_actor_msg()))

    await adapter.suspend(NAME)

    request = substrate_fake.calls_to("SuspendActor")[0].request
    assert request.options.mode == pb.DURABILITY_MODE_UNSPECIFIED


@pytest.mark.asyncio
async def test_resume_returns_actor(adapter, substrate_fake):
    substrate_fake.respond("ResumeActor", pb.ResumeActorResponse(actor=_actor_msg(), resumed=True))

    actor = await adapter.resume(NAME)

    assert actor.name == NAME
    assert substrate_fake.calls_to("ResumeActor")[0].request.actor.name == NAME


# --- snapshot --------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_snapshot_sends_atespace_scope_and_source_and_returns_template(adapter, substrate_fake):
    substrate_fake.respond("CreateTag", _tag_msg())

    snap = await adapter.snapshot(SNAP, _actor_value())

    assert snap.name == SNAP
    assert snap.template_name == "tpl-a"
    tag = substrate_fake.calls_to("CreateTag")[0].request.tag
    assert tag.metadata.name == SNAP
    assert tag.metadata.atespace == ATESPACE
    assert tag.scope == pb.TAG_SCOPE_ATESPACE
    assert (tag.source_actor.atespace, tag.source_actor.name) == (ATESPACE, NAME)


@pytest.mark.asyncio
async def test_snapshot_of_running_actor_is_invalid_state(adapter, substrate_fake):
    substrate_fake.respond("CreateTag", FakeStatus(grpc.StatusCode.FAILED_PRECONDITION, "actor is running"))

    with pytest.raises(InvalidState):
        await adapter.snapshot(SNAP, _actor_value())


@pytest.mark.asyncio
async def test_snapshot_rejects_non_rule_name_without_rpc(adapter, substrate_fake):
    with pytest.raises(ValueError, match="cm-"):
        await adapter.snapshot(OTHER, _actor_value())

    assert substrate_fake.calls == []


# --- delete ----------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_sends_uid_when_given(adapter, substrate_fake):
    substrate_fake.respond("DeleteActor", _actor_msg())

    await adapter.delete(NAME, uid="u-1")

    request = substrate_fake.calls_to("DeleteActor")[0].request
    assert request.actor.name == NAME
    assert request.options.uid == "u-1"


@pytest.mark.asyncio
async def test_delete_without_uid_leaves_it_unset(adapter, substrate_fake):
    substrate_fake.respond("DeleteActor", _actor_msg())

    await adapter.delete(NAME)

    assert substrate_fake.calls_to("DeleteActor")[0].request.options.uid == ""


@pytest.mark.asyncio
async def test_delete_snapshot_sends_uid_when_given(adapter, substrate_fake):
    substrate_fake.respond("DeleteTag", _tag_msg())

    await adapter.delete_snapshot(SNAP, uid="u-2")

    request = substrate_fake.calls_to("DeleteTag")[0].request
    assert request.tag.name == SNAP
    assert request.options.uid == "u-2"


@pytest.mark.asyncio
async def test_delete_refuses_non_rule_name_without_rpc(adapter, substrate_fake):
    with pytest.raises(ValueError, match="cm-"):
        await adapter.delete(OTHER)
    with pytest.raises(ValueError, match="cm-"):
        await adapter.delete_snapshot(OTHER)

    assert substrate_fake.calls == []


# --- ensure_egress_policy --------------------------------------------------------------------------------------


POLICY = EgressPolicy(
    rules=(
        EgressRule(host="gw.example.com", port=8080, scheme="http", audience="codemie-integrations"),
        EgressRule(
            host="llm.example.com", port=443, scheme="https", audience="codemie-llm", header="X-Auth", prefix="Tok "
        ),
    ),
    expiration_seconds=900,
)


def _policy_msg(uid: str = "pol-uid", version: int = 7) -> pb.EgressPolicy:
    return pb.EgressPolicy(
        metadata=pb.ResourceMetadata(atespace=ATESPACE, name="default", uid=uid, version=version),
    )


@pytest.mark.asyncio
async def test_ensure_egress_policy_creates_default_policy_with_mapped_rules(adapter, substrate_fake):
    substrate_fake.respond("CreateActorEgressPolicy", _policy_msg())

    assert await adapter.ensure_egress_policy(NAME, POLICY) is None

    request = substrate_fake.calls_to("CreateActorEgressPolicy")[0].request
    assert (request.actor.atespace, request.actor.name) == (ATESPACE, NAME)
    assert (request.egress_policy.metadata.atespace, request.egress_policy.metadata.name) == (ATESPACE, "default")
    http_rule, https_rule = request.egress_policy.rules
    assert http_rule.HasField("http")
    assert list(http_rule.http.hostnames) == ["gw.example.com"]
    assert list(http_rule.http.ports.numbers) == [8080]
    header = http_rule.http.effects.replace_headers[0]
    assert (header.header, header.prefix) == ("Authorization", "Bearer ")
    assert list(header.actor_jwt.audiences) == ["codemie-integrations"]
    assert header.actor_jwt.expiration_seconds == 900
    assert https_rule.HasField("https")
    assert list(https_rule.https.hostnames) == ["llm.example.com"]
    assert list(https_rule.https.ports.numbers) == [443]
    header = https_rule.https.effects.replace_headers[0]
    assert (header.header, header.prefix) == ("X-Auth", "Tok ")
    assert list(header.actor_jwt.audiences) == ["codemie-llm"]
    assert substrate_fake.calls_to("GetActorEgressPolicy") == []
    assert substrate_fake.calls_to("UpdateActorEgressPolicy") == []


@pytest.mark.asyncio
async def test_ensure_egress_policy_already_exists_gets_then_updates_with_uid_and_version(adapter, substrate_fake):
    substrate_fake.respond("CreateActorEgressPolicy", FakeStatus(grpc.StatusCode.ALREADY_EXISTS))
    substrate_fake.respond("GetActorEgressPolicy", _policy_msg(uid="u-9", version=3))
    substrate_fake.respond("UpdateActorEgressPolicy", _policy_msg())

    await adapter.ensure_egress_policy(NAME, POLICY)

    get_request = substrate_fake.calls_to("GetActorEgressPolicy")[0].request
    assert (get_request.actor.name, get_request.name) == (NAME, "default")
    update = substrate_fake.calls_to("UpdateActorEgressPolicy")[0].request
    assert update.actor.name == NAME
    assert (update.egress_policy.metadata.uid, update.egress_policy.metadata.version) == ("u-9", 3)
    assert update.egress_policy.metadata.name == "default"
    assert len(update.egress_policy.rules) == 2


@pytest.mark.asyncio
async def test_ensure_egress_policy_retries_get_and_update_once_on_failed_precondition(adapter, substrate_fake):
    substrate_fake.respond("CreateActorEgressPolicy", FakeStatus(grpc.StatusCode.ALREADY_EXISTS))
    substrate_fake.respond("GetActorEgressPolicy", _policy_msg(version=3), _policy_msg(version=4))
    substrate_fake.respond("UpdateActorEgressPolicy", FakeStatus(grpc.StatusCode.FAILED_PRECONDITION), _policy_msg())

    await adapter.ensure_egress_policy(NAME, POLICY)

    updates = substrate_fake.calls_to("UpdateActorEgressPolicy")
    assert [u.request.egress_policy.metadata.version for u in updates] == [3, 4]
    assert len(substrate_fake.calls_to("GetActorEgressPolicy")) == 2


@pytest.mark.asyncio
async def test_ensure_egress_policy_second_failed_precondition_maps_to_invalid_state(adapter, substrate_fake):
    substrate_fake.respond("CreateActorEgressPolicy", FakeStatus(grpc.StatusCode.ALREADY_EXISTS))
    substrate_fake.set_default("GetActorEgressPolicy", _policy_msg())
    substrate_fake.set_default("UpdateActorEgressPolicy", FakeStatus(grpc.StatusCode.FAILED_PRECONDITION))

    with pytest.raises(InvalidState):
        await adapter.ensure_egress_policy(NAME, POLICY)

    assert len(substrate_fake.calls_to("UpdateActorEgressPolicy")) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (grpc.StatusCode.NOT_FOUND, NotFound),
        (grpc.StatusCode.INVALID_ARGUMENT, ProviderError),
        (grpc.StatusCode.PERMISSION_DENIED, ProviderAuth),
        (grpc.StatusCode.UNAVAILABLE, OutcomeUnknown),
    ],
)
async def test_ensure_egress_policy_create_errors_map_through_mutation_error(adapter, substrate_fake, code, expected):
    substrate_fake.respond("CreateActorEgressPolicy", FakeStatus(code))

    with pytest.raises(expected):
        await adapter.ensure_egress_policy(NAME, POLICY)

    assert substrate_fake.calls_to("GetActorEgressPolicy") == []


@pytest.mark.asyncio
async def test_ensure_egress_policy_get_and_update_errors_map(adapter, substrate_fake):
    substrate_fake.respond("CreateActorEgressPolicy", FakeStatus(grpc.StatusCode.ALREADY_EXISTS))
    substrate_fake.respond("GetActorEgressPolicy", FakeStatus(grpc.StatusCode.NOT_FOUND))
    with pytest.raises(NotFound):
        await adapter.ensure_egress_policy(NAME, POLICY)

    substrate_fake.respond("CreateActorEgressPolicy", FakeStatus(grpc.StatusCode.ALREADY_EXISTS))
    substrate_fake.respond("GetActorEgressPolicy", _policy_msg())
    substrate_fake.respond("UpdateActorEgressPolicy", FakeStatus(grpc.StatusCode.UNAVAILABLE))
    with pytest.raises(OutcomeUnknown):
        await adapter.ensure_egress_policy(NAME, POLICY)


@pytest.mark.asyncio
async def test_ensure_egress_policy_never_touches_golden_policy(adapter, substrate_fake):
    substrate_fake.respond("CreateActorEgressPolicy", _policy_msg())

    await adapter.ensure_egress_policy(NAME, POLICY)

    assert [c.method for c in substrate_fake.calls] == ["CreateActorEgressPolicy"]


# --- status mapping and outcome ----------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (grpc.StatusCode.NOT_FOUND, NotFound),
        (grpc.StatusCode.ALREADY_EXISTS, AlreadyExists),
        (grpc.StatusCode.FAILED_PRECONDITION, InvalidState),
        (grpc.StatusCode.INVALID_ARGUMENT, ProviderError),
        (grpc.StatusCode.PERMISSION_DENIED, ProviderAuth),
        (grpc.StatusCode.UNAUTHENTICATED, ProviderAuth),
        (grpc.StatusCode.INTERNAL, OutcomeUnknown),
        (grpc.StatusCode.UNKNOWN, OutcomeUnknown),
        (grpc.StatusCode.CANCELLED, OutcomeUnknown),
    ],
)
async def test_mutation_status_mapping(adapter, substrate_fake, code, expected):
    substrate_fake.respond("ResumeActor", FakeStatus(code, "boom"))

    with pytest.raises(expected):
        await adapter.resume(NAME)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [grpc.StatusCode.DEADLINE_EXCEEDED, grpc.StatusCode.UNAVAILABLE])
@pytest.mark.parametrize("op", ["snapshot", "create", "suspend", "delete"])
async def test_ambiguous_outcome_raises_outcome_unknown_with_name_and_is_not_retried(adapter, substrate_fake, op, code):
    methods = {"snapshot": "CreateTag", "create": "CreateActor", "suspend": "SuspendActor", "delete": "DeleteActor"}
    substrate_fake.respond(methods[op], FakeStatus(code, "lost"))
    calls = {
        "snapshot": lambda: adapter.snapshot(SNAP, _actor_value()),
        "create": lambda: adapter.create(NAME),
        "suspend": lambda: adapter.suspend(NAME),
        "delete": lambda: adapter.delete(NAME),
    }
    expected_name = SNAP if op == "snapshot" else NAME

    with pytest.raises(OutcomeUnknown) as raised:
        await calls[op]()

    assert raised.value.name == expected_name
    assert len(substrate_fake.calls_to(methods[op])) == 1


@pytest.mark.asyncio
async def test_mutation_unavailable_and_unauthenticated_request_a_probe(adapter, substrate_fake, probes):
    substrate_fake.respond(
        "ResumeActor",
        FakeStatus(grpc.StatusCode.UNAVAILABLE, "down"),
        FakeStatus(grpc.StatusCode.UNAUTHENTICATED, "cert"),
    )

    with pytest.raises(OutcomeUnknown):
        await adapter.resume(NAME)
    with pytest.raises(ProviderAuth):
        await adapter.resume(NAME)

    assert len(probes) == 2


@pytest.mark.asyncio
async def test_mutation_deadline_exceeded_does_not_request_a_probe(adapter, substrate_fake, probes):
    substrate_fake.respond("ResumeActor", FakeStatus(grpc.StatusCode.DEADLINE_EXCEEDED, "slow"))

    with pytest.raises(OutcomeUnknown):
        await adapter.resume(NAME)

    assert probes == []
