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

"""Composition root of the integration-gateway app: every misconfiguration keeps the listener stopped."""

from __future__ import annotations

import datetime
import json
import os
import ssl
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastapi import FastAPI

from codemie.clients.postgres import PostgresClient
from codemie.rest_api import integration_gateway_app as app_module
from codemie.rest_api.integration_gateway_app import build_gateway_app
from codemie.service.codeminions import gateway_caller_kind as gck
from codemie.service.integration_audit.batch_sink import BatchingAuditSink
from codemie.service.integration_audit.sink import ALERT_MAX_IN_FLIGHT, PostgresAuditSink
from codemie.service.integration_credentials.releaser import CodeMieReleaser
from codemie.service.integration_gateway.public_hosts import customer_public_hosts
from codemie.service.integration_gateway.catalogue import CatalogueError
from codemie.service.integration_gateway.decide import DECIDE_BUDGET_SECONDS, FAST_DB_WORKERS
from codemie.service.integration_gateway.lanes import LaneName
from codemie.service.integration_gateway.protocol_registry import PROTOCOLS

CALLER = "INTEGRATION_GATEWAY_CALLER_ISSUERS"
CALLER_CA = "INTEGRATION_GATEWAY_CALLER_CA_PATH"
USER = "JWKS_TRUSTED_ISSUERS"


def _issuers(*entries):
    return json.dumps(list(entries))


def _entry(kind="sandbox", issuer="https://caller.test", **extra):
    return {"kind": kind, "issuer": issuer, "jwks_uri": "https://caller.test/jwks", **extra}


def _cfg(callers=None, user="", caller_ca=""):
    return SimpleNamespace(
        INTEGRATION_GATEWAY_CALLER_ISSUERS=_issuers(_entry()) if callers is None else callers,
        INTEGRATION_GATEWAY_CALLER_CA_PATH=caller_ca,
        JWKS_TRUSTED_ISSUERS=user,
        INTEGRATION_GATEWAY_MAX_IN_FLIGHT=4,
        INTEGRATION_GATEWAY_FAST_MAX_IN_FLIGHT=5,
        INTEGRATION_GATEWAY_FAST_WAIT_MS=150,
        INTEGRATION_GATEWAY_LLM_MAX_IN_FLIGHT=3,
    )


@pytest.fixture
def logs(monkeypatch):
    mock = MagicMock()
    monkeypatch.setattr(app_module, "logger", mock)
    return lambda: " ".join(str(c.args[0]) for c in mock.error.call_args_list)


@pytest.fixture(autouse=True)
def wiring(monkeypatch):
    calls: list[dict] = []

    def build(raw, verify=None):
        calls.append({"raw": raw, "verify": verify})
        return {"gateway": object(), "llm": object()}

    monkeypatch.setattr(app_module, "build_caller_verifiers", build)
    monkeypatch.setattr(
        gck,
        "register_sandbox_kind",
        lambda kinds, **_: kinds.register("sandbox", object(), alerts_default=True) or ("authorization", "Bearer"),
    )
    monkeypatch.setattr(app_module, "load_catalogue", lambda **_: _catalogue())
    return calls


def _catalogue():
    """A catalogue stand-in: the app only hands it to the decider."""
    return SimpleNamespace()


def test_happy_path_has_the_authz_and_alerts_routes():
    app = build_gateway_app(_cfg())
    assert isinstance(app, FastAPI)
    assert [r.path for r in app.routes] == ["/v1/integration-gateway/authz", "/v1/integration-gateway/alerts"]


def test_decider_and_alerts_router_share_one_postgres_audit_sink(monkeypatch):
    captured = {}
    real_alerts = app_module.make_alerts_router

    def spy_alerts(sink, kinds):
        captured["alerts"] = sink
        captured["kinds"] = kinds
        return real_alerts(sink, kinds)

    real_decider = app_module.Decider

    def spy_decider(**kwargs):
        captured["decider"] = kwargs["audit"]
        return real_decider(**kwargs)

    monkeypatch.setattr(app_module, "make_alerts_router", spy_alerts)
    monkeypatch.setattr(app_module, "Decider", spy_decider)

    assert build_gateway_app(_cfg()) is not None
    assert isinstance(captured["decider"], PostgresAuditSink)
    assert captured["alerts"] is captured["decider"]
    assert captured["kinds"].alerts_default == "sandbox"


def test_extra_issuer_key_returns_none(logs):
    bad = _issuers(_entry(extra_key="x"))
    assert build_gateway_app(_cfg(callers=bad)) is None
    assert CALLER in logs()


def test_overlap_with_user_issuers_returns_none(logs):
    user = json.dumps([{"issuer": "https://caller.test", "jwks_uri": "https://caller.test/jwks"}])
    assert build_gateway_app(_cfg(user=user)) is None
    assert CALLER in logs() and USER in logs()


def test_unparseable_user_setting_returns_none(logs):
    assert build_gateway_app(_cfg(user="not json")) is None
    assert USER in logs()


def test_unregistered_kind_returns_none(logs):
    assert build_gateway_app(_cfg(callers=_issuers(_entry(kind="other")))) is None
    assert CALLER in logs()


def test_sandbox_not_registered_returns_none(monkeypatch, logs):
    monkeypatch.setattr(gck, "register_sandbox_kind", lambda kinds, **_: None)
    assert build_gateway_app(_cfg()) is None
    assert CALLER in logs()


def test_decider_uses_gateway_verifier_codemie_releaser_and_configured_max_in_flight(monkeypatch):
    gateway, llm = object(), object()
    monkeypatch.setattr(app_module, "build_caller_verifiers", lambda raw, verify=None: {"gateway": gateway, "llm": llm})
    captured = {}
    real = app_module.Decider

    def spy(**kwargs):
        captured.update(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(app_module, "Decider", spy)
    cfg = _cfg()
    cfg.INTEGRATION_GATEWAY_MAX_IN_FLIGHT = 7
    app = build_gateway_app(cfg)
    assert app is not None
    assert captured["verifier"] is gateway
    assert captured["max_in_flight"] == 7
    assert isinstance(captured["releaser"], CodeMieReleaser)
    assert captured["releaser"].max_workers == 7
    assert captured["public_hosts"] is customer_public_hosts  # the customer config's groups, read per request
    assert isinstance(app.state.decider, real)


def _decider_kwargs(monkeypatch, cfg):
    """Build the app and return what its `Decider` was wired with."""
    captured = {}
    real = app_module.Decider

    def spy(**kwargs):
        captured.update(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(app_module, "Decider", spy)
    assert build_gateway_app(cfg) is not None
    return captured


def test_decider_gets_a_fast_lane_with_the_configured_bound_and_wait_batching_into_the_shared_sink(monkeypatch):
    captured = _decider_kwargs(monkeypatch, _cfg())

    lane = captured["fast_lane"]
    assert lane.name is LaneName.FAST
    assert lane.slots._value == 5
    assert lane.wait_seconds == 0.15
    assert isinstance(lane.audit, BatchingAuditSink)
    assert lane.audit._sink is captured["audit"]


def test_the_shared_audit_sink_has_connections_for_decisions_alerts_and_the_batch_writer(monkeypatch):
    sink = _decider_kwargs(monkeypatch, _cfg())["audit"]
    get_engine = MagicMock()
    monkeypatch.setattr(PostgresClient, "get_integration_gateway_audit_async_engine", get_engine)

    sink.connect()

    get_engine.assert_called_once_with(pool_size=4 + ALERT_MAX_IN_FLIGHT + 1, pool_timeout=DECIDE_BUDGET_SECONDS)
    assert app_module.audit_pool_size(_cfg()) == 4 + ALERT_MAX_IN_FLIGHT + 1


def test_the_sandbox_kind_gets_the_fast_lanes_executor_of_its_own(monkeypatch):
    captured = {}

    def register(kinds, *, fast_executor=None):
        captured["executor"] = fast_executor
        kinds.register("sandbox", object(), alerts_default=True)
        return ("authorization", "Bearer")

    monkeypatch.setattr(gck, "register_sandbox_kind", register)

    assert build_gateway_app(_cfg()) is not None

    assert isinstance(captured["executor"], ThreadPoolExecutor)
    assert captured["executor"]._max_workers == FAST_DB_WORKERS == 3


@pytest.mark.parametrize(
    "user_entry",
    [
        {"issuer": "https://caller.test/", "jwks_uri": "https://user.test/jwks"},
        {"issuer": "HTTPS://CALLER.test", "jwks_uri": "https://user.test/jwks"},
        {"issuer": "https://user.test", "jwks_uri": "https://caller.test/jwks/"},
        {"issuer": "https://user.test", "discovery_url": "https://caller.test/jwks"},
    ],
)
def test_normalised_issuer_or_shared_key_source_overlap_returns_none(logs, user_entry):
    assert build_gateway_app(_cfg(user=json.dumps([user_entry]))) is None
    assert CALLER in logs() and USER in logs()


def test_distinct_user_issuer_is_accepted():
    user = json.dumps([{"issuer": "https://user.test", "jwks_uri": "https://user.test/jwks"}])
    assert build_gateway_app(_cfg(user=user)) is not None


def test_catalogue_error_returns_none(monkeypatch, logs):
    def boom(**_):
        raise CatalogueError("bad")

    monkeypatch.setattr(app_module, "load_catalogue", boom)
    assert build_gateway_app(_cfg()) is None
    assert "integration gateway catalogue" in logs()


def test_app_loads_the_catalogue_with_the_registry_path_classes(monkeypatch):
    calls = []

    def spy(**kwargs):
        calls.append(kwargs)
        return _catalogue()

    monkeypatch.setattr(app_module, "load_catalogue", spy)
    assert build_gateway_app(_cfg()) is not None
    assert calls == [{"path_classes": PROTOCOLS.handlers}]


@pytest.mark.parametrize("error", [RuntimeError("no enterprise"), ValueError("bad")])
def test_verifier_build_failure_returns_none(monkeypatch, logs, error):
    def boom(raw, verify=None):
        raise error

    monkeypatch.setattr(app_module, "build_caller_verifiers", boom)
    assert build_gateway_app(_cfg()) is None
    assert CALLER in logs() and type(error).__name__ in logs()


def _paths(app):
    return {r.path for r in app.routes}


def test_llm_routes_mounted_with_llm_verifier_when_litellm_enabled(monkeypatch):
    gateway, llm = object(), object()
    monkeypatch.setattr(app_module, "build_caller_verifiers", lambda raw, verify=None: {"gateway": gateway, "llm": llm})
    monkeypatch.setattr(app_module, "is_litellm_enabled", lambda: True)
    captured = {}
    real = app_module.make_llm_router

    def spy(verifier, kinds, **location):
        captured["verifier"] = verifier
        captured["location"] = location
        return real(verifier, kinds, **location)

    monkeypatch.setattr(app_module, "make_llm_router", spy)

    app = build_gateway_app(_cfg())

    assert captured["verifier"] is llm
    assert "/v1/integration-gateway/llm/v1/chat/completions" in _paths(app)


def test_llm_router_gets_the_token_location_the_registered_kind_reports(monkeypatch):
    monkeypatch.setattr(app_module, "is_litellm_enabled", lambda: True)
    monkeypatch.setattr(
        gck,
        "register_sandbox_kind",
        lambda kinds, **_: kinds.register("sandbox", object(), alerts_default=True) or ("x-sbx-token", ""),
    )
    captured = {}
    real = app_module.make_llm_router

    def spy(verifier, kinds, **location):
        captured.update(location)
        return real(verifier, kinds, **location)

    monkeypatch.setattr(app_module, "make_llm_router", spy)

    build_gateway_app(_cfg())

    assert captured == {"token_header": "x-sbx-token", "token_scheme": ""}


def test_llm_routes_not_mounted_when_litellm_disabled(monkeypatch):
    monkeypatch.setattr(app_module, "is_litellm_enabled", lambda: False)

    app = build_gateway_app(_cfg())

    assert not any(p.startswith("/v1/integration-gateway/llm") for p in _paths(app))


def test_llm_routes_are_bounded_by_the_configured_llm_in_flight(monkeypatch):
    from codemie.rest_api.routers.integration_gateway_llm import LlmInFlightBound

    monkeypatch.setattr(app_module, "is_litellm_enabled", lambda: True)

    app = build_gateway_app(_cfg())

    [bound] = [m for m in app.user_middleware if m.cls is LlmInFlightBound]
    assert bound.kwargs == {"limit": 3}


def test_app_pool_budget_sums_decisions_notes_and_the_fast_database_workers_only():
    """LLM calls hold the app pool only for short pre-stream checks, so their bound is not part of the budget; nor are
    fast-lane decisions and notes, whose one read runs on the fast workers."""
    from codemie.service.integration_gateway.decide import NOTE_MAX_IN_FLIGHT

    assert app_module.app_pool_budget(_cfg()) == 4 + NOTE_MAX_IN_FLIGHT + FAST_DB_WORKERS


def test_default_app_pool_budget_is_below_the_app_pool_capacity():
    """AR-15/AR-23: at the defaults the worst case fits the pool and its overflow, both read from config."""
    from codemie.configs.config import Config

    defaults = {name: Config.model_fields[name].default for name in ("PG_POOL_SIZE", "PG_MAX_OVERFLOW")}
    cfg = _cfg()
    cfg.INTEGRATION_GATEWAY_MAX_IN_FLIGHT = Config.model_fields["INTEGRATION_GATEWAY_MAX_IN_FLIGHT"].default

    assert app_module.app_pool_budget(cfg) < defaults["PG_POOL_SIZE"] + defaults["PG_MAX_OVERFLOW"]
    assert not hasattr(app_module, "APP_POOL_OVERFLOW")


def test_app_pool_budget_does_not_grow_with_the_llm_bound():
    cfg = _cfg()
    before = app_module.app_pool_budget(cfg)
    cfg.INTEGRATION_GATEWAY_LLM_MAX_IN_FLIGHT = 500

    assert app_module.app_pool_budget(cfg) == before


def test_llm_in_flight_default_matches_the_proxy_client_connection_limit():
    import httpx

    from codemie.configs.config import Config

    default = Config.model_fields["INTEGRATION_GATEWAY_LLM_MAX_IN_FLIGHT"].default
    # The LiteLLM proxy client (`enterprise.litellm.client`) is a plain AsyncClient: httpx's default connection limit.
    client = httpx.AsyncClient(base_url="http://proxy.test", timeout=5)

    assert default == client._transport._pool._max_connections == 100


def test_authz_router_gets_the_agentgateway_adapter(monkeypatch):
    from codemie.service.integration_gateway.adapters.agentgateway.mapping import ADAPTER

    captured = {}
    real = app_module.make_authz_router

    def spy(decider, adapter):
        captured["adapter"] = adapter
        return real(decider, adapter)

    monkeypatch.setattr(app_module, "make_authz_router", spy)

    build_gateway_app(_cfg())

    assert captured["adapter"] is ADAPTER


def _ca_bytes() -> bytes:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "caller-ca")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM)


def test_empty_caller_ca_path_builds_verifiers_with_the_default_trust(wiring):
    assert build_gateway_app(_cfg(caller_ca="  ")) is not None
    assert [call["verify"] for call in wiring] == [None]


def test_caller_ca_path_passes_a_verifying_context(tmp_path, wiring):
    path = tmp_path / "caller_ca"
    path.write_bytes(_ca_bytes())

    assert build_gateway_app(_cfg(caller_ca=str(path))) is not None

    [call] = wiring
    assert isinstance(call["verify"], ssl.SSLContext)
    assert call["verify"].verify_mode == ssl.CERT_REQUIRED


def _missing(tmp_path):
    return str(tmp_path / "absent")


def _directory(tmp_path):
    return str(tmp_path)


def _unreadable(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root can read any file")
    path = tmp_path / "locked"
    path.write_bytes(_ca_bytes())
    path.chmod(0)
    return str(path)


def _not_pem(tmp_path):
    path = tmp_path / "garbage"
    path.write_bytes(b"not a certificate at all")
    return str(path)


@pytest.mark.parametrize("make_path", [_missing, _directory, _unreadable, _not_pem])
def test_bad_caller_ca_returns_none_naming_only_the_setting(tmp_path, logs, wiring, make_path):
    path = make_path(tmp_path)

    assert build_gateway_app(_cfg(caller_ca=path)) is None

    logged = logs()
    assert f"setting={CALLER_CA} error_type=BadCredentials" in logged
    assert path not in logged and "not a certificate" not in logged
    assert wiring == []
