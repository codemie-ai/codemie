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

"""Internal mTLS listener: real uvicorn server, runtime certificates, every misconfiguration keeps it stopped."""

from __future__ import annotations

import asyncio
import datetime
import ipaddress
import socket
import ssl
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastapi import FastAPI

from codemie.rest_api import integration_gateway_listener as listener_module
from codemie.rest_api.integration_gateway_app import app_pool_budget
from codemie.rest_api.integration_gateway_listener import start_gateway_listener

PATH = "/v1/integration-gateway/authz"
MAX_IN_FLIGHT = 2


def _name(cn: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def _pem_key(key) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )


def _pem_cert(cert) -> bytes:
    return cert.public_bytes(serialization.Encoding.PEM)


def _cert(subject: str, key, issuer_name: x509.Name, issuer_key, *, ca: bool, server: bool = False):
    now = datetime.datetime.now(datetime.timezone.utc)
    builder = (
        x509.CertificateBuilder()
        .subject_name(_name(subject))
        .issuer_name(issuer_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
    )
    if server:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False
        )
    return builder.sign(issuer_key, hashes.SHA256())


class _Ca:
    def __init__(self, cn: str):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cert = _cert(cn, self.key, _name(cn), self.key, ca=True)

    def issue(self, cn: str, *, server: bool = False):
        key = ec.generate_private_key(ec.SECP256R1())
        return _cert(cn, key, self.cert.subject, self.key, ca=False, server=server), key


@pytest.fixture
def pki(tmp_path):
    server_ca, gateway_ca, other_ca = _Ca("server-ca"), _Ca("gateway-ca"), _Ca("other-ca")
    server_cert, server_key = server_ca.issue("listener", server=True)
    files = {
        "bundle": _pem_cert(server_cert) + _pem_key(server_key),
        "client_ca": _pem_cert(gateway_ca.cert),
        "server_ca": _pem_cert(server_ca.cert),
        "server_cert": _pem_cert(server_cert),
    }
    for name, ca in (("good", gateway_ca), ("bad", other_ca)):
        cert, key = ca.issue(f"{name}-client")
        files[f"{name}_cert"], files[f"{name}_key"] = _pem_cert(cert), _pem_key(key)
    paths = {}
    for name, data in files.items():
        path = tmp_path / f"{name}.pem"
        path.write_bytes(data)
        paths[name] = str(path)
    return SimpleNamespace(paths=paths, other_key=_pem_key(other_ca.key))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _cfg(pki, **overrides):
    values = {
        "INTEGRATION_GATEWAY_LISTENER_HOST": "127.0.0.1",
        "INTEGRATION_GATEWAY_LISTENER_PORT": _free_port(),
        "INTEGRATION_GATEWAY_TLS_BUNDLE_PATH": pki.paths["bundle"],
        "INTEGRATION_GATEWAY_CLIENT_CA_PATH": pki.paths["client_ca"],
        "INTEGRATION_GATEWAY_CALLER_ISSUERS": '[{"kind": "sandbox"}]',
        "INTEGRATION_GATEWAY_MAX_IN_FLIGHT": MAX_IN_FLIGHT,
        "INTEGRATION_GATEWAY_LLM_MAX_IN_FLIGHT": 2,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def logs(monkeypatch):
    mock = MagicMock()
    monkeypatch.setattr(listener_module, "logger", mock)

    def text() -> str:
        calls = mock.error.call_args_list + mock.warning.call_args_list + mock.info.call_args_list
        return " ".join(str(c.args[0]) for c in calls)

    return text


@pytest.fixture(autouse=True)
def fake_app(monkeypatch):
    app = FastAPI()

    @app.post(PATH)
    async def authz() -> dict:
        return {"ok": True}

    monkeypatch.setattr(listener_module, "build_gateway_app", lambda cfg: app)
    return app


def _client_ctx(pki, client: str | None) -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=pki.paths["server_ca"])
    if client:
        ctx.load_cert_chain(pki.paths[f"{client}_cert"], pki.paths[f"{client}_key"])
    return ctx


async def _open(port: int, ctx: ssl.SSLContext):
    return await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port, ssl=ctx), timeout=5)


async def _ask(reader, writer) -> bytes:
    writer.write(f"POST {PATH} HTTP/1.1\r\nHost: listener\r\nContent-Length: 0\r\n\r\n".encode())
    await writer.drain()
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
    length = int(
        next(line.split(b":")[1] for line in head.split(b"\r\n") if line.lower().startswith(b"content-length"))
    )
    await reader.readexactly(length)
    return head.split(b"\r\n")[0]


async def _request(port: int, ctx: ssl.SSLContext) -> bytes:
    reader, writer = await _open(port, ctx)
    try:
        return await _ask(reader, writer)
    finally:
        writer.close()


async def _no_response(port: int, ctx: ssl.SSLContext) -> bool:
    try:
        status = await _request(port, ctx)
    except (ssl.SSLError, ConnectionError, asyncio.IncompleteReadError, OSError):
        return True
    return not status


@pytest.mark.asyncio
async def test_gateway_client_completes_and_others_fail_handshake(pki):
    cfg = _cfg(pki)
    listener = await start_gateway_listener(cfg)
    assert listener is not None
    try:
        port = cfg.INTEGRATION_GATEWAY_LISTENER_PORT
        assert await _request(port, _client_ctx(pki, "good")) == b"HTTP/1.1 200 OK"
        assert await _no_response(port, _client_ctx(pki, None))
        assert await _no_response(port, _client_ctx(pki, "bad"))
    finally:
        await listener.stop()
    assert listener.task.done()


def test_main_app_has_no_gateway_route():
    # Importing the full main app is heavy but already done by other lifespan tests; a route listing is enough.
    from codemie.rest_api.main import app

    assert PATH not in {getattr(r, "path", None) for r in app.routes}


@pytest.mark.asyncio
async def test_idle_keep_alive_connections_do_not_refuse_a_new_request(pki):
    cfg = _cfg(pki)
    listener = await start_gateway_listener(cfg)
    assert listener is not None
    port = cfg.INTEGRATION_GATEWAY_LISTENER_PORT
    idle = []
    try:
        for _ in range(2 * MAX_IN_FLIGHT):
            reader, writer = await _open(port, _client_ctx(pki, "good"))
            assert await _ask(reader, writer) == b"HTTP/1.1 200 OK"
            idle.append(writer)
        assert await _request(port, _client_ctx(pki, "good")) == b"HTTP/1.1 200 OK"
    finally:
        for writer in idle:
            writer.close()
        await listener.stop()


@pytest.mark.asyncio
async def test_start_logs_not_after_dates(pki, logs):
    listener = await start_gateway_listener(_cfg(pki))
    await listener.stop()
    assert "not_after" in logs()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enterprise", "tms_enabled", "redis_lock", "mode"),
    [
        (True, True, True, "redis"),
        (True, True, False, "cas"),
        (True, False, True, "unavailable"),
        (False, True, True, "unavailable"),
    ],
)
async def test_start_logs_the_token_refresh_mode_once(
    pki, logs, monkeypatch, enterprise, tms_enabled, redis_lock, mode
):
    from codemie.service.integration_credentials import releaser as releaser_module
    from tests.codemie.rest_api.integration_gateway_stand.stand import refresh_mode

    monkeypatch.setattr(releaser_module, "has_mcp_auth", lambda: enterprise)
    cfg = _cfg(pki, MCP_AUTH_TMS_ENABLED=tms_enabled, MCP_AUTH_TMS_REDIS_LOCK_ENABLED=redis_lock)
    listener = await start_gateway_listener(cfg)
    await listener.stop()
    assert logs().count("integration gateway: token refresh lock=") == 1
    assert f"integration gateway: token refresh lock={mode}" in logs()
    # The stand R1 check reads the mode back from the pod log with this parser.
    assert refresh_mode("noise\n" + logs() + "\nmore") == mode


def test_stand_parser_finds_no_mode_in_a_log_without_the_line():
    from tests.codemie.rest_api.integration_gateway_stand.stand import refresh_mode

    assert refresh_mode("Integration gateway listener started on port 1") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "setting",
    [
        "INTEGRATION_GATEWAY_LISTENER_HOST",
        "INTEGRATION_GATEWAY_LISTENER_PORT",
        "INTEGRATION_GATEWAY_TLS_BUNDLE_PATH",
        "INTEGRATION_GATEWAY_CLIENT_CA_PATH",
        "INTEGRATION_GATEWAY_CALLER_ISSUERS",
    ],
)
async def test_missing_setting_keeps_listener_stopped(pki, logs, setting):
    empty = 0 if setting.endswith("PORT") else ""
    assert await start_gateway_listener(_cfg(pki, **{setting: empty})) is None
    assert setting in logs()


@pytest.mark.asyncio
async def test_nothing_configured_stays_stopped_quietly(logs):
    cfg = SimpleNamespace(
        INTEGRATION_GATEWAY_LISTENER_HOST="",
        INTEGRATION_GATEWAY_LISTENER_PORT=0,
        INTEGRATION_GATEWAY_TLS_BUNDLE_PATH="",
        INTEGRATION_GATEWAY_CLIENT_CA_PATH="",
        INTEGRATION_GATEWAY_CALLER_ISSUERS="",
    )
    assert await start_gateway_listener(cfg) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", ["INTEGRATION_GATEWAY_TLS_BUNDLE_PATH", "INTEGRATION_GATEWAY_CLIENT_CA_PATH"])
async def test_unreadable_file_keeps_listener_stopped(pki, logs, tmp_path, setting):
    cfg = _cfg(pki, **{setting: str(tmp_path / "missing.pem")})
    assert await start_gateway_listener(cfg) is None
    assert setting in logs()
    assert "BadCredentials" in logs()


@pytest.mark.asyncio
async def test_key_not_matching_leaf_keeps_listener_stopped(pki, logs, tmp_path):
    bundle = tmp_path / "mismatch.pem"
    bundle.write_bytes(Path(pki.paths["server_cert"]).read_bytes() + pki.other_key)
    assert await start_gateway_listener(_cfg(pki, INTEGRATION_GATEWAY_TLS_BUNDLE_PATH=str(bundle))) is None
    assert "INTEGRATION_GATEWAY_TLS_BUNDLE_PATH" in logs()


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", ["CODEMINIONS_SUBSTRATE_CA_PATH", "CODEMINIONS_ROUTER_CA_PATH"])
async def test_client_ca_equal_to_codeminions_ca_keeps_listener_stopped(pki, logs, tmp_path, monkeypatch, setting):
    """The CodeMinions CA settings come from their own settings model (``SubstrateEnv``), as in production, so the
    platform configuration passed to the listener carries none of them."""
    copy = tmp_path / "codeminions-ca.pem"
    copy.write_bytes(Path(pki.paths["client_ca"]).read_bytes())
    monkeypatch.setenv(setting, str(copy))
    assert await start_gateway_listener(_cfg(pki)) is None
    assert setting in logs() and "INTEGRATION_GATEWAY_CLIENT_CA_PATH" in logs()


@pytest.mark.asyncio
async def test_different_codeminions_ca_does_not_block(pki, monkeypatch):
    monkeypatch.setenv("CODEMINIONS_ROUTER_CA_PATH", pki.paths["server_ca"])
    listener = await start_gateway_listener(_cfg(pki))
    assert listener is not None
    await listener.stop()


@pytest.mark.asyncio
async def test_port_already_bound_keeps_listener_stopped(pki, logs):
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        assert await start_gateway_listener(_cfg(pki, INTEGRATION_GATEWAY_LISTENER_PORT=port)) is None
    assert "INTEGRATION_GATEWAY_LISTENER_PORT" in logs()


@pytest.mark.asyncio
async def test_app_build_returning_none_keeps_listener_stopped(pki, logs, monkeypatch):
    monkeypatch.setattr(listener_module, "build_gateway_app", lambda cfg: None)
    assert await start_gateway_listener(_cfg(pki)) is None
    # build_gateway_app has already logged the setting at fault; the listener blames none of its own.
    assert "build_gateway_app gave no app" in logs()
    assert "INTEGRATION_GATEWAY_CALLER_ISSUERS" not in logs()


@pytest.mark.asyncio
async def test_serve_system_exit_is_caught_and_logged(pki, logs, monkeypatch):
    async def exiting(self, sockets=None):
        raise SystemExit(3)

    monkeypatch.setattr(uvicorn.Server, "serve", exiting)
    listener = await start_gateway_listener(_cfg(pki))
    assert listener is not None
    await asyncio.wait_for(asyncio.shield(listener.task), timeout=2)
    await asyncio.sleep(0)
    assert "SystemExit" in logs()
    assert "ended" in logs()
    await listener.stop()


@pytest.mark.asyncio
async def test_stop_is_bounded_and_idempotent(pki):
    listener = await start_gateway_listener(_cfg(pki))
    await listener.stop()
    await listener.stop()


@pytest.mark.asyncio
async def test_lifespan_helpers_store_and_stop_the_listener(monkeypatch):
    from codemie.rest_api import main

    stopped = []
    fake = SimpleNamespace(stop=lambda: asyncio.sleep(0, result=stopped.append(True)))

    async def start(cfg):
        return fake

    monkeypatch.setattr(listener_module, "start_gateway_listener", start)
    app = FastAPI()
    await main._start_integration_gateway_listener(app)
    assert app.state.integration_gateway_listener is fake
    await main._stop_integration_gateway_listener(app)
    assert stopped == [True] and app.state.integration_gateway_listener is None
    await main._stop_integration_gateway_listener(FastAPI())


@pytest.mark.asyncio
async def test_lifespan_helper_survives_a_raising_start(monkeypatch):
    from codemie.rest_api import main

    async def start(cfg):
        raise RuntimeError("boom")

    monkeypatch.setattr(listener_module, "start_gateway_listener", start)
    app = FastAPI()
    await main._start_integration_gateway_listener(app)
    assert app.state.integration_gateway_listener is None


@pytest.mark.asyncio
async def test_lifespan_helper_survives_a_listener_module_import_failure(monkeypatch):
    import codemie.rest_api as rest_api_package
    from codemie.rest_api import main

    monkeypatch.delattr(rest_api_package, "integration_gateway_listener")
    monkeypatch.setitem(sys.modules, "codemie.rest_api.integration_gateway_listener", None)
    app = FastAPI()
    await main._start_integration_gateway_listener(app)
    assert app.state.integration_gateway_listener is None


@pytest.mark.asyncio
async def test_app_pool_budget_not_below_pool_capacity_logs_a_warning(pki, logs):
    cfg = _cfg(pki, PG_MAX_OVERFLOW=3)
    cfg.PG_POOL_SIZE = app_pool_budget(cfg) - 3
    listener = await start_gateway_listener(cfg)
    await listener.stop()
    text = " ".join(str(c.args[0]) for c in listener_module.logger.warning.call_args_list)
    assert "INTEGRATION_GATEWAY_MAX_IN_FLIGHT" in text and "INTEGRATION_GATEWAY_LLM_MAX_IN_FLIGHT" not in text
    assert "PG_POOL_SIZE" in text and "PG_MAX_OVERFLOW=3" in text


@pytest.mark.asyncio
async def test_app_pool_budget_below_pool_capacity_logs_no_warning(pki, logs):
    cfg = _cfg(pki, PG_MAX_OVERFLOW=3)
    cfg.PG_POOL_SIZE = app_pool_budget(cfg) - 3 + 1
    listener = await start_gateway_listener(cfg)
    await listener.stop()
    assert not listener_module.logger.warning.call_args_list


def _expired_ca_pem() -> bytes:
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(_name("expired-ca"))
        .issuer_name(_name("expired-ca"))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=2))
        .not_valid_after(now - datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    return _pem_cert(cert)


@pytest.mark.asyncio
async def test_expired_client_ca_is_logged_at_error_naming_the_setting(pki, logs, tmp_path):
    expired = tmp_path / "expired-ca.pem"
    expired.write_bytes(_expired_ca_pem())
    listener = await start_gateway_listener(_cfg(pki, INTEGRATION_GATEWAY_CLIENT_CA_PATH=str(expired)))
    assert listener is not None
    await listener.stop()
    text = " ".join(str(c.args[0]) for c in listener_module.logger.error.call_args_list)
    assert "INTEGRATION_GATEWAY_CLIENT_CA_PATH" in text and "expired" in text


@pytest.mark.asyncio
async def test_valid_certificates_log_no_error(pki, logs):
    listener = await start_gateway_listener(_cfg(pki))
    await listener.stop()
    assert not listener_module.logger.error.call_args_list


@pytest.mark.asyncio
async def test_stop_closes_the_decider_after_the_server_exits(pki, fake_app):
    events: list[str] = []
    fake_app.state.decider = SimpleNamespace(aclose=AsyncMock(side_effect=lambda: events.append("aclose")))
    listener = await start_gateway_listener(_cfg(pki))
    await listener.stop()
    fake_app.state.decider.aclose.assert_awaited_once()
    assert listener.task.done()
