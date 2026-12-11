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

"""Caller-token verifier (E6): ES256 keys are generated at runtime, JWKS is served through pytest-httpx."""

from __future__ import annotations

import asyncio
import base64
import datetime
import ipaddress
import json
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

pytest.importorskip("codemie_enterprise.idp.jwks", reason="requires codemie-enterprise with JWKS support")

from codemie.core.exceptions import ExtendedHTTPException  # noqa: E402
from codemie.rest_api.security import gateway_caller_verifier as gcv  # noqa: E402
from codemie.rest_api.security.idp.base import BaseIdp  # noqa: E402
from codemie.rest_api.security.idp.jwks_validating import JwksValidatingIdp  # noqa: E402
from codemie.rest_api.security.jwks import runtime  # noqa: E402
from codemie.rest_api.security.user import User  # noqa: E402
from codemie.service.codeminions.credentials import ca_context  # noqa: E402
from codemie.service.integration_gateway.types import Deny, DenyReason, VerifiedIdentity  # noqa: E402

ISSUER = "https://sandbox-idp.test.example"
JWKS_URI = f"{ISSUER}/jwks.json"
AUD_GATEWAY = "codemie-integrations"
AUD_LLM = "codemie-llm"
KIND = "sandbox"


def _b64(value: int) -> str:
    raw = value.to_bytes(32, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class _Key:
    def __init__(self, kid: str) -> None:
        self.kid = kid
        self.private = ec.generate_private_key(ec.SECP256R1())

    @property
    def jwk(self) -> dict[str, str]:
        nums = self.private.public_key().public_numbers()
        return {
            "kty": "EC",
            "crv": "P-256",
            "use": "sig",
            "alg": "ES256",
            "kid": self.kid,
            "x": _b64(nums.x),
            "y": _b64(nums.y),
        }

    def token(self, aud: str = AUD_GATEWAY, *, exp_delta: int = 300, algorithm: str = "ES256", key: Any = None) -> str:
        now = int(time.time())
        claims = {"iss": ISSUER, "sub": "sandbox-1", "aud": aud, "iat": now, "exp": now + exp_delta}
        return jwt.encode(claims, key or self.private, algorithm=algorithm, headers={"kid": self.kid})


@pytest.fixture
def key() -> _Key:
    return _Key("k1")


@pytest.fixture
def jwks_state(key, httpx_mock) -> dict[str, list[dict]]:
    state = {"keys": [key.jwk]}
    httpx_mock.add_callback(
        lambda request: httpx.Response(200, json={"keys": state["keys"]}),
        url=JWKS_URI,
        is_reusable=True,
        is_optional=True,
    )
    return state


@pytest.fixture
def raw_issuers() -> str:
    return json.dumps([{"kind": KIND, "issuer": ISSUER, "jwks_uri": JWKS_URI}])


@pytest.fixture
def verifiers(raw_issuers, jwks_state):
    return gcv.build_caller_verifiers(raw_issuers)


class TestSharedJwksClient:
    @pytest.mark.asyncio
    async def test_one_client_serves_both_audiences_and_keeps_them_apart(self, verifiers, key, httpx_mock):
        clients = {id(v._validator._jwks_client) for v in verifiers.values()}
        assert len(clients) == 1

        assert isinstance(await verifiers["gateway"].verify(key.token(AUD_GATEWAY)), VerifiedIdentity)
        assert isinstance(await verifiers["llm"].verify(key.token(AUD_LLM)), VerifiedIdentity)
        assert isinstance(await verifiers["llm"].verify(key.token(AUD_GATEWAY)), Deny)
        assert isinstance(await verifiers["gateway"].verify(key.token(AUD_LLM)), Deny)
        assert len(httpx_mock.get_requests(url=JWKS_URI)) == 1


class TestGatewayVerifier:
    @pytest.mark.asyncio
    async def test_accepts_es256_token_without_email_or_groups(self, verifiers, key):
        result = await verifiers["gateway"].verify(key.token())

        assert isinstance(result, VerifiedIdentity)
        assert (result.kind, result.iss, result.sub, result.aud) == (KIND, ISSUER, "sandbox-1", (AUD_GATEWAY,))
        assert isinstance(result.exp, int)

    @pytest.mark.asyncio
    async def test_refuses_llm_audience(self, verifiers, key):
        result = await verifiers["gateway"].verify(key.token(AUD_LLM))

        assert result == Deny(DenyReason.INVALID_CALLER, result.message)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad", ["", "not-a-token", "a.b.c"])
    async def test_refuses_missing_or_garbage_token(self, verifiers, bad):
        result = await verifiers["gateway"].verify(bad)

        assert isinstance(result, Deny) and result.reason is DenyReason.INVALID_CALLER

    @pytest.mark.asyncio
    async def test_refuses_wrongly_signed_token(self, verifiers, key):
        other = _Key(key.kid)

        result = await verifiers["gateway"].verify(other.token())

        assert isinstance(result, Deny) and result.reason is DenyReason.INVALID_CALLER

    @pytest.mark.asyncio
    async def test_refuses_expired_token(self, verifiers, key):
        result = await verifiers["gateway"].verify(key.token(exp_delta=-3600))

        assert isinstance(result, Deny) and result.reason is DenyReason.INVALID_CALLER

    @pytest.mark.asyncio
    async def test_refuses_hs256_token(self, verifiers, key):
        token = jwt.encode(
            {"iss": ISSUER, "sub": "s", "aud": AUD_GATEWAY, "iat": int(time.time()), "exp": int(time.time()) + 300},
            "x" * 64,
            algorithm="HS256",
            headers={"kid": key.kid},
        )

        result = await verifiers["gateway"].verify(token)

        assert isinstance(result, Deny) and result.reason is DenyReason.INVALID_CALLER

    @pytest.mark.asyncio
    async def test_accepts_key_added_after_first_fetch_with_one_refetch(self, verifiers, key, jwks_state, httpx_mock):
        assert isinstance(await verifiers["gateway"].verify(key.token()), VerifiedIdentity)
        new_key = _Key("k2")
        jwks_state["keys"] = [key.jwk, new_key.jwk]

        result = await verifiers["gateway"].verify(new_key.token())

        assert isinstance(result, VerifiedIdentity)
        assert len(httpx_mock.get_requests(url=JWKS_URI)) == 2

    @pytest.mark.asyncio
    async def test_logs_error_type_only(self, verifiers, key, monkeypatch):
        logged: list[str] = []
        monkeypatch.setattr(gcv.logger, "warning", lambda msg, *a, **k: logged.append(str(msg)))
        token = key.token(AUD_LLM)

        await verifiers["gateway"].verify(token)

        assert logged and all(token not in line for line in logged)


class TestLlmVerifier:
    @pytest.mark.asyncio
    async def test_accepts_llm_audience(self, verifiers, key):
        result = await verifiers["llm"].verify(key.token(AUD_LLM))

        assert isinstance(result, VerifiedIdentity) and result.kind == KIND and result.aud == (AUD_LLM,)

    @pytest.mark.asyncio
    async def test_refuses_integrations_audience(self, verifiers, key):
        result = await verifiers["llm"].verify(key.token(AUD_GATEWAY))

        assert isinstance(result, Deny) and result.reason is DenyReason.INVALID_CALLER


class TestBuild:
    def test_builds_gateway_and_llm_only(self, verifiers):
        assert set(verifiers) == {"gateway", "llm"}

    def test_does_not_touch_user_auth_singletons(self, raw_issuers, monkeypatch):
        before = runtime._get_singletons.cache_info().currsize

        def _boom(*_a, **_k):
            raise AssertionError("user-auth singletons must not be used")

        monkeypatch.setattr(runtime, "_get_singletons", _boom)
        monkeypatch.setattr(runtime, "get_global_validator", _boom)
        monkeypatch.setattr(runtime, "get_global_jwks_client", _boom)

        gcv.build_caller_verifiers(raw_issuers)
        monkeypatch.undo()

        assert runtime._get_singletons.cache_info().currsize == before

    def test_parse_error_names_setting(self):
        with pytest.raises(ValueError, match="INTEGRATION_GATEWAY_CALLER_ISSUERS"):
            gcv.build_caller_verifiers("not json")

    def test_unsupported_key_is_rejected(self):
        raw = json.dumps([{"kind": KIND, "issuer": ISSUER, "jwks_uri": JWKS_URI, "audience": "x"}])
        with pytest.raises(ValueError, match="INTEGRATION_GATEWAY_CALLER_ISSUERS"):
            gcv.build_caller_verifiers(raw)

    def test_raises_without_enterprise(self, raw_issuers, monkeypatch):
        monkeypatch.setattr(gcv, "HAS_IDP", False)
        with pytest.raises(RuntimeError):
            gcv.build_caller_verifiers(raw_issuers)


class _StubInnerIdp(BaseIdp):
    def get_session_cookie(self) -> str:
        return ""

    async def authenticate(self, request: Request) -> User:  # pragma: no cover - never reached on 401
        raise AssertionError("inner idp must not run")


@pytest.fixture
def non_mocked_hosts() -> list[str]:
    return ["testserver"]


class TestUserRouteRejectsSandboxToken:
    def test_sandbox_shaped_token_gets_401_on_user_route(self, key, jwks_state):
        from codemie_enterprise.idp.jwks import JwksClient, TokenSignatureValidator, TrustedIssuer

        user_issuer = TrustedIssuer(issuer=ISSUER, audience=AUD_GATEWAY, jwks_uri=JWKS_URI)
        client = JwksClient(issuers=[user_issuer], ttl_seconds=300)
        validator = TokenSignatureValidator(jwks_client=client, issuers=[user_issuer], allowed_algorithms=("ES256",))
        idp = JwksValidatingIdp(inner=_StubInnerIdp(), validator=validator)
        app = FastAPI()

        async def authenticate(request: Request) -> User:
            return await idp.authenticate(request)

        @app.exception_handler(ExtendedHTTPException)
        async def _exc(_request: Request, exc: ExtendedHTTPException):
            return JSONResponse(status_code=exc.code, content={"message": exc.message})

        @app.get("/protected")
        async def protected(user: User = Depends(authenticate)) -> dict:
            return {"user_id": user.id}

        resp = TestClient(app).get("/protected", headers={"Authorization": f"Bearer {key.token()}"})

        assert resp.status_code == 401


def _name(cn: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def _pem_cert(cert) -> bytes:
    return cert.public_bytes(serialization.Encoding.PEM)


def _pem_key(key) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )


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
        self.pem = _pem_cert(self.cert)

    def issue(self, cn: str, *, server: bool = False):
        key = ec.generate_private_key(ec.SECP256R1())
        return _cert(cn, key, self.cert.subject, self.key, ca=False, server=server), key


@pytest.fixture
def recorded(monkeypatch) -> dict[str, list]:
    """Spies on JwksClient and httpx.AsyncClient: capture their kwargs and delegate to the real classes."""
    import codemie_enterprise.idp.jwks as jwks_pkg

    calls: dict[str, list] = {"jwks": [], "clients": []}
    real_jwks, real_async = jwks_pkg.JwksClient, httpx.AsyncClient

    def jwks_client(**kwargs):
        instance = real_jwks(**kwargs)
        calls["jwks"].append((kwargs, instance))
        return instance

    class _AsyncClient(real_async):
        def __init__(self, **kwargs):
            calls["clients"].append((kwargs, self))
            super().__init__(**kwargs)

    monkeypatch.setattr(jwks_pkg, "JwksClient", jwks_client)
    monkeypatch.setattr(httpx, "AsyncClient", _AsyncClient)
    return calls


class TestCallerCa:
    def test_without_context_injects_no_http_client(self, raw_issuers, recorded):
        gcv.build_caller_verifiers(raw_issuers, verify=None)

        # One JwksClient serves both audiences.
        assert len(recorded["jwks"]) == 1
        assert all(kwargs.get("http_client") is None for kwargs, _ in recorded["jwks"])
        assert recorded["clients"] == []

    def test_context_injects_one_shared_verifying_client(self, raw_issuers, recorded):
        ctx = ca_context(_Ca("caller-ca").pem, "S")

        gcv.build_caller_verifiers(raw_issuers, verify=ctx)

        assert len(recorded["clients"]) == 1
        client_kwargs, client = recorded["clients"][0]
        assert [kwargs["http_client"] for kwargs, _ in recorded["jwks"]] == [client]
        verify = client_kwargs["verify"]
        assert verify is ctx
        assert verify.verify_mode == ssl.CERT_REQUIRED
        assert verify.check_hostname is True
        assert verify.minimum_version == ssl.TLSVersion.TLSv1_2

    def test_client_timeout_is_the_jwks_http_timeout(self, raw_issuers, recorded):
        gcv.build_caller_verifiers(raw_issuers, verify=ca_context(_Ca("caller-ca").pem, "S"))

        assert recorded["clients"][0][0]["timeout"] == gcv.config.JWKS_HTTP_TIMEOUT_SECONDS


@pytest.fixture
def tls_issuer(tmp_path, key):
    """A real https issuer on 127.0.0.1 serving discovery and the JWKS, with a cert issued by a test CA."""
    server_ca = _Ca("issuer-ca")
    cert, cert_key = server_ca.issue("issuer", server=True)
    bundle = tmp_path / "server_bundle"
    bundle.write_bytes(_pem_cert(cert) + _pem_key(cert_key))
    state: dict[str, str] = {}

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server naming
            if self.path == "/.well-known/openid-configuration":
                body = {"issuer": state["issuer"], "jwks_uri": f"{state['issuer']}/jwks.json"}
            elif self.path == "/jwks.json":
                body = {"keys": [key.jwk]}
            else:
                self.send_error(404)
                return
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(str(bundle))
    server.socket = server_ctx.wrap_socket(server.socket, server_side=True)
    state["issuer"] = f"https://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state["issuer"], server_ca.pem
    finally:
        server.shutdown()
        server.server_close()


class TestCallerCaRealTls:
    """Real TLS, no httpx_mock: the injected client trusts the configured CA and nothing else."""

    def _signing_key(self, issuer: str, ctx: ssl.SSLContext, recorded, kid: str):
        discovery = f"{issuer}/.well-known/openid-configuration"
        gcv.build_caller_verifiers(
            json.dumps([{"kind": KIND, "issuer": issuer, "discovery_url": discovery}]), verify=ctx
        )
        _, client = recorded["jwks"][0]
        return asyncio.run(client.get_signing_key(issuer, kid))

    def test_trusted_ca_resolves_the_key(self, tls_issuer, recorded, key):
        issuer, ca_bytes = tls_issuer

        jwk = self._signing_key(issuer, ca_context(ca_bytes, "S"), recorded, key.kid)

        assert jwk.key_id == key.kid

    def test_unrelated_ca_fails(self, tls_issuer, recorded, key):
        from codemie_enterprise.idp.jwks.exceptions import JwksFetchError

        issuer, _ = tls_issuer

        with pytest.raises(JwksFetchError):
            self._signing_key(issuer, ca_context(_Ca("other-ca").pem, "S"), recorded, key.kid)
