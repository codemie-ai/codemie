# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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


import asyncio
import json
from enum import StrEnum

from codemie_tools.base.models import CredentialTypes
from fastapi import Request, status
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from codemie.clients.postgres import get_async_session, get_session
from codemie.configs import logger
from codemie.core.ability import Ability, Action
from codemie.core.exceptions import ExtendedHTTPException
from codemie.repository.application_repository import application_repository
from codemie.rest_api.models.settings import ProjectSetting, Settings
from codemie.rest_api.security.user import User
from codemie.service.activity.activity_models import (
    ActivityDomain,
    ActivityEntityType,
    ActivityEventCreate,
    IntegrationEvent,
)
from codemie.service.activity.activity_repository import activity_event_repository
from codemie.service.internal_requests.base import (
    ControlPlaneRequestVerifier,
    InternalRequestServiceBase,
    VerifiedControlPlaneRequest,
)
from codemie.service.internal_requests.encryption import SealBinding, SealedFields
from codemie.service.settings.settings import SettingsService
from codemie.service.settings.settings_index_service import SettingsIndexService
from codemie.service.user.user_by_id_loader import aload_user_by_id

control_plane_verifier = ControlPlaneRequestVerifier()


class InvalidResolveRequestError(ExtendedHTTPException):
    def __init__(self, error: ValidationError) -> None:
        fields = "; ".join(f"{'.'.join(str(part) for part in e['loc'])}: {e['msg']}" for e in error.errors())
        super().__init__(code=status.HTTP_422_UNPROCESSABLE_ENTITY, message="Invalid request", details=fields)


class IntegrationResolveError(ExtendedHTTPException):
    """A resolve that was refused or failed; `event_type` is the activity event that records it."""

    event_type: str

    def __init__(self, code: int, message: str, details: str | dict | None = None, expected: bool = False) -> None:
        super().__init__(code=code, message=message, details=details, expected=expected)


class IntegrationAccessDeniedError(IntegrationResolveError):
    """The principal may not read the integrations: `details` names why, in a fixed code that quotes no value."""

    event_type = IntegrationEvent.DENIED
    reason: str = "no_integration_access"

    def __init__(self) -> None:
        super().__init__(status.HTTP_403_FORBIDDEN, "Access denied", self.reason)


class UnknownPrincipalError(IntegrationAccessDeniedError):
    """The user the caller acts for does not exist or is deactivated."""

    reason = "principal_inactive"


class ProjectAccessDeniedError(IntegrationAccessDeniedError):
    """The project does not exist or the principal cannot see it: one answer for both, so a name cannot be probed."""

    reason = "no_project_access"


class IntegrationResolveFailedError(IntegrationResolveError):
    event_type = IntegrationEvent.FAILED

    def __init__(self) -> None:
        super().__init__(status.HTTP_500_INTERNAL_SERVER_ERROR, "The integration could not be resolved")


class ResolveUnavailableError(IntegrationResolveError):
    event_type = IntegrationEvent.FAILED

    def __init__(self) -> None:
        super().__init__(status.HTTP_503_SERVICE_UNAVAILABLE, "Service temporarily unavailable", expected=True)


class AuditUnavailableError(ResolveUnavailableError):
    """The record of a release could not be stored, so nothing is released."""


class CallerRun(BaseModel):
    id: str = Field(min_length=1, max_length=128)
    kind: str | None = Field(default=None, max_length=64)


class PrincipalKind(StrEnum):
    """Whose credential made the Control Plane name the principal.

    `user` and `creator` are people: the principal reads only what CodeMie lets them read. `project` and `service` are
    CodeMie service tokens an operator configured on the Control Plane: a project's token (CP_CODEMIE_TOKEN_<PROJECT>)
    or the deployment's one with sign-in off (CP_CODEMIE_TOKEN). Those runs act for the deployment, not for a person."""

    USER = "user"
    CREATOR = "creator"
    PROJECT = "project"
    SERVICE = "service"


class ActingAs(BaseModel):
    """Signed with the body, as every body field is (the signature covers its SHA-256)."""

    kind: PrincipalKind = PrincipalKind.USER
    # the CodeMie project the token belongs to: required for `project`, ignored otherwise
    project: str | None = Field(default=None, min_length=1, max_length=255)

    @model_validator(mode="after")
    def _project_token_names_its_project(self) -> "ActingAs":
        if self.kind == PrincipalKind.PROJECT and not self.project:
            raise ValueError("a project token names its project")
        return self


class ResolveRequest(BaseModel):
    project: str = Field(min_length=1, max_length=255)
    credential_type: CredentialTypes
    run: CallerRun
    # an older Control Plane sends none: its principal is checked as a person's
    acting_as: ActingAs = Field(default_factory=ActingAs)


class ResolvedIntegration(BaseModel):
    """The answer: what names the integration in clear, its credential fields sealed for the calling application."""

    setting_id: str
    alias: str | None
    credential_type: str
    project: str
    public_fields: dict[str, str]
    sealed_fields: SealedFields


class SignedResolveCall(BaseModel):
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    application: VerifiedControlPlaneRequest
    request: ResolveRequest


class InternalIntegrationsService(InternalRequestServiceBase):
    """List and seal the project integrations the run principal can read, for a signed Control Plane call."""

    async def run(self, request: Request) -> list[ResolvedIntegration]:
        key_path = control_plane_verifier.key_path(request.headers, self.origin)
        raw = await self._read_body(request)
        verified = control_plane_verifier.verify(key_path, request.headers, request.method, raw)
        try:
            call = SignedResolveCall(application=verified, request=ResolveRequest.model_validate_json(raw))
        except ValidationError as exc:
            raise InvalidResolveRequestError(exc) from None
        return await self.resolve(call)

    async def resolve(self, call: SignedResolveCall) -> list[ResolvedIntegration]:
        """Return the readable integrations and audit each release."""
        principal: User | None = None
        try:
            principal = await self._load_principal(call.application.principal_id)
            resolved = await asyncio.to_thread(self._resolve_for, principal, call)
        except IntegrationResolveError as refusal:
            await self._record(call, refusal.event_type, principal=principal)
            raise
        except Exception as exc:
            logger.error(f"integration resolve failed cause={type(exc).__name__}")
            await self._record(call, IntegrationEvent.FAILED, principal=principal)
            raise IntegrationResolveFailedError from None
        if resolved:
            await self._record(call, IntegrationEvent.RELEASED, principal=principal, resolved=resolved)
        else:
            await self._record(call, IntegrationEvent.NOT_FOUND, principal=principal)
        return resolved

    @staticmethod
    async def _load_principal(principal_id: str) -> User:
        """The active user the call acts for; an unknown or deactivated id is never replaced by a stand-in."""
        try:
            async with get_async_session() as session:
                lookup = await aload_user_by_id(session, principal_id)
        except Exception as exc:
            logger.error(f"integration resolve: principal lookup failed cause={type(exc).__name__}")
            raise ResolveUnavailableError from None
        if lookup.user is None:
            raise UnknownPrincipalError
        return lookup.user

    def _resolve_for(self, principal: User, call: SignedResolveCall) -> list[ResolvedIntegration]:
        """Blocking: the integrations of the type the principal can read are decrypted and sealed (KMS calls).
        A visible project with none answers an empty list; stored ones the principal cannot read are refused."""
        request = call.request
        exempt = self._acts_for_the_deployment(request)
        if exempt is None or not (
            self._project_exists(request.project) if exempt else self._can_see_project(principal, request.project)
        ):
            raise ProjectAccessDeniedError
        stored = Settings.get_by_project_names([request.project], credential_type=request.credential_type)
        if not stored:
            return []
        ability = Ability(principal)
        readable = [
            setting
            for setting in stored
            if (exempt or ability.can(Action.READ, ProjectSetting(setting)))
            and not SettingsService.is_budget_integration_hidden_from(setting, principal)
        ]
        if not readable:
            raise IntegrationAccessDeniedError
        return [self._seal(setting, call) for setting in readable]

    @staticmethod
    def _acts_for_the_deployment(request: ResolveRequest) -> bool | None:
        """True when the run acts on a service token, so the principal's own project rights are not asked; None when a
        project token asks for another project than its own.

        Trust: only the Control Plane holds the signing key, and the kind travels in the signed body, so nobody but the
        Control Plane can claim it. It is trusted to say which token it used, as it is trusted with the principal; the
        tokens are an operator's configuration, not a person's sign-in. What EPMCDME-18571 closed is a person (a run's
        starter or a schedule's creator) reading a project they are not in, and those runs still get every check.
        A project's token is good for that project alone."""
        acting = request.acting_as
        if acting.kind == PrincipalKind.SERVICE:
            return True
        if acting.kind == PrincipalKind.PROJECT:
            return True if acting.project == request.project else None
        return False

    @staticmethod
    def _project_exists(name: str) -> bool:
        with get_session() as session:
            return application_repository.get_active_by_name(session, name) is not None

    @staticmethod
    def _can_see_project(principal: User, name: str) -> bool:
        """The lookup ignores case, so only the exact name counts: settings are stored under it."""
        with get_session() as session:
            project = application_repository.get_visible_project(session, name, principal.id, principal.is_admin)
        return project is not None and project.name == name

    @staticmethod
    def _seal(setting: Settings, call: SignedResolveCall) -> ResolvedIntegration:
        force_all = setting.credential_type == CredentialTypes.ENVIRONMENT_VARS
        encrypted_values = [field.model_copy(deep=True) for field in setting.credential_values]
        values = SettingsIndexService._decrypt_fields(encrypted_values, force_all=force_all)
        plaintext = json.dumps({c.key: c.value for c in values}, separators=(",", ":")).encode("utf-8")
        binding = SealBinding(
            nonce=call.application.nonce,
            principal=call.application.principal_id,
            project=call.request.project,
            credential_type=call.request.credential_type.value,
            setting_id=setting.id,
            alias=setting.alias,
        )
        return ResolvedIntegration(
            setting_id=setting.id,
            alias=setting.alias,
            credential_type=setting.credential_type.value,
            project=setting.project_name,
            public_fields={},
            sealed_fields=call.application.crypto.seal(plaintext, binding),
        )

    async def _record(
        self,
        call: SignedResolveCall,
        event_type: str,
        *,
        principal: User | None = None,
        resolved: list[ResolvedIntegration] | None = None,
    ) -> None:
        """Audit a release before returning it, and record refusals on a best-effort basis."""
        try:
            async with get_async_session() as session:
                insert = (
                    activity_event_repository.async_insert_strict
                    if resolved is not None
                    else activity_event_repository.async_insert
                )
                for item in resolved if resolved is not None else (None,):
                    await insert(self._event(call, event_type, principal, item), session)
                await session.commit()
        except Exception as exc:
            logger.error(f"integration resolve: event not stored cause={type(exc).__name__}")
            if resolved is not None:
                raise AuditUnavailableError from None
        logger.info(
            f"integration resolve event={event_type} application={call.application.application_name!r} "
            f"principal={call.application.principal_id!r} project={call.request.project!r} "
            f"credential_type={call.request.credential_type.value!r} run_id={call.request.run.id!r}"
        )

    @staticmethod
    def _event(
        call: SignedResolveCall, event_type: str, principal: User | None, resolved: ResolvedIntegration | None
    ) -> ActivityEventCreate:
        request = call.request
        return ActivityEventCreate(
            domain=ActivityDomain.INTERNAL_INTEGRATIONS,
            event_type=event_type,
            entity_type=ActivityEntityType.INTERNAL_INTEGRATIONS if resolved else None,
            entity_id=resolved.setting_id if resolved else None,
            entity_label=resolved.alias if resolved else None,
            project_name=request.project,
            # an unknown principal has no email, which the model requires with an actor: its id stays in attributes
            actor_id=principal.id if principal else None,
            actor_email=principal.email if principal else None,
            actor_display_name=(principal.name or None) if principal else None,
            attributes={
                "principal": call.application.principal_id,
                "application": call.application.application_name,
                "project": request.project,
                "credential_type": request.credential_type.value,
                "run_id": request.run.id,
                "run_kind": request.run.kind,
                "principal_kind": request.acting_as.kind.value,
                "principal_project": request.acting_as.project,
            },
        )
