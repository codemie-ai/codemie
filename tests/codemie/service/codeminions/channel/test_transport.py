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
import secrets
import ssl
import traceback

import httpx
import pytest

from codemie.service.codeminions.channel.errors import HostUnavailable, RouterConfigError
from codemie.service.codeminions.channel.answers import read_capped
from codemie.service.codeminions.channel.client import DEFAULT_TIMING, ChannelTiming
from codemie.service.codeminions.sandbox.substrate import transport as transport_module
from codemie.service.codeminions.sandbox.substrate.transport import (
    BASE_URL_SETTING,
    BUNDLE_SETTING,
    CA_SETTING,
    TLS_SERVER_NAME_SETTING,
    RouterSettings,
    RouterTransport,
)
from codemie.service.codeminions.sandbox.substrate.settings import SubstrateEnv, SubstrateSettings
from codemie.service.codeminions.sandbox.values import ChannelAddress
from codemie.service.codeminions.credentials import BadCredentials
from tests.codemie.service.codeminions.channel.conftest import RouterPki, fingerprint, write_file
from tests.codemie.service.codeminions.provider_env import clean_provider_env

# Built at run time: a test placeholder, not a credential.
TOKEN = secrets.token_hex(16)
CONTRACT = "1"


def _base_settings(router_base_url: str = "") -> SubstrateSettings:
    return SubstrateSettings(
        endpoint="",
        atespace="cm-test",
        template="cm-template",
        ca_path="",
        bundle_path="",
        tls_server_name="",
        version="v1.0.0",
        read_deadline_s=5.0,
        mutation_deadline_s=30.0,
        probe_deadline_s=3.0,
        reprobe_interval_s=30.0,
        router_base_url=router_base_url,
    )


def _address(base_url: str) -> ChannelAddress:
    return ChannelAddress(
        base_url=base_url, authority="actor-1.router.internal", headers=(("ate-target-actor", "cm-test/actor-1"),)
    )


def _headers() -> dict[str, str]:
    return {"Codeminions-Channel": TOKEN, "Codeminions-Contract": CONTRACT}


def _formatted(exc: BaseException) -> str:
    return "".join(traceback.format_exception(exc))


@pytest.mark.asyncio
async def test_wrong_server_name_receives_no_request_bytes(router_server, router_settings, codemie_logs):
    server = await router_server(identity="wrong")
    transport = RouterTransport(router_settings, _base_settings())
    try:
        with pytest.raises(RouterConfigError) as caught:
            await transport.request(_address(server.base_url), "GET", "/v1/ping", headers=_headers(), read_timeout=2)
    finally:
        await transport.close()

    assert caught.value.setting == TLS_SERVER_NAME_SETTING
    assert b"Codeminions-Channel" not in server.received
    assert server.received == b""
    assert TOKEN not in codemie_logs.text()
    assert TOKEN not in _formatted(caught.value)


async def _get(transport: RouterTransport, base_url: str) -> bytes:
    response = await transport.request(_address(base_url), "GET", "/v1/ping", headers=_headers(), read_timeout=2)
    try:
        return await response.aread()
    finally:
        await response.aclose()


@pytest.mark.asyncio
async def test_request_carries_address_and_headers(router_server, router_settings):
    server = await router_server()
    transport = RouterTransport(router_settings, _base_settings())
    try:
        body = await _get(transport, server.base_url)
    finally:
        await transport.close()

    assert body == b"ok"
    head = bytes(server.received).decode().lower()
    assert head.startswith("get /v1/ping http/1.1\r\n")
    assert "host: actor-1.router.internal\r\n" in head
    assert "ate-target-actor: cm-test/actor-1\r\n" in head
    assert f"codeminions-channel: {TOKEN}\r\n" in head
    assert f"codeminions-contract: {CONTRACT}\r\n" in head
    assert "accept-encoding: identity\r\n" in head


@pytest.mark.asyncio
async def test_non_https_base_url_refused(router_server, router_settings, tmp_path):
    missing = dataclasses.replace(router_settings, ca_path=str(tmp_path / "absent.pem"))
    transport = RouterTransport(missing, _base_settings("http://router.example:8080"))
    try:
        for base_url in ("http://router.example:8080", "", "ftp://127.0.0.1"):
            with pytest.raises(RouterConfigError) as caught:
                await transport.request(_address(base_url), "GET", "/v1/ping", headers=_headers(), read_timeout=2)
            assert caught.value.setting == BASE_URL_SETTING
    finally:
        await transport.close()

    plain = await router_server(identity=None)
    transport = RouterTransport(router_settings, _base_settings(plain.base_url))
    try:
        assert await _get(transport, "") == b"ok"
    finally:
        await transport.close()
    assert b"codeminions-channel" in bytes(plain.received).lower()


@pytest.mark.asyncio
async def test_empty_server_name_is_config_error(router_server, router_settings):
    server = await router_server()
    transport = RouterTransport(dataclasses.replace(router_settings, tls_server_name=""), _base_settings())
    try:
        with pytest.raises(RouterConfigError) as caught:
            await _get(transport, server.base_url)
    finally:
        await transport.close()

    assert caught.value.setting == TLS_SERVER_NAME_SETTING
    assert server.received == b""


@pytest.mark.asyncio
async def test_rotated_files_build_new_client(router_server, router_pki, router_settings):
    server = await router_server(client_ca_pem=router_pki.ca_pem)
    transport = RouterTransport(router_settings, _base_settings())
    try:
        await _get(transport, server.base_url)
        rotated = router_pki.issue("codemie-client-2")
        router_pki.write_bundle(rotated)
        await _get(transport, server.base_url)
        await asyncio.wait_for(_until_retired(transport), timeout=5)
    finally:
        await transport.close()

    assert server.client_fingerprints == [fingerprint(router_pki.client.cert_pem), fingerprint(rotated.cert_pem)]


async def _until_retired(transport: RouterTransport) -> None:
    while transport._closing:
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_bad_file_keeps_working_client(router_server, router_pki, router_settings, codemie_logs):
    server = await router_server(client_ca_pem=router_pki.ca_pem)
    transport = RouterTransport(router_settings, _base_settings())
    try:
        await _get(transport, server.base_url)
        write_file(router_pki.bundle_path, b"not a bundle")
        assert await _get(transport, server.base_url) == b"ok"
    finally:
        await transport.close()

    assert BUNDLE_SETTING in codemie_logs.text()
    assert len(server.client_fingerprints) == 1  # the kept client reused its pooled connection


@pytest.mark.asyncio
async def test_first_build_bad_file_names_setting(router_server, router_pki, router_settings):
    server = await router_server()
    write_file(router_pki.bundle_path, router_pki.client.cert_pem)  # no private key
    transport = RouterTransport(router_settings, _base_settings())
    try:
        with pytest.raises(RouterConfigError) as caught:
            await _get(transport, server.base_url)
    finally:
        await transport.close()

    assert caught.value.setting == BUNDLE_SETTING
    assert server.received == b""


@pytest.mark.asyncio
async def test_refused_client_cert_is_config_error(router_server, router_settings, tmp_path, codemie_logs):
    (tmp_path / "other").mkdir()
    other = RouterPki(tmp_path / "other", "other-ca")
    server = await router_server(client_ca_pem=other.ca_pem, mode="refuse")
    transport = RouterTransport(router_settings, _base_settings())
    try:
        with pytest.raises(RouterConfigError) as caught:
            await _get(transport, server.base_url)
    finally:
        await transport.close()

    assert caught.value.setting == BUNDLE_SETTING
    assert server.received == b""
    assert TOKEN not in codemie_logs.text()
    assert TOKEN not in _formatted(caught.value)


@pytest.mark.asyncio
async def test_reset_and_pool_timeout_are_host_unavailable(router_server, router_settings, codemie_logs):
    reset = await router_server(mode="reset")
    transport = RouterTransport(router_settings, _base_settings())
    try:
        with pytest.raises(HostUnavailable) as caught:
            await _get(transport, reset.base_url)
    finally:
        await transport.close()
    assert TOKEN not in _formatted(caught.value)

    server = await router_server()
    small = dataclasses.replace(router_settings, pool_size=1, pool_timeout_s=0.2)
    transport = RouterTransport(small, _base_settings())
    try:
        held = await transport.request(_address(server.base_url), "GET", "/v1/ping", headers=_headers(), read_timeout=2)
        with pytest.raises(HostUnavailable):
            await _get(transport, server.base_url)
        await held.aclose()
    finally:
        await transport.close()

    assert "PoolTimeout" in codemie_logs.text()
    assert TOKEN not in codemie_logs.text()


@pytest.mark.asyncio
async def test_router_from_untrusted_ca_names_ca_setting(router_server, router_settings, tmp_path):
    (tmp_path / "other").mkdir()
    other = RouterPki(tmp_path / "other", "other-ca")
    server = await router_server(identity=other.router)
    transport = RouterTransport(router_settings, _base_settings())
    try:
        with pytest.raises(RouterConfigError) as caught:
            await _get(transport, server.base_url)
    finally:
        await transport.close()

    assert caught.value.setting == CA_SETTING
    assert server.received == b""


@pytest.mark.asyncio
async def test_first_build_non_pem_ca_names_ca_setting(router_server, router_pki, router_settings):
    server = await router_server()
    write_file(router_pki.ca_path, b"not a pem file")
    transport = RouterTransport(router_settings, _base_settings())
    try:
        with pytest.raises(RouterConfigError) as caught:
            await _get(transport, server.base_url)
    finally:
        await transport.close()

    assert caught.value.setting == CA_SETTING
    assert server.received == b""


@pytest.mark.asyncio
async def test_refused_rebuild_is_not_retried_until_files_change(
    router_server, router_pki, router_settings, monkeypatch
):
    server = await router_server(client_ca_pem=router_pki.ca_pem)
    built = []
    real = transport_module._ssl_context

    def counting(material):
        built.append(material.digest)
        if len(built) == 2:  # the first rotation is refused by TLS
            raise BadCredentials(BUNDLE_SETTING)
        return real(material)

    monkeypatch.setattr(transport_module, "_ssl_context", counting)
    transport = RouterTransport(router_settings, _base_settings())
    try:
        await _get(transport, server.base_url)
        router_pki.write_bundle(router_pki.issue("codemie-client-2"))
        for _ in range(3):
            assert await _get(transport, server.base_url) == b"ok"
        assert len(built) == 2
        router_pki.write_bundle(router_pki.issue("codemie-client-3"))
        await _get(transport, server.base_url)
        assert len(built) == 3
    finally:
        await transport.close()


class _FailingRead(httpx.AsyncByteStream):
    def __init__(self, error: BaseException):
        self.error = error

    async def __aiter__(self):
        yield b"{"
        raise self.error


@pytest.mark.asyncio
async def test_tls_error_while_reading_the_answer_names_the_bundle_setting():
    response = httpx.Response(200, stream=transport_module._ClassifyingStream(_FailingRead(ssl.SSLError(1, "alert"))))

    with pytest.raises(RouterConfigError) as info:
        await read_capped(response, 1024)
    assert info.value.setting == BUNDLE_SETTING
    assert response.is_closed


def test_timing_is_the_settings_timing(router_settings):
    transport = RouterTransport(router_settings, _base_settings())

    assert transport.timing == ChannelTiming(
        wait_margin_s=router_settings.wait_margin_s,
        request_timeout_s=router_settings.request_timeout_s,
        pool_timeout_s=router_settings.pool_timeout_s,
        pool_size=router_settings.pool_size,
    )


@pytest.mark.asyncio
async def test_request_wraps_the_answer_stream_so_a_tls_error_while_reading_names_the_bundle(
    router_settings, monkeypatch
):
    client = httpx.AsyncClient()
    sent = []

    async def send(request, *, stream=False):
        sent.append(request)
        return httpx.Response(200, stream=_FailingRead(ssl.SSLError(1, "alert")), request=request)

    async def get_client():
        return client

    monkeypatch.setattr(client, "send", send)
    transport = RouterTransport(router_settings, _base_settings())
    monkeypatch.setattr(transport, "_get_client", get_client)
    try:
        response = await transport.request(
            _address("https://router.example:8443"), "GET", "/v1/ping", headers=_headers(), read_timeout=2
        )
        with pytest.raises(RouterConfigError) as info:
            await read_capped(response, 1024)
    finally:
        await transport.close()
        await client.aclose()

    assert len(sent) == 1
    assert info.value.setting == BUNDLE_SETTING
    assert response.is_closed


def test_router_defaults_come_from_the_channel_default_timing(monkeypatch):
    clean_provider_env(monkeypatch)

    env = SubstrateEnv()
    settings = RouterSettings.from_env(env)

    env_timing = ChannelTiming(
        wait_margin_s=env.CODEMINIONS_ROUTER_WAIT_MARGIN_S,
        request_timeout_s=env.CODEMINIONS_ROUTER_REQUEST_TIMEOUT_S,
        pool_timeout_s=env.CODEMINIONS_ROUTER_POOL_TIMEOUT_S,
        pool_size=env.CODEMINIONS_ROUTER_POOL_SIZE,
    )
    assert env_timing == DEFAULT_TIMING
    assert transport_module._DEFAULTS == {
        "WAIT_MARGIN_S": DEFAULT_TIMING.wait_margin_s,
        "REQUEST_TIMEOUT_S": DEFAULT_TIMING.request_timeout_s,
        "POOL_SIZE": DEFAULT_TIMING.pool_size,
        "POOL_TIMEOUT_S": DEFAULT_TIMING.pool_timeout_s,
    }
    assert settings.timing == DEFAULT_TIMING
