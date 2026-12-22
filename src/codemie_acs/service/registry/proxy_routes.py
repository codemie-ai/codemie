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

from http import HTTPMethod
from typing import Final

from codemie.configs.config import Config
from codemie.configs.logger import logger
from codemie_acs.service.registry.entries import RouteLink
from codemie_acs.service.registry.operations import operation_key

DEFAULT_PROXY_METHODS: Final = (HTTPMethod.POST,)


def _endpoint_routes(endpoint: object) -> list[tuple[HTTPMethod, str]]:
    if not isinstance(endpoint, dict):
        return []
    path = endpoint.get("path")
    methods = endpoint.get("methods", DEFAULT_PROXY_METHODS)
    if not isinstance(path, str) or not path or not isinstance(methods, list | tuple):
        return []
    if not all(isinstance(method, str) for method in methods):
        return []
    if not path.startswith("/"):
        logger.warning(f"acs_proxy_route_skipped: path={path!r}, cause=no leading slash, domain=acs")
        return []
    return [(HTTPMethod(method.upper()), path) for method in methods if method.upper() in HTTPMethod.__members__]


def lite_llm_proxy_routes(cfg: Config) -> tuple[tuple[HTTPMethod, str], ...]:
    routes = (route for endpoint in cfg.LITE_LLM_PROXY_ENDPOINTS for route in _endpoint_routes(endpoint))
    return tuple(dict.fromkeys(routes))


def proxy_route_links(cfg: Config, host_links: tuple[RouteLink, ...]) -> tuple[RouteLink, ...]:
    host_routes = {(link.method, link.path) for link in host_links}
    invoke = (operation_key("llm-proxy.invoke"),)
    return tuple(
        RouteLink(method, path, invoke)
        for method, path in lite_llm_proxy_routes(cfg)
        if (method, path) not in host_routes
    )
