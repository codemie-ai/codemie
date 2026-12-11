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
import dataclasses
import threading

import grpc
import pytest

from codemie.service.codeminions.sandbox.substrate.ateapi.v1 import ateapi_pb2, ateapi_pb2_grpc
from codemie.service.codeminions.sandbox.substrate.channel import ChannelManager
from codemie.service.codeminions.sandbox.errors import ProviderUnavailable
from tests.codemie.service.codeminions.sandbox.substrate.conftest import (
    TEST_SERVER_NAME,
    FakeControlServer,
    FakeStatus,
    TestPki,
    wait_until,
)

_REQUEST = ateapi_pb2.GetActorRequest(actor=ateapi_pb2.ObjectRef(atespace="cm-test", name="a1"))


async def _get_actor(channel, timeout: float = 5.0):
    return await ateapi_pb2_grpc.ControlStub(channel).GetActor(_REQUEST, timeout=timeout, wait_for_ready=True)


class _ProbeCounter:
    def __init__(self):
        self.count = 0

    def __call__(self):
        self.count += 1


@pytest.fixture
def probes():
    return _ProbeCounter()


@pytest.mark.asyncio
async def test_get_connects_with_the_configured_client_cert(substrate_fake, substrate_pki, substrate_settings, probes):
    substrate_fake.set_default("GetActor", ateapi_pb2.Actor())
    manager = ChannelManager(substrate_settings, probes)
    try:
        await _get_actor(await manager.get())
    finally:
        await manager.close()

    assert substrate_fake.calls[-1].client_fingerprint == substrate_pki.client.fingerprint
    assert probes.count == 0


@pytest.mark.asyncio
async def test_unchanged_files_reuse_the_same_channel(substrate_fake, substrate_settings, probes):
    manager = ChannelManager(substrate_settings, probes)
    try:
        assert await manager.get() is await manager.get()
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_replaced_bundle_swaps_channel_and_presents_new_cert(
    substrate_fake, substrate_pki, substrate_settings, probes
):
    substrate_fake.set_default("GetActor", ateapi_pb2.Actor())
    manager = ChannelManager(substrate_settings, probes)
    try:
        first = await manager.get()
        await _get_actor(first)
        rotated = substrate_pki.new_client()
        substrate_pki.write_bundle(rotated)

        second = await manager.get()
        await _get_actor(second)
    finally:
        await manager.close()

    assert second is not first
    assert substrate_fake.calls[-1].client_fingerprint == rotated.fingerprint
    assert probes.count == 1


@pytest.mark.asyncio
async def test_garbage_bundle_keeps_old_channel_and_later_valid_file_is_picked_up(
    substrate_fake, substrate_pki, substrate_settings, probes
):
    substrate_fake.set_default("GetActor", ateapi_pb2.Actor())
    manager = ChannelManager(substrate_settings, probes)
    try:
        first = await manager.get()
        substrate_pki.write_raw_bundle(b"-----BEGIN CERTIFICATE-----\nnot a cert\n-----END CERTIFICATE-----\n")

        assert await manager.get() is first
        assert await manager.get() is first
        await _get_actor(first)
        assert probes.count == 0

        rotated = substrate_pki.new_client()
        substrate_pki.write_bundle(rotated)
        second = await manager.get()
        await _get_actor(second)
    finally:
        await manager.close()

    assert second is not first
    assert substrate_fake.calls[-1].client_fingerprint == rotated.fingerprint
    assert probes.count == 1


@pytest.mark.asyncio
async def test_bundle_without_private_key_keeps_old_channel(substrate_fake, substrate_pki, substrate_settings, probes):
    manager = ChannelManager(substrate_settings, probes)
    try:
        first = await manager.get()
        substrate_pki.write_raw_bundle(substrate_pki.new_client().cert_pem)
        assert await manager.get() is first
    finally:
        await manager.close()
    assert probes.count == 0


@pytest.mark.asyncio
async def test_bad_files_without_a_channel_raise_provider_unavailable_naming_the_setting(
    substrate_pki, substrate_settings, probes
):
    secret_marker = b"TOP-SECRET-KEY-MATERIAL"
    substrate_pki.write_raw_bundle(secret_marker)
    manager = ChannelManager(substrate_settings, probes)

    with pytest.raises(ProviderUnavailable) as raised:
        await manager.get()

    assert "CODEMINIONS_SUBSTRATE_BUNDLE_PATH" in raised.value.reason
    assert secret_marker.decode() not in str(raised.value)
    await manager.close()


@pytest.mark.asyncio
async def test_missing_ca_without_a_channel_raises_provider_unavailable(substrate_settings, probes):
    settings = dataclasses.replace(substrate_settings, ca_path=substrate_settings.ca_path + ".missing")
    manager = ChannelManager(settings, probes)

    with pytest.raises(ProviderUnavailable) as raised:
        await manager.get()

    assert "CODEMINIONS_SUBSTRATE_CA_PATH" in raised.value.reason


@pytest.mark.asyncio
async def test_get_from_another_event_loop_raises_runtime_error(substrate_settings, probes):
    manager = ChannelManager(substrate_settings, probes)
    await manager.get()
    errors: list[BaseException] = []

    def other_loop():
        try:
            asyncio.run(manager.get())
        except BaseException as exc:  # noqa: BLE001 - the test inspects whatever was raised
            errors.append(exc)

    thread = threading.Thread(target=other_loop)
    thread.start()
    thread.join(10)
    await manager.close()

    assert len(errors) == 1
    assert isinstance(errors[0], RuntimeError)
    assert "event loop" in str(errors[0])


@pytest.mark.asyncio
async def test_slow_in_flight_call_on_old_channel_does_not_delay_new_channel(
    substrate_fake, substrate_pki, substrate_settings, probes
):
    release = asyncio.Event()

    async def slow(request, context):
        await release.wait()
        return ateapi_pb2.Actor()

    substrate_fake.respond("GetActor", slow)
    substrate_fake.set_default("GetActor", ateapi_pb2.Actor())
    manager = ChannelManager(substrate_settings, probes)
    try:
        old = await manager.get()
        in_flight = asyncio.create_task(_get_actor(old, timeout=20))
        await wait_until(lambda: len(substrate_fake.calls) == 1)

        substrate_pki.write_bundle(substrate_pki.new_client())
        new = await asyncio.wait_for(manager.get(), timeout=2)
        await asyncio.wait_for(_get_actor(new), timeout=5)
        assert not in_flight.done()

        release.set()
        assert await asyncio.wait_for(in_flight, timeout=5) == ateapi_pb2.Actor()
    finally:
        release.set()
        await manager.close()

    assert new is not old
    assert probes.count == 1


@pytest.mark.asyncio
async def test_fake_rejects_unexpected_client_cert_and_recovers_after_restart(
    substrate_fake, substrate_pki, substrate_settings, probes
):
    substrate_fake.set_default("GetActor", ateapi_pb2.Actor())
    substrate_fake.respond("GetActor", FakeStatus(grpc.StatusCode.NOT_FOUND, "no actor"))
    manager = ChannelManager(substrate_settings, probes)
    try:
        channel = await manager.get()
        with pytest.raises(grpc.aio.AioRpcError) as not_found:
            await _get_actor(channel)
        assert not_found.value.code() == grpc.StatusCode.NOT_FOUND

        substrate_fake.require_client_cert(substrate_pki.new_client().cert_pem)
        with pytest.raises(grpc.aio.AioRpcError) as rejected:
            await _get_actor(channel)
        assert rejected.value.code() == grpc.StatusCode.UNAUTHENTICATED

        substrate_fake.require_client_cert(None)
        await substrate_fake.restart()
        await _get_actor(await manager.get(), timeout=10)
        with pytest.raises(grpc.aio.AioRpcError) as unimplemented:
            await ateapi_pb2_grpc.ControlStub(channel).ListTags(ateapi_pb2.ListTagsRequest(), timeout=5)
        assert unimplemented.value.code() == grpc.StatusCode.UNIMPLEMENTED
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_bundle_with_key_not_matching_the_leaf_cert_keeps_old_channel(
    substrate_fake, substrate_pki, substrate_settings, probes
):
    substrate_fake.set_default("GetActor", ateapi_pb2.Actor())
    manager = ChannelManager(substrate_settings, probes)
    try:
        first = await manager.get()
        mismatched = substrate_pki.new_client().cert_pem + substrate_pki.new_client().key_pem
        substrate_pki.write_raw_bundle(mismatched)

        assert await manager.get() is first
        await _get_actor(first)
    finally:
        await manager.close()

    assert substrate_fake.calls[-1].client_fingerprint == substrate_pki.client.fingerprint
    assert probes.count == 0


@pytest.mark.asyncio
async def test_bad_bundle_key_mismatch_without_a_channel_names_the_setting(substrate_pki, substrate_settings, probes):
    substrate_pki.write_raw_bundle(substrate_pki.new_client().cert_pem + substrate_pki.new_client().key_pem)
    manager = ChannelManager(substrate_settings, probes)

    with pytest.raises(ProviderUnavailable) as raised:
        await manager.get()

    assert "CODEMINIONS_SUBSTRATE_BUNDLE_PATH" in raised.value.reason
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("tls_server_name", "expected"), [(TEST_SERVER_NAME, None), ("", grpc.StatusCode.UNAVAILABLE)])
async def test_tls_server_name_override_is_what_verifies_the_server(
    tmp_path, substrate_settings, tls_server_name, expected
):
    directory = tmp_path / "dns-only"
    directory.mkdir()
    pki = TestPki(directory, server_dns_only=True)
    fake = FakeControlServer(pki)
    await fake.start()
    fake.set_default("GetActor", ateapi_pb2.Actor())
    settings = dataclasses.replace(
        substrate_settings,
        endpoint=fake.address,
        ca_path=pki.ca_path,
        bundle_path=pki.bundle_path,
        tls_server_name=tls_server_name,
    )
    manager = ChannelManager(settings, _ProbeCounter())
    try:
        stub = ateapi_pb2_grpc.ControlStub(await manager.get())
        if expected is None:
            assert await stub.GetActor(_REQUEST, timeout=5) == ateapi_pb2.Actor()
        else:
            with pytest.raises(grpc.aio.AioRpcError) as failed:
                await stub.GetActor(_REQUEST, timeout=5)
            assert failed.value.code() == expected
            assert fake.calls == []
    finally:
        await manager.close()
        await fake.stop()
