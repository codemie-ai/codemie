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

from codemie_tools.base.models import CredentialTypes
from fastapi import Request, status
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from codemie.clients.postgres import get_async_session, get_session
from codemie.configs import logger
from codemie.core.exceptions import ExtendedHTTPException
from codemie.repository.application_repository import application_repository
from codemie.rest_api.models.settings import Settings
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


class IntegrationNotFoundError(IntegrationResolveError):
    event_type = IntegrationEvent.NOT_FOUND

    def __init__(self) -> None:
        super().__init__(status.HTTP_404_NOT_FOUND, "No integration matches the request", "no_integration_match")


class UnknownPrincipalError(IntegrationResolveError):
    """The user the caller acts for does not exist or is deactivated."""

    event_type = IntegrationEvent.DENIED

    def __init__(self) -> None:
        super().__init__(status.HTTP_403_FORBIDDEN, "Access denied")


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


class ResolveRequest(BaseModel):
    project: str = Field(min_length=1, max_length=255)
    credential_type: CredentialTypes
    run: CallerRun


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
    """List and seal a project's integrations for a signed Control Plane call: the Control Plane reads them all."""

    async def run(self, request: Request) -> list[ResolvedIntegration]:
        key_path = control_plane_verifier.key_path(request.headers, self.origin)
        raw = await self._read_body(request)
        verified = control_plane_verifier.verify(key_path, request.headers, request.method, request.url.path, raw)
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
            resolved = await asyncio.to_thread(self._resolve_for, call)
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

    def _resolve_for(self, call: SignedResolveCall) -> list[ResolvedIntegration]:
        """Blocking: every stored integration of the type in the project is read, decrypted and sealed (KMS calls).
        A project with none answers an empty list; one that does not exist is not found."""
        request = call.request
        stored = Settings.get_by_project_names([request.project], credential_type=request.credential_type)
        if not stored and not self._project_exists(request.project):
            raise IntegrationNotFoundError
        return [self._seal(setting, call) for setting in stored]

    @staticmethod
    def _project_exists(name: str) -> bool:
        with get_session() as session:
            return application_repository.get_active_by_name(session, name) is not None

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
            },
        )
