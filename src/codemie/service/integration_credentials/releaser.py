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

"""`CodeMieReleaser`: the CodeMie credential releaser behind the gateway's `CredentialReleaser` seam.

The releaser reads no database (S1-23a): it releases from the `CredentialHandle` the caller kind built on its one read
of the request, after it applied the scope rule, the principal's user and `Ability` READ to the same rows. Nothing is
cached, so a stop or revoke applies on the next request. Access is not re-checked.

The release is the `IntegrationResolver` credential step, run on the releaser's own bounded thread pool:
1. the handle's loaded row gives the no-secret Api again (`resolve_row`), whose class and `upstream()` must equal the
   handle's Api, the one the caller was allowed; a Jira 3LO setting is refused here, before any secret or
   `TokenSource` call;
2. `credential_kinds()` must be `{"Authorization"}`, checked before any decrypt;
3. the row is rebuilt with its stored values decrypted (`resolve_row_decrypted`); the Api class and `upstream()` must
   equal the handle's Api again;
4. `credential()` on the decrypted instance, with the request facts the gateway handed over, gives the plan, which
   must hold `Authorization` only.
The releaser reads no config field: all of that goes through the Api. `ConsentRequired` is returned as is (the
gateway answers `consent_required`). Every refusal (a core `Refusal`) is `Deny(no_integration)` with one text, so the
answer never says which check failed; an error raised by a decrypt or a `TokenSource` read is `Deny(internal)`.
Blocking work never runs on the loop's default executor, so a release stalled past its cancellation cannot starve
unrelated `asyncio.to_thread` users. Logs carry setting ids, cause codes and error type names only.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Final

from codemie.configs.logger import logger
from codemie.enterprise.loader import has_mcp_auth
from codemie.rest_api.models.settings import Settings
from codemie.service.encryption.encryption_factory import EncryptionFactory
from codemie.service.integration_credentials.resolver import IntegrationResolver
from codemie.service.integration_credentials.token_source import PortTokenSource
from codemie.service.integration_gateway.callers import Principal
from codemie.service.integration_gateway.seams import CredentialHandle
from codemie.service.integration_gateway.types import Deny, DenyReason
from codemie_integrations.api import IntegrationApi
from codemie_integrations.apis import JiraApi
from codemie_integrations.token_source import TokenSource
from codemie_integrations.values import ConsentRequired, CredentialFacts, CredentialPlan, Refusal

_NO_INTEGRATION = "no usable integration credential"
_INTERNAL = "credential release failed"
RELEASE_THREAD_PREFIX = "integration-gateway-release"
DEFAULT_MAX_WORKERS = 8

_AUTHORIZATION: Final = "Authorization"
_KINDS: Final = frozenset({_AUTHORIZATION})


def tms_refresh_mode(cfg: Any) -> str:
    """The single-flight the TMS refreshes an expired token under, from the settings the enterprise wiring reads.

    `redis` (a Redis lock across pods), `cas` (compare-and-swap) or `unavailable` (no enterprise package, or the TMS is
    disabled and no refresh happens at all).
    """
    if not has_mcp_auth() or not getattr(cfg, "MCP_AUTH_TMS_ENABLED", False):
        return "unavailable"
    return "redis" if getattr(cfg, "MCP_AUTH_TMS_REDIS_LOCK_ENABLED", True) else "cas"


def _same_api(api: IntegrationApi, allowed: IntegrationApi) -> bool:
    """Whether `api` is still the Api the caller was allowed: the same class at the same `upstream()`."""
    return type(api) is type(allowed) and api.upstream() == allowed.upstream()


def _decrypt(stored: str) -> str:
    """Decrypt into a local value; the row is never changed. Blocking."""
    return EncryptionFactory().get_current_encryption_service().decrypt(stored)


@dataclass(frozen=True)
class _Failed:
    """A raised error on the credential step: the cause code and the error (logged by type name only)."""

    cause: str
    error: BaseException


def _refused(setting_id: str, cause: str) -> Deny:
    logger.info(f"Gateway credential release refused: setting={setting_id} cause={cause}")
    return Deny(DenyReason.NO_INTEGRATION, _NO_INTEGRATION)


def _failed(setting_id: str, cause: str, error: BaseException) -> Deny:
    logger.error(
        f"Gateway credential release failed: setting={setting_id} cause={cause} error_type={type(error).__name__}"
    )
    return Deny(DenyReason.INTERNAL, _INTERNAL)


class CodeMieReleaser:
    def __init__(
        self,
        max_workers: int = DEFAULT_MAX_WORKERS,
        token_source: TokenSource | None = None,
        resolver: IntegrationResolver | None = None,
    ) -> None:
        self.max_workers = max_workers
        self._token_source = token_source or PortTokenSource()
        self._resolver = resolver or IntegrationResolver()
        # Threads start lazily; a stalled call holds one of these slots, never one of the default executor's.
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix=RELEASE_THREAD_PREFIX)

    async def _off_loop[T](self, call: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """`asyncio.to_thread` on the releaser's own pool: the caller's context variables travel with the call."""
        bound = functools.partial(contextvars.copy_context().run, call, *args, **kwargs)
        return await asyncio.get_running_loop().run_in_executor(self._executor, bound)

    async def release(
        self, principal: Principal, handle: CredentialHandle, facts: CredentialFacts
    ) -> CredentialPlan | ConsentRequired | Deny:
        setting_id = handle.setting_id
        try:
            outcome = await self._off_loop(self._credential_step, principal, handle, facts)
        # an unexpected error is an internal deny, logged by type name only
        except Exception as e:  # noqa: BLE001
            return _failed(setting_id, "credential_step", e)
        if isinstance(outcome, _Failed):
            return _failed(setting_id, outcome.cause, outcome.error)
        if isinstance(outcome, str):
            return _refused(setting_id, outcome)
        if isinstance(outcome, ConsentRequired):
            logger.info(f"Gateway credential release needs consent: setting={setting_id}")
        return outcome

    def _credential_step(  # noqa: PLR0911  # one early return per distinct outcome
        self, principal: Principal, handle: CredentialHandle, facts: CredentialFacts
    ) -> CredentialPlan | ConsentRequired | _Failed | str:
        """The `IntegrationResolver` credential step on the handle's loaded row. Blocking; a cause code on refusal."""
        setting_id, row = handle.setting_id, handle.material
        if not isinstance(row, Settings):
            return "missing_setting"
        resolved = self._resolver.resolve_row(setting_id, row, principal.user_id)
        if isinstance(resolved, Refusal):
            return "unresolvable"
        api = resolved.api
        if not _same_api(api, handle.api):
            return "api_changed"
        if isinstance(api, JiraApi) and api.oauth:
            return "jira_3lo"
        if api.credential_kinds() != _KINDS:
            return "credential_kinds"
        try:
            decrypted = self._resolver.resolve_row_decrypted(setting_id, row, _decrypt, principal.user_id)
        except Exception as e:  # noqa: BLE001 - logged by type name only: the message may hold the value
            return _Failed("decrypt", e)
        if isinstance(decrypted, Refusal):
            return "undecryptable_config"
        if not _same_api(decrypted.api, handle.api):
            return "api_changed"
        try:
            plan = decrypted.api.credential(facts, self._token_source)
        except Exception as e:  # noqa: BLE001 - logged by type name only: the message may hold a value
            return _Failed("credential", e)
        if isinstance(plan, ConsentRequired):
            return plan
        if isinstance(plan, Refusal):
            return "credential_refused"
        return plan if plan.kinds() == _KINDS else "credential_plan"
