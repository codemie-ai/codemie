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

"""Core `decide`: step order, no caching, one budget, a non-waiting load bound and one safe log line per call."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import logging
from datetime import UTC, datetime

import pytest

from codemie.core.tool_confirmation_policy import ToolCallPolicy
from codemie.service.integration_gateway import decide as decide_module
from codemie.service.codeminions.approvals import scope_hash
from codemie.service.integration_gateway.approvals import ApprovalRef, BodyBinding, PartialBodyBinding, binding_scope
from codemie.service.integration_gateway.callers import (
    AllowedIntegration,
    CallerContext,
    CallerKinds,
    CallerRefusal,
    Principal,
)
from codemie.service.integration_gateway.catalogue import Catalogue, Override, PathEntry, Rule, load_catalogue
from codemie.service.integration_gateway.decide import Decider
from codemie.service.integration_gateway.lanes import Lane, LaneName
from codemie.service.integration_gateway.protocol import ProtocolRegistry
from codemie.service.integration_gateway.public_hosts import PublicHostGroups
from codemie.service.integration_gateway.refusal import unknown_host_refusal
from codemie.service.integration_gateway.render import render
from codemie.service.integration_gateway.seams import AuditRecord, CredentialHandle, DecisionNote
from codemie.service.integration_gateway.types import (
    Allow,
    DecisionKind,
    Deny,
    DenyReason,
    E5Request,
    Upstream,
    VerifiedIdentity,
)
from codemie_integrations.apis import GitLabApi, JiraApi
from codemie_integrations.values import ConsentRequired, CredentialFacts, CredentialPlan
from tests.codemie.service.integration_gateway.integrations import address, github, gitlab, jira

CATALOGUE = load_catalogue()
KIND = "test-kind"
SUB = "subject-1"
TOKEN = "caller-" + "token-value"
QUERY_VALUE = "findme"
BODY = b'{"title": "body-secret"}'
SECRET = "released-" + "value"
CREDENTIAL = "Bearer " + SECRET
GIT_CREDENTIAL = "Basic " + base64.b64encode(f"oauth2:{SECRET}".encode()).decode("ascii")
NOW = datetime(2026, 11, 18, tzinfo=UTC)
DEFAULT = gitlab("setting-0", "https://h.example")
GL_AT = "git.example:8443/gl"  # the address of GITLAB below


class Recorder:
    def __init__(self) -> None:
        self.events: list[str] = []


class FakeVerifier:
    def __init__(self, rec: Recorder, *, result=None, error: Exception | None = None, gate_event=None) -> None:
        self.rec, self.result, self.error, self.gate_event = rec, result, error, gate_event
        self.calls = 0

    async def verify(self, token: str):
        self.calls += 1
        self.rec.events.append("verify")
        if self.gate_event is not None:
            await self.gate_event.wait()
        if self.error is not None:
            raise self.error
        return self.result or VerifiedIdentity(kind=KIND, iss="iss", sub=SUB, aud=("gw",), exp=1)


class FakeClaim:
    """Records `commit`/`rollback` into the shared event list; `commit_error` makes the commit raise."""

    def __init__(self, rec: Recorder) -> None:
        self.rec = rec
        self.commit_error: Exception | None = None
        self.rollback_error: Exception | None = None
        self.commits = 0
        self.rollbacks = 0

    async def commit(self) -> None:
        self.rec.events.append("commit")
        self.commits += 1
        if self.commit_error is not None:
            raise self.commit_error

    async def rollback(self) -> None:
        self.rec.events.append("rollback")
        self.rollbacks += 1
        if self.rollback_error is not None:
            raise self.rollback_error


class FakeSink:
    def __init__(self, rec: Recorder, state: str = "approved") -> None:
        self.rec, self.state = rec, state
        self.lost = False
        self.claims: list[FakeClaim] = []
        self.claim_calls: list[tuple[str, str | None]] = []

    async def find_or_create(self, binding, display=None):
        self.rec.events.append("find_or_create")
        self.binding = binding
        self.display = display
        self.tool_call_id = display.tool_call_id if display is not None else None
        return ApprovalRef("ap-1", self.state)

    async def claim(self, approval_id, request_id):
        self.rec.events.append("claim")
        self.claim_calls.append((approval_id, request_id))
        if self.lost:
            return None
        claim = FakeClaim(self.rec)
        self.claims.append(claim)
        return claim


class FakeKind:
    def __init__(
        self,
        rec: Recorder,
        sink: FakeSink,
        policy: ToolCallPolicy = ToolCallPolicy.AUTO_APPROVE,
        setup: bool = False,
    ) -> None:
        # Setup is the caller kind's fixed APPROVE_FOR_ME with no approver, whatever policy the assistant has.
        self.rec, self.sink = rec, sink
        self.policy = ToolCallPolicy.APPROVE_FOR_ME if setup else policy
        self.approval_available = not setup
        self.deny: Deny | CallerRefusal | None = None
        self.default = (DEFAULT,)
        self.calls = 0
        self.hook = None
        self.integrations: tuple[AllowedIntegration, ...] = ()  # added after the default one
        self.public_host_groups: tuple[str, ...] = ("npm",)  # the caller's current-phase public host group ids

    async def resolve(self, identity, *, lane):
        self.calls += 1
        self.rec.events.append("resolve")
        if self.deny is not None:
            return self.deny
        integrations = self.default + self.integrations
        return CallerContext(
            Principal("u1", "p1"),
            integrations,
            self.sink,
            tool_call_policy=self.policy,
            approval_available=self.approval_available,
            decision_hook=self.hook,
            public_host_groups=self.public_host_groups,
        )


def _git_path(api, path: str | None) -> bool:
    """Whether the Api routes `path` as git at any of its origins."""
    upstream = api.upstream()
    origins = (upstream.primary, *(extra.origin for extra in upstream.extras))
    return path is not None and any(api.route(origin, path) == "git" for origin in origins)


class FakeReleaser:
    """Releases SECRET as the core plans it: Basic with the git username (`oauth2` unless a test sets a `token_name`
    one) on a git path, Bearer elsewhere. `answer`, when set, is returned instead (a plan, `ConsentRequired`, a deny).
    """

    def __init__(self, rec: Recorder, error: Exception | None = None) -> None:
        self.rec, self.error = rec, error
        self.username = "oauth2"
        self.answer = None
        self.calls: list[tuple] = []
        self.handles: list[CredentialHandle] = []
        self.facts: list[CredentialFacts] = []

    async def release(self, principal, handle, facts):
        self.rec.events.append("release")
        self.calls.append((principal, handle.setting_id))
        self.handles.append(handle)
        self.facts.append(facts)
        if self.error is not None:
            raise self.error
        if self.answer is not None:
            return self.answer
        if _git_path(handle.api, facts.path):
            return CredentialPlan.basic(self.username, SECRET)
        return CredentialPlan.bearer(SECRET)


class FakeAudit:
    """Records each `record` call; raises `error` (strict only unless `always`), after running `during`."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[AuditRecord], bool, float]] = []
        self.error: Exception | None = None
        self.always = False
        self.during = None

    async def record(self, records, *, strict, deadline):
        self.calls.append((list(records), strict, deadline))
        if self.during is not None:
            self.during()
        if self.error is not None and (strict or self.always):
            raise self.error


class Setup:
    def __init__(
        self,
        *,
        policy=ToolCallPolicy.AUTO_APPROVE,
        setup=False,
        sink_state="approved",
        max_in_flight=4,
        catalogue=CATALOGUE,
        public_hosts=None,
        fast_lane=False,
        **verifier_kw,
    ) -> None:
        self.rec = Recorder()
        self.audit = FakeAudit()
        # The fast lane public-host requests take in production; off by default, on for the public-host flows.
        fast = Lane(LaneName.FAST, asyncio.Semaphore(max_in_flight), 0.0, self.audit) if fast_lane else None
        self.sink = FakeSink(self.rec, sink_state)
        self.verifier = FakeVerifier(self.rec, **verifier_kw)
        self.kind = FakeKind(self.rec, self.sink, policy, setup)
        self.releaser = FakeReleaser(self.rec)
        kinds = CallerKinds()
        kinds.register(KIND, self.kind)
        self.decider = Decider(
            catalogue=catalogue,
            verifier=self.verifier,
            kinds=kinds,
            releaser=self.releaser,
            audit=self.audit,
            max_in_flight=max_in_flight,
            clock=lambda: NOW,
            **({"public_hosts": public_hosts} if public_hosts is not None else {}),
            **({"fast_lane": fast} if fast is not None else {}),
        )


def _request(**overrides) -> E5Request:
    fields = {
        "header_names": (),
        "body_prefix": b"",
        "body_complete": True,
        "caller_token": TOKEN,
        "route_id": "i",
        "method": "GET",
        "raw_path": "/i/h.example/api/v4/projects",
        "raw_query": f"search={QUERY_VALUE}",
        "request_id": "req-1",
    }
    fields.update(overrides)
    return E5Request(**fields)


def _write(**overrides) -> E5Request:
    return _request(method="POST", raw_path="/i/h.example/api/v4/projects/1/issues", body_prefix=BODY, **overrides)


def _push(**overrides) -> E5Request:
    return _request(
        method="POST",
        raw_path="/i/h.example/g/r.git/git-receive-pack",
        raw_query=None,
        **overrides,
    )


def _reason(result) -> DenyReason:
    assert isinstance(result, Deny)
    return result.reason


class LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def logs():
    handler = LogCapture()
    logger = decide_module.logger
    old_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    yield handler
    logger.removeHandler(handler)
    logger.setLevel(old_level)


@pytest.mark.asyncio
@pytest.mark.parametrize("token", [None, ""])
async def test_missing_token_is_invalid_caller_before_route_validation(token):
    s = Setup()
    result, route = await s.decider.decide(_request(caller_token=token, route_id="nope"))
    assert _reason(result) is DenyReason.INVALID_CALLER
    assert route is None
    assert s.rec.events == []


@pytest.mark.asyncio
async def test_verifier_deny_short_circuits():
    s = Setup(result=Deny(DenyReason.INVALID_CALLER, "bad token"))
    result, _ = await s.decider.decide(_request(route_id="nope"))
    assert _reason(result) is DenyReason.INVALID_CALLER
    assert s.rec.events == ["verify"]


@pytest.mark.asyncio
async def test_unknown_route_after_verify():
    s = Setup()
    result, route = await s.decider.decide(_request(route_id="nope"))
    assert _reason(result) is DenyReason.UNKNOWN_ROUTE
    assert route is None
    assert s.rec.events == ["verify"]


@pytest.mark.asyncio
async def test_unknown_caller_kind_is_invalid_caller():
    s = Setup(result=VerifiedIdentity(kind="other", iss="iss", sub=SUB, aud=("gw",), exp=1))
    result, _ = await s.decider.decide(_request())
    assert _reason(result) is DenyReason.INVALID_CALLER


@pytest.mark.asyncio
async def test_read_releases_and_allows_with_credential():
    s = Setup()
    result, route = await s.decider.decide(_request())
    assert _authorization(result) == CREDENTIAL
    assert route is CATALOGUE.route("i")
    assert s.rec.events == ["verify", "resolve", "release"]
    assert s.releaser.calls == [(Principal("u1", "p1"), "setting-0")]
    assert [handle.api for handle in s.releaser.handles] == [DEFAULT.api]


@pytest.mark.asyncio
async def test_release_gets_the_credential_handle_the_caller_kind_allowed():
    s = Setup()
    handle = CredentialHandle("setting-0", DEFAULT.api, object())
    s.kind.default = (dataclasses.replace(DEFAULT, credential=handle),)

    result, _ = await s.decider.decide(_request())

    assert _authorization(result) == CREDENTIAL
    assert s.releaser.handles == [handle]


@pytest.mark.asyncio
async def test_release_of_an_integration_without_a_handle_gets_one_with_no_material():
    s = Setup()

    await s.decider.decide(_request())

    assert s.releaser.handles == [CredentialHandle(DEFAULT.setting_id, DEFAULT.api, None)]


@pytest.mark.asyncio
async def test_git_route_delivers_the_released_basic_plan_with_the_default_oauth2_username():
    s = Setup()
    result, _ = await s.decider.decide(_push())
    assert _authorization(result) == GIT_CREDENTIAL


@pytest.mark.asyncio
async def test_git_route_honours_the_released_token_name_username():
    s = Setup()
    s.releaser.username = "deploy-bot"
    result, _ = await s.decider.decide(_push())
    assert _authorization(result) == "Basic " + base64.b64encode(f"deploy-bot:{SECRET}".encode()).decode("ascii")


@pytest.mark.asyncio
async def test_release_gets_the_request_path_the_api_routes_and_the_method():
    s = Setup()
    await s.decider.decide(_request())
    await s.decider.decide(_push())
    assert [(facts.method, facts.path) for facts in s.releaser.facts] == [
        ("GET", "/api/v4/projects"),
        ("POST", "/g/r.git/git-receive-pack"),
    ]


@pytest.mark.asyncio
async def test_release_path_carries_the_setting_base_path():
    s = _i_setup()
    await s.decider.decide(_i("g/sub/r.git/info/refs", raw_query="service=git-upload-pack"))
    assert [facts.path for facts in s.releaser.facts] == ["/gl/g/sub/r.git/info/refs"]


@pytest.mark.asyncio
async def test_consent_required_from_release_denies_consent_required():
    s = Setup()
    s.releaser.answer = ConsentRequired("gitlab", "setting-0", "upstream said " + SECRET)
    result, _ = await s.decider.decide(_request())
    assert _reason(result) is DenyReason.CONSENT_REQUIRED
    answer = render(result, "/x")
    assert answer.status == 403
    assert "authorization" not in {name.lower() for name, _ in answer.headers}
    assert SECRET not in answer.body.decode()


@pytest.mark.asyncio
async def test_api_with_a_credential_kind_other_than_authorization_denies_internal_before_release(monkeypatch):
    monkeypatch.setattr(GitLabApi, "credential_kinds", lambda self: frozenset({"Authorization", "PRIVATE-TOKEN"}))
    s = Setup()
    result, _ = await s.decider.decide(_request())
    assert _reason(result) is DenyReason.INTERNAL
    assert s.releaser.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "plan",
    [
        CredentialPlan(headers=(("PRIVATE-TOKEN", SECRET),)),
        CredentialPlan(headers=(("Authorization", "Bearer " + SECRET),), query=(("private_token", SECRET),)),
        CredentialPlan(headers=(("Authorization", "Bearer " + SECRET), ("PRIVATE-TOKEN", SECRET))),
        CredentialPlan(headers=(("Authorization", " Bearer " + SECRET),)),
        CredentialPlan(headers=(("Authorization", "Bearer " + SECRET + "\u00e9"),)),
    ],
    ids=["other-header", "query", "extra-header", "surrounding-space", "non-ascii"],
)
async def test_plan_that_is_not_one_deliverable_authorization_denies_internal(plan):
    s = Setup()
    s.releaser.answer = plan
    result, _ = await s.decider.decide(_request())
    assert _reason(result) is DenyReason.INTERNAL
    assert SECRET not in render(result, "/x").body.decode()


def _revoked(s: Setup) -> None:
    s.kind.deny = Deny(DenyReason.REVOKED, "caller revoked")


def _unknown_actor(s: Setup) -> None:
    s.kind.deny = Deny(DenyReason.INVALID_CALLER, "unknown actor")


def _no_hosts(s: Setup) -> None:
    s.kind.default = ()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("setup_kw", "arrange", "request_factory", "reason"),
    [
        ({}, None, lambda: _request(route_id="nope"), DenyReason.UNKNOWN_ROUTE),
        ({}, None, lambda: _request(method=None), DenyReason.BAD_PATH),
        ({"result": Deny(DenyReason.INVALID_CALLER, "bad token")}, None, _request, DenyReason.INVALID_CALLER),
        ({}, _unknown_actor, _request, DenyReason.INVALID_CALLER),
        ({}, _revoked, _request, DenyReason.REVOKED),
        ({}, _no_hosts, _request, DenyReason.NO_INTEGRATION),
        ({"setup": True}, None, _write, DenyReason.WRITE_DENIED),
        (
            {"policy": ToolCallPolicy.APPROVE_FOR_ME, "sink_state": "pending"},
            None,
            _write,
            DenyReason.APPROVAL_REQUIRED,
        ),
    ],
)
async def test_every_2a_deny_path_never_calls_the_releaser(setup_kw, arrange, request_factory, reason):
    s = Setup(**setup_kw)
    if arrange is not None:
        arrange(s)
    result, _ = await s.decider.decide(request_factory())
    assert _reason(result) is reason
    assert s.releaser.calls == []
    assert "authorization" not in result.to_json()


@pytest.mark.asyncio
async def test_no_allowed_integration_is_no_integration():
    s = Setup()
    s.kind.default = ()
    result, _ = await s.decider.decide(_request())
    assert _reason(result) is DenyReason.NO_INTEGRATION
    assert "release" not in s.rec.events


@pytest.mark.asyncio
async def test_unknown_host_refusal_names_the_host_why_and_what_to_ask():
    s = Setup()
    s.kind.default = ()
    hook = _hooked(s)
    result, _ = await s.decider.decide(_request(tool_call_id="toolu_1"))
    await s.decider.aclose()
    assert _reason(result) is DenyReason.NO_INTEGRATION
    assert result.message == unknown_host_refusal("no_integration", "h.example")
    assert "h.example" in result.message
    assert "no integration" in result.message
    assert "add an integration for h.example" in result.message
    assert render(result, None).status == 403
    [record] = _only_call(s)[0]
    assert (record.decision, record.reason) == ("deny", "no_integration")
    [note] = hook.notes
    assert (note.decision, note.reason, note.tool_call_id) == ("deny", "no_integration", "toolu_1")


@pytest.mark.asyncio
async def test_write_in_deny_mode_is_write_denied():
    s = Setup(setup=True)
    result, _ = await s.decider.decide(_write())
    assert _reason(result) is DenyReason.WRITE_DENIED
    assert "release" not in s.rec.events


@pytest.mark.asyncio
async def test_approved_write_claims_last_with_a_body_binding():
    s = Setup(policy=ToolCallPolicy.APPROVE_FOR_ME)
    result, _ = await s.decider.decide(_write())
    assert _authorization(result) == CREDENTIAL
    assert s.rec.events == ["verify", "resolve", "find_or_create", "release", "claim", "commit"]
    assert s.sink.claim_calls == [("ap-1", "req-1")]
    assert isinstance(s.sink.binding, BodyBinding)
    assert s.sink.binding.integration == "setting-0"


@pytest.mark.asyncio
async def test_pending_write_is_approval_required_without_release():
    s = Setup(policy=ToolCallPolicy.APPROVE_FOR_ME, sink_state="pending")
    result, _ = await s.decider.decide(_write())
    assert _reason(result) is DenyReason.APPROVAL_REQUIRED
    assert result.approval_id == "ap-1"
    assert "release" not in s.rec.events


@pytest.mark.asyncio
async def test_push_binds_lazily_and_probe_passes_in_approval_mode():
    auto = Setup(policy=ToolCallPolicy.AUTO_APPROVE)
    result, _ = await auto.decider.decide(_push())
    assert _authorization(result) == GIT_CREDENTIAL

    approval = Setup(policy=ToolCallPolicy.APPROVE_FOR_ME)
    result, _ = await approval.decider.decide(_push())
    assert _reason(result) is DenyReason.WRITE_DENIED  # empty body: no command list to bind
    assert "find_or_create" not in approval.rec.events

    probe = Setup(policy=ToolCallPolicy.APPROVE_FOR_ME)
    result, _ = await probe.decider.decide(_push(body_prefix=b"0000"))
    assert _authorization(result) == GIT_CREDENTIAL
    assert "find_or_create" not in probe.rec.events

    denied = Setup(setup=True)
    result, _ = await denied.decider.decide(_push())
    assert _reason(result) is DenyReason.WRITE_DENIED


@pytest.mark.asyncio
async def test_two_identical_calls_verify_and_resolve_twice():
    s = Setup()
    await s.decider.decide(_request())
    await s.decider.decide(_request())
    assert s.verifier.calls == 2
    assert s.kind.calls == 2


@pytest.mark.asyncio
async def test_seam_that_raises_is_internal(logs):
    s = Setup(error=RuntimeError(TOKEN))
    result, _ = await s.decider.decide(_request())
    assert _reason(result) is DenyReason.INTERNAL
    text = logs.records[-1].getMessage()
    assert "RuntimeError" in text
    assert TOKEN not in text


@pytest.mark.asyncio
async def test_releaser_that_raises_is_internal():
    s = Setup()
    s.releaser.error = ValueError("boom")
    result, _ = await s.decider.decide(_request())
    assert _reason(result) is DenyReason.INTERNAL


@pytest.mark.asyncio
async def test_seam_slower_than_budget_is_unavailable(monkeypatch, logs):
    monkeypatch.setattr(decide_module, "DECIDE_BUDGET_SECONDS", 0.01)
    gate_event = asyncio.Event()
    s = Setup(gate_event=gate_event)
    result, _ = await s.decider.decide(_request())
    assert _reason(result) is DenyReason.UNAVAILABLE
    assert "TimeoutError" in logs.records[-1].getMessage()
    gate_event.set()
    await asyncio.sleep(0.01)


def test_budget_constant():
    assert decide_module.DECIDE_BUDGET_SECONDS == 3.0


def test_budget_and_commit_allowance_end_before_the_gateway_extauth_timeout():
    """AR-6: an approval is never consumed for an answer the gateway already dropped at its extAuth timeout."""
    assert decide_module.EXTAUTH_TIMEOUT_SECONDS == 5.0
    assert decide_module.EXTAUTH_TIMEOUT_MARGIN_SECONDS > 0
    assert (
        decide_module.DECIDE_BUDGET_SECONDS + decide_module.COMMIT_ALLOWANCE_SECONDS
        <= decide_module.EXTAUTH_TIMEOUT_SECONDS - decide_module.EXTAUTH_TIMEOUT_MARGIN_SECONDS
    )


@pytest.mark.asyncio
async def test_full_load_bound_denies_at_once_and_frees_slot_when_task_ends(monkeypatch, logs):
    monkeypatch.setattr(decide_module, "DECIDE_BUDGET_SECONDS", 0.01)
    gate_event = asyncio.Event()
    s = Setup(gate_event=gate_event, max_in_flight=2)

    for _ in range(2):
        result, _ = await s.decider.decide(_request())
        assert _reason(result) is DenyReason.UNAVAILABLE
    assert s.verifier.calls == 2

    monkeypatch.setattr(decide_module, "DECIDE_BUDGET_SECONDS", 10.0)
    loop = asyncio.get_running_loop()
    started = loop.time()
    result, _ = await s.decider.decide(_request())
    assert _reason(result) is DenyReason.UNAVAILABLE
    assert loop.time() - started < 1.0
    assert s.verifier.calls == 2
    assert "busy" in logs.records[-1].getMessage()

    gate_event.set()
    for _ in range(5):
        await asyncio.sleep(0)
    result, _ = await s.decider.decide(_request())
    assert _authorization(result) == CREDENTIAL


@pytest.mark.asyncio
async def test_one_safe_log_line_per_call(logs):
    s = Setup(policy=ToolCallPolicy.AUTO_APPROVE)
    await s.decider.decide(_write(raw_query=f"search={QUERY_VALUE}"))
    assert len(logs.records) == 1
    text = logs.records[0].getMessage()
    for part in (
        "request_id=req-1",
        "route_id=i",
        f"kind={KIND}",
        f"sub={SUB}",
        "decision=allow",
        "reason=",
        "duration_ms=",
    ):
        assert part in text
    for secret in (TOKEN, QUERY_VALUE, "body-secret", SECRET):
        assert secret not in text
        assert secret not in repr(logs.records[0].args)


@pytest.mark.asyncio
async def test_deny_log_line_carries_reason(logs):
    s = Setup(setup=True)
    await s.decider.decide(_write())
    assert len(logs.records) == 1
    text = logs.records[0].getMessage()
    assert "decision=deny" in text
    assert "reason=write_denied" in text


@pytest.mark.asyncio
async def test_partial_body_write_under_auto_needs_approval_with_a_partial_binding():
    s = Setup(policy=ToolCallPolicy.AUTO_APPROVE, sink_state="pending")
    result, _ = await s.decider.decide(_write(body_complete=False))
    assert _reason(result) is DenyReason.APPROVAL_REQUIRED
    assert isinstance(s.sink.binding, PartialBodyBinding)
    assert "release" not in s.rec.events


@pytest.mark.asyncio
async def test_timeout_and_busy_denies_carry_the_requested_route(monkeypatch):
    monkeypatch.setattr(decide_module, "DECIDE_BUDGET_SECONDS", 0.01)
    gate_event = asyncio.Event()
    s = Setup(gate_event=gate_event, max_in_flight=1)
    git_route = CATALOGUE.route("i")

    result, route = await s.decider.decide(_push())  # times out inside verify, before validate
    assert _reason(result) is DenyReason.UNAVAILABLE
    assert route is git_route

    result, route = await s.decider.decide(_push())  # the slot is still held: busy
    assert _reason(result) is DenyReason.UNAVAILABLE
    assert route is git_route

    result, route = await s.decider.decide(_request(route_id="nope"))
    assert route is None
    gate_event.set()
    await s.decider.aclose()


def test_a_hung_seam_is_cancelled_at_budget_plus_allowance_not_a_longer_cap():
    assert not hasattr(decide_module, "HARD_CAP_SECONDS")


@pytest.mark.asyncio
async def test_aclose_cancels_abandoned_seam_tasks_and_frees_their_slots(monkeypatch):
    monkeypatch.setattr(decide_module, "DECIDE_BUDGET_SECONDS", 0.01)
    s = Setup(gate_event=asyncio.Event(), max_in_flight=1)
    await s.decider.decide(_request())
    assert s.decider._running

    await s.decider.aclose()
    assert not s.decider._running
    assert not s.decider._slots.locked()


# --- E7 audit records ---------------------------------------------------------------------------------------------


def _only_call(s: Setup) -> tuple[list[AuditRecord], bool, float]:
    assert len(s.audit.calls) == 1
    return s.audit.calls[0]


@pytest.mark.asyncio
async def test_allowed_read_writes_one_strict_release_row_with_a_fingerprint():
    s = Setup()
    result, _ = await s.decider.decide(_request(traceparent="00-" + "a" * 32 + "-" + "b" * 16 + "-01"))
    assert _authorization(result) == CREDENTIAL
    records, strict, _ = _only_call(s)
    assert strict is True
    [row] = records
    assert row.decision == "release"
    assert row.source == "authz"
    assert row.time == NOW.isoformat()
    assert row.credential_id == "setting-0"
    assert row.credential_fp.startswith("sha256:")
    assert SECRET not in row.credential_fp
    assert row.method == "GET"
    assert row.route == "i"
    assert row.request_id == "req-1"
    assert row.trace_id == "a" * 32
    assert row.url.endswith("/projects?search=***")
    assert QUERY_VALUE not in row.url
    assert row.caller.kind == KIND
    assert (row.caller.iss, row.caller.sub) == ("iss", SUB)
    assert row.caller.principal == Principal("u1", "p1")
    assert SECRET not in repr(row)


@pytest.mark.asyncio
async def test_auto_write_writes_allow_and_release_in_one_strict_call():
    s = Setup(policy=ToolCallPolicy.AUTO_APPROVE)
    result, _ = await s.decider.decide(_write())
    assert _authorization(result) == CREDENTIAL
    records, strict, deadline = _only_call(s)
    assert strict is True
    assert [r.decision for r in records] == ["allow", "release"]
    assert records[0].credential_id is None
    assert records[1].credential_id == "setting-0"
    assert len({r.id for r in records}) == 2
    assert deadline > 0


@pytest.mark.asyncio
async def test_audit_rows_store_the_request_tag():
    allow = Setup(policy=ToolCallPolicy.AUTO_APPROVE)
    await allow.decider.decide(_write(tool_call_id="tc-1"))
    allow_rows, _, _ = _only_call(allow)
    assert [r.decision for r in allow_rows] == ["allow", "release"]
    assert [r.tool_call_id for r in allow_rows] == ["tc-1", "tc-1"]

    deny = Setup(setup=True)
    await deny.decider.decide(_write(tool_call_id="tc-2"))
    [deny_row], _, _ = _only_call(deny)
    assert (deny_row.decision, deny_row.tool_call_id) == ("deny", "tc-2")

    untagged = Setup()
    await untagged.decider.decide(_request())
    [release], _, _ = _only_call(untagged)
    assert release.tool_call_id is None

    corrected = Setup(policy=ToolCallPolicy.APPROVE_FOR_ME)
    original = corrected.sink.claim

    async def claim(approval_id, request_id):
        c = await original(approval_id, request_id)
        c.commit_error = OSError("commit lost")
        return c

    corrected.sink.claim = claim
    await corrected.decider.decide(_write(tool_call_id="tc-3"))
    [correction] = corrected.audit.calls[1][0]
    assert (correction.reason, correction.tool_call_id) == ("internal", "tc-3")


# --- CR-003: claim, audit, then commit -------------------------------------------------------------------------


def _audit_event(s: Setup) -> None:
    s.audit.during = lambda: s.rec.events.append("audit")


@pytest.mark.asyncio
async def test_failed_strict_audit_is_unavailable_and_rolls_back_claim():
    s = Setup(policy=ToolCallPolicy.APPROVE_FOR_ME)
    s.audit.error = OSError("db down")
    result, _ = await s.decider.decide(_write())
    assert _reason(result) is DenyReason.UNAVAILABLE
    [claim] = s.sink.claims
    assert claim.rollbacks == 0  # AR-14: the rollback runs off the answer path
    await s.decider.aclose()
    assert claim.rollbacks == 1
    assert claim.commits == 0


@pytest.mark.asyncio
async def test_approved_write_writes_allow_with_approval_id_and_release_then_commits():
    s = Setup(policy=ToolCallPolicy.APPROVE_FOR_ME)
    _audit_event(s)
    result, _ = await s.decider.decide(_write())
    assert _authorization(result) == CREDENTIAL
    records, strict, _ = _only_call(s)
    assert strict is True
    assert [r.decision for r in records] == ["allow", "release"]
    assert records[0].approval_id == "ap-1"
    assert s.rec.events[-3:] == ["claim", "audit", "commit"]
    [claim] = s.sink.claims
    assert (claim.commits, claim.rollbacks) == (1, 0)


@pytest.mark.asyncio
async def test_approved_push_grants_without_a_claim():
    s = Setup(policy=ToolCallPolicy.APPROVE_FOR_ME)
    command = b"0" * 40 + b" " + b"1" * 40 + b" refs/heads/main\x00report-status\n"
    body = b"%04x" % (len(command) + 4) + command + b"0000"
    result, _ = await s.decider.decide(_push(body_prefix=body))
    assert _authorization(result) == GIT_CREDENTIAL
    assert "find_or_create" in s.rec.events
    assert s.sink.claim_calls == []
    records, _, _ = _only_call(s)
    assert [r.decision for r in records] == ["allow", "release"]
    assert records[0].approval_id == "ap-1"


@pytest.mark.asyncio
async def test_approved_push_with_push_options_is_write_denied_without_a_card():
    """AR-2: `git push -o merge_request.create` asks for more than a {ref: sha} approval shows."""
    s = Setup(policy=ToolCallPolicy.APPROVE_FOR_ME)
    command = b"0" * 40 + b" " + b"1" * 40 + b" refs/heads/feature-1\x00report-status push-options\n"
    option = b"merge_request.create\n"
    body = b"%04x" % (len(command) + 4) + command + b"0000" + b"%04x" % (len(option) + 4) + option + b"0000PACK"
    result, _ = await s.decider.decide(_push(body_prefix=body))
    assert _reason(result) is DenyReason.WRITE_DENIED
    assert "find_or_create" not in s.rec.events
    assert "release" not in s.rec.events


@pytest.mark.asyncio
async def test_lost_claim_is_approval_required_with_id_and_no_allow_row():
    s = Setup(policy=ToolCallPolicy.APPROVE_FOR_ME)
    s.sink.lost = True
    result, _ = await s.decider.decide(_write())
    assert _reason(result) is DenyReason.APPROVAL_REQUIRED
    assert result.approval_id == "ap-1"
    [row], strict, _ = _only_call(s)
    assert strict is False
    assert (row.decision, row.reason, row.approval_id) == ("approval_required", "approval_required", "ap-1")


@pytest.mark.asyncio
async def test_failed_claim_commit_is_internal(logs):
    s = Setup(policy=ToolCallPolicy.APPROVE_FOR_ME)
    original = s.sink.claim

    async def claim(approval_id, request_id):
        c = await original(approval_id, request_id)
        c.commit_error = OSError("commit lost " + SECRET)
        return c

    s.sink.claim = claim
    result, _ = await s.decider.decide(_write())
    assert _reason(result) is DenyReason.INTERNAL
    assert "authorization" not in result.to_json()
    text = logs.records[-1].getMessage()
    assert "OSError" in text
    assert SECRET not in text


@pytest.mark.asyncio
async def test_failed_claim_commit_writes_a_corrective_deny_row():
    s = Setup(policy=ToolCallPolicy.APPROVE_FOR_ME)
    original = s.sink.claim

    async def claim(approval_id, request_id):
        c = await original(approval_id, request_id)
        c.commit_error = OSError("commit lost")
        return c

    s.sink.claim = claim
    result, _ = await s.decider.decide(_write())

    assert _reason(result) is DenyReason.INTERNAL
    assert result.approval_id is None
    assert len(s.audit.calls) == 2
    first, second = s.audit.calls
    assert [r.decision for r in first[0]] == ["allow", "release"]
    [row] = second[0]
    assert second[1] is False
    assert (row.decision, row.reason, row.approval_id) == ("deny", "internal", "ap-1")


@pytest.mark.asyncio
async def test_cancelled_claim_commit_still_finishes_and_writes_a_corrective_row():
    s = Setup(policy=ToolCallPolicy.APPROVE_FOR_ME)
    committing = asyncio.Event()
    finish = asyncio.Event()
    original = s.sink.claim

    async def claim(approval_id, request_id):
        c = await original(approval_id, request_id)
        inner = c.commit

        async def commit():
            committing.set()
            await finish.wait()
            await inner()

        c.commit = commit
        return c

    s.sink.claim = claim
    task = asyncio.ensure_future(s.decider.decide(_write()))
    await committing.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    finish.set()
    await asyncio.wait_for(s.decider.aclose(), timeout=2)

    [c] = s.sink.claims
    assert (c.commits, c.rollbacks) == (1, 0)
    assert len(s.audit.calls) == 2
    [row] = s.audit.calls[1][0]
    assert (row.decision, row.reason, row.approval_id) == ("deny", "internal", "ap-1")


@pytest.mark.asyncio
async def test_aclose_gives_up_on_a_hung_drain_and_cancels_it(monkeypatch, logs):
    monkeypatch.setattr(decide_module, "ACLOSE_DRAIN_SECONDS", 0.05)
    s = Setup()
    hung = s.decider._track(asyncio.Event().wait())

    await asyncio.wait_for(s.decider.aclose(), timeout=2)

    assert hung.cancelled()
    assert any("1" in r.getMessage() and "drain" in r.getMessage() for r in logs.records)


@pytest.mark.asyncio
async def test_claim_of_a_step_finishing_after_the_budget_is_rolled_back(monkeypatch):
    monkeypatch.setattr(decide_module, "DECIDE_BUDGET_SECONDS", 0.01)
    s = Setup(policy=ToolCallPolicy.APPROVE_FOR_ME)
    gate_event = asyncio.Event()
    original = s.sink.claim

    async def slow_claim(approval_id, request_id):
        await gate_event.wait()
        return await original(approval_id, request_id)

    s.sink.claim = slow_claim
    result, _ = await s.decider.decide(_write())
    assert _reason(result) is DenyReason.UNAVAILABLE
    gate_event.set()
    for _ in range(10):
        await asyncio.sleep(0)
    [claim] = s.sink.claims
    assert (claim.commits, claim.rollbacks) == (0, 1)
    assert s.audit.calls == []
    await s.decider.aclose()


@pytest.mark.asyncio
async def test_aclose_drains_pending_rollbacks(monkeypatch):
    monkeypatch.setattr(decide_module, "DECIDE_BUDGET_SECONDS", 0.01)
    s = Setup(policy=ToolCallPolicy.APPROVE_FOR_ME)
    gate_event = asyncio.Event()
    rolled = asyncio.Event()
    original = s.sink.claim

    async def slow_claim(approval_id, request_id):
        await gate_event.wait()
        claim = await original(approval_id, request_id)
        inner = claim.rollback

        async def rollback():
            await rolled.wait()
            await inner()

        claim.rollback = rollback
        return claim

    s.sink.claim = slow_claim
    await s.decider.decide(_write())
    gate_event.set()
    for _ in range(5):
        await asyncio.sleep(0)
    closing = asyncio.ensure_future(s.decider.aclose())
    await asyncio.sleep(0)
    assert not closing.done()
    rolled.set()
    await closing
    [claim] = s.sink.claims
    assert claim.rollbacks == 1


# --- decision hook ------------------------------------------------------------------------------------------------


class FakeHook:
    def __init__(self, rec: Recorder, error: Exception | None = None, gate_event=None) -> None:
        self.rec, self.error, self.gate_event = rec, error, gate_event
        self.notes: list[DecisionNote] = []

    async def decided(self, note: DecisionNote) -> None:
        self.rec.events.append("note")
        self.notes.append(note)
        if self.gate_event is not None:
            await self.gate_event.wait()
        if self.error is not None:
            raise self.error


def _hooked(s: Setup, **kw) -> FakeHook:
    hook = FakeHook(s.rec, **kw)
    s.kind.hook = hook
    return hook


async def _settle() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_hook_gets_one_note_for_an_approved_write_after_the_answer():
    s = Setup(policy=ToolCallPolicy.APPROVE_FOR_ME)
    _audit_event(s)
    hook = _hooked(s)
    result, _ = await s.decider.decide(_write(raw_query=f"search={QUERY_VALUE}"))
    assert _authorization(result) == CREDENTIAL
    await s.decider.aclose()
    [note] = hook.notes
    assert note.decision == "allow"
    assert note.reason is None
    assert note.route == "i"
    assert note.method == "POST"
    assert note.approval_id == "ap-1"
    assert note.request_id == "req-1"
    assert note.url == _only_call(s)[0][0].url
    assert QUERY_VALUE not in repr(note)
    assert s.rec.events.index("note") > s.rec.events.index("commit")


@pytest.mark.asyncio
async def test_hook_gets_a_deny_note_with_reason_and_approval_id():
    s = Setup(policy=ToolCallPolicy.APPROVE_FOR_ME, sink_state="pending")
    hook = _hooked(s)
    await s.decider.decide(_write())
    await s.decider.aclose()
    [note] = hook.notes
    assert (note.decision, note.reason, note.approval_id) == ("deny", "approval_required", "ap-1")


@pytest.mark.asyncio
async def test_hook_note_carries_the_final_answer_after_a_failed_strict_write():
    s = Setup(policy=ToolCallPolicy.APPROVE_FOR_ME)
    s.audit.error = OSError("db down")
    hook = _hooked(s)
    await s.decider.decide(_write())
    await s.decider.aclose()
    [note] = hook.notes
    assert (note.decision, note.reason) == ("deny", "unavailable")


_PUSH_COMMAND = b"0" * 40 + b" " + b"1" * 40 + b" refs/heads/main\x00report-status\n"
_PUSH_BODY = b"%04x" % (len(_PUSH_COMMAND) + 4) + _PUSH_COMMAND + b"0000"


def _bound_push(**overrides) -> E5Request:
    return _push(body_prefix=_PUSH_BODY, **overrides)


@pytest.mark.asyncio
@pytest.mark.parametrize("make", [_write, _bound_push], ids=["api-write", "git-push"])
async def test_tag_changes_no_decision(make):
    """AC2: the tag reaches the sink and the note only; every decision field is the same without it."""
    seen = []
    for tag in (None, "toolu_1"):
        s = Setup(policy=ToolCallPolicy.APPROVE_FOR_ME)
        hook = _hooked(s)
        result, _ = await s.decider.decide(make(tool_call_id=tag))
        await s.decider.aclose()
        [note] = hook.notes
        assert (s.sink.tool_call_id, note.tool_call_id) == (tag, tag)
        seen.append(
            (
                result,
                s.releaser.calls,
                s.sink.binding,
                scope_hash(binding_scope(s.sink.binding)),
                s.sink.claim_calls,
                dataclasses.replace(note, tool_call_id=None),
            )
        )
    untagged, tagged = seen
    assert isinstance(untagged[0], Allow)
    assert tagged == untagged


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["approved", "pending"])
async def test_preview_reaches_sink_and_never_changes_decision(state, monkeypatch, logs):
    """The sink gets the display preview; a preview that raises leaves the answer as it was and logs the type only."""
    s = Setup(policy=ToolCallPolicy.APPROVE_FOR_ME, sink_state=state)
    shown, _ = await s.decider.decide(_write(content_type="application/json", tool_call_id="toolu_1"))
    await s.decider.aclose()
    preview = s.sink.display.request
    assert preview == {
        "method": "POST",
        "url": "https://h.example/api/v4/projects/1/issues?search=***",
        "headers": {"content-type": "application/json"},
        "body": BODY.decode(),
        "body_bytes": len(BODY),
    }
    assert s.sink.display.tool_call_id == "toolu_1"

    def broken(*args, **kwargs):
        raise RuntimeError("preview-failure-detail")

    monkeypatch.setattr(decide_module, "request_preview", broken)
    failed = Setup(policy=ToolCallPolicy.APPROVE_FOR_ME, sink_state=state)
    result, _ = await failed.decider.decide(_write(content_type="application/json", tool_call_id="toolu_1"))
    await failed.decider.aclose()
    assert result == shown
    assert failed.sink.display.request is None
    assert failed.sink.display.tool_call_id == "toolu_1"
    [line] = [r.getMessage() for r in logs.records if "preview" in r.getMessage()]
    assert "RuntimeError" in line
    assert "preview-failure-detail" not in line
    assert "body-secret" not in line


@pytest.mark.asyncio
async def test_no_note_for_a_caller_refusal():
    s = Setup()
    hook = _hooked(s)
    s.kind.deny = CallerRefusal(Deny(DenyReason.REVOKED, "caller revoked"), Principal("u1", "p1"))
    await s.decider.decide(_request())
    await s.decider.aclose()
    assert hook.notes == []


@pytest.mark.asyncio
async def test_no_note_for_timeout_or_busy(monkeypatch):
    monkeypatch.setattr(decide_module, "DECIDE_BUDGET_SECONDS", 0.01)
    s = Setup(max_in_flight=1)
    hook = _hooked(s)
    gate_event = asyncio.Event()
    original = s.kind.resolve

    async def slow_resolve(identity, *, lane):
        await gate_event.wait()
        return await original(identity, lane=lane)

    s.kind.resolve = slow_resolve
    result, _ = await s.decider.decide(_request())  # timeout
    assert _reason(result) is DenyReason.UNAVAILABLE
    result, _ = await s.decider.decide(_request())  # busy
    assert _reason(result) is DenyReason.UNAVAILABLE
    gate_event.set()
    await _settle()
    await s.decider.aclose()
    assert hook.notes == []


@pytest.mark.asyncio
async def test_hook_that_raises_changes_nothing(logs):
    s = Setup()
    hook = _hooked(s, error=RuntimeError(SECRET))
    result, _ = await s.decider.decide(_request())
    assert _authorization(result) == CREDENTIAL
    await s.decider.aclose()
    assert len(hook.notes) == 1
    lines = [r.getMessage() for r in logs.records if "note" in r.getMessage()]
    assert lines and "RuntimeError" in lines[-1]
    assert all(SECRET not in line for line in lines)


@pytest.mark.asyncio
async def test_full_note_bound_drops_the_note_and_changes_nothing(monkeypatch, logs):
    monkeypatch.setattr(decide_module, "NOTE_MAX_IN_FLIGHT", 1)
    s = Setup()
    gate_event = asyncio.Event()
    hook = _hooked(s, gate_event=gate_event)
    first, _ = await s.decider.decide(_request())
    await _settle()
    second, _ = await s.decider.decide(_request())
    assert first == second and _authorization(first) == CREDENTIAL
    await _settle()
    assert len(hook.notes) == 1
    assert any("dropped" in r.getMessage() for r in logs.records)
    gate_event.set()
    await s.decider.aclose()


_API_WRITE_PREVIEW = {
    "method": "POST",
    "url": "https://h.example/api/v4/projects/1/issues?search=***",
    "headers": {"content-type": "application/json"},
    "body": BODY.decode(),
    "body_bytes": len(BODY),
}


def _sink_revokes(s: Setup) -> None:
    async def find_or_create(binding, display=None):
        s.sink.display = display
        return Deny(DenyReason.REVOKED, "caller revoked")

    s.sink.find_or_create = find_or_create


def _sink_loses_claim(s: Setup) -> None:
    s.sink.lost = True


def _releaser_raises(s: Setup) -> None:
    s.releaser.error = ValueError("boom")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("setup_kw", "arrange", "reason"),
    [
        ({"policy": ToolCallPolicy.APPROVE_FOR_ME}, None, None),
        ({"policy": ToolCallPolicy.APPROVE_FOR_ME, "sink_state": "pending"}, None, DenyReason.APPROVAL_REQUIRED),
        ({"setup": True}, None, DenyReason.WRITE_DENIED),
        ({"policy": ToolCallPolicy.APPROVE_FOR_ME}, _sink_revokes, DenyReason.REVOKED),
        ({"policy": ToolCallPolicy.APPROVE_FOR_ME}, _sink_loses_claim, DenyReason.APPROVAL_REQUIRED),
        ({"policy": ToolCallPolicy.APPROVE_FOR_ME}, _releaser_raises, DenyReason.INTERNAL),
    ],
    ids=["approved", "approval-required", "write-denied", "revoked", "claim-lost", "release-fails"],
)
async def test_write_note_carries_the_handler_preview_the_card_shows(setup_kw, arrange, reason):
    s = Setup(**setup_kw)
    if arrange is not None:
        arrange(s)
    hook = _hooked(s)
    result, _ = await s.decider.decide(_write(content_type="application/json"))
    await s.decider.aclose()
    assert (result.reason if isinstance(result, Deny) else None) is reason
    [note] = hook.notes
    assert note.request == _API_WRITE_PREVIEW
    if getattr(s.sink, "display", None) is not None:
        assert note.request == s.sink.display.request


@pytest.mark.asyncio
async def test_read_and_undeliverable_deny_notes_carry_the_handler_preview(monkeypatch):
    allowed = Setup()
    hook = _hooked(allowed)
    result, _ = await allowed.decider.decide(_request())
    await allowed.decider.aclose()
    assert isinstance(result, Allow)
    [note] = hook.notes
    assert note.request == {"method": "GET", "url": "https://h.example/api/v4/projects?search=***"}

    monkeypatch.setattr(GitLabApi, "credential_kinds", lambda self: frozenset({"PRIVATE-TOKEN"}))
    denied = Setup()
    hook = _hooked(denied)
    result, _ = await denied.decider.decide(_request())
    await denied.decider.aclose()
    assert _reason(result) is DenyReason.INTERNAL
    [note] = hook.notes
    assert note.request == {"method": "GET", "url": "https://h.example/api/v4/projects?search=***"}


@pytest.mark.asyncio
async def test_no_handler_note_carries_the_generic_preview():
    s = Setup()
    s.decider._protocols = ProtocolRegistry({})
    hook = _hooked(s)
    result, _ = await s.decider.decide(_write(content_type="application/json"))
    await s.decider.aclose()
    assert _reason(result) is DenyReason.INTERNAL
    [note] = hook.notes
    assert note.request == _API_WRITE_PREVIEW


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("at", "rest", "reason"),
    [("nope.example", "api/v4/x", DenyReason.NO_INTEGRATION), (GL_AT, "secure/x", DenyReason.BAD_PATH)],
)
async def test_pre_selection_deny_note_carries_the_size_only_preview(at, rest, reason):
    s = _i_setup()
    hook = _hooked(s)
    request = _i(rest, at=at, method="POST", content_type="application/json", body_prefix=BODY)
    result, _ = await s.decider.decide(request)
    await s.decider.aclose()
    assert _reason(result) is reason
    [note] = hook.notes
    assert note.request == {
        "method": "POST",
        "url": f"/i/{at}/{rest}",
        "headers": {"content-type": "application/json"},
        "body_bytes": len(BODY),
    }


@pytest.mark.asyncio
async def test_pre_selection_deny_without_a_located_url_has_no_preview(monkeypatch):
    monkeypatch.setattr(decide_module, "locate", lambda request, catalogue: (CATALOGUE.route("i"), None))
    s = _i_setup()
    hook = _hooked(s)
    await s.decider.decide(_i("api/v4/x", at="nope.example"))
    await s.decider.aclose()
    [note] = hook.notes
    assert note.request is None


@pytest.mark.asyncio
async def test_a_raising_preview_builder_leaves_the_answer_and_notes_no_request(monkeypatch, logs):
    def broken(*args, **kwargs):
        raise RuntimeError("preview-failure-detail")

    shown = _i_setup()
    expected, _ = await shown.decider.decide(_i("api/v4/x", at="nope.example"))
    await shown.decider.aclose()

    monkeypatch.setattr(decide_module, "generic_preview", broken)
    s = _i_setup()
    hook = _hooked(s)
    result, _ = await s.decider.decide(_i("api/v4/x", at="nope.example"))
    await s.decider.aclose()
    assert result == expected
    [note] = hook.notes
    assert note.request is None
    [line] = [r.getMessage() for r in logs.records if "preview" in r.getMessage()]
    assert "RuntimeError" in line and "preview-failure-detail" not in line


@pytest.mark.asyncio
async def test_preview_is_built_after_decide_returns_and_never_for_a_dropped_note(monkeypatch):
    calls = []
    original = decide_module.request_preview

    def recording(*args, **kwargs):
        calls.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(decide_module, "request_preview", recording)
    monkeypatch.setattr(decide_module, "NOTE_MAX_IN_FLIGHT", 1)
    s = Setup()
    gate_event = asyncio.Event()
    hook = _hooked(s, gate_event=gate_event)
    await s.decider.decide(_request())
    assert calls == []  # the answer is out before the preview is built
    await _settle()
    assert len(calls) == 1
    await s.decider.decide(_request())  # the note bound is full: this note is dropped
    await _settle()
    gate_event.set()
    await s.decider.aclose()
    assert len(calls) == 1
    assert len(hook.notes) == 1


@pytest.mark.asyncio
async def test_note_repr_never_shows_the_preview_body():
    s = Setup(policy=ToolCallPolicy.APPROVE_FOR_ME)
    hook = _hooked(s)
    await s.decider.decide(_write())
    await s.decider.aclose()
    [note] = hook.notes
    assert "body-secret" in note.request["body"]
    assert "body-secret" not in repr(note)


def test_note_bound_covers_the_default_decision_bound():
    """AR-15: a note per concurrent decision is never dropped at the default bounds."""
    from codemie.configs.config import Config

    assert decide_module.NOTE_MAX_IN_FLIGHT == 8
    decisions = Config.model_fields["INTEGRATION_GATEWAY_MAX_IN_FLIGHT"].default
    assert decisions <= decide_module.NOTE_MAX_IN_FLIGHT


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("setup_kw", "arrange", "request_factory", "reason"),
    [
        ({}, None, lambda: _request(route_id="nope"), DenyReason.UNKNOWN_ROUTE),
        ({}, None, lambda: _request(method=None), DenyReason.BAD_PATH),
        ({"result": Deny(DenyReason.INVALID_CALLER, "bad token")}, None, _request, DenyReason.INVALID_CALLER),
        ({}, _revoked, _request, DenyReason.REVOKED),
        ({}, _no_hosts, _request, DenyReason.NO_INTEGRATION),
        ({"setup": True}, None, _write, DenyReason.WRITE_DENIED),
        (
            {"policy": ToolCallPolicy.APPROVE_FOR_ME, "sink_state": "pending"},
            None,
            _write,
            DenyReason.APPROVAL_REQUIRED,
        ),
        ({"error": RuntimeError("boom")}, None, _request, DenyReason.INTERNAL),
    ],
)
async def test_each_step_deny_writes_one_non_strict_deny_row(setup_kw, arrange, request_factory, reason):
    s = Setup(**setup_kw)
    if arrange is not None:
        arrange(s)
    result, _ = await s.decider.decide(request_factory())
    assert _reason(result) is reason
    records, strict, _ = _only_call(s)
    assert strict is False
    [row] = records
    assert row.decision == ("approval_required" if reason is DenyReason.APPROVAL_REQUIRED else "deny")
    assert row.reason == reason.value
    assert row.credential_id is None and row.credential_fp is None


@pytest.mark.asyncio
async def test_deny_row_method_is_null_when_absent():
    s = Setup()
    await s.decider.decide(_request(method=None))
    [row], _, _ = _only_call(s)
    assert row.method is None


@pytest.mark.asyncio
async def test_revoked_deny_carries_principal_and_attributes():
    s = Setup()
    attributes = {"session": "s-1", "sandbox_provider": "fake", "sandbox_scope": "scope-1", "sandbox_name": "name-1"}
    s.kind.deny = CallerRefusal(Deny(DenyReason.REVOKED, "caller revoked"), Principal("u1", "p1"), attributes)
    result, _ = await s.decider.decide(_request())
    assert _reason(result) is DenyReason.REVOKED
    [row], _, _ = _only_call(s)
    assert row.reason == "revoked"
    assert row.caller.principal == Principal("u1", "p1")
    assert dict(row.caller.attributes) == attributes
    assert row.caller.kind == KIND


@pytest.mark.asyncio
async def test_allow_row_carries_the_context_attributes():
    s = Setup()

    original = s.kind.resolve

    async def resolve(identity, *, lane):
        ctx = await original(identity, lane=lane)
        return dataclasses.replace(ctx, attributes={"session": "s-1"})

    s.kind.resolve = resolve
    await s.decider.decide(_request())
    [row], _, _ = _only_call(s)
    assert dict(row.caller.attributes) == {"session": "s-1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("token", [None, ""])
async def test_pre_identity_deny_has_a_null_caller(token):
    s = Setup()
    await s.decider.decide(_request(caller_token=token))
    [row], _, _ = _only_call(s)
    assert row.caller is None
    assert row.reason == "invalid_caller"


@pytest.mark.asyncio
async def test_busy_and_timeout_and_late_task_write_nothing(monkeypatch):
    monkeypatch.setattr(decide_module, "DECIDE_BUDGET_SECONDS", 0.01)
    gate_event = asyncio.Event()
    s = Setup(gate_event=gate_event, max_in_flight=1)
    result, _ = await s.decider.decide(_request())  # timeout
    assert _reason(result) is DenyReason.UNAVAILABLE
    result, _ = await s.decider.decide(_request())  # busy
    assert _reason(result) is DenyReason.UNAVAILABLE
    gate_event.set()  # the timed-out task now finishes with an allow
    for _ in range(10):
        await asyncio.sleep(0)
    assert not s.decider._running
    assert s.audit.calls == []


@pytest.mark.asyncio
async def test_strict_write_failure_is_unavailable_and_holds_the_slot_during_the_write(logs):
    s = Setup(max_in_flight=1)
    seen: list[bool] = []
    s.audit.error = OSError("db down " + SECRET)
    s.audit.during = lambda: seen.append(s.decider._slots.locked())
    result, _ = await s.decider.decide(_request())
    assert _reason(result) is DenyReason.UNAVAILABLE
    assert "authorization" not in result.to_json()
    assert seen == [True]
    assert len(s.audit.calls) == 1  # no further deny row
    assert not s.decider._slots.locked()
    text = logs.records[-1].getMessage()
    assert "OSError" in text
    assert SECRET not in text


@pytest.mark.asyncio
async def test_deny_row_sink_failure_leaves_the_deny_unchanged(logs):
    s = Setup(setup=True)
    s.audit.error = OSError("db down " + SECRET)
    s.audit.always = True
    result, _ = await s.decider.decide(_write())
    assert _reason(result) is DenyReason.WRITE_DENIED
    assert not s.decider._slots.locked()
    (line,) = [r.getMessage() for r in logs.records if "deny row not written" in r.getMessage()]
    assert "OSError" in line
    assert SECRET not in line


@pytest.mark.asyncio
async def test_git_deny_row_masks_query_values_and_allowed_git_row_keeps_service():
    private = "x"
    denied = Setup()
    result, _ = await denied.decider.decide(
        _request(raw_path="/i/h.example/g/r.git/info/refs", raw_query=f"private_token={private}&y=a|b")
    )
    assert _reason(result) is DenyReason.BAD_PATH
    [row], _, _ = _only_call(denied)
    assert row.url.endswith("/g/r.git/info/refs?private_token=***&y=***")

    allowed = Setup()
    result, _ = await allowed.decider.decide(
        _request(raw_path="/i/h.example/g/r.git/info/refs", raw_query="service=git-upload-pack")
    )
    assert _authorization(result) == GIT_CREDENTIAL
    [row], _, _ = _only_call(allowed)
    assert row.url.endswith("/g/r.git/info/refs?service=git-upload-pack")


@pytest.mark.asyncio
async def test_unknown_route_deny_row_has_no_url_or_route():
    s = Setup()
    await s.decider.decide(_request(route_id="nope"))
    [row], _, _ = _only_call(s)
    assert row.url is None
    assert row.route is None


@pytest.mark.asyncio
async def test_answer_after_budget_plus_commit_allowance_logs_a_warning(monkeypatch, logs):
    monkeypatch.setattr(decide_module, "DECIDE_BUDGET_SECONDS", 0.0)
    monkeypatch.setattr(decide_module, "COMMIT_ALLOWANCE_SECONDS", 0.0)
    s = Setup()
    s.audit.during = lambda: __import__("time").sleep(0.01)
    await s.decider.decide(_request(caller_token=None))
    warnings = [r for r in logs.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "duration_ms=" in warnings[0].getMessage()


def test_commit_allowance_constant():
    assert decide_module.COMMIT_ALLOWANCE_SECONDS == 1.0


# --- C4: `/i/<host[:port]>/<path>` selects by address; `bad_path` before the gate --------------------------------

GITLAB = gitlab("gl-1", "https://git.example:8443/gl")
OTHER = gitlab("gl-2", "https://other.example")


def _at(integration: AllowedIntegration) -> str:
    """The integration's own address prefix, without the trailing slash."""
    return address(integration)


def _i(rest: str, *, at: str = GL_AT, **overrides) -> E5Request:
    fields = {"route_id": "i", "raw_path": f"/i/{at}/{rest}", "raw_query": None}
    fields.update(overrides)
    return _request(**fields)


def _authorization(result: Allow | Deny) -> str | None:
    return result.authorization if isinstance(result, Allow) else None


def _i_setup(**kw) -> Setup:
    s = Setup(**kw)
    s.kind.integrations = (OTHER, GITLAB)
    return s


@pytest.mark.asyncio
async def test_integration_route_at_an_unknown_address_is_no_integration_without_release():
    s = _i_setup()
    result, route = await s.decider.decide(_i("api/v4/projects", at="nope.example"))
    assert _reason(result) is DenyReason.NO_INTEGRATION
    assert route is CATALOGUE.route("i")
    assert s.releaser.calls == []
    assert "release" not in s.rec.events


@pytest.mark.asyncio
async def test_host_address_reaches_the_setting_upstream():
    s = Setup()
    s.kind.default = (gitlab("gl-9", "https://gitlab.com"),)
    result, _ = await s.decider.decide(_i("group/repo.git/info/refs", at="gitlab.com"))
    assert isinstance(result, Allow)
    assert result.upstream == Upstream("gitlab.com", 443, True, "/group/repo.git/info/refs")
    assert [setting for _, setting in s.releaser.calls] == ["gl-9"]


@pytest.mark.asyncio
@pytest.mark.parametrize("at", ["gl-1", "gl-1/git.example:8443/gl"])
async def test_setting_id_address_is_no_integration(at):
    """NG8: `/i/<setting id>/` is not an address; there is no dual format."""
    s = _i_setup()
    result, _ = await s.decider.decide(_i("api/v4/projects", at=at))
    assert _reason(result) is DenyReason.NO_INTEGRATION
    assert s.releaser.calls == []


@pytest.mark.asyncio
async def test_longest_address_prefix_wins():
    s = Setup()
    root = gitlab("gl-root", "https://git.example")
    nested = gitlab("gl-nested", "https://git.example/team")
    s.kind.default = (root, nested)
    result, _ = await s.decider.decide(_i("api/v4/projects", at="git.example/team"))
    assert isinstance(result, Allow)
    assert result.upstream == Upstream("git.example", 443, True, "/team/api/v4/projects")
    assert [setting for _, setting in s.releaser.calls] == ["gl-nested"]


@pytest.mark.asyncio
async def test_allow_row_candidates_take_part_in_the_match():
    s = _kinds_setup()
    s.kind.default = (gitlab("gl-twin", "https://registry.example/npm"),)
    result, _ = await s.decider.decide(_registry())
    # the row and the integration claim one address: the row owns the host, so it alone is matched
    assert result == Allow(None, Upstream("registry.example", 443, True, f"/npm/{TARBALL}"))
    assert s.releaser.calls == []


@pytest.mark.asyncio
async def test_two_integrations_at_one_address_are_no_integration():
    s = Setup()
    s.kind.default = (DEFAULT, dataclasses.replace(DEFAULT, setting_id="setting-twin"))
    result, _ = await s.decider.decide(_request())
    assert _reason(result) is DenyReason.NO_INTEGRATION
    assert s.releaser.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rest", "raw_query", "credential"),
    [("api/v4/projects", "search=x", CREDENTIAL), ("g/sub/r.git/info/refs", "service=git-upload-pack", GIT_CREDENTIAL)],
)
async def test_integration_route_allows_with_the_released_plan(rest, raw_query, credential):
    s = _i_setup()
    result, _ = await s.decider.decide(_i(rest, raw_query=raw_query))
    assert _authorization(result) == credential
    assert [setting for _, setting in s.releaser.calls] == ["gl-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("rest", ["secure/x", "api/v3/projects/1/issues"])
async def test_path_the_api_does_not_route_is_bad_path_before_the_write_gate(rest):
    s = _i_setup(policy=ToolCallPolicy.APPROVE_FOR_ME, sink_state="pending")
    result, _ = await s.decider.decide(_i(rest, method="POST", body_prefix=BODY))
    assert _reason(result) is DenyReason.BAD_PATH
    assert "find_or_create" not in s.rec.events
    assert s.releaser.calls == []


@pytest.mark.asyncio
async def test_revoked_caller_on_a_bad_path_is_revoked():
    s = _i_setup()
    _revoked(s)
    result, _ = await s.decider.decide(_i("secure/x"))
    assert _reason(result) is DenyReason.REVOKED


@pytest.mark.asyncio
async def test_revoked_caller_with_a_method_override_is_revoked():
    s = _i_setup()
    _revoked(s)
    result, _ = await s.decider.decide(_i("g/r.git/info/refs", raw_query="_method=x"))
    assert _reason(result) is DenyReason.REVOKED


@pytest.mark.asyncio
async def test_pre_selection_deny_audits_the_request_path_with_masked_query_values():
    s = _i_setup()
    await s.decider.decide(_i("api/v4/x", at="nope.example", raw_query=f"a={QUERY_VALUE}&b=2"))
    [row], strict, _ = _only_call(s)
    assert strict is False
    assert row.url == "/i/nope.example/api/v4/x?a=***&b=***"
    assert row.route == "i"


@pytest.mark.asyncio
async def test_write_binding_and_audit_use_the_setting_upstream_url():
    s = _i_setup(policy=ToolCallPolicy.APPROVE_FOR_ME, sink_state="pending")
    result, _ = await s.decider.decide(
        _i("api/v4/projects/1/issues", method="POST", body_prefix=BODY, raw_query=f"a={QUERY_VALUE}")
    )
    assert _reason(result) is DenyReason.APPROVAL_REQUIRED
    assert s.sink.binding.integration == "gl-1"
    assert s.sink.binding.normalized_url == f"https://git.example:8443/gl/api/v4/projects/1/issues?a={QUERY_VALUE}"
    [row], _, _ = _only_call(s)
    assert row.url == "https://git.example:8443/gl/api/v4/projects/1/issues?a=***"


@pytest.mark.asyncio
async def test_same_rest_on_another_integration_binds_another_url():
    s = _i_setup(policy=ToolCallPolicy.APPROVE_FOR_ME, sink_state="pending")
    await s.decider.decide(_i("api/v4/projects/1/issues", at="other.example", method="POST", body_prefix=BODY))
    assert s.sink.binding.integration == "gl-2"
    assert s.sink.binding.normalized_url == "https://other.example/api/v4/projects/1/issues"


# --- AC11 / AC5: one upstream; what is approved and audited is what is sent ---------------------------------------

GH = github("gh-1", "https://github.com")
GHE = github("ghe-1", "https://ghe.example")


def _sent_url(upstream: Upstream) -> str:
    scheme, default = ("https", 443) if upstream.tls else ("http", 80)
    port = "" if upstream.port == default else f":{upstream.port}"
    return f"{scheme}://{upstream.host}{port}{upstream.path}"


def _prefixed_setup(**kw) -> Setup:
    s = Setup(**kw)
    s.kind.integrations = (GITLAB, GH, GHE)
    return s


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("at", "rest", "url"),
    [
        (GL_AT, "api/v4/projects/1", "https://git.example:8443/gl/api/v4/projects/1"),
        ("github.com", "o/r.git/info/refs", "https://github.com/o/r.git/info/refs"),
        ("api.github.com", "repos/o/r", "https://api.github.com/repos/o/r"),
        ("ghe.example/api/v3", "repos/o/r", "https://ghe.example/api/v3/repos/o/r"),
        ("ghe.example", "api/r.git/info/refs", "https://ghe.example/api/r.git/info/refs"),
    ],
    ids=["gitlab-api", "prefixed-git", "prefixed-api", "prefixed-api-server", "git-under-api-owner-server"],
)
async def test_allowed_read_is_sent_to_the_audited_url(at, rest, url):
    s = _prefixed_setup()
    result, _ = await s.decider.decide(_i(rest, at=at))
    assert isinstance(result, Allow)
    await s.decider.aclose()
    [row], _, _ = _only_call(s)
    assert _sent_url(result.upstream) == row.url == url


@pytest.mark.asyncio
@pytest.mark.parametrize("at", ["github.com", "ghe.example"])
async def test_api_entry_at_the_git_address_does_not_reach_the_api_upstream(at):
    """The git candidate serves every entry except `api/…`: those are reached only at the API address."""
    s = _prefixed_setup()
    result, _ = await s.decider.decide(_i("api/repos/o/r", at=at))
    assert _reason(result) is DenyReason.BAD_PATH
    assert s.releaser.calls == []


@pytest.mark.asyncio
async def test_api_address_selects_the_api_entry_with_the_lead_added():
    s = _prefixed_setup()
    hook = _hooked(s)
    result, _ = await s.decider.decide(_i("repos/o/r", at="api.github.com"))
    assert isinstance(result, Allow)
    assert result.upstream == Upstream("api.github.com", 443, True, "/repos/o/r")
    assert result.authorization == CREDENTIAL
    assert [setting for _, setting in s.releaser.calls] == ["gh-1"]
    await s.decider.aclose()
    [note] = hook.notes
    assert note.url == "https://api.github.com/repos/o/r"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("at", "rest", "url"),
    [
        ("api.github.com", "repos/o/r/info/refs", "https://api.github.com/repos/o/r/info/refs"),
        ("api.github.com", "repos/o/git-upload-pack", "https://api.github.com/repos/o/git-upload-pack"),
        ("ghe.example/api/v3", "repos/o/r/info/refs", "https://ghe.example/api/v3/repos/o/r/info/refs"),
    ],
    ids=["info-refs", "git-upload-pack", "info-refs-server"],
)
async def test_api_path_ending_like_a_git_path_reaches_the_api_upstream(at, rest, url):
    """The request goes to the API origin it was addressed at. The core GitHub Api routes a git glob at the API origin
    as `git` (its git globs come first, as in the catalogue row), so the credential is the git one (Basic)."""
    s = _prefixed_setup()
    hook = _hooked(s)
    result, _ = await s.decider.decide(_i(rest, at=at))
    assert isinstance(result, Allow)
    assert result.authorization == GIT_CREDENTIAL
    assert [setting for _, setting in s.releaser.calls] == [GH.setting_id if at == "api.github.com" else GHE.setting_id]
    await s.decider.aclose()
    [note] = hook.notes
    assert note.url == url


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("at", "url", "host", "path"),
    [
        ("api.github.com", "https://api.github.com/repos/o/r/pulls", "api.github.com", "/repos/o/r/pulls"),
        ("ghe.example/api/v3", "https://ghe.example/api/v3/repos/o/r/pulls", "ghe.example", "/api/v3/repos/o/r/pulls"),
    ],
    ids=["prefixed-api", "prefixed-api-server"],
)
async def test_prefixed_api_write_needs_approval_and_is_sent_to_the_approved_url(at, url, host, path):
    pending = _prefixed_setup(policy=ToolCallPolicy.APPROVE_FOR_ME, sink_state="pending")
    write = _i("repos/o/r/pulls", at=at, method="POST", body_prefix=BODY, content_type="application/json")
    denied, _ = await pending.decider.decide(write)
    assert _reason(denied) is DenyReason.APPROVAL_REQUIRED
    assert pending.sink.binding.normalized_url == url
    assert pending.sink.display.request["url"] == url
    assert SECRET not in repr(pending.sink.display.request)
    assert TOKEN not in repr(pending.sink.display.request)

    approved = _prefixed_setup(policy=ToolCallPolicy.APPROVE_FOR_ME, sink_state="approved")
    result, _ = await approved.decider.decide(write)
    assert isinstance(result, Allow)
    assert (result.upstream.host, result.upstream.path) == (host, path)
    assert _sent_url(result.upstream) == approved.sink.binding.normalized_url == url
    answer = render(result, write.raw_path)
    assert TOKEN not in repr(answer.upstream) and TOKEN.encode() not in answer.body
    assert SECRET not in repr(answer.upstream) and SECRET.encode() not in answer.body


# --- C5: every consumer reads the matched path class -------------------------------------------------------------


@pytest.mark.asyncio
async def test_subgroup_info_refs_on_the_integration_route_is_a_git_read():
    s = _i_setup(setup=True)
    result, _ = await s.decider.decide(_i("group/sub/repo.git/info/refs", raw_query="service=git-upload-pack"))
    assert _authorization(result) == GIT_CREDENTIAL
    upload, _ = await s.decider.decide(_i("group/sub/repo.git/git-upload-pack", method="POST", body_prefix=b"0000"))
    assert _authorization(upload) == GIT_CREDENTIAL
    assert "find_or_create" not in s.rec.events


@pytest.mark.asyncio
async def test_api_path_ending_in_git_upload_pack_is_an_api_write():
    s = _i_setup(policy=ToolCallPolicy.APPROVE_FOR_ME, sink_state="pending")
    result, _ = await s.decider.decide(
        _i("api/v4/projects/1/repository/files/git-upload-pack", method="POST", body_prefix=BODY)
    )
    assert _reason(result) is DenyReason.APPROVAL_REQUIRED
    assert s.sink.binding.integration == "gl-1"
    assert (
        s.sink.binding.normalized_url
        == "https://git.example:8443/gl/api/v4/projects/1/repository/files/git-upload-pack"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rest", "expected"),
    [
        ("g/r.git/info/refs", "https://git.example:8443/gl/g/r.git/info/refs?service=git-upload-pack"),
        ("api/v4/projects", "https://git.example:8443/gl/api/v4/projects?service=***"),
    ],
)
async def test_allowed_row_keeps_query_values_only_for_the_git_class(rest, expected):
    s = _i_setup()
    result, _ = await s.decider.decide(_i(rest, raw_query="service=git-upload-pack"))
    assert isinstance(result, Allow)
    [row], _, _ = _only_call(s)
    assert row.url == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["private_token", "job_token", "access_token"])
async def test_allowed_git_request_audits_a_caller_token_masked(name):
    """CR-001: a caller token in the query of an allowed git request reaches neither the E7 row nor the note."""
    s = _i_setup()
    hook = _hooked(s)
    result, _ = await s.decider.decide(_i("g/r.git/info/refs", raw_query=f"service=git-upload-pack&{name}=tok3nVALUE"))
    assert isinstance(result, Allow)
    await s.decider.aclose()
    [row], _, _ = _only_call(s)
    assert row.url == f"https://git.example:8443/gl/g/r.git/info/refs?service=git-upload-pack&{name}=***"
    [note] = hook.notes
    assert note.url == row.url
    assert "tok3nVALUE" not in repr(note)


@pytest.mark.asyncio
async def test_private_token_header_on_the_integration_api_path_follows_the_one_rule():
    """§5.8: a GitLab `PRIVATE-TOKEN` header is not refused; the allow carries the released credential as
    `Authorization`, which the gateway sets in place of the caller's."""
    s = _i_setup()
    result, _ = await s.decider.decide(_i("api/v4/x", header_names=("PRIVATE-TOKEN",), raw_query="private_token=x"))
    assert _authorization(result) == CREDENTIAL
    assert [handle.api for handle in s.releaser.handles] == [GITLAB.api]


@pytest.mark.asyncio
async def test_receive_pack_on_the_integration_route_binds_the_push():
    pack = b"0000"
    approval = _i_setup(policy=ToolCallPolicy.APPROVE_FOR_ME)
    result, _ = await approval.decider.decide(_i("g/sub/r.git/git-receive-pack", method="POST"))
    assert _reason(result) is DenyReason.WRITE_DENIED  # empty body: no command list to bind, as on the host route
    probe = _i_setup(policy=ToolCallPolicy.APPROVE_FOR_ME)
    result, _ = await probe.decider.decide(_i("g/sub/r.git/git-receive-pack", method="POST", body_prefix=pack))
    assert _authorization(result) == GIT_CREDENTIAL
    assert "find_or_create" not in approval.rec.events + probe.rec.events


@pytest.mark.asyncio
async def test_a_catalogue_rule_named_like_an_integration_type_does_not_reach_the_integration():
    """The type rules are gone: an integration takes its route and class from its Api, never a catalogue rule."""
    paths = (PathEntry("api/v4/**", "api"),)
    rules = [Rule("gitlab", "Git", paths, (Override("POST", "api/v4/graphql", "read"),), kind="approval")]
    s = _i_setup(setup=True, catalogue=Catalogue(CATALOGUE.routes, rules))
    assert _authorization((await s.decider.decide(_i("api/v4/projects")))[0]) == CREDENTIAL
    result, _ = await s.decider.decide(_i("api/v4/graphql", method="POST", body_prefix=BODY))
    assert _reason(result) is DenyReason.WRITE_DENIED


# --- C6: the `/i/` allow carries the neutral upstream -------------------------------------------------------------


@pytest.mark.asyncio
async def test_integration_allow_carries_the_setting_upstream_with_the_query_verbatim():
    s = _i_setup()
    result, _ = await s.decider.decide(_i("api/v4/x", raw_query="a=1&b=%2F"))
    assert result == Allow(CREDENTIAL, Upstream("git.example", 8443, True, "/gl/api/v4/x?a=1&b=%2F"))


@pytest.mark.asyncio
async def test_integration_allow_at_a_root_setting_on_plain_http():
    s = _i_setup()
    s.kind.integrations = (gitlab("gl-3", "http://h"),)
    result, _ = await s.decider.decide(_i("g/r.git/info/refs", at="h"))
    assert result == Allow(GIT_CREDENTIAL, Upstream("h", 80, False, "/g/r.git/info/refs"))


@pytest.mark.asyncio
async def test_every_allow_carries_the_selected_setting_upstream():
    s = Setup()
    result, _ = await s.decider.decide(_request())
    assert isinstance(result, Allow)
    assert result.upstream == Upstream("h.example", 443, True, f"/api/v4/projects?search={QUERY_VALUE}")


JIRA_SERVER = jira("jr-1", "https://jira.example")
JIRA_CLOUD_INT = jira("jc-1", "https://acme.atlassian.example", cloud=True)
JIRA_USER = "jira-user@example.test"


def _jira_setup(integration: AllowedIntegration, **kw) -> Setup:
    s = Setup(**kw)
    s.kind.default = (integration,)

    async def release(principal, handle, facts):
        s.rec.events.append("release")
        s.releaser.calls.append((principal, handle.setting_id))
        s.releaser.handles.append(handle)
        s.releaser.facts.append(facts)
        cloud = isinstance(handle.api, JiraApi) and handle.api.cloud
        return CredentialPlan.basic(JIRA_USER, SECRET) if cloud else CredentialPlan.bearer(SECRET)

    s.releaser.release = release
    return s


_JIRA_CASES = [
    (JIRA_SERVER, "Bearer " + SECRET),
    (JIRA_CLOUD_INT, "Basic " + base64.b64encode(f"{JIRA_USER}:{SECRET}".encode()).decode("ascii")),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("integration", "credential"), _JIRA_CASES, ids=["jira", "jira-cloud"])
async def test_jira_read_releases_the_formatted_credential_and_drops_the_caller_authorization(integration, credential):
    s = _jira_setup(integration)
    result, _ = await s.decider.decide(_i("rest/api/2/issue/X-1", at=_at(integration), header_names=("authorization",)))
    assert _authorization(result) == credential
    assert [handle.api for handle in s.releaser.handles] == [integration.api]


@pytest.mark.asyncio
@pytest.mark.parametrize(("integration", "credential"), _JIRA_CASES, ids=["jira", "jira-cloud"])
@pytest.mark.parametrize(
    ("method", "rest"),
    [
        ("POST", "rest/api/2/issue"),
        ("PUT", "rest/api/2/issue/X-1"),
        ("DELETE", "rest/api/2/issue/X-1"),
    ],
)
async def test_jira_write_needs_a_body_hash_approval(integration, credential, method, rest):
    s = _jira_setup(integration, policy=ToolCallPolicy.APPROVE_FOR_ME, sink_state="pending")
    result, _ = await s.decider.decide(_i(rest, at=_at(integration), method=method, body_prefix=BODY))
    assert _reason(result) is DenyReason.APPROVAL_REQUIRED
    assert isinstance(s.sink.binding, BodyBinding)
    assert s.releaser.calls == []


_JIRA_SEARCHES = ["rest/api/2/search", "rest/api/3/search/jql"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("integration", "credential"), _JIRA_CASES, ids=["jira", "jira-cloud"])
@pytest.mark.parametrize("rest", _JIRA_SEARCHES)
async def test_jira_search_post_on_a_fully_read_body_is_a_read_with_no_approval(integration, credential, rest):
    """Spec What 7: a Jira search POST is a read (supersedes C133/A5); these four cases were writes."""
    s = _jira_setup(integration, policy=ToolCallPolicy.APPROVE_FOR_ME, sink_state="pending")
    result, _ = await s.decider.decide(_i(rest, at=_at(integration), method="POST", body_prefix=BODY))
    assert _authorization(result) == credential
    assert "find_or_create" not in s.rec.events


@pytest.mark.asyncio
@pytest.mark.parametrize(("integration", "credential"), _JIRA_CASES, ids=["jira", "jira-cloud"])
@pytest.mark.parametrize("rest", _JIRA_SEARCHES)
async def test_jira_search_post_on_a_partly_read_body_needs_approval(integration, credential, rest):
    """AC6: the search POST needs no approval only when the body was fully read."""
    s = _jira_setup(integration, policy=ToolCallPolicy.APPROVE_FOR_ME, sink_state="pending")
    request = _i(rest, at=_at(integration), method="POST", body_prefix=BODY, body_complete=False)
    result, _ = await s.decider.decide(request)
    assert _reason(result) is DenyReason.APPROVAL_REQUIRED
    assert isinstance(s.sink.binding, PartialBodyBinding)
    assert s.releaser.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("rest", ["rest/api/2/searc%68", "rest/api/latest/%73earch"])
async def test_jira_search_post_with_an_escape_in_the_raw_path_needs_approval(rest):
    """The core reads the normalized path; an escape normalization decoded makes the search POST a write (AC5)."""
    s = _jira_setup(JIRA_SERVER, policy=ToolCallPolicy.APPROVE_FOR_ME, sink_state="pending")
    result, _ = await s.decider.decide(_i(rest, at=_at(JIRA_SERVER), method="POST", body_prefix=BODY))
    assert _reason(result) is DenyReason.APPROVAL_REQUIRED
    assert s.releaser.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("integration", "credential"), _JIRA_CASES, ids=["jira", "jira-cloud"])
async def test_jira_path_outside_rest_is_bad_path_with_no_approval_row(integration, credential):
    s = _jira_setup(integration, policy=ToolCallPolicy.APPROVE_FOR_ME, sink_state="pending")
    result, _ = await s.decider.decide(_i("secure/x", at=_at(integration), method="POST", body_prefix=BODY))
    assert _reason(result) is DenyReason.BAD_PATH
    assert "find_or_create" not in s.rec.events
    assert s.releaser.calls == []


@pytest.mark.asyncio
async def test_jira_cloud_audit_rows_hold_neither_username_token_nor_basic_blob():
    s = _jira_setup(JIRA_CLOUD_INT)
    result, _ = await s.decider.decide(_i("rest/api/2/issue/X-1", at=_at(JIRA_CLOUD_INT)))
    blob = _authorization(result)
    assert blob is not None
    rows = [row for records, _, _ in s.audit.calls for row in records]
    assert rows
    text = repr(rows) + repr([dataclasses.asdict(row) for row in rows])
    assert JIRA_USER not in text
    assert SECRET not in text
    assert blob.removeprefix("Basic ") not in text


# --- AC17 / C133: method overrides for every type, GitLab names for GitLab only, caller Authorization never kept ----


@pytest.mark.asyncio
@pytest.mark.parametrize(("integration", "credential"), _JIRA_CASES, ids=["jira", "jira-cloud"])
@pytest.mark.parametrize(
    "overrides",
    [{"header_names": ("X-HTTP-Method-Override",)}, {"raw_query": "_method=DELETE"}],
    ids=["header", "query"],
)
async def test_jira_get_with_a_method_override_is_denied_without_release(integration, credential, overrides):
    s = _jira_setup(integration)
    result, _ = await s.decider.decide(_i("rest/api/2/issue/X", at=_at(integration), **overrides))
    assert _reason(result) is DenyReason.BAD_PATH
    assert s.releaser.calls == []
    assert "release" not in s.rec.events


@pytest.mark.asyncio
@pytest.mark.parametrize("rest", ["api/v4/projects", "g/r.git/info/refs"])
async def test_gitlab_get_with_a_method_override_header_is_denied_without_release(rest):
    s = _i_setup()
    result, _ = await s.decider.decide(_i(rest, header_names=("X-HTTP-Method-Override",)))
    assert _reason(result) is DenyReason.BAD_PATH
    assert s.releaser.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("integration", "credential"), _JIRA_CASES, ids=["jira", "jira-cloud"])
async def test_jira_request_with_gitlab_credential_names_is_allowed(integration, credential):
    s = _jira_setup(integration)
    request = _i(
        "rest/api/2/issue/X",
        at=_at(integration),
        raw_query="private_token=x",
        header_names=("PRIVATE-TOKEN",),
    )
    result, _ = await s.decider.decide(request)
    assert _authorization(result) == credential


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("integration", "rest", "credential"),
    [
        (GITLAB, "api/v4/projects", CREDENTIAL),
        (GITLAB, "g/r.git/info/refs", GIT_CREDENTIAL),
        (JIRA_SERVER, "rest/api/2/issue/X", _JIRA_CASES[0][1]),
        (JIRA_CLOUD_INT, "rest/api/2/issue/X", _JIRA_CASES[1][1]),
    ],
    ids=["gitlab-api", "gitlab-git", "jira", "jira-cloud"],
)
async def test_every_type_answers_the_released_credential_in_place_of_the_caller_authorization(
    integration, rest, credential
):
    """The allow's Authorization is always the formatted released credential, set over the caller's own header."""
    s = _jira_setup(integration) if isinstance(integration.api, JiraApi) else _i_setup()
    result, _ = await s.decider.decide(_i(rest, at=_at(integration), header_names=("Authorization",)))
    assert isinstance(result, Allow)
    assert result.authorization == credential
    headers = render(result, f"/i/{_at(integration)}/{rest}").headers
    assert [v for n, v in headers if n.lower() == "authorization"] == [credential]


# --- AR-2: only a policy decision is a 403 ------------------------------------------------------------------------


def _raising_seam() -> tuple[Setup, E5Request]:
    return Setup(error=RuntimeError("seam down")), _request()


def _raising_releaser() -> tuple[Setup, E5Request]:
    s = Setup()
    s.releaser.error = ValueError("boom")
    return s, _request()


def _undeliverable_kinds() -> tuple[Setup, E5Request]:
    s = Setup()
    s.releaser.answer = CredentialPlan(headers=(("PRIVATE-TOKEN", SECRET),))
    return s, _request()


def _undeliverable_value() -> tuple[Setup, E5Request]:
    s = Setup()
    s.releaser.answer = CredentialPlan(headers=(("Authorization", "Bearer " + SECRET + "\t"),))
    return s, _push()


def _failed_commit() -> tuple[Setup, E5Request]:
    s = Setup(policy=ToolCallPolicy.APPROVE_FOR_ME)
    original = s.sink.claim

    async def claim(approval_id, request_id):
        c = await original(approval_id, request_id)
        c.commit_error = OSError("commit lost")
        return c

    s.sink.claim = claim
    return s, _write()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arrange",
    [_raising_seam, _raising_releaser, _undeliverable_kinds, _undeliverable_value, _failed_commit],
    ids=["internal", "releaser-raises", "undeliverable-kinds", "undeliverable-value", "failed-commit"],
)
async def test_non_policy_failures_answer_unavailable(arrange):
    """AR-2: a failure that is not a policy decision answers 503 with Retry-After and never a credential."""
    s, request = arrange()
    result, _ = await s.decider.decide(request)
    answer = render(result, request.raw_path)

    assert isinstance(result, Deny)
    assert answer.status == 503
    names = {name.lower(): value for name, value in answer.headers}
    assert names["retry-after"].isdigit()
    assert "authorization" not in names
    assert SECRET not in answer.body.decode()
    await s.decider.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("setup_kw", "arrange", "request_factory"),
    [
        ({}, _revoked, _request),
        ({}, _no_hosts, _request),
        ({"setup": True}, None, _write),
        ({"policy": ToolCallPolicy.APPROVE_FOR_ME, "sink_state": "pending"}, None, _write),
        ({"policy": ToolCallPolicy.APPROVE_FOR_ME, "sink_state": "pending"}, None, _push),
        ({}, None, lambda: _request(header_names=("x-http-method-override",))),
    ],
    ids=["revoked", "no-integration", "write-denied", "approval-required", "push-awaiting-approval", "override"],
)
async def test_policy_denies_stay_403(setup_kw, arrange, request_factory):
    s = Setup(**setup_kw)
    if arrange is not None:
        arrange(s)
    request = request_factory()
    result, _ = await s.decider.decide(request)
    answer = render(result, request.raw_path)
    assert answer.status == 403
    assert "retry-after" not in {name.lower() for name, _ in answer.headers}


@pytest.mark.asyncio
async def test_hung_decision_frees_slot_at_budget_plus_allowance(monkeypatch, logs):
    """A decision task past budget + commit allowance is cancelled: its slot frees and its claim rolls back."""
    monkeypatch.setattr(decide_module, "DECIDE_BUDGET_SECONDS", 0.01)
    monkeypatch.setattr(decide_module, "COMMIT_ALLOWANCE_SECONDS", 0.05)
    s = Setup(policy=ToolCallPolicy.APPROVE_FOR_ME, max_in_flight=1)
    original = s.sink.claim
    never = asyncio.Event()

    async def hung_claim(approval_id, request_id):
        claim = await original(approval_id, request_id)
        try:
            await never.wait()  # the seam hangs holding its claim
        except asyncio.CancelledError:
            await claim.rollback()  # a sink rolls back a claim it never handed out
            raise
        return claim

    s.sink.claim = hung_claim
    result, _ = await s.decider.decide(_write())
    assert _reason(result) is DenyReason.UNAVAILABLE

    await asyncio.sleep(0.2)
    assert not s.decider._running
    assert not s.decider._slots.locked()
    [claim] = s.sink.claims
    assert (claim.commits, claim.rollbacks) == (0, 1)

    await s.decider.decide(_request())
    assert s.verifier.calls == 2  # not busy: the slot was freed at budget + allowance
    assert "busy" not in logs.records[-1].getMessage()
    await s.decider.aclose()


@pytest.mark.asyncio
async def test_push_preview_reaching_sink_is_type_and_size_only():
    """A git push hands the sink its content type and size but no body: pkt-line bytes are never shown."""
    s = Setup(policy=ToolCallPolicy.APPROVE_FOR_ME, sink_state="pending")
    await s.decider.decide(_bound_push(content_type="application/x-git-receive-pack-request"))
    await s.decider.aclose()
    assert s.sink.display.request == {
        "method": "POST",
        "url": "https://h.example/g/r.git/git-receive-pack",
        "headers": {"content-type": "application/x-git-receive-pack-request"},
        "body_binary": True,
        "body_bytes": len(_PUSH_BODY),
    }


@pytest.mark.asyncio
async def test_allowed_git_row_note_and_payload_url_are_one_masked_form():
    """AC8: the row, the note and the `gateway.decision` payload carry the same url, only `service` unmasked."""
    s = _i_setup()
    hook = _hooked(s)
    result, _ = await s.decider.decide(_i("g/r.git/info/refs", raw_query="service=git-upload-pack&x=1"))
    assert isinstance(result, Allow)
    await s.decider.aclose()
    [row], _, _ = _only_call(s)
    [note] = hook.notes
    expected = "https://git.example:8443/gl/g/r.git/info/refs?service=git-upload-pack&x=***"
    assert row.url == note.url == expected


@pytest.mark.asyncio
async def test_denied_and_non_git_requests_mask_every_value_service_included():
    """AC9: no path class keeps `service` outside git; a deny keeps nothing."""
    allowed = _i_setup()
    await allowed.decider.decide(_i("api/v4/projects", raw_query="service=git-upload-pack&x=1"))
    [row], _, _ = _only_call(allowed)
    assert row.url == "https://git.example:8443/gl/api/v4/projects?service=***&x=***"

    denied = _i_setup()
    hook = _hooked(denied)
    await denied.decider.decide(_i("g/r.git/info/refs", raw_query="service=git-upload-pack&_method=x"))
    await denied.decider.aclose()
    [row], _, _ = _only_call(denied)
    [note] = hook.notes
    assert "git-upload-pack" not in row.url
    assert row.url == note.url


@pytest.mark.asyncio
async def test_pre_selection_deny_masks_a_bare_segment_in_row_and_note():
    """AC19: the request path audited before selection is masked by the shared rule, a bare segment included."""
    s = _i_setup()
    hook = _hooked(s)
    await s.decider.decide(_i("y", at="x", raw_query="a=1&b"))
    await s.decider.aclose()
    [row], _, _ = _only_call(s)
    [note] = hook.notes
    assert row.url == note.url == "/i/x/y?a=***&***"


# --- Public hosts: GET and HEAD with no credential, only for the caller's current-phase groups ---------------------

REGISTRY_AT = "registry.example/npm"
TARBALL = "left-pad/-/left-pad-1.0.0.tgz"
# "npm" is the caller's group (FakeKind); "other" is configured but not the caller's.
PUBLIC_GROUPS = PublicHostGroups.of([("npm", ["registry.example"]), ("other", ["other.example:8443"])])
REGISTRY_UPSTREAM = Upstream("registry.example", 443, True, f"/npm/{TARBALL}")


def _kinds_setup(**kw) -> Setup:
    return Setup(public_hosts=lambda: PUBLIC_GROUPS, **kw)


def _registry(rest: str = TARBALL, **overrides) -> E5Request:
    return _i(rest, at=REGISTRY_AT, **overrides)


@pytest.mark.asyncio
async def test_read_on_a_public_host_allows_with_its_upstream_and_no_credential():
    s = _kinds_setup()
    result, _ = await s.decider.decide(_registry())
    assert result == Allow(None, REGISTRY_UPSTREAM)
    assert result.kind is DecisionKind.ALLOW
    assert s.releaser.calls == []
    assert "release" not in s.rec.events
    assert "claim" not in s.rec.events


@pytest.mark.asyncio
async def test_allowed_public_host_request_logs_its_query_length_and_never_the_query_text(logs):
    s = _kinds_setup()
    result, _ = await s.decider.decide(_registry(raw_query="token=hunter2-secret&x=1"))
    assert isinstance(result, Allow)
    messages = [r.getMessage() for r in logs.records]
    assert any("integration gateway public host" in m and "query_length=24" in m for m in messages)
    assert not any("hunter2" in m or "token=" in m for m in messages)


@pytest.mark.asyncio
async def test_public_host_read_writes_one_strict_allow_row_holding_a_slot_under_the_bound():
    s = _kinds_setup(max_in_flight=8)
    free: list[int] = []
    s.audit.during = lambda: free.append(s.decider._slots._value)
    result, _ = await s.decider.decide(_registry())
    assert isinstance(result, Allow)
    records, strict, _ = _only_call(s)
    assert strict is True
    [row] = records
    assert row.decision == "allow"
    assert row.credential_id is None
    assert row.credential_fp is None
    assert row.approval_id is None
    assert row.url == f"https://registry.example/npm/{TARBALL}"
    assert free == [7]
    assert s.decider._slots._value == 8


@pytest.mark.asyncio
async def test_failed_strict_public_host_row_write_is_unavailable():
    s = _kinds_setup()
    s.audit.error = OSError("db down")
    result, _ = await s.decider.decide(_registry())
    assert _reason(result) is DenyReason.UNAVAILABLE


@pytest.mark.asyncio
async def test_public_host_answer_renders_200_with_the_upstream_and_no_authorization():
    s = _kinds_setup()
    request = _registry()
    result, _ = await s.decider.decide(request)
    answer = render(result, request.raw_path)
    assert answer.status == 200
    assert answer.upstream == REGISTRY_UPSTREAM
    assert answer.headers == (("Cache-Control", "no-store"),)


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [ToolCallPolicy.AUTO_APPROVE, ToolCallPolicy.APPROVE_FOR_ME])
async def test_write_on_a_public_host_is_write_denied_without_a_card_or_release(policy):
    s = _kinds_setup(policy=policy)
    result, _ = await s.decider.decide(_registry(method="PUT", body_prefix=BODY))
    assert _reason(result) is DenyReason.WRITE_DENIED
    assert "GET and HEAD" in result.message
    assert "find_or_create" not in s.rec.events
    assert s.releaser.calls == []
    records, strict, _ = _only_call(s)
    assert strict is False
    assert [(r.decision, r.reason) for r in records] == [("deny", "write_denied")]


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["PUT", "POST", "DELETE", "PATCH", "OPTIONS"])
async def test_public_host_refuses_every_method_but_get_and_head(method):
    s = _kinds_setup()
    result, _ = await s.decider.decide(_registry(method=method))
    assert _reason(result) is DenyReason.WRITE_DENIED
    assert "find_or_create" not in s.rec.events
    assert s.releaser.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_public_host_serves_get_and_head(method):
    s = _kinds_setup()
    result, _ = await s.decider.decide(_registry(method=method))
    assert result == Allow(None, REGISTRY_UPSTREAM)
    assert s.releaser.calls == []


# npm and PyPI are public hosts by configuration alone: no registry name lives in src.
PACKAGE_REGISTRY_GROUPS = PublicHostGroups.of([("npm", ["registry.npmjs.org", "pypi.org", "files.pythonhosted.org"])])
PACKAGE_REGISTRY_CASES = [
    ("registry.npmjs.org", "left-pad/-/left-pad-1.0.0.tgz", "registry.npmjs.org", "/left-pad/-/left-pad-1.0.0.tgz"),
    ("pypi.org/simple", "requests/", "pypi.org", "/simple/requests/"),
    (
        "files.pythonhosted.org/packages",
        "ab/cd/requests-2.0.tar.gz",
        "files.pythonhosted.org",
        "/packages/ab/cd/requests-2.0.tar.gz",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize(("at", "rest", "host", "path"), PACKAGE_REGISTRY_CASES)
async def test_package_registry_hosts_serve_get_and_head_from_configuration_alone(at, rest, host, path, method):
    s = Setup(public_hosts=lambda: PACKAGE_REGISTRY_GROUPS)
    result, _ = await s.decider.decide(_i(rest, at=at, method=method))
    assert result == Allow(None, Upstream(host, 443, True, path))
    assert s.releaser.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["POST", "PUT"])
@pytest.mark.parametrize(("at", "rest", "host", "path"), PACKAGE_REGISTRY_CASES)
async def test_package_registry_hosts_write_denied_for_post_and_put_from_configuration_alone(
    at, rest, host, path, method
):
    s = Setup(public_hosts=lambda: PACKAGE_REGISTRY_GROUPS)
    result, _ = await s.decider.decide(_i(rest, at=at, method=method, body_prefix=BODY))
    assert _reason(result) is DenyReason.WRITE_DENIED
    assert s.releaser.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_pending_public_host_read_under_ask_is_approval_required_with_one_row(method):
    s = _kinds_setup(policy=ToolCallPolicy.ASK_FOR_APPROVAL, sink_state="pending")
    result, _ = await s.decider.decide(_registry(method=method))
    assert _reason(result) is DenyReason.APPROVAL_REQUIRED
    assert result.approval_id == "ap-1"
    assert s.sink.claim_calls == []
    assert s.releaser.calls == []
    records, strict, _ = _only_call(s)
    assert strict is False
    [row] = records
    assert (row.decision, row.reason, row.approval_id) == ("approval_required", "approval_required", "ap-1")


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_approved_public_host_read_under_ask_allows_with_the_approval_id_and_claims_once(method):
    s = _kinds_setup(policy=ToolCallPolicy.ASK_FOR_APPROVAL)
    result, _ = await s.decider.decide(_registry(method=method))
    assert result == Allow(None, REGISTRY_UPSTREAM)
    assert s.sink.claim_calls == [("ap-1", "req-1")]
    assert s.releaser.calls == []
    assert "release" not in s.rec.events
    assert s.sink.claims[0].commits == 1
    records, strict, _ = _only_call(s)
    assert strict is True
    [row] = records
    assert (row.decision, row.approval_id, row.credential_id, row.credential_fp) == ("allow", "ap-1", None, None)


@pytest.mark.asyncio
async def test_lost_claim_on_a_public_host_read_under_ask_is_approval_required():
    s = _kinds_setup(policy=ToolCallPolicy.ASK_FOR_APPROVAL)
    s.sink.lost = True
    result, _ = await s.decider.decide(_registry())
    assert _reason(result) is DenyReason.APPROVAL_REQUIRED
    assert result.approval_id == "ap-1"
    assert s.releaser.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [ToolCallPolicy.APPROVE_FOR_ME, ToolCallPolicy.AUTO_APPROVE])
async def test_public_host_read_under_a_non_asking_policy_touches_no_sink(policy):
    s = _kinds_setup(policy=policy)
    result, _ = await s.decider.decide(_registry())
    assert isinstance(result, Allow)
    assert "find_or_create" not in s.rec.events
    assert s.sink.claim_calls == []
    [row] = _only_call(s)[0]
    assert (row.decision, row.approval_id) == ("allow", None)


@pytest.mark.asyncio
async def test_options_on_a_public_host_stays_write_denied_under_ask():
    s = _kinds_setup(policy=ToolCallPolicy.ASK_FOR_APPROVAL)
    result, _ = await s.decider.decide(_registry(method="OPTIONS"))
    assert _reason(result) is DenyReason.WRITE_DENIED
    assert "find_or_create" not in s.rec.events


@pytest.mark.asyncio
async def test_gated_read_credential_request_keeps_the_allow_then_release_pair():
    s = Setup(policy=ToolCallPolicy.ASK_FOR_APPROVAL)
    result, _ = await s.decider.decide(_request())
    assert _authorization(result) == CREDENTIAL
    records, strict, _ = _only_call(s)
    assert strict is True
    assert [(r.decision, r.approval_id) for r in records] == [("allow", "ap-1"), ("release", None)]
    assert s.sink.claim_calls == [("ap-1", "req-1")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [{"header_names": ("X-HTTP-Method-Override",)}, {"raw_query": "_method=DELETE"}],
    ids=["header", "query"],
)
async def test_method_override_on_a_public_host_is_bad_path(overrides):
    s = _kinds_setup()
    result, _ = await s.decider.decide(_registry(**overrides))
    assert _reason(result) is DenyReason.BAD_PATH


@pytest.mark.asyncio
@pytest.mark.parametrize("groups", [(), ("other",), ("gone",)], ids=["none", "another-group", "unknown-id"])
async def test_public_host_outside_the_callers_groups_is_public_host_not_allowed(groups):
    s = _kinds_setup()
    s.kind.public_host_groups = groups
    result, _ = await s.decider.decide(_registry())
    assert _reason(result) is DenyReason.PUBLIC_HOST_NOT_ALLOWED
    assert render(result, None).status == 403
    assert s.releaser.calls == []
    records, strict, _ = _only_call(s)
    assert strict is False
    assert [(r.decision, r.reason) for r in records] == [("deny", "public_host_not_allowed")]


@pytest.mark.asyncio
async def test_public_host_refusal_names_the_host_why_and_what_to_ask_and_is_one_chat_deny():
    s = _kinds_setup()
    s.kind.public_host_groups = ()
    hook = _hooked(s)
    result, _ = await s.decider.decide(_registry(tool_call_id="toolu_2"))
    await s.decider.aclose()
    assert _reason(result) is DenyReason.PUBLIC_HOST_NOT_ALLOWED
    assert result.message == unknown_host_refusal("outside_groups", "registry.example")
    assert "registry.example" in result.message
    assert "outside this session's groups" in result.message
    assert "public host group" in result.message
    [note] = hook.notes
    assert (note.decision, note.reason, note.tool_call_id) == ("deny", "public_host_not_allowed", "toolu_2")


@pytest.mark.asyncio
async def test_a_host_in_two_groups_is_served_through_either():
    groups = PublicHostGroups.of([("a", ["registry.example"]), ("b", ["registry.example", "x.example"])])
    s = Setup(public_hosts=lambda: groups)
    s.kind.public_host_groups = ("b",)
    result, _ = await s.decider.decide(_registry())
    assert result == Allow(None, REGISTRY_UPSTREAM)


@pytest.mark.asyncio
async def test_a_public_host_on_a_port_is_served_at_that_port():
    s = _kinds_setup()
    s.kind.public_host_groups = ("other",)
    result, _ = await s.decider.decide(_i("x", at="other.example:8443"))
    assert result == Allow(None, Upstream("other.example", 8443, True, "/x"))


@pytest.mark.asyncio
async def test_the_groups_are_read_on_every_request_so_a_removed_group_closes_at_once():
    current = [PUBLIC_GROUPS]
    s = Setup(public_hosts=lambda: current[0])
    first, _ = await s.decider.decide(_registry())
    assert isinstance(first, Allow)
    current[0] = PublicHostGroups.of([("other", ["other.example:8443"])])  # the admin removed "npm"
    second, _ = await s.decider.decide(_registry())
    assert _reason(second) is DenyReason.NO_INTEGRATION  # no longer a public host: an integration address
    current[0] = PublicHostGroups.of([("npm", ["elsewhere.example"]), ("x", ["registry.example"])])
    third, _ = await s.decider.decide(_registry())
    assert _reason(third) is DenyReason.PUBLIC_HOST_NOT_ALLOWED  # still public, but not in the caller's groups


@pytest.mark.asyncio
async def test_a_public_host_source_that_raises_serves_no_public_host(logs):
    def broken() -> PublicHostGroups:
        raise RuntimeError("config gone")

    s = Setup(public_hosts=broken)
    result, _ = await s.decider.decide(_registry())
    assert _reason(result) is DenyReason.NO_INTEGRATION
    assert any("public host groups not read error=RuntimeError" in r.getMessage() for r in logs.records)


def _under_the_public_host(base_path: str) -> AllowedIntegration:
    """An integration on the public host, at a longer prefix."""
    return gitlab("gl-under", f"https://registry.example{base_path}")


@pytest.mark.asyncio
@pytest.mark.parametrize("base_path", ["/private/team", "/npm/team"])
async def test_an_integration_under_a_public_host_is_never_matched_and_never_released(base_path):
    """The public host wins its whole host: the request goes upstream with no credential."""
    s = _kinds_setup()
    s.kind.integrations = (_under_the_public_host(base_path),)
    result, _ = await s.decider.decide(_i("api/v4/projects", at=f"registry.example{base_path}"))
    assert result == Allow(None, Upstream("registry.example", 443, True, f"{base_path}/api/v4/projects"))
    assert s.releaser.calls == []
    assert "release" not in s.rec.events


@pytest.mark.asyncio
async def test_an_integration_under_a_public_host_outside_the_callers_groups_is_still_not_reached():
    s = _kinds_setup()
    s.kind.public_host_groups = ()
    s.kind.integrations = (_under_the_public_host("/private/team"),)
    result, _ = await s.decider.decide(_i("api/v4/projects", at="registry.example/private/team"))
    assert _reason(result) is DenyReason.PUBLIC_HOST_NOT_ALLOWED
    assert s.releaser.calls == []


# --- S1-25: the tool-call policy x call kind matrix ---------------------------------------------------------------

ASK = ToolCallPolicy.ASK_FOR_APPROVAL
FOR_ME = ToolCallPolicy.APPROVE_FOR_ME
AUTO = ToolCallPolicy.AUTO_APPROVE
ALL_POLICIES = (ASK, FOR_ME, AUTO)


def _gitlab_setup(**kw) -> Setup:
    return Setup(**kw)


def _github_setup(**kw) -> Setup:
    return _prefixed_setup(**kw)


def _jira_server_setup(**kw) -> Setup:
    return _jira_setup(JIRA_SERVER, **kw)


def _git_info_refs() -> E5Request:
    return _request(raw_path="/i/h.example/g/r.git/info/refs", raw_query="service=git-upload-pack")


def _git_upload_pack(**overrides) -> E5Request:
    return _request(
        method="POST", raw_path="/i/h.example/g/r.git/git-upload-pack", raw_query=None, body_prefix=b"0000", **overrides
    )


def _jira_read() -> E5Request:
    return _i("rest/api/2/issue/X-1", at=_at(JIRA_SERVER))


def _jira_write() -> E5Request:
    return _i("rest/api/2/issue", at=_at(JIRA_SERVER), method="POST", body_prefix=BODY)


def _github_read() -> E5Request:
    return _i("repos/o/r", at="api.github.com")


def _github_write() -> E5Request:
    return _i("repos/o/r/issues", at="api.github.com", method="POST", body_prefix=BODY)


# (id, setup factory, request factory, safe): git has reads and pushes, the APIs reads and writes.
_CALLS = [
    ("git-info-refs-read", _gitlab_setup, _git_info_refs, True),
    ("git-upload-pack-read", _gitlab_setup, _git_upload_pack, True),
    ("git-push", _gitlab_setup, _bound_push, False),
    ("jira-api-read", _jira_server_setup, _jira_read, True),
    ("jira-api-write", _jira_server_setup, _jira_write, False),
    ("gitlab-api-read", _gitlab_setup, _request, True),
    ("gitlab-api-write", _gitlab_setup, _write, False),
    ("github-api-read", _github_setup, _github_read, True),
    ("github-api-write", _github_setup, _github_write, False),
]


def _asks(policy: ToolCallPolicy, safe: bool) -> bool:
    """The spec table: ASK asks for every request, APPROVE_FOR_ME for unsafe ones, AUTO never."""
    return policy is ASK or (policy is FOR_ME and not safe)


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ALL_POLICIES, ids=lambda p: p.value)
@pytest.mark.parametrize(("make_setup", "make_request", "safe"), [c[1:] for c in _CALLS], ids=[c[0] for c in _CALLS])
async def test_policy_matrix_asks_exactly_per_the_table(policy, make_setup, make_request, safe):
    s = make_setup(policy=policy, sink_state="pending")
    result, _ = await s.decider.decide(make_request())
    if _asks(policy, safe):
        assert _reason(result) is DenyReason.APPROVAL_REQUIRED
        assert result.approval_id == "ap-1"
        assert s.rec.events.count("find_or_create") == 1
        assert "release" not in s.rec.events
    else:
        assert isinstance(result, Allow)
        assert result.authorization is not None
        assert "find_or_create" not in s.rec.events


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ALL_POLICIES, ids=lambda p: p.value)
@pytest.mark.parametrize(("make_setup", "make_request", "safe"), [c[1:] for c in _CALLS], ids=[c[0] for c in _CALLS])
async def test_policy_matrix_approved_request_is_allowed(policy, make_setup, make_request, safe):
    s = make_setup(policy=policy, sink_state="approved")
    result, _ = await s.decider.decide(make_request())
    assert isinstance(result, Allow)
    assert ("find_or_create" in s.rec.events) is _asks(policy, safe)


@pytest.mark.asyncio
async def test_a_read_asked_under_ask_is_bound_as_a_read():
    s = _gitlab_setup(policy=ASK, sink_state="pending")
    await s.decider.decide(_request())
    assert isinstance(s.sink.binding, BodyBinding)
    assert s.sink.binding.classification == "read"
    assert binding_scope(s.sink.binding)["binding_kind"] == "http_read"


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ALL_POLICIES, ids=lambda p: p.value)
async def test_partial_body_upload_pack_asks_only_under_ask(policy):
    s = _gitlab_setup(policy=policy, sink_state="pending")
    result, _ = await s.decider.decide(_git_upload_pack(body_complete=False))
    if policy is ASK:
        assert _reason(result) is DenyReason.APPROVAL_REQUIRED
        assert isinstance(s.sink.binding, PartialBodyBinding)
        assert s.sink.binding.classification == "read"
    else:
        assert _authorization(result) == GIT_CREDENTIAL
        assert "find_or_create" not in s.rec.events


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ALL_POLICIES, ids=lambda p: p.value)
async def test_partial_body_write_asks_under_every_policy(policy):
    s = _gitlab_setup(policy=policy, sink_state="pending")
    result, _ = await s.decider.decide(_write(body_complete=False))
    assert _reason(result) is DenyReason.APPROVAL_REQUIRED
    assert "not fully inspected" in result.message
    assert isinstance(s.sink.binding, PartialBodyBinding)
    assert s.releaser.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ALL_POLICIES, ids=lambda p: p.value)
@pytest.mark.parametrize(("make_setup", "make_request", "safe"), [c[1:] for c in _CALLS], ids=[c[0] for c in _CALLS])
async def test_setup_phase_denies_writes_and_passes_reads_whatever_the_policy(policy, make_setup, make_request, safe):
    s = make_setup(policy=policy, setup=True, sink_state="pending")
    result, _ = await s.decider.decide(make_request())
    if safe:
        assert isinstance(result, Allow)
        assert result.authorization is not None
    else:
        assert _reason(result) is DenyReason.WRITE_DENIED
        assert s.releaser.calls == []
    assert "find_or_create" not in s.rec.events


@pytest.mark.asyncio
async def test_setup_phase_read_under_ask_passes_with_no_approval_row_and_no_sink_call():
    s = _gitlab_setup(policy=ASK, setup=True, sink_state="pending")
    result, _ = await s.decider.decide(_request())
    assert _authorization(result) == CREDENTIAL
    assert s.rec.events == ["verify", "resolve", "release"]
    assert not hasattr(s.sink, "binding")
    assert s.sink.claim_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ALL_POLICIES, ids=lambda p: p.value)
@pytest.mark.parametrize(("make_setup", "make_request", "safe"), [c[1:] for c in _CALLS], ids=[c[0] for c in _CALLS])
async def test_setup_is_fixed_at_approve_for_me_whatever_the_assistant_policy(policy, make_setup, make_request, safe):
    """Setup shares the APPROVE_FOR_ME matrix: safe passes, a must-ask request is denied with no card or sink call."""
    s = make_setup(policy=policy, setup=True, sink_state="pending")
    assert s.kind.policy is FOR_ME
    result, _ = await s.decider.decide(make_request())
    if safe:
        assert isinstance(result, Allow)
    else:
        assert _reason(result) is DenyReason.WRITE_DENIED
        assert s.releaser.calls == []
    assert "find_or_create" not in s.rec.events
    assert s.sink.claim_calls == []
    assert not hasattr(s.sink, "binding")


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ALL_POLICIES, ids=lambda p: p.value)
@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_setup_public_host_read_passes_whatever_the_assistant_policy(policy, method):
    s = _kinds_setup(policy=policy, setup=True, sink_state="pending")
    result, _ = await s.decider.decide(_registry(method=method))
    assert result == Allow(None, REGISTRY_UPSTREAM)
    assert "find_or_create" not in s.rec.events
