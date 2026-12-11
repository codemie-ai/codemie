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

from __future__ import annotations

import asyncio
import time

import grpc
import pytest
import pytest_asyncio

from codemie.configs import config
from codemie.service.codeminions.sandbox.substrate.ateapi.v1 import ateapi_pb2
from codemie.service.codeminions import runtime as runtime_module
from codemie.service.codeminions import wiring
from codemie.service.codeminions.channel.client import UnavailableTransport
from codemie.service.codeminions.runtime import CodeMinionsRuntime
from codemie.service.codeminions.sandbox.capabilities import Capabilities
from codemie.service.codeminions.sandbox.handle import ProviderReasons
from codemie.service.codeminions.sandbox.substrate import provider as provider_module
from codemie.service.codeminions.sandbox.substrate.provider import CONFINEMENT_REASON
from codemie.service.codeminions.sessions.egress import EgressPolicy, EgressRule
from codemie.service.codeminions.sandbox.errors import ProviderError, ProviderUnavailable
from codemie.service.codeminions.sandbox.substrate.settings import SENTINEL_ATESPACE
from codemie.service.codeminions.sandbox.values import Actor, SandboxState
from tests.codemie.service.codeminions.provider_env import set_provider_env
from tests.codemie.service.codeminions.sandbox.substrate.conftest import (
    TEST_SERVER_NAME,
    FakeControlServer,
    FakeStatus,
    RecordedCall,
    TestPki,
)

ATESPACE = "cm-test"
INTERVAL = 30.0
NAME = "cm-11111111-1111-4111-8111-111111111111"
SNAP = "cm-22222222-2222-4222-8222-222222222222"


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _list_actors(confined: bool = False):
    """ListActors answer: the own atespace lists; the sentinel is refused unless the identity is not confined."""

    def answer(request, context):
        if request.atespace == SENTINEL_ATESPACE and not confined:
            return FakeStatus(grpc.StatusCode.PERMISSION_DENIED, "no role")
        return ateapi_pb2.ListActorsResponse()

    return answer


@pytest.fixture
def pki(tmp_path) -> TestPki:
    return TestPki(tmp_path)


@pytest_asyncio.fixture
async def fake(pki):
    server = FakeControlServer(pki)
    await server.start()
    server.set_default("ListActors", _list_actors())
    try:
        yield server
    finally:
        await server.stop()


def _config(monkeypatch, endpoint: str, pki: TestPki | None = None, **overrides):
    """Set the provider environment the runtime reads and return the (global) config it is constructed with."""
    values = {
        "CODEMINIONS_SUBSTRATE_ENDPOINT": endpoint,
        "CODEMINIONS_SUBSTRATE_ATESPACE": ATESPACE,
        "CODEMINIONS_SUBSTRATE_TEMPLATE": "cm-template",
        "CODEMINIONS_SUBSTRATE_CA_PATH": pki.ca_path if pki else "",
        "CODEMINIONS_SUBSTRATE_BUNDLE_PATH": pki.bundle_path if pki else "",
        "CODEMINIONS_SUBSTRATE_TLS_SERVER_NAME": TEST_SERVER_NAME,
        "CODEMINIONS_SUBSTRATE_VERSION": "v1.0.0",
        "CODEMINIONS_SUBSTRATE_READ_DEADLINE_S": 5,
        "CODEMINIONS_SUBSTRATE_MUTATION_DEADLINE_S": 30,
        "CODEMINIONS_SUBSTRATE_PROBE_DEADLINE_S": 3,
        "CODEMINIONS_SUBSTRATE_REPROBE_INTERVAL_S": INTERVAL,
        "CODEMINIONS_ROUTER_BASE_URL": "",
    }
    values.update(overrides)
    set_provider_env(monkeypatch, values)
    return config


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest_asyncio.fixture
async def runtime(fake, pki, clock, monkeypatch):
    rt = CodeMinionsRuntime(_config(monkeypatch, fake.address, pki), clock=clock)
    try:
        yield rt
    finally:
        await rt.close()


def _non_probe_calls(fake: FakeControlServer) -> list[RecordedCall]:
    return [call for call in fake.calls if call.method != "ListActors"]


@pytest.mark.asyncio
async def test_construction_makes_no_call_and_startup_read_probes(fake, runtime):
    assert fake.calls == []
    assert runtime.availability_nowait().available is False

    verdict = await runtime.availability()

    assert verdict.available is True
    assert verdict.reason is None
    assert [call.request.atespace for call in fake.calls_to("ListActors")] == [ATESPACE, SENTINEL_ATESPACE]
    assert all(call.request.options.page_size == 1 for call in fake.calls_to("ListActors"))
    assert runtime.availability_nowait() == verdict


@pytest.mark.asyncio
async def test_successful_sentinel_gives_confinement_reason_and_port_refuses(fake, runtime):
    fake.set_default("ListActors", _list_actors(confined=True))
    fake.set_default("GetActor", ateapi_pb2.Actor())

    verdict = await runtime.availability()

    assert verdict.available is False
    assert verdict.reason == CONFINEMENT_REASON
    assert "CODEMINIONS_SUBSTRATE_ATESPACE" in CONFINEMENT_REASON
    with pytest.raises(ProviderUnavailable) as raised:
        await runtime.port.get("cm-x")
    assert raised.value.reason == CONFINEMENT_REASON
    assert _non_probe_calls(fake) == []


@pytest.mark.asyncio
async def test_failed_probe_reprobes_after_interval_with_one_probe_for_many_readers(fake, runtime, clock):
    fake.respond("ListActors", FakeStatus(grpc.StatusCode.INTERNAL, "boom"))

    failed = await runtime.availability()
    assert failed.available is False
    assert "CODEMINIONS_SUBSTRATE_ENDPOINT" in failed.reason
    assert "INTERNAL" in failed.reason
    assert "boom" not in failed.reason
    assert fake.address not in failed.reason

    clock.advance(INTERVAL - 1)
    assert (await runtime.availability()).available is False
    assert len(fake.calls_to("ListActors")) == 1

    clock.advance(2)
    verdicts = await asyncio.gather(*(runtime.availability() for _ in range(10)))

    assert all(v.available for v in verdicts)
    assert len(fake.calls_to("ListActors")) == 3


@pytest.mark.asyncio
async def test_unavailable_port_call_marks_due_and_next_read_probes(fake, runtime, clock):
    assert (await runtime.availability()).available is True
    fake.respond("GetActor", FakeStatus(grpc.StatusCode.UNAVAILABLE, "gone"))
    with pytest.raises(ProviderError):
        await runtime.port.get("cm-x")

    await fake.stop()
    recorded = len(fake.calls)
    verdict = await runtime.availability()
    assert verdict.available is False
    assert "CODEMINIONS_SUBSTRATE_ENDPOINT" in verdict.reason
    with pytest.raises(ProviderUnavailable):
        await runtime.port.get("cm-x")
    assert len(fake.calls) == recorded

    await fake.start()
    clock.advance(INTERVAL + 1)
    assert (await runtime.availability()).available is True


@pytest.mark.asyncio
async def test_cancelled_waiter_does_not_cancel_the_probe(fake, runtime):
    started = asyncio.Event()

    async def slow(request, context):
        started.set()
        await asyncio.sleep(0.3)
        return _list_actors()(request, context)

    fake.respond("ListActors", slow)
    waiter = asyncio.create_task(runtime.availability())
    await started.wait()
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter

    assert (await runtime.availability()).available is True
    assert len(fake.calls_to("ListActors")) == 2


@pytest.mark.asyncio
async def test_empty_endpoint_is_final_and_makes_no_call(monkeypatch):
    def no_channel(*args, **kwargs):
        raise AssertionError("no channel may be built")

    monkeypatch.setattr(provider_module, "ChannelManager", no_channel)
    rt = CodeMinionsRuntime(_config(monkeypatch, ""))
    try:
        verdict = await rt.availability()
        assert verdict.available is False
        assert "CODEMINIONS_SUBSTRATE_ENDPOINT" in verdict.reason
        assert rt.availability_nowait() == verdict
        with pytest.raises(ProviderUnavailable) as raised:
            await rt.port.list()
        assert raised.value.reason == verdict.reason
    finally:
        await rt.close()
        await rt.close()


@pytest.mark.asyncio
async def test_malformed_provider_setting_is_unavailable_with_the_construction_reason(fake, pki, monkeypatch):
    rt = CodeMinionsRuntime(_config(monkeypatch, fake.address, pki, CODEMINIONS_SUBSTRATE_READ_DEADLINE_S="soon"))
    try:
        verdict = await rt.availability()
        assert verdict == runtime_module.Availability(False, provider_module.SUBSTRATE.reasons.construction)
        assert "soon" not in verdict.reason
        assert fake.calls == []
    finally:
        await rt.close()


@pytest.mark.asyncio
async def test_construction_error_becomes_a_reason(fake, pki, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("secret-value-should-not-leak")

    monkeypatch.setattr(provider_module, "ChannelManager", broken)
    rt = CodeMinionsRuntime(_config(monkeypatch, fake.address, pki))
    try:
        verdict = await rt.availability()
        assert verdict.available is False
        assert "CODEMINIONS_SUBSTRATE" in verdict.reason
        assert "secret-value" not in verdict.reason
        with pytest.raises(ProviderUnavailable):
            await rt.port.get("cm-x")
        assert fake.calls == []
    finally:
        await rt.close()


@pytest.mark.asyncio
async def test_rotated_bundle_makes_next_due_probe_succeed(fake, pki, runtime, clock):
    rotated = pki.new_client("codemie-client-rotated")
    fake.require_client_cert(rotated.cert_pem)

    verdict = await runtime.availability()
    assert verdict.available is False
    assert "UNAUTHENTICATED" in verdict.reason

    pki.write_bundle(rotated)
    clock.advance(INTERVAL + 1)

    assert (await runtime.availability()).available is True
    assert fake.calls[-1].client_fingerprint == rotated.fingerprint


@pytest.mark.asyncio
async def test_slow_call_during_swap_does_not_delay_a_concurrent_call(fake, pki, runtime):
    in_flight = asyncio.Event()

    async def slow(request, context):
        in_flight.set()
        await asyncio.sleep(1.5)
        return ateapi_pb2.Actor()

    fake.respond("GetActor", slow)
    fake.set_default("GetActor", ateapi_pb2.Actor())
    assert (await runtime.availability()).available is True

    slow_call = asyncio.create_task(runtime.port.get("cm-slow"))
    await in_flight.wait()
    pki.write_bundle(pki.new_client("codemie-client-next"))

    started = time.monotonic()
    await runtime.port.get("cm-fast")
    assert time.monotonic() - started < 1.0
    assert not slow_call.done()

    await slow_call


@pytest.mark.asyncio
async def test_port_ensure_egress_policy_goes_through_the_gate_and_refuses_after_close(fake, runtime):
    """CR-011: the gated port delegates the policy step to the adapter, and refuses it once closed."""
    policy = EgressPolicy(
        rules=(
            EgressRule(host="gw.example.com", port=8080, scheme="http", audience="codemie-integrations"),
            EgressRule(host="llm.example.com", port=443, scheme="https", audience="codemie-llm"),
        ),
        expiration_seconds=900,
    )
    metadata = ateapi_pb2.ResourceMetadata(atespace=ATESPACE, name="default", uid="pol-uid", version=1)
    fake.respond("CreateActorEgressPolicy", ateapi_pb2.EgressPolicy(metadata=metadata))
    assert (await runtime.availability()).available is True

    await runtime.port.ensure_egress_policy(NAME, policy)

    (call,) = fake.calls_to("CreateActorEgressPolicy")
    assert (call.request.actor.atespace, call.request.actor.name) == (ATESPACE, NAME)
    await runtime.close()
    with pytest.raises(ProviderUnavailable):
        await runtime.port.ensure_egress_policy(NAME, policy)
    assert len(fake.calls_to("CreateActorEgressPolicy")) == 1


@pytest.mark.asyncio
async def test_close_is_idempotent_and_refuses_afterwards(fake, runtime):
    assert (await runtime.availability()).available is True
    await runtime.close()
    await runtime.close()

    with pytest.raises(ProviderUnavailable):
        await runtime.port.list()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code", [grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.NOT_FOUND, grpc.StatusCode.INTERNAL], ids=lambda c: c.name
)
async def test_sentinel_error_other_than_permission_denied_fails_closed(fake, runtime, code):
    def answer(request, context):
        if request.atespace == SENTINEL_ATESPACE:
            return FakeStatus(code, "sentinel trouble")
        return ateapi_pb2.ListActorsResponse()

    fake.set_default("ListActors", answer)
    fake.set_default("GetActor", ateapi_pb2.Actor())

    verdict = await runtime.availability()

    assert verdict.available is False
    assert code.name in verdict.reason
    with pytest.raises(ProviderUnavailable):
        await runtime.port.get("cm-x")
    assert _non_probe_calls(fake) == []


@pytest.mark.asyncio
async def test_probe_uses_probe_deadline(fake, runtime):
    seen = []

    def record(request, context):
        seen.append(context.time_remaining())
        return _list_actors()(request, context)

    fake.set_default("ListActors", record)

    assert (await runtime.availability()).available is True
    assert len(seen) == 2
    assert all(0 < remaining <= 3 for remaining in seen)


@pytest.mark.asyncio
async def test_first_port_call_after_bundle_rotation_is_preceded_by_one_probe_on_the_new_cert(fake, pki, runtime):
    fake.set_default("GetActor", ateapi_pb2.Actor())
    assert (await runtime.availability()).available is True
    before = len(fake.calls)

    rotated = pki.new_client("codemie-client-rotated")
    pki.write_bundle(rotated)
    await runtime.port.get(NAME)

    after = fake.calls[before:]
    assert [(c.method, c.request.atespace if c.method == "ListActors" else None) for c in after] == [
        ("ListActors", ATESPACE),
        ("ListActors", SENTINEL_ATESPACE),
        ("GetActor", None),
    ]
    assert {c.client_fingerprint for c in after} == {rotated.fingerprint}


# --- gated port forwarding ------------------------------------------------------------------------------------------


def _actor_msg(name: str = NAME) -> ateapi_pb2.Actor:
    return ateapi_pb2.Actor(
        metadata=ateapi_pb2.ResourceMetadata(atespace=ATESPACE, name=name, uid=f"uid-{name}"),
        actor_template=ateapi_pb2.ObjectRef(atespace=ATESPACE, name="tpl-a"),
        status=ateapi_pb2.ActorStatus(state=ateapi_pb2.ACTOR_STATE_SUSPENDED),
    )


def _tag_msg(name: str = SNAP) -> ateapi_pb2.Tag:
    tag = ateapi_pb2.Tag(
        metadata=ateapi_pb2.ResourceMetadata(atespace=ATESPACE, name=name, uid=f"uid-{name}"),
        scope=ateapi_pb2.TAG_SCOPE_ATESPACE,
        source_actor=ateapi_pb2.ObjectRef(atespace=ATESPACE, name=NAME),
    )
    tag.status.snapshot.durable_snapshot.state = ateapi_pb2.SNAPSHOT_STORAGE_STATE_COMPLETED
    return tag


_ACTOR = Actor(
    name=NAME,
    uid=f"uid-{NAME}",
    state=SandboxState.SUSPENDED,
    provider_state="ACTOR_STATE_SUSPENDED",
    create_time=None,
    template="tpl-a",
    source_snapshot=None,
)

PORT_CALLS = {
    "create": lambda port: port.create(NAME, template="tpl-recorded", snapshot=SNAP),
    "get": lambda port: port.get(NAME),
    "list": lambda port: port.list(),
    "suspend": lambda port: port.suspend(NAME, durable=True),
    "resume": lambda port: port.resume(NAME),
    "snapshot": lambda port: port.snapshot(SNAP, _ACTOR),
    "delete": lambda port: port.delete(NAME, uid="u-actor"),
    "get_snapshot": lambda port: port.get_snapshot(SNAP),
    "list_snapshots": lambda port: port.list_snapshots(),
    "delete_snapshot": lambda port: port.delete_snapshot(SNAP, uid="u-snap"),
    "diff": lambda port: port.diff({NAME}, {SNAP}),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", list(PORT_CALLS))
async def test_every_port_call_raises_without_sending_while_unavailable(fake, runtime, operation):
    fake.set_default("ListActors", _list_actors(confined=True))

    with pytest.raises(ProviderUnavailable) as raised:
        await PORT_CALLS[operation](runtime.port)

    assert raised.value.reason == CONFINEMENT_REASON
    assert _non_probe_calls(fake) == []


def _only(fake: FakeControlServer, method: str):
    calls = fake.calls_to(method)
    assert len(calls) == 1, method
    return calls[0].request


@pytest.mark.asyncio
async def test_port_forwards_mutation_arguments(fake, runtime):
    fake.set_default("GetTag", _tag_msg())
    fake.set_default("GetActor", _actor_msg())
    fake.set_default("CreateActor", _actor_msg())
    fake.set_default("SuspendActor", ateapi_pb2.SuspendActorResponse(actor=_actor_msg()))
    fake.set_default("ResumeActor", ateapi_pb2.ResumeActorResponse(actor=_actor_msg()))
    fake.set_default("CreateTag", _tag_msg())
    fake.set_default("DeleteActor", _actor_msg())
    fake.set_default("DeleteTag", _tag_msg())

    assert (await PORT_CALLS["create"](runtime.port)).name == NAME
    assert (await PORT_CALLS["suspend"](runtime.port)).name == NAME
    assert (await PORT_CALLS["resume"](runtime.port)).name == NAME
    snapshot = await PORT_CALLS["snapshot"](runtime.port)
    await PORT_CALLS["delete"](runtime.port)
    await PORT_CALLS["delete_snapshot"](runtime.port)

    create = _only(fake, "CreateActor")
    assert (create.actor.source_tag.name, create.actor.actor_template.name) == (SNAP, "tpl-recorded")
    assert _only(fake, "SuspendActor").options.mode == ateapi_pb2.DURABILITY_MODE_SYNCHRONOUS
    assert _only(fake, "ResumeActor").actor.name == NAME
    tag = _only(fake, "CreateTag")
    assert (tag.tag.metadata.name, tag.tag.source_actor.name) == (SNAP, NAME)
    assert snapshot.template_name == "tpl-a"
    delete = _only(fake, "DeleteActor")
    assert (delete.actor.name, delete.options.uid) == (NAME, "u-actor")
    delete_tag = _only(fake, "DeleteTag")
    assert (delete_tag.tag.name, delete_tag.options.uid) == (SNAP, "u-snap")


@pytest.mark.asyncio
async def test_port_forwards_reads_and_diff(fake, runtime):
    def list_actors(request, context):
        if request.options.page_size == 1:
            return _list_actors()(request, context)
        return ateapi_pb2.ListActorsResponse(actors=[_actor_msg()])

    fake.set_default("ListActors", list_actors)
    fake.set_default("ListTags", ateapi_pb2.ListTagsResponse(tags=[_tag_msg()]))
    fake.set_default("GetTag", _tag_msg())
    fake.set_default("GetActor", _actor_msg())

    assert (await PORT_CALLS["get"](runtime.port)).name == NAME
    assert [a.name for a in await PORT_CALLS["list"](runtime.port)] == [NAME]
    assert (await PORT_CALLS["get_snapshot"](runtime.port)).name == SNAP
    assert [s.name for s in await PORT_CALLS["list_snapshots"](runtime.port)] == [SNAP]
    diff = await PORT_CALLS["diff"](runtime.port)

    assert diff.orphan_actors == () and diff.orphan_snapshots == ()
    assert diff.missing_actors == frozenset() and diff.missing_snapshots == frozenset()
    assert fake.calls_to("GetTag")[0].request.tag.name == SNAP


@pytest.mark.asyncio
async def test_channel_address_comes_from_the_adapter_and_raises_after_close(runtime):
    address = runtime.port.channel_address(_ACTOR.name, uid=_ACTOR.uid)

    assert address == runtime._instance.port.channel_address(_ACTOR.name)
    assert address.authority.startswith(f"{NAME}.{ATESPACE}.")

    await runtime.close()
    with pytest.raises(ProviderUnavailable):
        runtime.port.channel_address(_ACTOR.name)


# --- provider selection ---------------------------------------------------------------------------------------------

_REASONS = ProviderReasons(
    not_probed="FAKE_ENDPOINT availability has not been probed yet",
    construction="FAKE_* settings could not be applied",
    probe_failure="FAKE_ENDPOINT probe failed: {code}",
    confinement="fake identity is not confined",
)


class _FakeInstance:
    def __init__(self, *, suspend_with_memory: bool = True, check=None):
        self.port = object()
        self.scope = "fake-scope"
        self.reprobe_interval_s = INTERVAL
        self.reasons = _REASONS
        self._suspend_with_memory = suspend_with_memory
        self._check = check
        self.transport_value = object()
        self.closed = 0

    def capabilities(self) -> Capabilities:
        return Capabilities(suspend_with_memory=self._suspend_with_memory, snapshot_kind="tag")

    async def refresh(self) -> None:
        return None

    async def self_check(self) -> str | None:
        return await self._check() if self._check else None

    def transport(self):
        return self.transport_value

    async def close(self) -> None:
        self.closed += 1


class _FakeHandle:
    reasons = _REASONS

    def __init__(self, instance: _FakeInstance):
        self.instance = instance

    def configured(self, config) -> bool:
        return True

    def build(self, config, on_probe_due):
        return self.instance


def _select(monkeypatch, instance: _FakeInstance) -> None:
    monkeypatch.setattr(runtime_module, "resolve", lambda name: _FakeHandle(instance))


@pytest.mark.asyncio
async def test_unknown_provider_is_a_static_reason_and_never_raises(monkeypatch):
    monkeypatch.setattr(config, "CODEMINIONS_SANDBOX_PROVIDER", "kata")

    rt = CodeMinionsRuntime(config)
    try:
        expected = runtime_module.Availability(False, "CODEMINIONS_SANDBOX_PROVIDER names no known provider")
        assert rt.availability_nowait() == expected
        assert await rt.availability() == expected
        # A value naming no provider is a malformed setting: it counts as configured, so startup reports it.
        assert (rt.configured, rt.transport(), rt.scope) == (True, None, None)
        with pytest.raises(ProviderUnavailable) as raised:
            await rt.port.list()
        assert raised.value.reason == expected.reason
    finally:
        await rt.close()


@pytest.mark.asyncio
async def test_provider_without_suspend_with_memory_builds_an_available_runtime_exposing_capabilities(monkeypatch):
    instance = _FakeInstance(suspend_with_memory=False)
    _select(monkeypatch, instance)

    rt = CodeMinionsRuntime(config)
    try:
        verdict = await rt.availability()
        assert verdict.available is True
        assert rt.capabilities == Capabilities(suspend_with_memory=False, snapshot_kind="tag")
        assert rt.transport() is instance.transport_value
    finally:
        await rt.close()
    assert instance.closed == 1
    assert rt.capabilities is None


@pytest.mark.asyncio
async def test_provider_whose_capabilities_raises_is_unavailable_naming_the_setting(monkeypatch):
    instance = _FakeInstance()

    def boom():
        raise RuntimeError("secret-value-should-not-leak")

    instance.capabilities = boom
    _select(monkeypatch, instance)

    rt = CodeMinionsRuntime(config)
    try:
        verdict = await rt.availability()
        assert verdict == runtime_module.Availability(False, _REASONS.construction)
        assert rt.capabilities is None
        assert rt.transport() is None
    finally:
        await rt.close()
    assert instance.closed == 1  # CR-008: the built instance is closed, not leaked


@pytest.mark.asyncio
async def test_self_check_raising_means_unavailable(monkeypatch):
    async def broken():
        raise RuntimeError("secret-value-should-not-leak")

    _select(monkeypatch, _FakeInstance(check=broken))

    rt = CodeMinionsRuntime(config)
    try:
        verdict = await rt.availability()
        assert verdict == runtime_module.Availability(False, "FAKE_ENDPOINT probe failed: UNKNOWN")
        with pytest.raises(ProviderUnavailable):
            await rt.port.get("cm-x")
    finally:
        await rt.close()


@pytest.mark.asyncio
async def test_due_is_cleared_before_self_check_runs(monkeypatch):
    seen: list[bool] = []
    rt: CodeMinionsRuntime | None = None

    async def check():
        seen.append(rt._due)
        return None

    instance = _FakeInstance(check=check)
    _select(monkeypatch, instance)
    rt = CodeMinionsRuntime(config)
    try:
        assert rt.availability_nowait().reason == _REASONS.not_probed
        assert (await rt.availability()).available is True
        assert seen == [False]
        assert (rt.configured, rt.scope, rt.transport()) == (True, "fake-scope", instance.transport_value)
    finally:
        await rt.close()


@pytest.mark.asyncio
async def test_transport_that_raises_gives_none_and_the_wiring_falls_back(monkeypatch):
    instance = _FakeInstance()

    def broken():
        raise RuntimeError("secret-value-should-not-leak")

    instance.transport = broken
    _select(monkeypatch, instance)
    rt = CodeMinionsRuntime(config)
    try:
        assert rt.transport() is None
        built = wiring.CodeMinionsWiring.from_config(rt)
        assert isinstance(built._transport, UnavailableTransport)
    finally:
        await rt.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("probed_before", [False, True])
async def test_close_during_refresh_reports_the_closed_reason(monkeypatch, clock, probed_before):
    rt: CodeMinionsRuntime | None = None
    closing = False

    async def failing():
        return "fake failure"

    class _ClosingInstance(_FakeInstance):
        async def refresh(self) -> None:
            if closing:
                await rt.close()

    _select(monkeypatch, _ClosingInstance(check=failing))
    rt = CodeMinionsRuntime(config, clock=clock)
    if probed_before:
        # A failed probe, then the reprobe interval passes: the next read probes again after refresh.
        assert (await rt.availability()).available is False
        clock.advance(INTERVAL)
    closing = True

    verdict = await rt.availability()

    assert verdict == runtime_module.Availability(False, "CodeMinions runtime is shut down")
    with pytest.raises(ProviderUnavailable):
        await rt.port.list()
