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


"""Gateway LLM routes: Bearer -> llm verifier -> the kind's LLM caller resolver -> ProxyCaller, one 401 per refusal."""

from __future__ import annotations

import importlib
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from codemie.configs import config
from codemie.core.constants import PROJECT
from codemie.rest_api.routers.integration_gateway_llm import PREFIX, UNAUTHORIZED, make_llm_router
from codemie.service.integration_llm.caller import LlmCaller
from codemie.service.integration_gateway.callers import CallerKinds, CallerRefusal, Principal
from codemie.service.integration_gateway.types import Deny, DenyReason, VerifiedIdentity

# the package re-exports a router under this name, so the module is imported explicitly
proxy_router = importlib.import_module("codemie.enterprise.litellm.proxy_router")
KIND = "test-kind"
TOKEN = "caller-" + "token-value"
URL = f"{PREFIX}/v1/chat/completions"
SENTINEL = {"proxied": True}


class FakeVerifier:
    def __init__(self, answer=None):
        self.answer = answer or VerifiedIdentity(kind=KIND, iss="iss", sub="subject-1", aud=("codemie-llm",), exp=1)
        self.tokens = []

    async def verify(self, token: str):
        self.tokens.append(token)
        return self.answer


class FakeKind:
    """A caller kind that also resolves LLM callers; `resolve` (integrations) must never run on the LLM path."""

    def __init__(self, answer):
        self.answer = answer
        self.calls = []
        self.integration_calls = []

    async def resolve(self, identity, *, lane):
        self.integration_calls.append(identity)
        raise AssertionError("the LLM path resolved the integrations caller")

    async def resolve_llm(self, identity):
        self.calls.append(identity)
        return self.answer


async def _sink(payload):
    return True


def _ctx(user, project="proj-1", refusal_sink=_sink):
    return LlmCaller(principal=Principal(user_id="u-1", project=project), user=user, refusal_sink=refusal_sink)


def _client(verifier, answer, **location):
    kinds = CallerKinds()
    kind = FakeKind(answer)
    kinds.register(KIND, kind)
    app = FastAPI()
    app.include_router(make_llm_router(verifier, kinds, **location))
    return TestClient(app), kind


@pytest.fixture
def core(monkeypatch):
    spy = AsyncMock(return_value=SENTINEL)
    monkeypatch.setattr(proxy_router, "_proxy_to_llm_proxy", spy)
    return spy


def _auth(token=TOKEN):
    return {"Authorization": f"Bearer {token}"}


def test_revoked_session_is_401_before_cached_key(monkeypatch):
    credentials = MagicMock()
    monkeypatch.setattr(proxy_router, "resolve_litellm_user_credentials", credentials)
    client, _ = _client(FakeVerifier(), CallerRefusal(Deny(DenyReason.REVOKED, "revoked")))

    response = client.post(URL, headers=_auth(), json={})

    assert response.status_code == 401
    assert response.json() == {"detail": UNAUTHORIZED}
    credentials.assert_not_called()


@pytest.mark.parametrize(
    "answer",
    [
        CallerRefusal(Deny(DenyReason.REVOKED, "revoked")),
        CallerRefusal(Deny(DenyReason.INVALID_CALLER, "unknown session")),
        Deny(DenyReason.INVALID_CALLER, "unknown caller kind"),
    ],
)
def test_every_refusal_is_the_same_401(core, answer):
    client, _ = _client(FakeVerifier(), answer)

    response = client.post(URL, headers=_auth(), json={})

    assert (response.status_code, response.json()) == (401, {"detail": UNAUTHORIZED})
    core.assert_not_called()


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Basic abc"}, {"Authorization": "Bearer "}])
def test_missing_or_malformed_token_is_401(core, headers):
    verifier = FakeVerifier()
    client, kind = _client(verifier, _ctx(user=SimpleNamespace(id="u-1")))

    response = client.post(URL, headers=headers, json={})

    assert (response.status_code, response.json()) == (401, {"detail": UNAUTHORIZED})
    assert verifier.tokens == [] and kind.calls == []


def test_bad_token_or_wrong_audience_is_401(core):
    verifier = FakeVerifier(Deny(DenyReason.INVALID_CALLER, "caller token is not valid"))
    client, kind = _client(verifier, _ctx(user=SimpleNamespace(id="u-1")))

    response = client.post(URL, headers=_auth(), json={})

    assert (response.status_code, response.json()) == (401, {"detail": UNAUTHORIZED})
    assert kind.calls == []


def test_valid_caller_reaches_the_core_with_user_and_gateway_attribution(core, monkeypatch):
    user = SimpleNamespace(id="u-1", username="alice")
    info = {"attribution": "gateway", PROJECT: "proj-9"}
    seen = {}

    def request_info(u, project, request_id):
        seen["args"] = (u, project, request_id)
        return info

    monkeypatch.setattr("codemie.rest_api.routers.integration_gateway_llm.gateway_request_info", request_info)
    ctx = _ctx(user, project="proj-9")
    client, kind = _client(FakeVerifier(), ctx)

    response = client.post(URL, headers=_auth(), json={})

    assert response.status_code == 200 and response.json() == SENTINEL
    assert len(kind.calls) == 1 and kind.integration_calls == []
    assert seen["args"] == (user, "proj-9", None)
    caller = core.call_args.kwargs["caller"]
    llm_attribution = importlib.import_module("codemie.rest_api.routers.integration_gateway_llm_attribution")
    assert caller.user is user and caller.request_info is info
    assert caller.strip_headers == llm_attribution.GATEWAY_STRIP_HEADERS
    assert caller.strip_prefixes == llm_attribution.GATEWAY_STRIP_PREFIXES
    assert caller.strip_body_fields == llm_attribution.GATEWAY_STRIP_BODY_FIELDS
    assert "x-litellm-tags" in caller.extra_headers
    assert caller.on_error_response is not None


def test_a_caller_without_a_refusal_sink_gets_no_error_hook(core):
    client, _ = _client(FakeVerifier(), _ctx(user=SimpleNamespace(id="u-1"), refusal_sink=None))

    response = client.post(URL, headers=_auth(), json={})

    assert response.status_code == 200
    assert core.call_args.kwargs["caller"].on_error_response is None


# --- AC13: where the caller token travels comes from the provider's configuration -----------------------------------


def test_a_raw_token_is_read_from_the_configured_header_and_never_goes_upstream(core):
    verifier = FakeVerifier()
    client, kind = _client(verifier, _ctx(user=SimpleNamespace(id="u-1")), token_header="x-sbx-token", token_scheme="")

    response = client.post(URL, headers={"X-Sbx-Token": TOKEN, "x-keep": "1"}, json={})

    assert response.status_code == 200
    assert verifier.tokens == [TOKEN] and len(kind.calls) == 1
    strip = core.call_args.kwargs["caller"].strip_headers
    assert "x-sbx-token" in strip and "authorization" in strip


def test_with_a_configured_header_the_authorization_bearer_is_not_a_credential(core):
    verifier = FakeVerifier()
    client, _ = _client(verifier, _ctx(user=SimpleNamespace(id="u-1")), token_header="x-sbx-token", token_scheme="")

    response = client.post(URL, headers=_auth(), json={})

    assert (response.status_code, response.json()) == (401, {"detail": UNAUTHORIZED})
    assert verifier.tokens == []


def test_the_configured_header_reaches_the_upstream_stripped(monkeypatch):
    seen = {}

    async def fake_upstream(*args, **kwargs):
        caller = kwargs["caller"]
        request = kwargs.get("request") or next(a for a in args if hasattr(a, "headers"))
        seen["headers"] = {k.lower() for k in request.headers if k.lower() not in caller.strip_headers}
        return SENTINEL

    monkeypatch.setattr(proxy_router, "_proxy_to_llm_proxy", fake_upstream)
    client, _ = _client(
        FakeVerifier(), _ctx(user=SimpleNamespace(id="u-1")), token_header="x-sbx-token", token_scheme=""
    )

    response = client.post(URL, headers={"x-sbx-token": TOKEN, "x-keep": "1"}, json={})

    assert response.status_code == 200
    assert "x-sbx-token" not in seen["headers"] and "x-keep" in seen["headers"]


def test_a_kind_without_an_llm_resolver_is_401(core):
    class IntegrationsOnly:
        async def resolve(self, identity, *, lane):
            raise AssertionError("not the LLM path")

    kinds = CallerKinds()
    kinds.register(KIND, IntegrationsOnly())
    app = FastAPI()
    app.include_router(make_llm_router(FakeVerifier(), kinds))

    response = TestClient(app).post(URL, headers=_auth(), json={})

    assert (response.status_code, response.json()) == (401, {"detail": UNAUTHORIZED})
    core.assert_not_called()


def test_token_never_reaches_the_logs(core, caplog):
    client, _ = _client(FakeVerifier(), CallerRefusal(Deny(DenyReason.REVOKED, "revoked")))

    with caplog.at_level(logging.DEBUG):
        client.post(URL, headers=_auth(), json={})

    assert TOKEN not in caplog.text


def test_routes_are_the_proxy_endpoints_under_the_prefix():
    router = make_llm_router(FakeVerifier(), CallerKinds())

    mounted = {(r.path, m) for r in router.routes for m in r.methods}
    expected = {(PREFIX + e["path"], m) for e in config.LITE_LLM_PROXY_ENDPOINTS for m in e.get("methods", ["POST"])}
    assert mounted == expected


def test_resolve_error_is_the_same_401_and_logs_the_type_only(core, monkeypatch):
    class BrokenKind:
        async def resolve(self, identity, *, lane):
            raise AssertionError("not the LLM path")

        async def resolve_llm(self, identity):
            raise ConnectionError("db down " + TOKEN)

    kinds = CallerKinds()
    kinds.register(KIND, BrokenKind())
    app = FastAPI()
    app.include_router(make_llm_router(FakeVerifier(), kinds))

    log = MagicMock()
    monkeypatch.setattr("codemie.rest_api.routers.integration_gateway_llm.logger", log)

    response = TestClient(app).post(URL, headers=_auth(), json={})

    assert (response.status_code, response.json()) == (401, {"detail": UNAUTHORIZED})
    core.assert_not_called()
    text = " ".join(str(c) for c in log.mock_calls)
    assert "ConnectionError" in text
    assert TOKEN not in text and "db down" not in text


# --- AR-5/AR-6: a non-waiting in-flight bound on the LLM routes, held for the whole response ------------------------


def _bounded_app(limit: int, release):
    import asyncio

    from fastapi.responses import StreamingResponse

    from codemie.rest_api.routers.integration_gateway_llm import LlmInFlightBound

    app = FastAPI()

    @app.post(f"{PREFIX}/v1/chat/completions")
    async def stream():
        async def chunks():
            yield b"first"
            await release.wait()
            yield b"last"

        return StreamingResponse(chunks())

    @app.get("/v1/integration-gateway/authz-like")
    async def other():
        await asyncio.sleep(0)
        return {"ok": True}

    app.add_middleware(LlmInFlightBound, limit=limit)
    return app


@pytest.mark.asyncio
async def test_llm_bound_refuses_at_once_while_a_stream_holds_the_slot_and_frees_it_after():
    import asyncio

    import httpx

    from codemie.rest_api.routers.integration_gateway_llm import BUSY

    release = asyncio.Event()
    app = _bounded_app(1, release)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://gw") as client:
        first = asyncio.ensure_future(client.post(URL))
        for _ in range(50):
            await asyncio.sleep(0)
        busy = await asyncio.wait_for(client.post(URL), timeout=1)
        other = await client.get("/v1/integration-gateway/authz-like")
        release.set()
        done = await first
        after = await client.post(URL)

    assert busy.status_code == 503
    assert busy.json() == {"detail": BUSY}
    assert other.status_code == 200  # only the LLM routes are bounded
    assert done.status_code == 200 and done.content == b"firstlast"
    assert after.status_code == 200


def test_llm_bound_limit_must_be_positive():
    from codemie.rest_api.routers.integration_gateway_llm import LlmInFlightBound

    with pytest.raises(ValueError):
        LlmInFlightBound(FastAPI(), limit=0)
