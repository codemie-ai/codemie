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

"""Caller kinds: a stub kind answers the gateway's questions through the registry; integration selection; seams."""

from __future__ import annotations

import inspect
from dataclasses import dataclass

import pytest

from codemie.service.integration_gateway.callers import (
    AllowedIntegration,
    CallerContext,
    CallerKinds,
    CallerRefusal,
    Principal,
)
from codemie.core.tool_confirmation_policy import ToolCallPolicy
from codemie.service.integration_gateway.seams import (
    AuditCaller,
    AuditRecord,
    AuditSink,
    CallerVerifier,
    CredentialHandle,
    CredentialReleaser,
)
from codemie.service.integration_gateway.types import Deny, DenyReason, VerifiedIdentity
from codemie_integrations.values import CredentialFacts, CredentialPlan, Origin
from tests.codemie.service.integration_gateway.integrations import gitlab

KIND = "test-kind"
SINK = object()


def _identity(sub: str = "s1", kind: str = KIND) -> VerifiedIdentity:
    return VerifiedIdentity(kind=kind, iss="iss", sub=sub, aud=("gw",), exp=1)


class StubKind:
    def __init__(self, integrations: tuple[AllowedIntegration, ...] = ()) -> None:
        self.integrations = integrations

    async def resolve(self, identity: VerifiedIdentity, *, lane):
        if identity.sub == "revoked":
            return Deny(DenyReason.REVOKED, "revoked")
        return CallerContext(
            Principal("u1", "p1"), self.integrations, SINK, tool_call_policy=ToolCallPolicy.AUTO_APPROVE
        )


@pytest.mark.asyncio
async def test_registry_resolves_through_stub_kind():
    kinds = CallerKinds()
    kinds.register(KIND, StubKind())
    ctx = await kinds.resolve(_identity())
    assert isinstance(ctx, CallerContext)
    assert ctx.principal == Principal("u1", "p1")
    assert ctx.tool_call_policy is ToolCallPolicy.AUTO_APPROVE
    assert ctx.approval_available is True
    assert ctx.approval_sink is SINK
    assert ctx.allowed_integrations == ()


@pytest.mark.asyncio
async def test_revoked_identity_denied():
    kinds = CallerKinds()
    kinds.register(KIND, StubKind())
    result = await kinds.resolve(_identity("revoked"))
    assert isinstance(result, Deny) and result.reason is DenyReason.REVOKED


@pytest.mark.asyncio
async def test_unregistered_kind_is_invalid_caller():
    result = await CallerKinds().resolve(_identity(kind="other"))
    assert isinstance(result, Deny) and result.reason is DenyReason.INVALID_CALLER


def test_reregistering_kind_raises():
    kinds = CallerKinds()
    kinds.register(KIND, StubKind())
    with pytest.raises(ValueError):
        kinds.register(KIND, StubKind())


def test_caller_context_carries_the_policy_and_the_writes_flag_and_defaults_to_asking():
    from codemie.service.integration_gateway import callers

    assert not hasattr(callers, "WriteMode")
    ctx = CallerContext(Principal("u1"), (), SINK)
    assert ctx.tool_call_policy is ToolCallPolicy.ASK_FOR_APPROVAL
    assert ctx.approval_available is True
    setup = CallerContext(
        Principal("u1"), (), SINK, tool_call_policy=ToolCallPolicy.AUTO_APPROVE, approval_available=False
    )
    assert (setup.tool_call_policy, setup.approval_available) == (ToolCallPolicy.AUTO_APPROVE, False)


def _ctx(*integrations: AllowedIntegration) -> CallerContext:
    return CallerContext(Principal("u1"), tuple(integrations), SINK, approval_available=False)


def test_callers_module_has_no_selection_by_setting_id():
    """NG8: an integration is selected by address (`candidates.match`), never by setting id."""
    from codemie.service.integration_gateway import callers

    assert not hasattr(callers, "select_integration")


def test_allowed_integration_has_no_legacy_host_field():
    assert "host" not in AllowedIntegration.__dataclass_fields__


def test_allowed_integration_carries_the_setting_id_and_its_core_api_only():
    """The origin fields, the type name and the lead base are gone: the Api answers its origins and routes."""
    assert list(AllowedIntegration.__dataclass_fields__) == ["setting_id", "api", "credential"]
    integration = gitlab("a", "https://git.example")
    assert integration.api.upstream().primary == Origin("https", "git.example")


def test_the_temporary_legacy_type_helper_is_gone():
    from codemie.service.integration_gateway import callers

    assert not hasattr(callers, "legacy_type")


@pytest.mark.asyncio
async def test_seams_are_protocols_a_stub_satisfies():
    @dataclass
    class Stub:
        async def verify(self, token: str) -> VerifiedIdentity | Deny:
            return _identity()

        async def release(self, principal, handle, facts) -> CredentialPlan | Deny:
            return CredentialPlan.bearer(handle.setting_id)

        async def record(self, records, *, strict, deadline) -> None:
            return None

    stub = Stub()
    verifier: CallerVerifier = stub
    releaser: CredentialReleaser = stub
    sink: AuditSink = stub
    assert await verifier.verify("t") == _identity()
    handle = CredentialHandle("s", gitlab("s", "https://git.example").api, object())
    facts = CredentialFacts(method="GET", path="/api/v4/projects")
    assert await releaser.release(Principal("u"), handle, facts) == CredentialPlan.bearer("s")
    caller = AuditCaller("k", "iss", "sub", Principal("u"), {})
    record = AuditRecord(
        id="1",
        time="t",
        source="gw",
        caller=caller,
        method="GET",
        url="u",
        route="r",
        request_id=None,
        trace_id=None,
        decision="allow",
    )
    assert await sink.record([record], strict=True, deadline=0.0) is None


def test_registered_is_false_until_register():
    kinds = CallerKinds()
    assert kinds.registered("x") is False
    kinds.register("x", StubKind())
    assert kinds.registered("x") is True


def test_alerts_default_is_the_kind_registered_for_it():
    kinds = CallerKinds()
    assert kinds.alerts_default is None
    kinds.register("x", StubKind())
    kinds.register("y", StubKind(), alerts_default=True)
    assert kinds.alerts_default == "y"
    with pytest.raises(ValueError):
        kinds.register("z", StubKind(), alerts_default=True)


def test_every_seam_method_is_a_coroutine():
    from codemie.service.integration_gateway.approvals import ApprovalClaim, ApprovalSink
    from codemie.service.integration_gateway.callers import CallerKind
    from codemie.service.integration_gateway.seams import DecisionHook

    methods = [
        CallerVerifier.verify,
        CredentialReleaser.release,
        AuditSink.record,
        ApprovalSink.find_or_create,
        ApprovalSink.claim,
        ApprovalClaim.commit,
        ApprovalClaim.rollback,
        DecisionHook.decided,
        CallerKind.resolve,
        CallerKinds.resolve,
    ]
    for method in methods:
        assert inspect.iscoroutinefunction(method), method
        assert ("deadline" in inspect.signature(method).parameters) is (method is AuditSink.record), method


@pytest.mark.asyncio
async def test_registry_passes_a_caller_refusal_through():
    refusal = CallerRefusal(Deny(DenyReason.REVOKED, "revoked"), Principal("u1"), {"session": "s1"})

    class Refusing:
        async def resolve(self, identity, *, lane):
            return refusal

    kinds = CallerKinds()
    kinds.register(KIND, Refusing())
    assert await kinds.resolve(_identity()) is refusal


def test_caller_context_attributes_default_to_empty():
    assert _ctx().attributes == {}


def test_caller_context_hook_defaults_to_none():
    assert _ctx().decision_hook is None


def test_core_holds_no_llm_vocabulary():
    """AR-11: the LLM path resolves its caller outside the core."""
    import dataclasses

    import codemie.service.integration_gateway.callers as callers

    assert not hasattr(callers, "CallPurpose")
    assert "user" not in {f.name for f in dataclasses.fields(CallerContext)}


def test_implementation_returns_the_registered_kind():
    kinds = CallerKinds()
    impl = StubKind()
    kinds.register(KIND, impl)
    assert kinds.implementation(KIND) is impl
    assert kinds.implementation("other") is None
