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

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Annotated, NoReturn

from fastapi import Depends, Request
from fastapi.dependencies.models import Dependant
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute, APIWebSocketRoute

from codemie.configs.logger import logger
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie_acs.service import facade
from codemie_acs.service.codes import refuse
from codemie_acs.service.context import get_request_context, make_anonymous_context, set_request_context
from codemie_acs.service.decision import Governed, ListAccess, ObjectDecision, ObjectTarget, Target
from codemie_acs.service.errors import AcsError, raise_check_failed
from codemie_acs.service.registry import is_anonymous_permission, registration_for
from codemie_acs.service.registry.entries import TypeRuleEntry

_STREAMS_ATTRIBUTE = "_acs_streams"


class AcsForm:
    stream: bool = False


@dataclass(frozen=True)
class Authorized(AcsForm):
    model: Governed
    operation: str
    not_found: Callable[[str], NoReturn]
    denied: Callable[[], NoReturn]
    id_param: str | None = field(default=None, kw_only=True)
    stream: bool = field(default=False, kw_only=True)

    def id_parameter(self) -> str | None:
        return self._id_parameter(registration_for(self.model))

    def _id_parameter(self, registration: TypeRuleEntry | None) -> str | None:
        if self.id_param is not None:
            return self.id_param
        return None if registration is None else registration.id_param

    def __call__(
        self,
        request: Request,
        _user: Annotated[User, Depends(authenticate)],
    ) -> ObjectDecision:
        site = request.scope["route"].path
        registration = registration_for(self.model)
        if registration is None:
            raise_check_failed(site, "model has no registration")
        id_parameter = self._id_parameter(registration)
        object_id = None if id_parameter is None else request.path_params.get(id_parameter)
        if object_id is None:
            raise_check_failed(site, "no object id in the path")
        context = get_request_context()
        decision = facade.check(
            context,
            self.operation,
            Target(registration.type, object_id, registration.id_column.name),
            site,
            model=self.model,
        )
        if not decision.allowed:
            refuse(decision, ObjectTarget(self.model, object_id), self.not_found, self.denied, site=site)
        return decision


@dataclass(frozen=True)
class Visible(AcsForm):
    model: Governed
    operation: str
    unless: Callable[[Request], bool] | None = field(default=None, kw_only=True)

    def __call__(
        self,
        request: Request,
        _user: Annotated[User, Depends(authenticate)],
    ) -> ListAccess | None:
        if self.unless is not None and self.unless(request):
            return None
        return facade.visible(get_request_context(), self.operation, request.scope["route"].path, model=self.model)


@dataclass(frozen=True)
class Gate(AcsForm):
    permission: str
    denied: Callable[[], NoReturn] | None = None
    stream: bool = field(default=False, kw_only=True)

    def __post_init__(self) -> None:
        identity = anonymous_context if is_anonymous_permission(self.permission) else authenticate
        parameters = [
            inspect.Parameter("request", inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=Request),
            inspect.Parameter(
                "_identity",
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                annotation=Annotated[User | None, Depends(identity)],
            ),
        ]
        object.__setattr__(self, "__signature__", inspect.Signature(parameters, return_annotation=ObjectDecision))

    def __call__(self, request: Request, _identity: User | None = None) -> ObjectDecision:
        site = request.scope["route"].path
        decision = facade.gate_decision(get_request_context(), self.permission, site)
        if not decision.allowed:
            refuse(decision, None, None, self.denied, site=site)
        return decision


async def anonymous_context(request: Request) -> None:  # NOSONAR(S7503)
    set_request_context(
        make_anonymous_context(
            getattr(request.state, "uuid", None),
            stream=route_streams(request.scope.get("route")),
        )
    )


def _dependant_streams(dependant: Dependant) -> bool:
    return any(
        (isinstance(dependency.call, AcsForm) and dependency.call.stream) or _dependant_streams(dependency)
        for dependency in dependant.dependencies
    )


def route_streams(route: APIRoute | APIWebSocketRoute | None) -> bool:
    if route is None:
        return False
    try:
        cached = getattr(route, _STREAMS_ATTRIBUTE, None)
        if cached is not None:
            return cached is True
        streams = _dependant_streams(route.dependant)
        setattr(route, _STREAMS_ATTRIBUTE, streams)
        return streams
    except Exception:
        logger.error(f"acs_stream_scan_failed: route={getattr(route, 'path', None)}, domain=acs", exc_info=True)
        return False


def acs_error_handler(_request: Request, exc: AcsError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.code,
        content={"error": {"message": exc.message, "details": exc.details, "help": exc.help}},
    )
