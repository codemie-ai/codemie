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


"""The sandbox caller kind (slice 2a, spec item 7): identity -> CallerContext through the 4b session lookup."""

from __future__ import annotations

import sys
import types
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

from codemie.clients import postgres
from codemie.configs import config
from codemie.rest_api.models.codeminions import SessionPhase, SessionState
from codemie.rest_api.models.settings import CredentialValues, Settings, SettingType
from codemie.rest_api.security.user import User
from codemie.service.codeminions import feature
from codemie.service.codeminions import gateway_caller_kind as gck
from codemie.service.codeminions.gateway_served import JIRA_OAUTH_REFUSAL
from codemie.service.codeminions import wiring
from codemie.service.codeminions.sandbox.identity import SandboxIdentity
from codemie.service.integration_credentials import releaser as releaser_module
from codemie.service.integration_credentials import setting_access
from codemie.service.integration_credentials.releaser import CodeMieReleaser
from codemie.service.integration_gateway.callers import (
    CallerContext,
    CallerKinds,
    CallerRefusal,
    Principal,
)
from codemie.core.tool_confirmation_policy import ToolCallPolicy
from codemie.service.integration_llm.caller import LlmCaller, LlmCallerResolver
from codemie.service.integration_gateway.lanes import LaneName
from codemie.service.integration_gateway.types import Deny, DenyReason, VerifiedIdentity
from codemie_integrations.apis.github import GitHubApi
from codemie_integrations.apis.jira import JiraApi
from codemie_integrations.apis.gitlab import GitLabApi
from codemie_integrations.values import CredentialFacts, CredentialPlan, ExtraOrigin, Origin, Upstream
from codemie_tools.base.models import CredentialTypes

pytestmark = pytest.mark.asyncio

SCOPE = "scope-1"
ATTRIBUTES = {"session": "s1", "sandbox_provider": "fake", "sandbox_scope": SCOPE, "sandbox_name": "n1"}
CALLERS_MODULE = "codemie.service.codeminions.sessions.callers"


@dataclass(frozen=True)
class FakeSessionCaller:
    session_id: str = "s1"
    user_id: str = "u1"
    project: str | None = "p1"
    phase: SessionPhase = SessionPhase.WORK
    setting_ids: Any = None
    revoked: bool = False
    state: SessionState = SessionState.WORK
    turn_id: str | None = None
    tool_call_policy: ToolCallPolicy = ToolCallPolicy.APPROVE_FOR_ME
    public_hosts: Any = field(default_factory=dict)


def _caller(**kw: Any) -> FakeSessionCaller:
    kw.setdefault("setting_ids", {"setup": ("a", "b"), "work": ("c", "d", "e")})
    return FakeSessionCaller(**kw)


def _identity() -> VerifiedIdentity:
    return VerifiedIdentity(kind="sandbox", iss="iss", sub="sub", aud=("aud",), exp=1, claims={"any": "claim"})


class FakeVerifier:
    """A provider's identity verifier: answers a fixed sandbox identity (or Deny) and records what it saw."""

    def __init__(
        self, result: SandboxIdentity | Deny | None = None, header: str = "authorization", scheme: str = "Bearer"
    ):
        self.token_header = header
        self.token_scheme = scheme
        self.result = result if result is not None else SandboxIdentity("fake", SCOPE, "n1", "uid1")
        self.seen: list[VerifiedIdentity] = []

    def identify(self, identity: VerifiedIdentity) -> SandboxIdentity | Deny:
        self.seen.append(identity)
        return self.result


class Env:
    def __init__(self) -> None:
        self.lookups: list[tuple[str, str]] = []
        self.snapshot_reads = 0
        self.executors: list[Any] = []  # the executor each snapshot read was asked to run on
        self.caller: FakeSessionCaller | None = _caller()
        self.urls: dict[str, str | None] = {}
        self.rows: dict[str, Settings] = {}
        # The integrations path's owner, built from the snapshot's rows (None: inactive or unknown).
        self.owner: User | None = User(id="u1", username="u1", project_names=["p1"])
        self.loaded: list[str] = []
        self.user: object | None = SimpleNamespace(id="u1")

    def phase_rows(self) -> dict[str, Settings]:
        """The phase's setting rows the one read brings: an id with neither url nor row has no row."""
        ids = self.caller.setting_ids.get(self.caller.phase.value, ())
        return {i: self.rows[i] if i in self.rows else _setting(i, url=self.urls[i]) for i in ids if self._has(i)}

    def _has(self, setting_id: str) -> bool:
        return setting_id in self.urls or setting_id in self.rows


def _no_session(*_args, **_kwargs):
    raise AssertionError("a database session was opened besides the one read")


@pytest.fixture
def env(monkeypatch) -> Env:
    e = Env()

    async def caller_by_actor(name: str, uid: str):
        e.lookups.append((name, uid))
        return e.caller

    async def caller_snapshot_by_actor(name: str, uid: str, *, executor: Any = None):
        e.lookups.append((name, uid))
        e.snapshot_reads += 1
        e.executors.append(executor)
        if e.caller is None:
            return None
        return SimpleNamespace(caller=e.caller, user=e.owner, has_user_row=True, settings=e.phase_rows())

    module = types.ModuleType(CALLERS_MODULE)
    module.SessionCaller = FakeSessionCaller
    module.caller_by_actor = caller_by_actor
    module.caller_snapshot_by_actor = caller_snapshot_by_actor
    monkeypatch.setitem(sys.modules, CALLERS_MODULE, module)

    async def load_user(user_id: str):
        e.loaded.append(user_id)
        return e.user

    monkeypatch.setattr(gck, "_load_user", load_user)
    monkeypatch.setattr(feature, "codeminions_enabled", lambda: True)
    # ENV=local makes every user an admin; user management mode takes `is_admin` as given (False).
    monkeypatch.setattr(config, "ENV", "dev")
    # AC7: the integrations path decides on the one read; no other session, no user load.
    monkeypatch.setattr(gck, "get_session", _no_session, raising=False)
    monkeypatch.setattr(postgres, "get_session", _no_session)
    monkeypatch.setattr(postgres, "get_async_session", _no_session)
    monkeypatch.setattr(setting_access, "load_user_by_id", _no_session)
    return e


async def _resolve(
    identity: VerifiedIdentity, verifier: FakeVerifier | None = None
) -> CallerContext | Deny | CallerRefusal:
    return await gck.SandboxCallerKind(verifier or FakeVerifier()).resolve(identity)


def _assert_revoked(result: Any) -> None:
    assert isinstance(result, CallerRefusal)
    assert result.deny.reason == DenyReason.REVOKED
    assert result.principal == Principal("u1", "p1")
    assert result.attributes == ATTRIBUTES


def _assert_deny(result: Any, reason: DenyReason) -> None:
    assert isinstance(result, Deny)
    assert result.reason == reason


async def test_setup_uses_setup_ids_in_order_and_denies_writes(env: Env) -> None:
    env.caller = _caller(phase=SessionPhase.SETUP, tool_call_policy=ToolCallPolicy.AUTO_APPROVE)
    env.urls = {
        "a": "https://a.gitlab.example.com/x",
        "b": "http://b.gitlab.example.com:8080",
        "c": "https://c.gitlab.example.com",
    }

    ctx = await _resolve(_identity())

    assert isinstance(ctx, CallerContext)
    assert ctx.principal == Principal("u1", "p1")
    assert [(i.setting_id, i.api.upstream()) for i in ctx.allowed_integrations] == [
        ("a", Upstream(Origin("https", "a.gitlab.example.com"), "/x")),
        ("b", Upstream(Origin("http", "b.gitlab.example.com", 8080), "")),
    ]
    assert ctx.approval_available is False
    assert env.lookups == [("n1", "uid1")]
    assert env.snapshot_reads == 1


async def test_work_uses_work_ids_in_order(env: Env) -> None:
    env.urls = {i: f"https://{i}.gitlab.example.com" for i in "abcde"}
    ctx = await _resolve(_identity())
    assert isinstance(ctx, CallerContext)
    assert [i.setting_id for i in ctx.allowed_integrations] == ["c", "d", "e"]


@pytest.mark.parametrize(
    ("phase", "expected"),
    [(SessionPhase.SETUP, ("npm",)), (SessionPhase.WORK, ("pip", "npm", "gone"))],
)
async def test_the_context_carries_the_current_phase_public_host_group_ids_once(env: Env, phase, expected) -> None:
    """The ids as snapshotted, deduplicated, unknown ones kept: the decision resolves them per request."""
    env.caller = _caller(phase=phase, public_hosts={"setup": ("npm",), "work": ("pip", "npm", "pip", "gone")})
    env.urls = {i: f"https://{i}.gitlab.example.com" for i in "abcde"}
    ctx = await _resolve(_identity())
    assert isinstance(ctx, CallerContext)
    assert ctx.public_host_groups == expected


async def test_a_setting_listed_twice_in_the_phase_is_allowed_once(env: Env) -> None:
    """Save and start dedupe the ids; two entries for one setting would tie at one address and deny its host."""
    env.caller = _caller(setting_ids={"setup": (), "work": ("c", "d", "c")})
    env.urls = {"c": "https://c.gitlab.example.com", "d": "https://d.gitlab.example.com"}
    ctx = await _resolve(_identity())
    assert isinstance(ctx, CallerContext)
    assert [i.setting_id for i in ctx.allowed_integrations] == ["c", "d"]
    assert [i.credential.setting_id for i in ctx.allowed_integrations] == ["c", "d"]


async def test_each_allowed_integration_carries_a_handle_to_its_loaded_row(env: Env) -> None:
    env.urls = {"c": "https://c.gitlab.example.com", "d": "https://d.gitlab.example.com"}
    ctx = await _resolve(_identity())
    assert isinstance(ctx, CallerContext)
    rows = env.phase_rows()  # fresh rows; the handle must hold the very row of the read, compared by content
    handles = [i.credential for i in ctx.allowed_integrations]
    assert [h.setting_id for h in handles] == ["c", "d"]
    assert [h.api for h in handles] == [i.api for i in ctx.allowed_integrations]
    assert all(isinstance(h.api, GitLabApi) for h in handles)
    assert all(isinstance(h.material, Settings) for h in handles)
    assert [h.material.id for h in handles] == [rows["c"].id, rows["d"].id]
    assert "https://c.gitlab.example.com" not in repr(ctx.allowed_integrations)


@pytest.mark.parametrize("policy", list(ToolCallPolicy))
async def test_work_carries_the_session_policy_and_allows_writes(env: Env, policy: ToolCallPolicy) -> None:
    env.caller = _caller(tool_call_policy=policy)
    ctx = await _resolve(_identity())
    assert isinstance(ctx, CallerContext)
    assert ctx.tool_call_policy is policy
    assert ctx.approval_available is True


@pytest.mark.parametrize("phase", [SessionPhase.SETUP, SessionPhase.WORK])
@pytest.mark.parametrize("policy", list(ToolCallPolicy))
async def test_setup_is_fixed_to_approve_for_me_and_work_keeps_the_assistant_policy(
    env: Env, phase: SessionPhase, policy: ToolCallPolicy
) -> None:
    env.caller = _caller(phase=phase, tool_call_policy=policy)
    ctx = await _resolve(_identity())
    assert isinstance(ctx, CallerContext)
    if phase == SessionPhase.SETUP:
        assert (ctx.tool_call_policy, ctx.approval_available) == (ToolCallPolicy.APPROVE_FOR_ME, False)
        assert gck.SETUP_POLICY is ToolCallPolicy.APPROVE_FOR_ME
    else:
        assert (ctx.tool_call_policy, ctx.approval_available) == (policy, True)


async def test_missing_url_or_setting_is_skipped_and_logged_by_id(env: Env, monkeypatch) -> None:
    env.urls = {"c": None, "d": "https://d.gitlab.example.com"}  # c has no url, e does not exist
    warnings: list[str] = []
    monkeypatch.setattr(gck.logger, "warning", warnings.append)
    ctx = await _resolve(_identity())
    assert isinstance(ctx, CallerContext)
    assert [i.setting_id for i in ctx.allowed_integrations] == ["d"]
    assert any("setting=c" in w for w in warnings)
    assert any("setting=e" in w for w in warnings)
    assert not any("setting=d" in w for w in warnings)


async def test_refused_settings_are_skipped_and_logged_by_id_and_reason(env: Env, monkeypatch) -> None:
    env.urls = {"c": "https://git.example.org/org", "d": "https://user:topsecret@d.gitlab.example.com"}
    env.rows = {"e": _setting("e", url="https://e.gitlab.example.com", ctype=CredentialTypes.CONFLUENCE)}
    warnings: list[str] = []
    monkeypatch.setattr(gck.logger, "warning", warnings.append)
    ctx = await _resolve(_identity())
    assert isinstance(ctx, CallerContext)
    assert ctx.allowed_integrations == ()
    assert all(f"setting={i}" in " ".join(warnings) for i in "cde")
    assert not any("topsecret" in w or "git.example.org" in w for w in warnings)


def _with(row: Settings, **values: Any) -> Settings:
    row.credential_values = [
        *row.credential_values,
        *(CredentialValues.model_construct(key=k, value=v) for k, v in values.items()),
    ]
    return row


async def test_github_setting_carries_its_api_with_the_api_origin(env: Env) -> None:
    env.rows = {"c": _with(_setting("c", url="https://github.com/acme"), token="enc:stored")}
    ctx = await _resolve(_identity())
    assert isinstance(ctx, CallerContext)
    [integration] = ctx.allowed_integrations
    assert integration.setting_id == "c"
    assert isinstance(integration.api, GitHubApi)
    assert integration.api.upstream() == Upstream(
        Origin("https", "github.com"),
        "/acme",
        (
            ExtraOrigin("api", Origin("https", "api.github.com"), ""),
            ExtraOrigin("uploads", Origin("https", "uploads.github.com"), ""),
        ),
    )
    assert integration.credential.api is integration.api


async def test_settings_the_gateway_never_serves_are_refused_at_resolution(env: Env, monkeypatch) -> None:
    """A GitHub App and a Jira Cloud setting without a username are never released, so they claim no address: the
    same rule as the save check and the session's git rewrites (CR-002)."""
    env.rows = {
        "c": _with(
            _setting("c", url="https://github.com/acme"), app_id="1", private_key="enc:key", auth_type="github_app"
        ),
        "e": _with(
            _setting("e", url="https://acme.atlassian.example", ctype=CredentialTypes.JIRA),
            cloud=True,
            token="enc:stored",
        ),
        "d": _with(_setting("d", url="https://jira.example", ctype=CredentialTypes.JIRA), token="enc:stored"),
    }
    warnings: list[str] = []
    monkeypatch.setattr(gck.logger, "warning", warnings.append)
    ctx = await _resolve(_identity())
    assert isinstance(ctx, CallerContext)
    assert [i.setting_id for i in ctx.allowed_integrations] == ["d"]
    assert any("setting=c" in w for w in warnings)
    assert any("setting=e" in w for w in warnings)


async def test_jira_3lo_setting_is_refused_at_resolution_and_logged_with_its_cause(env: Env, monkeypatch) -> None:
    env.rows = {
        "c": _with(_setting("c", url="https://acme.atlassian.example", ctype=CredentialTypes.JIRA), auth_type="oauth"),
        "d": _with(_setting("d", url="https://jira.example", ctype=CredentialTypes.JIRA), token="enc:stored"),
    }
    warnings: list[str] = []
    monkeypatch.setattr(gck.logger, "warning", warnings.append)
    ctx = await _resolve(_identity())
    assert isinstance(ctx, CallerContext)
    assert [i.setting_id for i in ctx.allowed_integrations] == ["d"]
    assert isinstance(ctx.allowed_integrations[0].api, JiraApi)
    assert any("setting=c" in w and JIRA_OAUTH_REFUSAL.reason in w for w in warnings)


async def test_unparseable_url_is_skipped(env: Env) -> None:
    env.urls = {"c": "not a url", "d": "https://d.gitlab.example.com"}
    ctx = await _resolve(_identity())
    assert isinstance(ctx, CallerContext)
    assert [i.setting_id for i in ctx.allowed_integrations] == ["d"]


async def test_no_session_is_invalid_caller(env: Env) -> None:
    env.caller = None
    _assert_deny(await _resolve(_identity()), DenyReason.INVALID_CALLER)


@pytest.mark.parametrize(
    "state",
    [
        SessionState.STOPPING,
        SessionState.SUSPENDING,
        SessionState.SUSPENDED,
        SessionState.STOPPED,
        SessionState.FAILED,
    ],
)
async def test_not_live_state_is_revoked(env: Env, state: SessionState) -> None:
    env.caller = _caller(state=state)
    _assert_revoked(await _resolve(_identity()))
    assert env.snapshot_reads == 1


@pytest.mark.parametrize("state", [SessionState.STARTING, SessionState.WORK, SessionState.RESUMING])
async def test_live_state_resolves(env: Env, state: SessionState) -> None:
    env.caller = _caller(state=state)
    env.urls = {"c": "https://c.gitlab.example.com"}
    assert isinstance(await _resolve(_identity()), CallerContext)


async def test_unknown_state_fails_closed(env: Env) -> None:
    env.caller = _caller(state="hibernating")
    _assert_revoked(await _resolve(_identity()))


async def test_every_session_state_is_classified() -> None:
    live = {SessionState.STARTING, SessionState.WORK, SessionState.RESUMING}
    assert live == gck._LIVE_STATES
    assert set(SessionState) - live == {
        SessionState.STOPPING,
        SessionState.SUSPENDING,
        SessionState.SUSPENDED,
        SessionState.STOPPED,
        SessionState.FAILED,
    }


async def test_revoked_flag_is_revoked(env: Env) -> None:
    env.caller = _caller(revoked=True)
    _assert_revoked(await _resolve(_identity()))


async def test_live_caller_reports_attributes(env: Env) -> None:
    env.urls = {"c": "https://c.gitlab.example.com"}

    ctx = await _resolve(_identity())

    assert isinstance(ctx, CallerContext)
    assert ctx.attributes == ATTRIBUTES


async def test_the_verifier_sees_the_verified_identity_and_names_the_session(env: Env) -> None:
    verifier = FakeVerifier(SandboxIdentity("fake", SCOPE, "name-x", "uid-x"))
    identity = _identity()

    await _resolve(identity, verifier)

    assert verifier.seen == [identity]
    assert env.lookups == [("name-x", "uid-x")]


async def test_llm_path_looks_up_the_verifier_identity(env: Env) -> None:
    verifier = FakeVerifier(SandboxIdentity("fake", SCOPE, "name-x", "uid-x"))

    await gck.SandboxCallerKind(verifier).resolve_llm(_identity())

    assert env.lookups == [("name-x", "uid-x")]


async def test_verifier_deny_is_returned_unchanged(env: Env) -> None:
    deny = Deny(DenyReason.INVALID_CALLER, "not one of mine")
    verifier = FakeVerifier(deny)

    assert await _resolve(_identity(), verifier) is deny
    assert await gck.SandboxCallerKind(verifier).resolve_llm(_identity()) is deny
    assert env.lookups == []


async def test_feature_off_is_invalid_caller(env: Env, monkeypatch) -> None:
    monkeypatch.setattr(feature, "codeminions_enabled", lambda: False)
    _assert_deny(await _resolve(_identity()), DenyReason.INVALID_CALLER)
    assert env.lookups == []


async def test_resolve_hands_a_per_session_sink_and_hook(env: Env) -> None:
    from codemie.service.codeminions.gateway_approvals import SessionApprovalSink, SessionDecisionHook

    first = await _resolve(_identity())
    env.caller = _caller(session_id="s2")
    second = await _resolve(_identity())

    assert isinstance(first, CallerContext) and isinstance(second, CallerContext)
    assert isinstance(first.approval_sink, SessionApprovalSink)
    assert isinstance(first.decision_hook, SessionDecisionHook)
    assert (first.approval_sink.session_id, first.decision_hook.session_id) == ("s1", "s1")
    assert (second.approval_sink.session_id, second.decision_hook.session_id) == ("s2", "s2")


async def test_resolve_builds_the_decision_hook_with_the_caller_phase(env: Env) -> None:
    env.caller = _caller(phase=SessionPhase.SETUP)
    setup = await _resolve(_identity())
    env.caller = _caller(phase=SessionPhase.WORK)
    work = await _resolve(_identity())

    assert isinstance(setup, CallerContext) and isinstance(work, CallerContext)
    assert (setup.decision_hook.phase, work.decision_hook.phase) == ("setup", "work")


async def test_two_resolves_look_up_and_read_twice(env: Env) -> None:
    env.urls = {"c": "https://c.gitlab.example.com"}
    await _resolve(_identity())
    await _resolve(_identity())
    assert len(env.lookups) == 2
    assert env.snapshot_reads == 2


@pytest.mark.parametrize("lane", list(LaneName))
async def test_the_approval_sink_runs_on_the_lanes_executor(env: Env, lane: LaneName) -> None:
    env.urls = {"c": "https://c.gitlab.example.com"}
    fast_executor = object()
    kind = gck.SandboxCallerKind(FakeVerifier(), fast_executor=fast_executor)

    context = await kind.resolve(_identity(), lane=lane)

    assert isinstance(context, CallerContext)
    assert context.approval_sink._executor is (fast_executor if lane is LaneName.FAST else None)


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda: _caller(revoked=True), id="revoked"),
        pytest.param(lambda: _caller(state=SessionState.STOPPING), id="stopping"),
        pytest.param(lambda: _caller(state=SessionState.SUSPENDED), id="suspended"),
    ],
)
async def test_a_revoke_or_non_live_state_between_two_requests_revokes_the_second(env: Env, change) -> None:
    """AC8: nothing is cached; the second request reads the stopped session and is refused."""
    env.urls = {"c": "https://c.gitlab.example.com"}
    assert isinstance(await _resolve(_identity()), CallerContext)

    env.caller = change()

    _assert_revoked(await _resolve(_identity()))
    assert env.snapshot_reads == 2


# --- the fast lane: the same one read, on the lane's own executor ------------------------------------------------


@pytest.mark.parametrize("lane", list(LaneName))
async def test_only_a_fast_resolve_reads_on_the_fast_executor_and_reads_once(env: Env, lane: LaneName) -> None:
    env.urls = {"c": "https://c.gitlab.example.com"}
    fast_executor = object()
    kind = gck.SandboxCallerKind(FakeVerifier(), fast_executor=fast_executor)

    assert isinstance(await kind.resolve(_identity(), lane=lane), CallerContext)

    assert env.executors == [fast_executor if lane is LaneName.FAST else None]
    assert env.snapshot_reads == 1


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda: _caller(revoked=True), id="revoked"),
        pytest.param(lambda: _caller(state=SessionState.STOPPING), id="stopping"),
        pytest.param(lambda: _caller(state=SessionState.STOPPED), id="stopped"),
    ],
)
async def test_a_revoke_or_stop_is_revoked_on_the_next_fast_request(env: Env, change) -> None:
    """AC9: one read, no cache; the next fast-lane request reads the stopped session and is refused."""
    fast_executor = object()
    kind = gck.SandboxCallerKind(FakeVerifier(), fast_executor=fast_executor)
    assert isinstance(await kind.resolve(_identity(), lane=LaneName.FAST), CallerContext)

    env.caller = change()

    _assert_revoked(await kind.resolve(_identity(), lane=LaneName.FAST))
    assert env.executors == [fast_executor, fast_executor]
    assert env.snapshot_reads == 2


async def test_the_registered_kind_reads_fast_requests_on_the_executor_it_was_given(
    env: Env, configured_verifier: FakeVerifier
) -> None:
    fast_executor = object()
    kinds = CallerKinds()
    gck.register_sandbox_kind(kinds, fast_executor=fast_executor)

    await kinds.resolve(_identity(), lane=LaneName.FAST)
    await kinds.resolve(_identity())

    assert env.executors == [fast_executor, None]


# --- AC9: the same answers as before the one read ---------------------------------------------------------------


async def test_inactive_owner_is_revoked(env: Env) -> None:
    env.owner = None
    env.urls = {"c": "https://c.gitlab.example.com"}

    _assert_revoked(await _resolve(_identity()))


@pytest.mark.parametrize(
    ("row", "owner_projects"),
    [
        pytest.param({"user_id": "u2"}, ["p1"], id="other_users_user_setting"),
        pytest.param(
            {"user_id": "u2", "project_name": "p2", "setting_type": SettingType.PROJECT},
            ["p1", "p2"],
            id="other_project",
        ),
        pytest.param({"user_id": "u2", "setting_type": SettingType.PROJECT}, ["other"], id="failed_ability_read"),
    ],
)
async def test_out_of_scope_or_unreadable_setting_is_left_out(env: Env, monkeypatch, row, owner_projects) -> None:
    """AC9: such a setting is not allowed, so a request for it finds no integration (`no_integration`)."""
    env.owner = User(id="u1", username="u1", project_names=owner_projects)
    env.rows = {"c": _setting("c", url="https://c.gitlab.example.com", **row)}
    env.urls = {"d": "https://d.gitlab.example.com"}
    warnings: list[str] = []
    monkeypatch.setattr(gck.logger, "warning", warnings.append)

    ctx = await _resolve(_identity())

    assert isinstance(ctx, CallerContext)
    assert [i.setting_id for i in ctx.allowed_integrations] == ["d"]
    assert any("setting=c" in w for w in warnings)


async def test_project_setting_of_the_owner_project_is_allowed(env: Env) -> None:
    env.rows = {"c": _setting("c", url="https://c.gitlab.example.com", user_id="u2", setting_type=SettingType.PROJECT)}
    ctx = await _resolve(_identity())
    assert isinstance(ctx, CallerContext)
    assert [i.setting_id for i in ctx.allowed_integrations] == ["c"]


# --- AC7: a resolved PAT read decides and releases on the one read --------------------------------------------------


async def test_resolved_pat_read_opens_no_session_besides_the_one_read(env: Env, monkeypatch) -> None:
    class Encryption:
        def decrypt(self, data: str) -> str:
            return data.removeprefix("enc:")

    class Factory:
        def get_current_encryption_service(self):
            return Encryption()

    monkeypatch.setattr(releaser_module, "EncryptionFactory", Factory)
    monkeypatch.setattr(releaser_module, "get_session", _no_session, raising=False)
    row = _setting("c", url="https://c.gitlab.example.com")
    row.credential_values = [*row.credential_values, CredentialValues.model_construct(key="token", value="enc:value")]
    env.rows = {"c": row}

    ctx = await _resolve(_identity())
    assert isinstance(ctx, CallerContext)
    facts = CredentialFacts(method="GET", path="/g/r.git/info/refs")
    released = await CodeMieReleaser().release(ctx.principal, ctx.allowed_integrations[0].credential, facts)

    assert released == CredentialPlan.basic("oauth2", "value")
    assert env.snapshot_reads == 1
    assert env.loaded == []


# --- live_refusal: the one pure rule of both paths --------------------------------------------------------------


@pytest.mark.parametrize(
    ("caller", "user", "refused"),
    [
        pytest.param(_caller(), object(), False, id="live"),
        pytest.param(_caller(), None, True, id="no_user"),
        pytest.param(_caller(revoked=True), object(), True, id="revoked"),
        pytest.param(_caller(state=SessionState.STOPPED), object(), True, id="stopped"),
        pytest.param(_caller(state="hibernating"), object(), True, id="unknown_state"),
    ],
)
async def test_live_refusal(caller, user, refused: bool) -> None:
    result = gck.live_refusal(caller, user)
    if refused:
        assert isinstance(result, Deny) and result.reason == DenyReason.REVOKED
    else:
        assert result is None


@pytest.fixture
def configured_verifier(monkeypatch) -> FakeVerifier:
    verifier = FakeVerifier(header="x-sandbox-token", scheme="")
    monkeypatch.setattr(wiring, "sandbox_identity_verifier", lambda: verifier)
    return verifier


async def test_registers_when_4b_module_present(env: Env, configured_verifier: FakeVerifier) -> None:
    kinds = CallerKinds()
    assert gck.register_sandbox_kind(kinds) == ("x-sandbox-token", "")
    assert kinds.registered("sandbox")
    assert kinds.alerts_default == "sandbox"  # platform alerts without a caller kind are the sandbox's


async def test_registered_kind_uses_the_configured_verifier(env: Env, configured_verifier: FakeVerifier) -> None:
    kinds = CallerKinds()
    gck.register_sandbox_kind(kinds)
    identity = _identity()

    await kinds.resolve(identity)

    assert configured_verifier.seen == [identity]


async def test_does_not_register_without_a_verifier_for_the_configured_provider(env: Env, monkeypatch) -> None:
    monkeypatch.setattr(wiring, "sandbox_identity_verifier", lambda: None)
    kinds = CallerKinds()
    assert gck.register_sandbox_kind(kinds) is None
    assert not kinds.registered("sandbox")


def _setting(
    setting_id: str,
    *,
    url: Any = "https://x.example.com",
    values: Any = ...,
    ctype: CredentialTypes = CredentialTypes.GIT,
    **kw: Any,
) -> Settings:
    fields = {"user_id": "u1", "project_name": "p1", "setting_type": SettingType.USER, **kw}
    row = Settings(id=setting_id, credential_type=ctype, credential_values=[], **fields)
    # Assigned after construction: a legacy NULL list or a non-string url never passes model validation.
    row.credential_values = [CredentialValues.model_construct(key="url", value=url)] if values is ... else values
    return row


async def test_untyped_own_setting_and_null_or_non_string_urls_are_handled(env: Env) -> None:
    env.caller = _caller(setting_ids={"setup": (), "work": ("untyped", "null", "number")})
    env.rows = {
        "untyped": _setting("untyped", url="https://u.gitlab.example.com", setting_type=None),
        "null": _setting("null", values=None),
        "number": _setting("number", url=5),
    }
    ctx = await _resolve(_identity())
    assert isinstance(ctx, CallerContext)
    assert [i.setting_id for i in ctx.allowed_integrations] == ["untyped"]


async def test_integrations_path_loads_no_user_beside_the_one_read(env: Env) -> None:
    ctx = await _resolve(_identity())

    assert isinstance(ctx, CallerContext)
    assert env.loaded == []
    assert env.snapshot_reads == 1


async def test_dead_session_is_refused_before_any_user_read(env: Env) -> None:
    env.caller = _caller(revoked=True)

    _assert_revoked(await _resolve(_identity()))

    assert env.loaded == []


async def test_llm_caller_loads_the_user_once_and_skips_integrations(env: Env) -> None:
    caller = await gck.SandboxCallerKind(FakeVerifier()).resolve_llm(_identity())

    assert isinstance(caller, LlmCaller)
    assert caller.user is env.user
    assert caller.principal == Principal("u1", "p1")
    assert caller.attributes == ATTRIBUTES
    assert env.loaded == ["u1"]
    assert env.snapshot_reads == 0  # NG3: the LLM path keeps its own reads


async def test_llm_caller_carries_the_session_turn_id_as_its_request_id(env: Env) -> None:
    env.caller = _caller(turn_id="turn-7")

    caller = await gck.SandboxCallerKind(FakeVerifier()).resolve_llm(_identity())

    assert isinstance(caller, LlmCaller)
    assert caller.request_id == "turn-7"


async def test_llm_caller_of_a_session_without_a_turn_id_has_no_request_id(env: Env) -> None:
    env.caller = _caller(turn_id=None)

    caller = await gck.SandboxCallerKind(FakeVerifier()).resolve_llm(_identity())

    assert isinstance(caller, LlmCaller)
    assert caller.request_id is None


async def test_llm_caller_records_a_refusal_on_its_session(env: Env, monkeypatch) -> None:
    appended: list[tuple[str, dict]] = []

    async def append(session_id, payload, *, events=None):
        appended.append((session_id, dict(payload)))
        return True

    monkeypatch.setattr(gck, "append_llm_refused", append)
    caller = await gck.SandboxCallerKind(FakeVerifier()).resolve_llm(_identity())

    assert isinstance(caller, LlmCaller) and caller.refusal_sink is not None
    stored = await caller.refusal_sink({"reason": "budget_exceeded"})

    assert stored is True
    assert appended == [(env.caller.session_id, {"reason": "budget_exceeded"})]


async def test_llm_caller_refuses_a_missing_user_as_revoked(env: Env) -> None:
    env.user = None

    _assert_revoked(await gck.SandboxCallerKind(FakeVerifier()).resolve_llm(_identity()))


async def test_llm_caller_refuses_a_dead_session_before_any_user_read(env: Env) -> None:
    env.caller = _caller(revoked=True)

    _assert_revoked(await gck.SandboxCallerKind(FakeVerifier()).resolve_llm(_identity()))

    assert env.loaded == []


def test_sandbox_kind_is_an_llm_caller_resolver() -> None:
    assert isinstance(gck.SandboxCallerKind(FakeVerifier()), LlmCallerResolver)
