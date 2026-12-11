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

"""SubstrateAdapter reads against the in-process fake Control server."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import grpc
import pytest
import pytest_asyncio
from google.protobuf.timestamp_pb2 import Timestamp

from codemie.service.codeminions.sandbox.substrate.ateapi.v1 import ateapi_pb2 as pb
from codemie.service.codeminions.sandbox.substrate.adapter import SubstrateAdapter
from codemie.service.codeminions.sandbox.substrate.channel import ChannelManager
from codemie.service.codeminions.sandbox.errors import NotFound, ProviderAuth, ProviderError
from codemie.service.codeminions.sandbox.values import Actor, Readiness, SandboxState, Snapshot
from tests.codemie.service.codeminions.sandbox.substrate.conftest import FakeStatus

ATESPACE = "cm-test"
CREATED = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


def _ts(moment: datetime) -> Timestamp:
    stamp = Timestamp()
    stamp.FromDatetime(moment)
    return stamp


def _actor(name: str, state=pb.ACTOR_STATE_RUNNING, source_tag: str | None = None, created=True) -> pb.Actor:
    actor = pb.Actor(
        metadata=pb.ResourceMetadata(atespace=ATESPACE, name=name, uid=f"uid-{name}"),
        actor_template=pb.ObjectRef(atespace=ATESPACE, name="tpl-a"),
        status=pb.ActorStatus(state=state),
    )
    if created:
        actor.metadata.create_time.CopyFrom(_ts(CREATED))
    if source_tag:
        actor.source_tag.CopyFrom(pb.ObjectRef(atespace=ATESPACE, name=source_tag))
    return actor


def _tag(name: str, durable=pb.SNAPSHOT_STORAGE_STATE_COMPLETED, source_actor: str = "cm-a") -> pb.Tag:
    tag = pb.Tag(
        metadata=pb.ResourceMetadata(atespace=ATESPACE, name=name, uid=f"uid-{name}"),
        scope=pb.TAG_SCOPE_ATESPACE,
        source_actor=pb.ObjectRef(atespace=ATESPACE, name=source_actor),
    )
    tag.metadata.create_time.CopyFrom(_ts(CREATED))
    tag.status.actor_template_uid = "tpl-uid"
    if durable is not None:
        tag.status.snapshot.durable_snapshot.state = durable
    return tag


@pytest_asyncio.fixture
async def probes():
    return []


@pytest_asyncio.fixture
async def adapter(substrate_settings, probes):
    channels = ChannelManager(substrate_settings, on_probe_due=lambda: None)
    instance = SubstrateAdapter(substrate_settings, channels, on_probe_due=lambda: probes.append(1))
    yield instance
    await channels.close()


@pytest.mark.asyncio
async def test_get_sends_ref_and_maps_fields(adapter, substrate_fake):
    substrate_fake.respond("GetActor", _actor("cm-a", source_tag="cm-snap"))

    actor = await adapter.get("cm-a")

    assert actor == Actor(
        name="cm-a",
        uid="uid-cm-a",
        state=SandboxState.RUNNING,
        provider_state="ACTOR_STATE_RUNNING",
        create_time=CREATED,
        template="tpl-a",
        source_snapshot="cm-snap",
    )
    assert actor.create_time.tzinfo is not None
    request = substrate_fake.calls_to("GetActor")[0].request
    assert (request.actor.atespace, request.actor.name) == (ATESPACE, "cm-a")


@pytest.mark.asyncio
async def test_get_maps_unset_create_time_and_source_to_none(adapter, substrate_fake):
    substrate_fake.respond("GetActor", _actor("cm-a", created=False))

    actor = await adapter.get("cm-a")

    assert actor.create_time is None
    assert actor.source_snapshot is None


@pytest.mark.asyncio
async def test_list_follows_pages_and_sends_atespace(adapter, substrate_fake):
    substrate_fake.respond(
        "ListActors",
        pb.ListActorsResponse(actors=[_actor("cm-1")], next_page_token="p2"),
        pb.ListActorsResponse(actors=[_actor("cm-2")], next_page_token="p3"),
        pb.ListActorsResponse(actors=[_actor("cm-3")]),
    )

    actors = await adapter.list()

    assert [a.name for a in actors] == ["cm-1", "cm-2", "cm-3"]
    requests = [c.request for c in substrate_fake.calls_to("ListActors")]
    assert [r.options.page_token for r in requests] == ["", "p2", "p3"]
    assert {r.atespace for r in requests} == {ATESPACE}


@pytest.mark.asyncio
async def test_unknown_actor_state_maps_to_unknown_and_keeps_the_provider_name(adapter, substrate_fake):
    substrate_fake.respond("GetActor", _actor("cm-a", state=99))
    substrate_fake.respond("ListActors", pb.ListActorsResponse(actors=[_actor("cm-a", state=99), _actor("cm-b")]))

    actor = await adapter.get("cm-a")
    assert actor.state is SandboxState.UNKNOWN
    assert actor.provider_state == "ACTOR_STATE_UNKNOWN_99"
    listed = await adapter.list()
    assert [(a.state, a.provider_state) for a in listed] == [
        (SandboxState.UNKNOWN, "ACTOR_STATE_UNKNOWN_99"),
        (SandboxState.RUNNING, "ACTOR_STATE_RUNNING"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("proto_state", "member", "name"),
    [
        (pb.ACTOR_STATE_RUNNING, SandboxState.RUNNING, "ACTOR_STATE_RUNNING"),
        (pb.ACTOR_STATE_SUSPENDED, SandboxState.SUSPENDED, "ACTOR_STATE_SUSPENDED"),
        (pb.ACTOR_STATE_CRASHED, SandboxState.CRASHED, "ACTOR_STATE_CRASHED"),
        (pb.ACTOR_STATE_RESUMING, SandboxState.UNKNOWN, "ACTOR_STATE_RESUMING"),
        (pb.ACTOR_STATE_UNSPECIFIED, SandboxState.UNKNOWN, "ACTOR_STATE_UNSPECIFIED"),
    ],
)
async def test_actor_state_maps_to_a_neutral_member_and_keeps_the_provider_name(
    adapter, substrate_fake, proto_state, member, name
):
    substrate_fake.respond("GetActor", _actor("cm-a", state=proto_state))

    actor = await adapter.get("cm-a")

    assert actor.state is member
    assert actor.provider_state == name


@pytest.mark.asyncio
async def test_repeated_page_token_raises_provider_error_instead_of_looping(adapter, substrate_fake):
    substrate_fake.set_default("ListActors", pb.ListActorsResponse(actors=[_actor("cm-1")], next_page_token="p2"))

    with pytest.raises(ProviderError) as raised:
        await asyncio.wait_for(adapter.list(), timeout=5)

    assert "page token" in str(raised.value)
    assert len(substrate_fake.calls_to("ListActors")) == 2


@pytest.mark.asyncio
async def test_get_snapshot_maps_fields_with_template_name_from_source_actor(adapter, substrate_fake):
    substrate_fake.respond("GetTag", _tag("cm-snap"))
    substrate_fake.respond("GetActor", _actor("cm-a"))

    snapshot = await adapter.get_snapshot("cm-snap")

    assert snapshot == Snapshot(
        name="cm-snap",
        uid="uid-cm-snap",
        readiness=Readiness.READY,
        template_name="tpl-a",
        template_uid="tpl-uid",
        create_time=CREATED,
    )
    request = substrate_fake.calls_to("GetTag")[0].request
    assert (request.tag.atespace, request.tag.name) == (ATESPACE, "cm-snap")
    assert substrate_fake.calls_to("GetActor")[0].request.actor.name == "cm-a"


@pytest.mark.asyncio
async def test_get_snapshot_template_name_empty_when_source_actor_gone(adapter, substrate_fake):
    substrate_fake.respond("GetTag", _tag("cm-snap"))
    substrate_fake.respond("GetActor", FakeStatus(grpc.StatusCode.NOT_FOUND, "gone"))

    snapshot = await adapter.get_snapshot("cm-snap")

    assert snapshot.template_name == ""
    assert snapshot.template_uid == "tpl-uid"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("durable", "expected"),
    [
        (pb.SNAPSHOT_STORAGE_STATE_COMPLETED, Readiness.READY),
        (pb.SNAPSHOT_STORAGE_STATE_PENDING, Readiness.PENDING),
        (pb.SNAPSHOT_STORAGE_STATE_UNSPECIFIED, Readiness.PENDING),
        (None, Readiness.PENDING),
    ],
)
async def test_snapshot_readiness_mapping(adapter, substrate_fake, durable, expected):
    substrate_fake.respond("GetTag", _tag("cm-snap", durable=durable))
    substrate_fake.respond("GetActor", _actor("cm-a"))

    assert (await adapter.get_snapshot("cm-snap")).readiness is expected


@pytest.mark.asyncio
async def test_list_snapshots_follows_pages_and_resolves_templates_once(adapter, substrate_fake):
    substrate_fake.respond(
        "ListTags",
        pb.ListTagsResponse(tags=[_tag("cm-s1")], next_page_token="p2"),
        pb.ListTagsResponse(tags=[_tag("cm-s2", durable=pb.SNAPSHOT_STORAGE_STATE_PENDING)]),
    )
    substrate_fake.respond("ListActors", pb.ListActorsResponse(actors=[_actor("cm-a")]))

    snapshots = await adapter.list_snapshots()

    assert [(s.name, s.readiness, s.template_name) for s in snapshots] == [
        ("cm-s1", Readiness.READY, "tpl-a"),
        ("cm-s2", Readiness.PENDING, "tpl-a"),
    ]
    requests = [c.request for c in substrate_fake.calls_to("ListTags")]
    assert [r.options.page_token for r in requests] == ["", "p2"]
    assert {r.atespace for r in requests} == {ATESPACE}
    assert len(substrate_fake.calls_to("ListActors")) == 1


@pytest.mark.asyncio
async def test_read_uses_read_deadline(adapter, substrate_fake, substrate_settings):
    seen = []
    substrate_fake.respond("GetActor", lambda request, context: (seen.append(context.time_remaining()), _actor("a"))[1])

    await adapter.get("a")

    # gRPC rounds the timeout up and the server clock is cached, so the remaining time can land a hair above the
    # deadline; a strict `<=` flakes. The lower bound tells the read deadline apart from the mutation one.
    assert substrate_settings.read_deadline_s - 2 < seen[0] <= substrate_settings.read_deadline_s + 1


READ_CALLS = [
    ("GetActor", lambda a: a.get("x")),
    ("ListActors", lambda a: a.list()),
    ("GetTag", lambda a: a.get_snapshot("x")),
    ("ListTags", lambda a: a.list_snapshots()),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "call"), READ_CALLS)
@pytest.mark.parametrize(
    ("code", "error", "probe"),
    [
        (grpc.StatusCode.NOT_FOUND, NotFound, False),
        (grpc.StatusCode.PERMISSION_DENIED, ProviderAuth, False),
        (grpc.StatusCode.UNAUTHENTICATED, ProviderAuth, True),
        (grpc.StatusCode.UNAVAILABLE, ProviderError, True),
        (grpc.StatusCode.INTERNAL, ProviderError, False),
    ],
)
async def test_read_status_mapping_and_probe(adapter, substrate_fake, probes, method, call, code, error, probe):
    substrate_fake.set_default(method, FakeStatus(code, "boom detail"))

    with pytest.raises(error) as raised:
        await call(adapter)

    assert type(raised.value) is error
    assert code.name in str(raised.value) or error is NotFound
    assert len(probes) == (1 if probe else 0)


@pytest.mark.asyncio
async def test_deadline_exceeded_maps_to_provider_error_and_probes(substrate_settings, substrate_fake, probes):
    import asyncio
    from dataclasses import replace

    settings = replace(substrate_settings, read_deadline_s=0.2)
    channels = ChannelManager(settings, on_probe_due=lambda: None)
    adapter = SubstrateAdapter(settings, channels, on_probe_due=lambda: probes.append(1))
    substrate_fake.respond("GetActor", lambda request, context: asyncio.sleep(1, _actor("a")))
    try:
        with pytest.raises(ProviderError):
            await adapter.get("a")
    finally:
        await channels.close()

    assert len(probes) == 1
