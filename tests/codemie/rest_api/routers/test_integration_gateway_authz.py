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

"""Authz router: AC4 deny rows, AC5 allow answer and AC8 safe logs, through a real Decider and the real catalogue."""

from __future__ import annotations

import hashlib
import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from codemie.rest_api.models.settings import CredentialValues, Settings, SettingType
from codemie.rest_api.routers.integration_gateway_authz import make_authz_router
from codemie.service.integration_credentials.resolver import IntegrationResolver, ResolvedIntegration
from codemie.service.integration_gateway import decide as decide_module
from codemie.service.integration_gateway.adapters.agentgateway.mapping import ADAPTER
from codemie.service.integration_gateway.approvals import ApprovalRef
from codemie.service.integration_gateway.callers import (
    AllowedIntegration,
    CallerContext,
    CallerKinds,
    Principal,
)
from codemie.core.tool_confirmation_policy import ToolCallPolicy
from codemie.service.integration_gateway.catalogue import load_catalogue
from codemie.service.integration_gateway.decide import Decider
from codemie_integrations.values import CredentialPlan
from codemie.service.integration_gateway.types import Deny, DenyReason, VerifiedIdentity
from codemie_tools.base.models import CredentialTypes
from tests.codemie.service.integration_gateway.integrations import gitlab

CATALOGUE = load_catalogue()
KIND = "test-kind"
URL = "/v1/integration-gateway/authz"
TOKEN = "caller-" + "token-value"
QUERY_VALUE = "findme"
BODY = b'{"title": "body-secret"}'
SECRET = "released-" + "value"
CREDENTIAL = "Bearer " + SECRET


def _plan(facts) -> CredentialPlan:
    """The core's GitLab plan: Basic with the default git username on a git path, Bearer elsewhere."""
    git = facts.path is not None and ".git/" in facts.path
    return CredentialPlan.basic("oauth2", SECRET) if git else CredentialPlan.bearer(SECRET)


SETTING = "setting-0"
HOST = "h.example"


class FakeVerifier:
    async def verify(self, token: str):
        return VerifiedIdentity(kind=KIND, iss="iss", sub="subject-1", aud=("gw",), exp=1)


class RaisingSink:
    async def find_or_create(self, binding, display=None):
        raise RuntimeError("sink is not available")

    async def claim(self, approval_id, request_id):
        raise RuntimeError("sink is not available")


class ApprovedSink:
    async def find_or_create(self, binding, display=None):
        return ApprovalRef("ap-1", "approved")

    async def claim(self, approval_id, request_id):
        return None


class PendingSink:
    async def find_or_create(self, binding, display=None):
        return ApprovalRef("ap-1", "pending")

    async def claim(self, approval_id, request_id):
        return None


class NullAudit:
    """Accepts every audit record set; the rows themselves are covered by the decide tests."""

    async def record(self, records, *, strict, deadline):
        return None


class FakeKind:
    def __init__(self, outcome) -> None:
        self.outcome = outcome

    async def resolve(self, identity, *, lane):
        return self.outcome


class UnavailableReleaser:
    """Release that always fails closed, standing in for a releaser that cannot reach the credential."""

    async def release(self, principal, handle, facts):
        return Deny(DenyReason.INTERNAL, "credential release is not available")


class FakeReleaser:
    """A GitLab release: the secret with the default git username (`oauth2`)."""

    async def release(self, principal, handle, facts):
        return _plan(facts)


def _context(policy=ToolCallPolicy.AUTO_APPROVE, setting_ids=(SETTING,), sink=None, *, setup=False) -> CallerContext:
    integrations = tuple(gitlab(i, f"https://{HOST}") for i in setting_ids)
    return CallerContext(
        Principal("u1", "p1"),
        integrations,
        sink or RaisingSink(),
        tool_call_policy=ToolCallPolicy.APPROVE_FOR_ME if setup else policy,
        approval_available=not setup,
    )


def _orig_method(headers) -> str:
    items = headers.items() if isinstance(headers, dict) else headers
    return next((value for name, value in items if name.lower() == "x-codemie-orig-method"), "POST")


class _ExtAuthClient(TestClient):
    """Calls the authz route the way agentgateway's HTTP extAuth does: with the original request's method, which
    the tests name in `x-codemie-orig-method`."""

    def post(self, url, *, headers=None, **kwargs):  # type: ignore[override]
        return self.request(_orig_method(headers or {}), url, headers=headers, **kwargs)


def _client(outcome, releaser=None, max_in_flight=4) -> TestClient:
    kinds = CallerKinds()
    kinds.register(KIND, FakeKind(outcome))
    decider = Decider(
        catalogue=CATALOGUE,
        verifier=FakeVerifier(),
        kinds=kinds,
        releaser=releaser or UnavailableReleaser(),
        audit=NullAudit(),
        max_in_flight=max_in_flight,
    )
    app = FastAPI()
    app.include_router(make_authz_router(decider, ADAPTER))
    return _ExtAuthClient(app)


def _headers(route="i", method="GET", path=f"/i/{HOST}/api/v4/projects?search={QUERY_VALUE}", partial="false"):
    headers = {
        "x-codemie-caller-token": TOKEN,
        "x-codemie-orig-method": method,
        "x-codemie-orig-path": path,
        "x-envoy-auth-partial-body": partial,
        "x-request-id": "req-1",
    }
    if route is not None:
        headers["x-codemie-route"] = route
    return headers


WRITE = {"method": "POST", "path": f"/i/{HOST}/api/v4/projects/1/issues"}
PUSH = {"method": "POST", "path": f"/i/{HOST}/g/r.git/git-receive-pack"}
READ_GIT = {"method": "GET", "path": f"/i/{HOST}/g/r.git/info/refs"}


_NOT_POLICY = (DenyReason.INTERNAL, DenyReason.UNAVAILABLE)


def _assert_denied(response, reason: DenyReason, *, text: bool = False) -> None:
    """A policy deny is 403; a non-policy failure (AR-2) is 503 with Retry-After. Neither carries a credential."""
    if reason in _NOT_POLICY:
        assert response.status_code == 503
        assert response.headers["retry-after"].isdigit()
    else:
        assert response.status_code == 403
    assert "authorization" not in {k.lower() for k in response.headers}
    assert response.headers["content-type"].startswith("text/plain" if text else "application/json")
    assert response.text.startswith(f"{reason.value}:") if text else f'"reason":"{reason.value}"' in response.text


@pytest.mark.parametrize("request_kw", [{}, PUSH])
def test_a_load_bound_reject_is_503_with_retry_after_not_403(request_kw):
    """AC16: a full in-flight bound answers `unavailable` 503 with Retry-After and no credential, never a 403."""
    response = _client(_context(), FakeReleaser(), max_in_flight=0).post(URL, headers=_headers(**request_kw))
    assert response.status_code == 503
    assert response.status_code != 403
    assert response.headers["retry-after"].isdigit()
    assert "authorization" not in {k.lower() for k in response.headers}
    assert "unavailable" in response.text
    assert SECRET not in response.text


def test_a_push_waiting_for_approval_stays_403():
    command = b"0" * 40 + b" " + b"1" * 40 + b" refs/heads/main\x00report-status\n"
    body = b"%04x" % (len(command) + 4) + command + b"0000"
    client = _client(_context(ToolCallPolicy.APPROVE_FOR_ME, sink=PendingSink()))
    response = client.post(URL, headers=_headers(**PUSH), content=body)
    _assert_denied(response, DenyReason.APPROVAL_REQUIRED, text=True)


@pytest.mark.parametrize("route", [None, "nope", "gitlab-git", "gitlab-api"])
def test_unknown_or_missing_route(route):
    response = _client(_context()).post(URL, headers=_headers(route=route))
    _assert_denied(response, DenyReason.UNKNOWN_ROUTE)


def test_setup_phase_write_is_write_denied():
    response = _client(_context(setup=True)).post(URL, headers=_headers(**WRITE), content=BODY)
    _assert_denied(response, DenyReason.WRITE_DENIED)


def test_setup_phase_push_is_write_denied_as_text():
    response = _client(_context(setup=True)).post(URL, headers=_headers(**PUSH))
    _assert_denied(response, DenyReason.WRITE_DENIED, text=True)


def test_work_phase_full_body_write_auto_reaches_release_stub():
    response = _client(_context(ToolCallPolicy.AUTO_APPROVE)).post(URL, headers=_headers(**WRITE), content=BODY)
    _assert_denied(response, DenyReason.INTERNAL)


def test_work_phase_partial_body_write_reaches_sink_stub():
    response = _client(_context(ToolCallPolicy.AUTO_APPROVE)).post(
        URL, headers=_headers(partial="true", **WRITE), content=BODY
    )
    _assert_denied(response, DenyReason.INTERNAL)
    assert "sink is not available" not in response.text


def test_work_phase_push_auto_reaches_release_stub():
    response = _client(_context(ToolCallPolicy.AUTO_APPROVE)).post(URL, headers=_headers(**PUSH))
    _assert_denied(response, DenyReason.INTERNAL, text=True)


def test_work_phase_approved_push_is_not_claimed_and_reaches_release_stub():
    command = b"0" * 40 + b" " + b"1" * 40 + b" refs/heads/main\x00report-status\n"
    body = b"%04x" % (len(command) + 4) + command + b"0000"
    client = _client(_context(ToolCallPolicy.APPROVE_FOR_ME, sink=ApprovedSink()))
    response = client.post(URL, headers=_headers(**PUSH), content=body)
    _assert_denied(response, DenyReason.INTERNAL, text=True)
    assert "credential release is not available" in response.text


@pytest.mark.parametrize("request_kw", [{}, READ_GIT])
def test_read_reaches_release_stub(request_kw):
    response = _client(_context()).post(URL, headers=_headers(**request_kw))
    _assert_denied(response, DenyReason.INTERNAL, text=bool(request_kw))
    assert "credential release is not available" in response.text


def test_unknown_actor_is_invalid_caller():
    response = _client(Deny(DenyReason.INVALID_CALLER, "unknown actor")).post(URL, headers=_headers())
    _assert_denied(response, DenyReason.INVALID_CALLER)


def test_revoked_caller():
    response = _client(Deny(DenyReason.REVOKED, "caller revoked")).post(URL, headers=_headers())
    _assert_denied(response, DenyReason.REVOKED)


def test_host_outside_the_phase_set_is_no_integration():
    response = _client(_context(setting_ids=())).post(URL, headers=_headers())
    _assert_denied(response, DenyReason.NO_INTEGRATION)


def test_the_setting_id_form_is_no_integration():
    """The address is the real host, not the setting id: `/i/<setting id>/...` names no integration."""
    response = _client(_context()).post(URL, headers=_headers(path=f"/i/{SETTING}/api/v4/projects?search=x"))
    _assert_denied(response, DenyReason.NO_INTEGRATION)


def test_released_credential_is_allowed_and_not_cached():
    response = _client(_context(), releaser=FakeReleaser()).post(URL, headers=_headers())
    assert response.status_code == 200
    assert response.headers["authorization"] == CREDENTIAL
    assert response.headers["cache-control"] == "no-store"


CALLER_UPSTREAM = [
    ("x-codemie-upstream", "evil.example:1"),
    ("x-codemie-upstream", "evil2.example:2"),
    ("x-codemie-tls", "false"),
    ("x-codemie-tls", "false"),
    ("x-codemie-path", "/evil"),
]


def test_integration_allow_sets_one_authz_derived_upstream_whatever_the_caller_sent():
    headers = list(_headers(path=f"/i/{HOST}/api/v4/x?a=1").items()) + CALLER_UPSTREAM
    response = _client(_context(), releaser=FakeReleaser()).post(URL, headers=headers)
    assert response.status_code == 200
    assert response.headers["authorization"] == CREDENTIAL
    assert response.headers.get_list("x-codemie-upstream") == ["h.example:443"]
    assert response.headers.get_list("x-codemie-tls") == ["true"]
    assert response.headers.get_list("x-codemie-path") == ["/api/v4/x?a=1"]


@pytest.mark.parametrize("request_kw", [{}, READ_GIT])
def test_a_deny_never_echoes_caller_sent_upstream_headers(request_kw):
    headers = list(_headers(**request_kw).items()) + CALLER_UPSTREAM
    response = _client(_context()).post(URL, headers=headers)
    assert response.status_code == 503  # the release stub fails: not a policy deny (AR-2)
    names = {k.lower() for k in response.headers}
    assert not names & {"x-codemie-upstream", "x-codemie-tls", "x-codemie-path"}


def test_a_git_allow_carries_only_the_authz_derived_upstream():
    headers = list(_headers(**READ_GIT).items()) + CALLER_UPSTREAM
    response = _client(_context(), releaser=FakeReleaser()).post(URL, headers=headers)
    assert response.status_code == 200
    assert response.headers.get_list("x-codemie-upstream") == ["h.example:443"]
    assert response.headers.get_list("x-codemie-tls") == ["true"]
    assert response.headers.get_list("x-codemie-path") == ["/g/r.git/info/refs"]


STAND_HOST = "gitlab.gitlab.svc.cluster.local"
STAND_GITLAB = f"http://{STAND_HOST}/gitlab"  # a GitLab served under a path prefix


def _described_context(url: str) -> CallerContext:
    """The caller context the way the sandbox caller kind builds it: the stored setting's core Api (no secret read)."""
    setting = Settings(
        id=SETTING,
        user_id="u1",
        project_name="",
        setting_type=SettingType.USER,
        credential_type=CredentialTypes.GIT,
        credential_values=[],
    )
    setting.credential_values = [CredentialValues.model_construct(key="url", value=url)]
    resolved = IntegrationResolver().resolve_row(SETTING, setting)
    assert isinstance(resolved, ResolvedIntegration)
    integration = AllowedIntegration(SETTING, resolved.api)
    return CallerContext(
        Principal("u1", "p1"), (integration,), RaisingSink(), tool_call_policy=ToolCallPolicy.AUTO_APPROVE
    )


@pytest.mark.parametrize(
    ("agent_path", "upstream_path"),
    [
        (f"/i/{STAND_HOST}/gitlab/api/v4/projects?search=x", "/gitlab/api/v4/projects?search=x"),
        (
            f"/i/{STAND_HOST}/gitlab/g/r.git/info/refs?service=git-upload-pack",
            "/gitlab/g/r.git/info/refs?service=git-upload-pack",
        ),
    ],
)
def test_an_integration_under_a_base_path_keeps_it_before_the_agent_path(agent_path, upstream_path):
    """C127: the upstream path is the setting URL's base path + the agent's path, for the API and smart-HTTP alike."""
    response = _client(_described_context(STAND_GITLAB), releaser=FakeReleaser()).post(
        URL, headers=_headers(path=agent_path)
    )
    assert response.status_code == 200
    assert response.headers.get_list("x-codemie-upstream") == ["gitlab.gitlab.svc.cluster.local:80"]
    assert response.headers.get_list("x-codemie-tls") == ["false"]
    assert response.headers.get_list("x-codemie-path") == [upstream_path]


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


@pytest.mark.parametrize("allowed", [True, False])
def test_logs_hold_no_token_query_body_or_credential(allowed):
    handler = _Capture()
    logger = decide_module.logger
    old_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        releaser = FakeReleaser() if allowed else None
        _client(_context(), releaser=releaser).post(URL, headers=_headers(**WRITE), content=BODY)
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)
    assert handler.lines
    for line in handler.lines:
        for secret in (TOKEN, QUERY_VALUE, "body-secret", SECRET):
            assert secret not in line


class _RecordingDecider:
    def __init__(self) -> None:
        self.requests: list = []

    async def decide(self, request):
        self.requests.append(request)
        return Deny(DenyReason.INTERNAL, "recorded"), None


@pytest.mark.parametrize("extra", [0, 1, 1024 * 1024])
def test_body_is_read_up_to_the_cap_and_an_overflow_counts_as_partial(extra):
    from codemie.rest_api.routers import integration_gateway_authz as router_module

    cap = router_module.MAX_BODY_BYTES
    decider = _RecordingDecider()
    app = FastAPI()
    app.include_router(make_authz_router(decider, ADAPTER))
    TestClient(app).post(URL, headers=_headers(**WRITE), content=b"x" * (cap + extra))
    request = decider.requests[0]
    assert len(request.body_prefix) == cap
    assert request.body_complete is (extra == 0)


def test_body_cap_is_above_the_forwarded_prefix():
    from codemie.rest_api.routers import integration_gateway_authz as router_module

    assert router_module.MAX_BODY_BYTES >= 8 * 1024


class _CutIgnoringAdapter:
    """An edge adapter that forgets the cut: it trusts the edge's partial-body header as it is."""

    @staticmethod
    def to_e5(headers, body, cut, method):
        return ADAPTER.to_e5(headers, body, False, method)

    @staticmethod
    def to_wire(answer):
        return ADAPTER.to_wire(answer)


def test_a_cut_body_is_partial_even_when_the_adapter_ignores_the_cut():
    """AR-18: the router that cut the body marks it partial itself, whatever the adapter mapped."""
    from codemie.rest_api.routers import integration_gateway_authz as router_module

    decider = _RecordingDecider()
    app = FastAPI()
    app.include_router(make_authz_router(decider, _CutIgnoringAdapter()))
    client = TestClient(app)

    client.post(URL, headers=_headers(**WRITE), content=b"x" * (router_module.MAX_BODY_BYTES + 1))
    client.post(URL, headers=_headers(**WRITE), content=b"x" * 16)

    cut, whole = decider.requests
    assert cut.body_complete is False
    assert whole.body_complete is True


class _RecordingReleaser:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def release(self, principal, handle, facts):
        self.calls.append(handle.setting_id)
        return _plan(facts)


@pytest.mark.parametrize("override", ["X-HTTP-Method-Override", "X-HTTP-Method", "X-Method-Override"])
def test_method_override_header_through_authz_is_denied(override):
    """AC17 / AR-1: an override header the gateway forwards (extAuth `allowedRequestHeaders`) reaches the decision
    through router -> adapter -> E5 request, and a GET carrying `DELETE` in it is denied with no credential read."""
    releaser = _RecordingReleaser()
    client = _client(_context(), releaser)
    headers = {**_headers(), override: "DELETE"}

    response = client.post(URL, headers=headers)

    _assert_denied(response, DenyReason.BAD_PATH)
    assert releaser.calls == []
    assert SECRET not in response.text

    allowed = client.post(URL, headers=_headers())
    assert allowed.status_code == 200
    assert releaser.calls == [SETTING]


# --- the authz route answers the original request method (agentgateway HTTP extAuth) --------------------------------

ALL_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
_READS = {"GET", "HEAD", "OPTIONS"}
API_PATH = f"/i/{HOST}/api/v4/projects/1/issues"


class _BindingSink:
    """Records the binding the decision asks approval for, and leaves it pending."""

    def __init__(self) -> None:
        self.bindings: list = []

    async def find_or_create(self, binding, display=None):
        self.bindings.append(binding)
        return ApprovalRef("ap-1", "pending")

    async def claim(self, approval_id, request_id):
        return None


def _bare_client(outcome, releaser=None) -> TestClient:
    """A plain client: the test sets the wire method itself."""
    kinds = CallerKinds()
    kinds.register(KIND, FakeKind(outcome))
    decider = Decider(
        catalogue=CATALOGUE,
        verifier=FakeVerifier(),
        kinds=kinds,
        releaser=releaser or UnavailableReleaser(),
        audit=NullAudit(),
        max_in_flight=4,
    )
    app = FastAPI()
    app.include_router(make_authz_router(decider, ADAPTER))
    return TestClient(app)


@pytest.mark.parametrize("method", ALL_METHODS)
def test_every_method_reaches_the_decision_and_is_classified_by_the_wire_method(method):
    """Reads are allowed in the setup phase; every other method is a write and is denied there. No 405."""
    releaser = _RecordingReleaser()
    client = _bare_client(_context(setup=True), releaser)
    headers = _headers(method=method, path=API_PATH)

    response = client.request(method, URL, headers=headers, content=b"" if method in _READS else BODY)

    assert response.status_code != 405
    if method in _READS:
        assert response.status_code == 200
        assert response.headers["authorization"] == CREDENTIAL
        assert releaser.calls == [SETTING]
    else:
        assert response.status_code == 403
        assert response.headers["content-type"].startswith("application/json")
        assert '"reason":"write_denied"' in response.text
        assert releaser.calls == []


@pytest.mark.parametrize("method", ALL_METHODS)
def test_without_the_orig_method_header_the_wire_method_is_the_method(method):
    releaser = _RecordingReleaser()
    client = _bare_client(_context(setup=True), releaser)
    headers = {k: v for k, v in _headers(path=API_PATH).items() if k != "x-codemie-orig-method"}

    response = client.request(method, URL, headers=headers)

    assert response.status_code == (200 if method in _READS else 403)


@pytest.mark.parametrize(("wire", "claimed"), [("POST", "GET"), ("GET", "POST"), ("DELETE", "GET"), ("PUT", "get")])
def test_a_wire_method_the_orig_method_header_disagrees_with_is_denied(wire, claimed):
    """The method classified must be the method the upstream runs: a disagreement never releases a credential."""
    releaser = _RecordingReleaser()
    client = _bare_client(_context(ToolCallPolicy.AUTO_APPROVE), releaser)

    response = client.request(wire, URL, headers=_headers(method=claimed, path=API_PATH))

    assert response.status_code == 403
    assert "authorization" not in {k.lower() for k in response.headers}
    assert releaser.calls == []


def test_a_repeated_orig_method_header_is_denied():
    releaser = _RecordingReleaser()
    client = _bare_client(_context(ToolCallPolicy.AUTO_APPROVE), releaser)
    headers = [*_headers(path=API_PATH).items(), ("x-codemie-orig-method", "GET")]

    response = client.request("GET", URL, headers=headers)

    assert response.status_code == 403
    assert releaser.calls == []


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_a_write_approval_is_bound_to_the_hash_of_the_body_the_edge_forwarded(method):
    sink = _BindingSink()
    client = _bare_client(_context(ToolCallPolicy.APPROVE_FOR_ME, sink=sink))

    response = client.request(method, URL, headers=_headers(method=method, path=API_PATH), content=BODY)

    _assert_denied(response, DenyReason.APPROVAL_REQUIRED)
    (binding,) = sink.bindings
    assert binding.method == method
    assert binding.body_sha256 == hashlib.sha256(BODY).hexdigest()
