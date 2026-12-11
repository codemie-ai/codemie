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

"""SubstrateAdapter.diff and channel_address against the in-process fake Control server."""

from __future__ import annotations

import pytest
import pytest_asyncio

from codemie.service.codeminions.sandbox.substrate.ateapi.v1 import ateapi_pb2 as pb
from codemie.service.codeminions.sandbox.substrate.adapter import SubstrateAdapter
from codemie.service.codeminions.sandbox.substrate.channel import ChannelManager
from codemie.service.codeminions.sandbox.values import ChannelAddress
from tests.codemie.service.codeminions.sandbox.substrate.test_adapter_reads import ATESPACE, CREATED, _actor, _tag

# Names matching the CodeMie rule (cm-<uuid4>), sorted by name below.
A1 = "cm-00000000-0000-4000-8000-000000000001"
A2 = "cm-00000000-0000-4000-8000-000000000002"
A3 = "cm-00000000-0000-4000-8000-000000000003"
S1 = "cm-10000000-0000-4000-8000-000000000001"
S2 = "cm-10000000-0000-4000-8000-000000000002"
S3 = "cm-10000000-0000-4000-8000-000000000003"
MISSING_A = "cm-00000000-0000-4000-8000-0000000000aa"
MISSING_S = "cm-10000000-0000-4000-8000-0000000000aa"


@pytest_asyncio.fixture
async def adapter(substrate_settings):
    channels = ChannelManager(substrate_settings, on_probe_due=lambda: None)
    instance = SubstrateAdapter(substrate_settings, channels, on_probe_due=lambda: None)
    yield instance
    await channels.close()


@pytest.mark.asyncio
async def test_diff_reports_exact_orphans_and_missing_across_pages(adapter, substrate_fake):
    substrate_fake.respond(
        "ListActors",
        pb.ListActorsResponse(actors=[_actor(A3), _actor("foo-1")], next_page_token="p2"),
        pb.ListActorsResponse(actors=[_actor(A1), _actor("cm-not-a-uuid")], next_page_token="p3"),
        pb.ListActorsResponse(actors=[_actor(A2)]),
    )
    substrate_fake.set_default("ListActors", pb.ListActorsResponse(actors=[_actor("cm-a")]))
    substrate_fake.respond(
        "ListTags",
        pb.ListTagsResponse(tags=[_tag(S2), _tag("foo-1")], next_page_token="p2"),
        pb.ListTagsResponse(tags=[_tag(S1), _tag("other")], next_page_token="p3"),
        pb.ListTagsResponse(tags=[_tag(S3)]),
    )

    diff = await adapter.diff(known_actors={A1, MISSING_A}, known_snapshots={S3, MISSING_S})

    assert [a.name for a in diff.orphan_actors] == [A2, A3]
    assert all(a.create_time == CREATED for a in diff.orphan_actors)
    assert [s.name for s in diff.orphan_snapshots] == [S1, S2]
    assert diff.missing_actors == frozenset({MISSING_A})
    assert diff.missing_snapshots == frozenset({MISSING_S})
    assert not any(a.name == "foo-1" for a in diff.orphan_actors)
    assert not any(s.name == "foo-1" for s in diff.orphan_snapshots)


@pytest.mark.asyncio
async def test_diff_reports_known_crashed_actors_apart_from_missing_and_orphans(adapter, substrate_fake):
    substrate_fake.set_default(
        "ListActors",
        pb.ListActorsResponse(
            actors=[_actor(A1, state=pb.ACTOR_STATE_CRASHED), _actor(A2), _actor(A3, state=pb.ACTOR_STATE_CRASHED)]
        ),
    )
    substrate_fake.set_default("ListTags", pb.ListTagsResponse())

    diff = await adapter.diff(known_actors={A1, A2, MISSING_A}, known_snapshots=set())

    assert diff.crashed_actors == frozenset({A1})
    assert diff.missing_actors == frozenset({MISSING_A})
    assert [a.name for a in diff.orphan_actors] == [A3]


@pytest.mark.asyncio
async def test_diff_sends_only_list_rpcs(adapter, substrate_fake):
    substrate_fake.set_default("ListActors", pb.ListActorsResponse(actors=[_actor(A1)]))
    substrate_fake.set_default("ListTags", pb.ListTagsResponse(tags=[_tag(S1)]))

    await adapter.diff(known_actors=set(), known_snapshots=set())

    sent = {
        method
        for method in ("CreateActor", "DeleteActor", "SuspendActor", "ResumeActor", "CreateTag", "DeleteTag")
        if substrate_fake.calls_to(method)
    }
    assert sent == set()
    assert substrate_fake.calls_to("ListActors")
    assert substrate_fake.calls_to("ListTags")


def test_channel_address_uses_router_url_authority_and_target_header(substrate_settings):
    name = "cm-00000000-0000-4000-8000-0000000000bb"
    adapter = SubstrateAdapter(substrate_settings, channels=None, on_probe_due=lambda: None)  # type: ignore[arg-type]
    address = adapter.channel_address(name, uid="uid-1")

    assert address == ChannelAddress(
        base_url=substrate_settings.router_base_url,
        authority=f"{name}.{ATESPACE}.actors.resources.substrate.ate.dev",
        headers=(("ate-target-actor", f"{ATESPACE}/{name}"),),
    )
    assert address.headers_map() == {"ate-target-actor": f"{ATESPACE}/{name}"}
