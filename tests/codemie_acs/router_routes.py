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

import importlib
import re
from collections.abc import Collection, Iterable, Iterator, Mapping
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock

from fastapi import APIRouter, FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute

import codemie.rest_api.routers as host_routers
import codemie_acs.rest_api.routers as acs_routers
from codemie.enterprise.mcp_auth import router as mcp_auth_module
from codemie.rest_api.routers import integration_gateway_alerts, integration_gateway_authz, integration_gateway_llm
from codemie.rest_api.security.authentication import authenticate
from codemie_acs.rest_api.security import Authorized, Gate, anonymous_context
from codemie_acs.rest_api.streams import AcsForm
from codemie_acs.service import facade
from codemie_acs.service.registry import object_operation_verb, registration_for
from codemie_acs.service.registry.entries import OperationKey

proxy_module = importlib.import_module("codemie.enterprise.litellm.proxy_router")

RouteKey = tuple[str, str]
ROUTER_PACKAGES = (host_routers, acs_routers)
MCP_AUTH_ROUTERS = ("router", "enabled_router", "cimd_router", "enabled_cimd_router")


def _module_names(package: ModuleType) -> Iterator[str]:
    root = Path(package.__path__[0])
    for path in sorted(root.rglob("*.py")):
        parts = path.relative_to(root).with_suffix("").parts
        if "__pycache__" not in parts:
            yield ".".join((package.__name__, *(parts[:-1] if parts[-1] == "__init__" else parts)))


def _package_prefix(package_name: str) -> str:
    package_router = getattr(importlib.import_module(package_name), "router", None)
    return package_router.prefix if isinstance(package_router, APIRouter) else ""


def _module_routers(root: ModuleType, module_name: str) -> Iterator[tuple[APIRouter, str]]:
    module = importlib.import_module(module_name)
    parent = module_name.rsplit(".", 1)[0]
    if hasattr(module, "__path__") and module_name != root.__name__:
        return
    prefix = "" if module_name == root.__name__ else _package_prefix(parent)
    for value in vars(module).values():
        if isinstance(value, APIRouter) and value is not proxy_module.proxy_router:
            yield value, prefix


def _factory_routers() -> Iterator[tuple[APIRouter, str]]:
    yield integration_gateway_alerts.make_alerts_router(MagicMock(), MagicMock()), integration_gateway_alerts.__name__
    yield integration_gateway_authz.make_authz_router(MagicMock(), MagicMock()), integration_gateway_authz.__name__
    yield integration_gateway_llm.make_llm_router(MagicMock(), MagicMock()), integration_gateway_llm.__name__
    for name in MCP_AUTH_ROUTERS:
        yield getattr(mcp_auth_module, name), mcp_auth_module.__name__
    proxy = APIRouter()
    proxy_module.add_proxy_routes(proxy, MagicMock())
    yield proxy, proxy_module.__name__


def _package_routers() -> Iterator[tuple[APIRouter, str, str]]:
    for package in ROUTER_PACKAGES:
        for module_name in _module_names(package):
            for router, prefix in _module_routers(package, module_name):
                yield router, prefix, module_name


def acs_area_routers() -> list[tuple[APIRouter, str]]:
    return [
        (router, prefix)
        for router, prefix, module_name in _package_routers()
        if module_name.startswith(f"{acs_routers.__name__}.")
    ]


def _forms_of(dependant: Dependant) -> Iterator[Authorized | Gate]:
    for dependency in dependant.dependencies:
        if isinstance(dependency.call, Authorized | Gate):
            yield dependency.call
        yield from _forms_of(dependency)


def _scanned_routers() -> list[tuple[APIRouter, str]]:
    return [
        *((router, prefix) for router, prefix, _ in _package_routers()),
        *((r, "") for r, _ in _factory_routers()),
    ]


def scanned_routes(routers: Iterable[tuple[APIRouter, str]] | None = None) -> Iterator[tuple[str, APIRoute]]:
    for router, prefix in _scanned_routers() if routers is None else routers:
        for route in router.routes:
            if isinstance(route, APIRoute):
                yield prefix, route


def route_forms(routers: Iterable[tuple[APIRouter, str]] | None = None) -> list[tuple[str, str, Authorized | Gate]]:
    forms: list[tuple[str, str, Authorized | Gate]] = []
    for prefix, route in scanned_routes(routers):
        for form in _forms_of(route.dependant):
            forms.extend((method, prefix + route.path, form) for method in sorted(route.methods))
    return forms


def _holds_acs_form(dependant: Dependant) -> bool:
    return any(
        isinstance(dependency.call, AcsForm) or _holds_acs_form(dependency) for dependency in dependant.dependencies
    )


def formless_routes(
    routers: Iterable[tuple[APIRouter, str]] | None = None, exempt: Collection[RouteKey] = ()
) -> list[str]:
    return [
        f"{method} {prefix + route.path}"
        for prefix, route in scanned_routes(routers)
        if not _holds_acs_form(route.dependant)
        for method in sorted(route.methods)
        if (method, prefix + route.path) not in exempt
    ]


def unscanned_forms(app: FastAPI, scanned: Iterable[tuple[str, str, Authorized | Gate]] | None = None) -> list[str]:
    known = set(route_forms() if scanned is None else scanned)
    return [
        f"{method} {path}"
        for method, path, form in route_forms([(app.router, "")])
        if (method, path, form) not in known
    ]


def form_problems(
    method: str,
    path: str,
    form: Authorized | Gate,
    links: Mapping[RouteKey, tuple[OperationKey, ...]],
) -> list[str]:
    site = f"{method} {path}"
    if isinstance(form, Gate):
        return [] if facade.gate_operation(form.permission) is not None else [f"{site}: no gate for {form.permission}"]
    registration = registration_for(form.model)
    if registration is None:
        return [f"{site}: no registration for {form.model.__name__}"]
    type_key = registration.type.value
    problems: list[str] = []
    if object_operation_verb(type_key, form.operation) is None:
        problems.append(f"{site}: {form.operation} is not an object operation of the type {type_key}")
    id_parameter = form.id_parameter()
    if id_parameter is None or not re.search(r"\{" + re.escape(id_parameter) + r"(:[^}]*)?\}", path):
        problems.append(f"{site}: missing path parameter {{{id_parameter}}}")
    refs = links.get((method, path))
    if refs and (form.operation, registration.type) not in refs:
        problems.append(
            f"{site}: operation not among the route's links, {form.operation} vs {[name for name, _ in refs]}"
        )
    return problems


def _calls_of(dependant: Dependant) -> Iterator[object]:
    for dependency in dependant.dependencies:
        yield dependency.call
        yield from _calls_of(dependency)


def identity_problems(route: APIRoute, prefix: str = "") -> list[str]:
    calls = list(_calls_of(route.dependant))
    if not (any(call is anonymous_context for call in calls) and any(call is authenticate for call in calls)):
        return []
    return [
        f"{method} {prefix}{route.path}: holds both anonymous_context and authenticate"
        for method in sorted(route.methods)
    ]
