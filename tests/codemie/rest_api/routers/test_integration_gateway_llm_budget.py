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

"""A session's LLM call through the gateway router reaches budget attribution as its owner (spec AC27, AC28).

The chain is real from the router to `_apply_budget_attribution`: the LLM router, the sandbox caller kind
(`SandboxCallerKind.resolve_llm`), `gateway_request_info`, the proxy core and the attribution resolver. Fakes stand
in for the sandbox identity, the session lookup, the owner load, project funding and the downstream send.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import sys
import types
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from codemie.configs import config
from codemie.configs.logger import logger
from codemie.core.constants import CLIENT_TYPE, LLM_MODEL, PROJECT
from codemie.rest_api.models.codeminions import SessionPhase, SessionState
from codemie.rest_api.routers import integration_gateway_llm as gateway_llm
from codemie.rest_api.routers.integration_gateway_llm import PREFIX, UNAUTHORIZED, make_llm_router
from codemie.service.budget.attribution_resolver import AssetKind
from codemie.service.codeminions import feature
from codemie.service.codeminions import gateway_caller_kind as gck
from codemie.service.codeminions.sandbox.identity import SandboxIdentity
from codemie.service.integration_gateway.callers import CallerKinds
from codemie.service.integration_gateway.types import VerifiedIdentity

proxy_router = importlib.import_module("codemie.enterprise.litellm.proxy_router")

CALLERS_MODULE = "codemie.service.codeminions.sessions.callers"
URL = f"{PREFIX}/v1/chat/completions"
TOKEN = "sandbox-" + "token-value"
APP_KEY = "app-" + "key-value"
INBOUND_KEY = "inbound-" + "key-value"
SESSION_PROJECT = "proj-session"
DEFAULT_PROJECT = "proj-default"
OWNER_EMAIL = "owner@example.com"


@dataclass(frozen=True)
class FakeSessionCaller:
    session_id: str = "s-1"
    user_id: str = "owner-1"
    project: str | None = SESSION_PROJECT
    phase: SessionPhase = SessionPhase.WORK
    setting_ids: Any = None
    revoked: bool = False
    state: SessionState = SessionState.WORK
    turn_id: str | None = None


class FakeTokenVerifier:
    """The gateway's token verifier: every token is the sandbox kind's identity."""

    async def verify(self, token: str) -> VerifiedIdentity:
        return VerifiedIdentity(kind=gck.KIND, iss="iss", sub="sub", aud=("codemie-llm",), exp=1)


class FakeSandboxVerifier:
    token_header = "authorization"
    token_scheme = "Bearer"

    def identify(self, identity: VerifiedIdentity) -> SandboxIdentity:
        return SandboxIdentity("fake", "scope-1", "actor-1", "uid-1")


def _owner(**over: Any) -> SimpleNamespace:
    values = {
        "id": "owner-1",
        "username": "owner",
        "email": OWNER_EMAIL,
        "project_names": [SESSION_PROJECT, DEFAULT_PROJECT],
        "admin_project_names": [],
        "default_project": DEFAULT_PROJECT,
    }
    values.update(over)
    return SimpleNamespace(**values)


class Env:
    def __init__(self) -> None:
        self.caller: FakeSessionCaller | None = FakeSessionCaller()
        self.owner: SimpleNamespace | None = _owner()
        self.loaded: list[str] = []
        self.funded: set[str] = {SESSION_PROJECT, DEFAULT_PROJECT}
        self.attributed: list[dict[str, Any]] = []
        self.credential_lookups: list[dict[str, Any]] = []
        self.sent: list[dict[str, str]] = []
        self.inputs: list[dict[str, Any]] = []
        self.bodies: list[bytes] = []
        self.downstream: tuple[int, bytes] | None = None  # an error answer from LiteLLM instead of the 200
        self.scope: str | None = None  # the spend scope the budget step records, when a test sets one
        self.downstream_headers: dict[str, str] = {}


@pytest.fixture
def env(monkeypatch) -> Env:
    e = Env()

    async def caller_by_actor(name: str, uid: str):
        return e.caller

    module = types.ModuleType(CALLERS_MODULE)
    module.caller_by_actor = caller_by_actor
    monkeypatch.setitem(sys.modules, CALLERS_MODULE, module)
    monkeypatch.setattr(feature, "codeminions_enabled", lambda: True)

    async def load_user(user_id: str):
        e.loaded.append(user_id)
        return e.owner

    monkeypatch.setattr(gck, "_load_user", load_user)

    def credentials(**kwargs):
        e.credential_lookups.append(kwargs)
        return None  # no personal key: the app key with attribution

    async def funds(user, request_info, project, user_budget_ids=None):
        return project in e.funded

    real_input = proxy_router.attribution_input_for_user

    def attribution_input(user, **kwargs):
        e.inputs.append(kwargs)
        return real_input(user, **kwargs)

    real_attribution = proxy_router._apply_budget_attribution

    async def budget_stream(body_bytes, user, request_info, user_credentials=None, charges_budget=True):
        e.bodies.append(body_bytes)
        decision = await real_attribution(user, request_info, {})
        if e.scope is not None:
            request_info[proxy_router.SPEND_SCOPE] = e.scope
        e.attributed.append({"user": user, "decision": decision, "info": dict(request_info)})

        async def body():
            yield body_bytes

        return body()

    async def send(**kwargs):
        e.sent.append(dict(kwargs["headers"]))
        if e.downstream is not None:
            status, body = e.downstream
            headers = {"content-type": "application/json", **e.downstream_headers}
            return httpx.Response(status, content=body, headers=headers)
        return JSONResponse({"proxied": True})

    monkeypatch.setattr(proxy_router, "attribution_input_for_user", attribution_input)
    monkeypatch.setattr(proxy_router, "is_litellm_enabled", lambda: True)
    monkeypatch.setattr(proxy_router, "is_premium_models_enabled", lambda: False)
    monkeypatch.setattr(proxy_router, "resolve_litellm_user_credentials", credentials)
    monkeypatch.setattr(proxy_router, "_project_funds_request", funds)
    monkeypatch.setattr(proxy_router, "_resolve_budget_attribution_stream", budget_stream)
    monkeypatch.setattr(proxy_router, "_send_downstream_request", send)
    monkeypatch.setattr(config, "LITE_LLM_PROXY_APP_KEY", APP_KEY)
    return e


def _client() -> TestClient:
    kinds = CallerKinds()
    kinds.register(gck.KIND, gck.SandboxCallerKind(FakeSandboxVerifier()))
    app = FastAPI()
    app.include_router(make_llm_router(FakeTokenVerifier(), kinds))
    return TestClient(app)


INBOUND_HEADERS = {
    "Authorization": f"Bearer {TOKEN}",
    "x-api-key": INBOUND_KEY,
    "api-key": INBOUND_KEY,
    "x-litellm-api-key": INBOUND_KEY,
    "x-litellm-customer-id": "someone-else",
    "x-litellm-tags": "free",
    "X-CodeMie-Project": "someone-elses-project",
    "X-CodeMie-Client": "web",
    "cookie": "session=abc",
}


def _call(headers: dict[str, str] | None = None):
    return _client().post(URL, headers=headers or INBOUND_HEADERS, json={"model": "gpt-4.1", "messages": []})


# --- AC27: owner, CLI client type, the project walk, inbound headers ignored -----------------------------------------


def test_a_session_call_reaches_attribution_as_its_owner_as_cli_traffic(env: Env) -> None:
    response = _call()

    assert response.status_code == 200
    [seen] = env.attributed
    assert seen["user"] is env.owner
    assert env.loaded == ["owner-1"]
    assert seen["info"][CLIENT_TYPE] == "codemie-cli"
    assert [i["kind"] for i in env.inputs] == [AssetKind.CLI]


def test_the_session_project_pays_while_the_owner_is_a_member(env: Env) -> None:
    _call()

    [seen] = env.attributed
    assert seen["decision"].charged_project == SESSION_PROJECT
    assert seen["info"][PROJECT] == SESSION_PROJECT


def test_a_former_member_falls_back_to_the_default_project(env: Env) -> None:
    env.owner = _owner(project_names=[DEFAULT_PROJECT])

    _call()

    [seen] = env.attributed
    assert seen["decision"].charged_project == DEFAULT_PROJECT
    assert seen["info"][PROJECT] == DEFAULT_PROJECT


def test_with_no_funded_project_the_owner_pays_personally(env: Env) -> None:
    env.owner = _owner(project_names=[DEFAULT_PROJECT])
    env.funded = set()

    _call()

    [seen] = env.attributed
    assert seen["decision"].charged_project is None
    assert seen["info"][PROJECT] == OWNER_EMAIL


def test_inbound_litellm_and_credential_headers_are_not_inputs_and_never_go_downstream(env: Env) -> None:
    _call()

    [seen] = env.attributed
    assert seen["info"][PROJECT] == SESSION_PROJECT  # not the project header the sandbox sent
    assert [i["cli_project"] for i in env.inputs] == [SESSION_PROJECT]
    assert seen["info"][CLIENT_TYPE] == "codemie-cli"  # not the client header
    [headers] = env.sent
    lowered = {k.lower(): v for k, v in headers.items()}
    assert lowered["authorization"] == f"Bearer {APP_KEY}"
    assert not any(
        k.startswith("x-litellm-") and v in {INBOUND_KEY, "someone-else", "free"} for k, v in lowered.items()
    )
    assert {"x-api-key", "api-key", "cookie", "x-codemie-project", "x-codemie-client"}.isdisjoint(lowered)
    assert INBOUND_KEY not in str(headers) and TOKEN not in str(headers)
    assert all(lookup["user_id"] == "owner-1" for lookup in env.credential_lookups)


# --- AC28: a revoked, stopped or deleted-owner session gets the uniform 401 and no call ------------------------------


@pytest.mark.parametrize(
    "arrange",
    [
        pytest.param(lambda e: setattr(e, "caller", FakeSessionCaller(revoked=True)), id="revoked"),
        pytest.param(lambda e: setattr(e, "caller", FakeSessionCaller(state=SessionState.STOPPED)), id="stopped"),
        pytest.param(lambda e: setattr(e, "owner", None), id="deleted-owner"),
        pytest.param(lambda e: setattr(e, "caller", None), id="unknown-session"),
    ],
)
def test_a_dead_session_gets_the_uniform_401_and_no_budget_is_resolved(env: Env, arrange) -> None:
    arrange(env)

    response = _call()

    assert (response.status_code, response.json()) == (401, {"detail": UNAUTHORIZED})
    assert env.attributed == [] and env.credential_lookups == [] and env.sent == []


# --- negative constraints: no model enforcement at the gateway, no gateway.decision for an LLM call -----------------


def test_an_llm_call_writes_no_gateway_decision_and_any_model_passes(env: Env, monkeypatch) -> None:
    from codemie.service.codeminions import gateway_approvals

    notes: list[Any] = []

    async def decided(self, note):
        notes.append(note)

    monkeypatch.setattr(gateway_approvals.SessionDecisionHook, "decided", decided)

    response = _client().post(URL, headers=INBOUND_HEADERS, json={"model": "any-model-the-agent-picks"})

    assert response.status_code == 200
    assert notes == []
    [seen] = env.attributed
    assert seen["info"][LLM_MODEL] == "any-model-the-agent-picks"


# --- AC15: body fields that steer LiteLLM's routing, credentials or attribution never go downstream ------------------


def test_gateway_drops_body_override_fields(env: Env) -> None:
    kept = {"model": "gpt-4.1", "messages": [{"role": "user", "content": "hi"}], "temperature": 0.2}
    dropped = {
        "api_base": "http://evil",
        "base_url": "http://evil",
        "api_key": "sk-caller",
        "api_version": "1",
        "organization": "org",
        "custom_llm_provider": "openai",
        "extra_headers": {"x-litellm-customer-id": "someone-else"},
        "user_config": {"model_list": []},
        "mock_response": "canned",
        "litellm_params": {"api_base": "http://evil"},
        "user": "someone-else",
        "tags": ["free"],
        "metadata": {"tags": ["free"]},
        "litellm_metadata": {"tags": ["free"]},
        "aws_access_key_id": "AKIA-caller",
        "aws_secret_access_key": "caller-secret",
        "aws_session_token": "caller-token",
        "aws_region_name": "us-east-1",
        "vertex_project": "caller-project",
        "vertex_location": "us-central1",
        "vertex_credentials": "{}",
        "azure_ad_token": "caller-token",
        "api_type": "azure",
        "fallbacks": ["other-model"],
        "context_window_fallbacks": [{"gpt-4.1": ["other-model"]}],
        "num_retries": 9,
        "extra_body": {"api_base": "http://evil"},
    }

    response = _client().post(URL, headers=INBOUND_HEADERS, json={**kept, **dropped})

    assert response.status_code == 200
    [forwarded] = env.bodies
    assert json.loads(forwarded) == kept


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"files": {"file": ("a.wav", b"RIFF")}, "data": {"api_base": "http://evil"}}, id="multipart"),
        pytest.param({"content": b"api_base=http://evil", "headers": {"content-type": "text/plain"}}, id="text"),
        pytest.param({"json": [{"api_base": "http://evil"}]}, id="json-array"),
    ],
)
def test_gateway_refuses_a_body_that_is_not_a_json_object(env: Env, body: dict[str, Any]) -> None:
    headers = {**INBOUND_HEADERS, **body.pop("headers", {})}

    response = _client().post(URL, headers=headers, **body)

    assert response.status_code == 400
    assert env.bodies == [] and env.sent == []


# --- AC11: the sandbox route tags its LiteLLM call by the web path's rule, never by an inbound header -----------------


@pytest.mark.parametrize(
    ("tagged_projects", "expected"),
    [
        pytest.param("", "default-tag", id="project-not-listed"),
        pytest.param(f"other-proj, {SESSION_PROJECT}", SESSION_PROJECT, id="project-listed"),
    ],
)
def test_gateway_sends_litellm_tags(env: Env, monkeypatch, tagged_projects: str, expected: str) -> None:
    monkeypatch.setattr(config, "LITE_LLM_TAGS_HEADER_VALUE", "default-tag")
    monkeypatch.setattr(config, "LITE_LLM_PROJECTS_TO_TAGS_LIST", tagged_projects)

    response = _call()

    assert response.status_code == 200
    [headers] = env.sent
    tags = [v for k, v in headers.items() if k.lower() == "x-litellm-tags"]
    assert tags == [expected]  # one value, never the inbound "free"


# --- Behaviour 1/4: a budget refusal reaches the sandbox unchanged and is recorded on the session first ---------------

# The End User shape is LiteLLM's recorded sample; the project and key shapes are ASSUMED (as in test_proxy_router.py).
END_USER_BUDGET_BODY = (
    b'{"error":{"message":"ExceededBudget: End User=user@example.com_premium_models over budget.'
    b' Spend=300.16, Budget=300.0","type":"budget_exceeded","param":null,"code":"400"}}'
)
PROJECT_BUDGET_BODY = (
    b'{"error":{"message":"Budget has been exceeded! Project=project-a Current cost: 120.5, Max budget: 100.0",'
    b'"type":"budget_exceeded","param":null,"code":"400"}}'
)
KEY_BUDGET_BODY = (
    b'{"error":{"message":"Budget has been exceeded! Current cost: 12.5, Max budget: 10.0",'
    b'"type":"budget_exceeded","param":null,"code":"400"}}'
)
KEY_BUDGET_LINE = "Budget has been exceeded! Current cost: 12.5, Max budget: 10.0"


@pytest.fixture
def appends(monkeypatch) -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def append(session_id, payload, *, events=None):
        calls.append((session_id, dict(payload)))
        return True

    monkeypatch.setattr(gck, "append_llm_refused", append)
    return calls


@pytest.fixture
def codemie_log(caplog):
    """caplog wired to the project logger, which does not propagate to root; a probe line proves it captures."""
    caplog.handler.setLevel(logging.DEBUG)
    logger.addHandler(caplog.handler)
    level = logger.level
    logger.setLevel(logging.DEBUG)
    logger.debug("codemie-log-probe")
    assert "codemie-log-probe" in caplog.text
    yield caplog
    logger.setLevel(level)
    logger.removeHandler(caplog.handler)


@pytest.mark.parametrize(
    ("scope", "body"),
    [
        pytest.param("project", PROJECT_BUDGET_BODY, id="project"),
        pytest.param("user", KEY_BUDGET_BODY, id="user"),
        pytest.param("premium", END_USER_BUDGET_BODY, id="premium"),
    ],
)
def test_budget_refusal_relayed_and_recorded(env: Env, appends, scope: str, body: bytes) -> None:
    env.scope = scope
    env.downstream = (400, body)

    response = _call()

    assert (response.status_code, response.content) == (400, body)
    line = json.loads(body)["error"]["message"]
    assert appends == [("s-1", {"reason": "budget_exceeded", "scope": scope, "model": "gpt-4.1", "budget_line": line})]


def _budget_body(message: Any, **error: Any) -> bytes:
    return json.dumps(
        {"error": {"message": message, "type": "budget_exceeded", "param": None, "code": "400", **error}}
    ).encode()


def _premium_body(monkeypatch) -> bytes:
    with monkeypatch.context() as patch:
        patch.setattr(proxy_router, "get_category_budget_id", lambda category: "premium_models")
        body = proxy_router._build_premium_budget_error_body(END_USER_BUDGET_BODY)
    assert body is not None
    return body


def _short_premium_body(monkeypatch) -> bytes:
    message = json.loads(_premium_body(monkeypatch))["error"]["message"][:200]
    return _budget_body(message)


def _deep_body() -> bytes:
    depth = 5000
    message = "Budget has been exceeded! Current cost: 12.5, Max budget: 10.0"
    return (
        b'{"error":{"message":"'
        + message.encode()
        + b'","type":"budget_exceeded","param":'
        + b"[" * depth
        + b"]" * depth
        + b',"code":"400"}}'
    )


class ClassifierBroke(RuntimeError):
    pass


@pytest.mark.parametrize(
    "case",
    [
        "too-long",
        "free-text",
        "unknown-shape",
        "not-budget-classified",
        "deep",
        "classifier-raises",
        "premium",
        "premium-short",
    ],
)
def test_budget_refusal_without_a_valid_line_records_no_budget_line(env: Env, appends, monkeypatch, case) -> None:
    bodies = {
        "too-long": lambda: _budget_body(
            "ExceededBudget: End User=" + "u" * 300 + " over budget. Spend=300.16, Budget=300.0"
        ),
        "free-text": lambda: _budget_body("Budget exceeded, top up at https://billing.example.com/top-up"),
        "unknown-shape": lambda: _budget_body("nothing to see"),
        "not-budget-classified": lambda: _budget_body({"text": "Budget has been exceeded"}),
        "deep": _deep_body,
        "classifier-raises": lambda: KEY_BUDGET_BODY,
        "premium": lambda: _premium_body(monkeypatch),
        "premium-short": lambda: _short_premium_body(monkeypatch),
    }
    body = bodies[case]()
    if case == "classifier-raises":

        def broke(self, exc):
            raise ClassifierBroke("classifier-detail")

        monkeypatch.setattr(gateway_llm.LiteLLMErrorClassifier, "classify", broke)
    env.scope = "user"
    env.downstream = (400, body)

    response = _call()

    assert (response.status_code, response.content) == (400, body)
    assert appends == [("s-1", {"reason": "budget_exceeded", "scope": "user", "model": "gpt-4.1"})]


@pytest.mark.parametrize("body", [b"not json", b"", b"[1, 2]", b'{"error": "x"}'])
def test_budget_line_of_a_body_that_is_not_a_litellm_error_is_none(body: bytes) -> None:
    assert gateway_llm._budget_line(400, body) is None


def test_budget_line_emits_no_error_metric_and_is_never_logged(env: Env, appends, monkeypatch, codemie_log) -> None:
    def forbidden(*args, **kwargs):
        raise AssertionError("the recorder must not emit an LLM error log or run the agent exception pipeline")

    monkeypatch.setattr(proxy_router, "emit_llm_error_log", forbidden)
    monkeypatch.setattr(proxy_router, "handle_agent_exception", forbidden)
    env.scope = "user"
    env.downstream = (400, KEY_BUDGET_BODY)

    response = _call()

    assert (response.status_code, response.content) == (400, KEY_BUDGET_BODY)
    line = json.loads(KEY_BUDGET_BODY)["error"]["message"]
    assert appends[0][1]["budget_line"] == line
    assert line not in codemie_log.text


@pytest.mark.parametrize("status", [401, 429, 500])
def test_non_budget_error_records_nothing(env: Env, appends, status: int) -> None:
    body = b'{"error":{"message":"nope","type":"auth_error","param":null,"code":"%d"}}' % status
    env.scope = "user"
    env.downstream = (status, body)

    response = _call()

    assert (response.status_code, response.content) == (status, body)
    assert appends == []


def _retry_values(response) -> list[str]:
    return response.headers.get_list("x-should-retry")


def test_budget_429_gets_no_retry_header(env: Env) -> None:
    env.downstream = (429, END_USER_BUDGET_BODY)

    response = _call()

    assert (response.status_code, response.content) == (429, END_USER_BUDGET_BODY)
    assert _retry_values(response) == ["false"]


def test_upstream_retry_header_replaced(env: Env) -> None:
    env.downstream = (429, END_USER_BUDGET_BODY)
    env.downstream_headers = {"x-should-retry": "true"}

    response = _call()

    assert (response.status_code, response.content) == (429, END_USER_BUDGET_BODY)
    assert _retry_values(response) == ["false"]


def test_header_set_without_refusal_sink(env: Env, monkeypatch) -> None:
    monkeypatch.setattr(gck, "SessionRefusalSink", lambda session_id: None)
    env.downstream = (429, END_USER_BUDGET_BODY)

    response = _call()

    assert response.status_code == 429
    assert _retry_values(response) == ["false"]


@pytest.mark.parametrize("status", [429, 500])
def test_non_budget_429_and_500_no_header(env: Env, status: int) -> None:
    body = b'{"error":{"message":"slow down","type":"rate_limit_error","param":null,"code":"%d"}}' % status
    env.downstream = (status, body)

    response = _call()

    assert (response.status_code, response.content) == (status, body)
    assert _retry_values(response) == []


class AppendBroke(RuntimeError):
    pass


@pytest.mark.parametrize("failure", ["raise", "timeout"])
def test_append_failure_keeps_response(env: Env, monkeypatch, codemie_log, failure: str) -> None:
    secret = "append-failure-detail"

    async def append(session_id, payload, *, events=None):
        if failure == "raise":
            raise AppendBroke(secret)
        await asyncio.sleep(5)
        return True

    monkeypatch.setattr(gck, "append_llm_refused", append)
    monkeypatch.setattr(gateway_llm, "REFUSAL_APPEND_TIMEOUT_S", 0.01)
    env.scope = "user"
    env.downstream = (400, KEY_BUDGET_BODY)

    response = _call()

    assert (response.status_code, response.content) == (400, KEY_BUDGET_BODY)
    expected = "AppendBroke" if failure == "raise" else "TimeoutError"
    assert expected in codemie_log.text
    if failure == "timeout":  # the worker may still commit: the log must not call the event lost
        assert "refusal record pending" in codemie_log.text and "not recorded" not in codemie_log.text
    assert secret not in codemie_log.text and "Budget has been exceeded" not in codemie_log.text


@pytest.mark.parametrize(
    "model",
    [
        pytest.param("m" * 129, id="oversized"),
        pytest.param("gpt 4.1", id="space"),
        pytest.param("gpt-4.1\nInjected", id="newline"),
        pytest.param("gpt<4>", id="angle"),
    ],
)
def test_model_bounded(env: Env, appends, model: str) -> None:
    env.scope = "user"
    env.downstream = (400, KEY_BUDGET_BODY)

    _client().post(URL, headers=INBOUND_HEADERS, json={"model": model, "messages": []})

    assert appends == [
        ("s-1", {"reason": "budget_exceeded", "scope": "user", "model": None, "budget_line": KEY_BUDGET_LINE})
    ]


def test_model_at_the_bound_is_kept(env: Env, appends) -> None:
    model = "vendor/model-v1.2:latest@x_" + "m" * 101
    assert len(model) == 128
    env.scope = "user"
    env.downstream = (400, KEY_BUDGET_BODY)

    _client().post(URL, headers=INBOUND_HEADERS, json={"model": model, "messages": []})

    assert appends == [
        ("s-1", {"reason": "budget_exceeded", "scope": "user", "model": model, "budget_line": KEY_BUDGET_LINE})
    ]


# --- The sandbox's proxy headers never reach LiteLLM, and LiteLLM's redirects never reach the sandbox --------------

FORWARDED_HEADERS = {
    "X-Forwarded-Proto": "http",
    "X-Forwarded-For": "10.0.0.7",
    "X-Forwarded-Host": "agentgateway",
    "X-Forwarded-Port": "80",
    "Forwarded": "for=10.0.0.7;proto=http",
    "X-Real-IP": "10.0.0.7",
}


def test_gateway_drops_forwarded_headers(env: Env) -> None:
    response = _call({"Authorization": f"Bearer {TOKEN}", **FORWARDED_HEADERS})

    assert response.status_code == 200
    [headers] = env.sent
    lowered = {k.lower() for k in headers}
    assert {"forwarded", "x-real-ip"}.isdisjoint(lowered)
    assert not any(k.startswith("x-forwarded-") for k in lowered)


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_gateway_refuses_an_upstream_redirect(env: Env, appends, status: int) -> None:
    env.downstream = (status, b"")
    env.downstream_headers = {"location": "https://litellm.example.com/v1/chat/completions"}

    response = _call()

    assert response.status_code == 502
    assert "location" not in {k.lower() for k in response.headers}
    assert "litellm.example.com" not in response.text
    assert appends == []


# --- the id of a call's request: one per turn when the caller carries it, one per call otherwise -----------------------

TURN_ID = "11111111-1111-4111-8111-111111111111"
NEXT_TURN_ID = "22222222-2222-4222-8222-222222222222"
SPEND_LOGS_HEADER = "x-litellm-spend-logs-metadata"


def _spend_logs(headers: dict[str, str]) -> dict[str, Any]:
    lowered = {k.lower(): v for k, v in headers.items()}
    return json.loads(lowered[SPEND_LOGS_HEADER])


def _with_turn(env: Env, turn_id: str | None) -> None:
    env.caller = FakeSessionCaller(turn_id=turn_id)


def test_two_calls_in_one_turn_reach_upstream_with_the_same_request_id(env: Env) -> None:
    _with_turn(env, TURN_ID)

    _call()
    _call()

    first, second = (_spend_logs(h) for h in env.sent)
    assert first["codemie_request_id"] == second["codemie_request_id"] == TURN_ID
    assert first["codemie_run_id"] != second["codemie_run_id"]


def test_the_call_after_the_turn_id_rotates_carries_the_new_id(env: Env) -> None:
    _with_turn(env, TURN_ID)
    _call()
    _with_turn(env, NEXT_TURN_ID)
    _call()

    first, second = (_spend_logs(h)["codemie_request_id"] for h in env.sent)
    assert (first, second) == (TURN_ID, NEXT_TURN_ID)


def test_a_sandbox_cannot_set_the_request_id_upstream(env: Env) -> None:
    _with_turn(env, TURN_ID)
    forged = "forged-by-the-sandbox"
    headers = {
        **INBOUND_HEADERS,
        "x-litellm-spend-logs-metadata": json.dumps({"codemie_request_id": forged}),
        "x-codemie-request-id": forged,
    }
    body = {"model": "gpt-4.1", "messages": [], "metadata": {"codemie_request_id": forged}}

    response = _client().post(URL, headers=headers, json=body)

    assert response.status_code == 200
    [sent] = env.sent
    assert _spend_logs(sent)["codemie_request_id"] == TURN_ID
    assert forged not in str(sent)
    assert forged not in env.bodies[0].decode()


def test_a_caller_without_a_request_id_gets_a_fresh_one_per_call(env: Env) -> None:
    _with_turn(env, None)

    _call()
    _call()

    first, second = (_spend_logs(h)["codemie_request_id"] for h in env.sent)
    assert first and second and first != second


def test_the_request_id_changes_no_other_header_or_spend_log_field(env: Env) -> None:
    _with_turn(env, None)
    _call()
    _with_turn(env, TURN_ID)
    _call()

    without, with_id = env.sent
    without_logs, with_logs = _spend_logs(without), _spend_logs(with_id)
    assert {k: v for k, v in without_logs.items() if k not in {"codemie_request_id", "codemie_run_id"}} == {
        k: v for k, v in with_logs.items() if k not in {"codemie_request_id", "codemie_run_id"}
    }
    others = {SPEND_LOGS_HEADER}
    strip = lambda h: {k.lower(): v for k, v in h.items() if k.lower() not in others}  # noqa: E731
    assert strip(without) == strip(with_id)
