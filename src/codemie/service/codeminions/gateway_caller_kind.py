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


"""Sandbox caller kind for the integration gateway (slice 2a, spec item 7).

Resolves a verified caller identity to a `CallerContext` through the 4b session lookup. Which sandbox the identity is
comes from the configured provider's identity verifier, so nothing here names a provider. Lives here, never in the
gateway core. Logs carry session and setting ids and reasons only, never claims or tokens.

S1-23a: a resolved request reads the database once (`caller_snapshot_by_actor`); the refusal (`live_refusal`), the
owner (built from the read's rows) and the `IntegrationResolver` no-secret step (class choice, the project match and
`Ability` READ, the core Api) then run in memory, and each allowed integration carries its Api and a
`CredentialHandle` to its loaded row for the releaser. A setting the gateway never serves (Jira 3LO, GitHub App, Jira
Cloud without a username; `gateway_served`) is refused here, so it claims no address; the releaser refuses it again.
Nothing is cached. The LLM path keeps its
own reads (NG3) and shares `live_refusal`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from codemie.clients.postgres import get_async_session
from codemie.configs.logger import logger
from codemie.core.thread_context import ContextExecutor
from codemie.core.tool_confirmation_policy import ToolCallPolicy
from codemie.rest_api.models.codeminions import SessionPhase, SessionState
from codemie.rest_api.models.settings import Settings
from codemie.service.codeminions import feature
from codemie.service.integration_llm.caller import LlmCaller
from codemie.service.codeminions.gateway_approvals import SessionApprovalSink, SessionDecisionHook
from codemie.service.codeminions.sandbox.identity import SandboxIdentity, SandboxIdentityVerifier
from codemie.service.codeminions.sessions.events import append_llm_refused
from codemie.service.integration_credentials.resolver import IntegrationResolver
from codemie.service.integration_gateway.callers import (
    AllowedIntegration,
    CallerContext,
    CallerKinds,
    CallerRefusal,
    Principal,
)
from codemie.service.integration_gateway.lanes import LaneName
from codemie.service.integration_gateway.seams import CredentialHandle
from codemie.service.integration_gateway.types import Deny, DenyReason, VerifiedIdentity
from codemie.service.user.user_by_id_loader import aload_user_by_id
from codemie.service.codeminions.gateway_served import gateway_refusal
from codemie_integrations.values import Refusal

if TYPE_CHECKING:
    from codemie.rest_api.security.user import User

KIND = "sandbox"
# Setup always runs this fixed policy through the shared matrix, whatever the assistant has.
SETUP_POLICY = ToolCallPolicy.APPROVE_FOR_ME
# Allowlist: every other state (stopping, suspending, suspended, stopped, failed, any added later) is not live and
# gives revoked. RESUMING stays live: the sandbox is coming back up and its reconnect may need integration reads.
_LIVE_STATES = frozenset({SessionState.STARTING, SessionState.WORK, SessionState.RESUMING})


async def _load_user(user_id: str) -> Any:
    """The session owner as an active user (None when deactivated or unknown); loaded once for the LLM path."""
    async with get_async_session() as session:
        return (await aload_user_by_id(session, user_id)).user


_RESOLVER = IntegrationResolver()


def _allowed(
    session_id: str, ids: tuple[str, ...], rows: Mapping[str, Settings], principal: Principal, user: User
) -> tuple[AllowedIntegration, ...]:
    """The phase's settings the owner may use, in order, each as its core Api with a handle to its loaded row.

    In memory: the resolver's no-secret step (no decryption), then the `gateway_refusal` rule. A refused setting is
    skipped and logged by id and the refusal's cause (a fixed phrase, never a URL or a value).
    """
    allowed: list[AllowedIntegration] = []
    for setting_id in ids:
        resolved = _RESOLVER.resolve(setting_id, rows, principal, user)
        refusal = resolved if isinstance(resolved, Refusal) else gateway_refusal(resolved.api)
        if refusal is not None:
            logger.warning(
                f"Gateway sandbox caller: setting skipped, {refusal.reason}: session={session_id} setting={setting_id}"
            )
            continue
        api = resolved.api
        allowed.append(
            AllowedIntegration(setting_id, api, credential=CredentialHandle(setting_id, api, rows[setting_id]))
        )
    return tuple(allowed)


_REVOKED = "sandbox session is no longer active"


def _session_live(caller: Any) -> bool:
    return not caller.revoked and caller.state in _LIVE_STATES


def live_refusal(caller: Any, user: object | None) -> Deny | None:
    """The one revocation and user-status rule of both paths: a live session and an active owner, else revoked.

    Pure: `user` is the owner's active record (or a marker), None when the owner is inactive or unknown.
    """
    if _session_live(caller) and user is not None:
        return None
    return Deny(DenyReason.REVOKED, _REVOKED)


class SessionRefusalSink:
    """The LLM caller's refusal sink: one verified refusal becomes an `llm.refused` on the session."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id

    async def __call__(self, payload: Mapping[str, object]) -> bool:
        return await append_llm_refused(self.session_id, payload)


class SandboxCallerKind:
    """The sandbox `CallerKind` for E5 decisions and the `LlmCallerResolver` for gateway LLM calls (AR-11).

    `verifier` is the configured provider's: it says which sandbox a verified identity is. `fast_executor` is the fast
    lane's own: a fast-lane resolve reads on it, so it never waits behind the default executor's work.
    """

    def __init__(self, verifier: SandboxIdentityVerifier, *, fast_executor: ContextExecutor | None = None) -> None:
        self._verifier = verifier
        self._fast_executor = fast_executor

    async def resolve(
        self, identity: VerifiedIdentity, *, lane: LaneName = LaneName.INTEGRATION
    ) -> CallerContext | Deny | CallerRefusal:
        """One database read (`caller_snapshot_by_actor`), then everything in memory on its detached rows.

        Both lanes make the same read; the fast lane's runs on `fast_executor`, when set.
        """
        sandbox = _sandbox(self._verifier, identity)
        if isinstance(sandbox, Deny):
            return sandbox

        from codemie.service.codeminions.sessions.callers import caller_snapshot_by_actor

        executor = self._fast_executor if lane is LaneName.FAST else None
        snapshot = await caller_snapshot_by_actor(sandbox.name, sandbox.uid, executor=executor)
        if snapshot is None:
            return Deny(DenyReason.INVALID_CALLER, "unknown sandbox")
        caller = snapshot.caller
        principal, attributes = _who(caller, sandbox)
        refused = _refused(caller, principal, attributes, snapshot.user)
        if refused is not None:
            return refused
        # Deduplicated as save and start check them: one setting twice would tie at one address and deny its host.
        ids = tuple(dict.fromkeys(caller.setting_ids.get(caller.phase.value, ())))
        in_setup = caller.phase == SessionPhase.SETUP
        return CallerContext(
            principal=principal,
            allowed_integrations=_allowed(caller.session_id, ids, snapshot.settings, principal, snapshot.user),
            approval_sink=SessionApprovalSink(caller.session_id, executor=executor),
            tool_call_policy=SETUP_POLICY if in_setup else caller.tool_call_policy,
            approval_available=not in_setup,  # nobody can approve in setup: a must-ask answer is denied
            decision_hook=SessionDecisionHook(caller.session_id, caller.phase.value),
            attributes=attributes,
            public_host_groups=tuple(dict.fromkeys(caller.public_hosts.get(caller.phase.value, ()))),
        )

    async def resolve_llm(self, identity: VerifiedIdentity) -> LlmCaller | Deny | CallerRefusal:
        live = await _live_caller(self._verifier, identity, _load_user)
        if not isinstance(live, _Live):
            return live
        return LlmCaller(
            principal=live.principal,
            user=live.user,
            attributes=live.attributes,
            refusal_sink=SessionRefusalSink(live.caller.session_id),
            request_id=live.caller.turn_id,
        )


@dataclass(frozen=True)
class _Live:
    caller: Any
    principal: Principal
    attributes: dict[str, str]
    user: Any


def _sandbox(verifier: SandboxIdentityVerifier, identity: VerifiedIdentity) -> SandboxIdentity | Deny:
    """Which sandbox the verified identity is, by the configured provider's verifier; a Deny when the kind is off."""
    if not feature.codeminions_enabled_fresh():
        return Deny(DenyReason.INVALID_CALLER, "caller kind unavailable")
    return verifier.identify(identity)


def _who(caller: Any, sandbox: SandboxIdentity) -> tuple[Principal, dict[str, str]]:
    attributes = {
        "session": caller.session_id,
        "sandbox_provider": sandbox.provider,
        "sandbox_scope": sandbox.scope,
        "sandbox_name": sandbox.name,
    }
    return Principal(caller.user_id, caller.project), attributes


def _refused(
    caller: Any, principal: Principal, attributes: dict[str, str], user: object | None
) -> CallerRefusal | None:
    deny = live_refusal(caller, user)
    if deny is None:
        return None
    logger.info(f"Gateway sandbox caller refused: session={caller.session_id} reason=revoked")
    return CallerRefusal(deny, principal, attributes)


async def _live_caller(
    verifier: SandboxIdentityVerifier,
    identity: VerifiedIdentity,
    user_status: Callable[[str], Awaitable[object | None]],
) -> _Live | Deny | CallerRefusal:
    """The LLM path's caller (NG3: it keeps its own reads): `live_refusal` on the session and the loaded owner.

    `user_status` answers the owner's active record and None when the owner is inactive or unknown; it is not called
    for a session that is not live.
    """
    sandbox = _sandbox(verifier, identity)
    if isinstance(sandbox, Deny):
        return sandbox

    from codemie.service.codeminions.sessions.callers import caller_by_actor

    caller = await caller_by_actor(sandbox.name, sandbox.uid)
    if caller is None:
        return Deny(DenyReason.INVALID_CALLER, "unknown sandbox")
    principal, attributes = _who(caller, sandbox)
    user = await user_status(caller.user_id) if _session_live(caller) else None
    refused = _refused(caller, principal, attributes, user)
    if refused is not None:
        return refused
    return _Live(caller, principal, attributes, user)


def register_sandbox_kind(
    kinds: CallerKinds, *, fast_executor: ContextExecutor | None = None
) -> tuple[str, str] | None:
    """Register the sandbox kind with the configured provider's identity verifier and the fast lane's executor.

    Returns where the caller token travels, `(token_header, token_scheme)`, when registered; None (nothing registered)
    when the configured provider has no identity verifier.
    """
    from codemie.service.codeminions import wiring

    verifier = wiring.sandbox_identity_verifier()
    if verifier is None:
        logger.error("Gateway sandbox caller kind not registered: the configured provider has no identity verifier")
        return None
    kind = SandboxCallerKind(verifier, fast_executor=fast_executor)
    kinds.register(KIND, kind, alerts_default=True)  # the platform forwarder's alerts
    return verifier.token_header, verifier.token_scheme
