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

"""``GitHubApi``: git smart HTTP at the web origin and the REST API at the API origin (github.com or GHE Server).

``upstream()`` keeps the gateway's derivation: the primary is the config URL's origin and base path (the web origin),
and the ``api`` extra is ``github_api_origin`` of that URL (``api.github.com``, ``<host>/api/v3`` on GHE Server, or
``api.<host>`` on ``*.ghe.com``).

Routing: at the web origin, under the config's base path, only the git globs serve (``**/info/refs``,
``**/git-upload-pack``, ``**/git-receive-pack``); at the API origin, under the API base path, the rest is matched as
``api/<rest>`` against the git globs first and then ``api/**``. Two more extras keep what the GitHub tool always
reached outside the REST base: on github.com the ``uploads`` origin (``uploads.github.com``, release asset uploads,
every path ``api``), and on GHE Server the ``api_root`` base ``/api`` on the API origin, which serves ``graphql`` and
``uploads/**`` as ``api`` (github.com's GraphQL is ``/graphql`` at the API origin already). When several bases hold a
path (GHE Server shares the host), the longer base path wins, as the gateway's longest-prefix match does.
``classify()`` and ``credential()`` see no origin: they take the route a path has at any origin, longer base path
first.

A safe method is a read; on a git path the shared smart-HTTP rule makes an upload-pack POST a read and a receive-pack
POST a push; everything else is a write. A GraphQL POST is a write too: the core sees no body, so it cannot tell a
query from a mutation. A PAT is ``Bearer`` on an API path and ``Basic`` with the git username on a
git path. A GitHub App setting is routed and classified, but ``credential()`` refuses it with ``github_app`` (its
token is minted per call from the app key); the tool adapter falls back to minting on that reason.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

from codemie_integrations.config import GithubConfig
from codemie_integrations.rules.git_http import git_username, smart_http_operation
from codemie_integrations.rules.github_urls import github_api_origin
from codemie_integrations.rules.http_methods import http_method_is_safe
from codemie_integrations.token_source import TokenSource
from codemie_integrations.values import (
    ApiRequest,
    ConsentRequired,
    CredentialFacts,
    CredentialNeeds,
    CredentialPlan,
    ExtraOrigin,
    Operation,
    Origin,
    Refusal,
    Route,
    Upstream,
    parse_base_url,
    require_secret,
)

API_EXTRA: Final = "api"
UPLOADS_EXTRA: Final = "uploads"
API_ROOT_EXTRA: Final = "api_root"
GITHUB_APP_REFUSAL: Final = "github_app"
"""The ``credential()`` refusal reason of a GitHub App setting; the tool adapter falls back to minting on it."""

_API_LEAD: Final = f"{API_EXTRA}/"
# The gateway catalogue's GitHub globs, in order (the first match wins): `**` is `.*`, the rest literal.
_GIT_ROUTES: Final[tuple[tuple[re.Pattern[str], Route], ...]] = (
    (re.compile(r".*/(?:info/refs|git-upload-pack|git-receive-pack)", re.DOTALL), "git"),
)
_ALL_ROUTES: Final = (*_GIT_ROUTES, (re.compile(r"api/.*", re.DOTALL), "api"))
_API_ROOT_ROUTES: Final[tuple[tuple[re.Pattern[str], Route], ...]] = (
    (re.compile(r"graphql|uploads/.+", re.DOTALL), "api"),
)
_UPLOADS_ROUTES: Final[tuple[tuple[re.Pattern[str], Route], ...]] = ((re.compile(r".+", re.DOTALL), "api"),)
_GITHUB_API_URL: Final = "https://api.github.com"
_GITHUB_UPLOADS: Final = Origin("https", "uploads.github.com")
_GHE_REST_BASE: Final = "/api/v3"
_NEEDS: Final = CredentialNeeds(path=True)
_KINDS: Final = frozenset({"Authorization"})


@dataclass(frozen=True)
class _Base:
    """One base the Api serves: its routes match the rest under the base path, after ``lead`` (``api/`` at the API
    base, so the catalogue's ``api/**`` glob reads as written)."""

    origin: Origin
    base_path: str
    routes: tuple[tuple[re.Pattern[str], Route], ...]
    lead: str = ""

    def route_of(self, path: str) -> Route | None:
        prefix = f"{self.base_path}/"
        if not path.startswith(prefix):
            return None
        rest = f"{self.lead}{path[len(prefix) :]}"
        return next((route for pattern, route in self.routes if pattern.fullmatch(rest)), None)


class GitHubApi:
    """The GitHub Api of one ``GithubConfig``; ``token_name`` is the PAT's name, the git username when set."""

    def __init__(self, config: GithubConfig, *, token_name: str | None = None) -> None:
        parsed = parse_base_url(config.url)
        api_parsed = parse_base_url(github_api_origin(config.url))
        if isinstance(parsed, Refusal) or isinstance(api_parsed, Refusal):
            raise ValueError("GitHubApi needs a config with a valid url; build it through the registry")
        self._config = config
        self._token_name = token_name
        api_origin, api_base = api_parsed
        extras = [ExtraOrigin(API_EXTRA, api_origin, api_base)]
        bases = [_Base(parsed[0], parsed[1], _GIT_ROUTES), _Base(api_origin, api_base, _ALL_ROUTES, _API_LEAD)]
        if api_origin.url() == _GITHUB_API_URL and not api_base:
            extras.append(ExtraOrigin(UPLOADS_EXTRA, _GITHUB_UPLOADS, ""))
            bases.append(_Base(_GITHUB_UPLOADS, "", _UPLOADS_ROUTES))
        elif api_base.endswith(_GHE_REST_BASE):
            root = api_base.removesuffix(_GHE_REST_BASE) + "/api"
            extras.append(ExtraOrigin(API_ROOT_EXTRA, api_origin, root))
            bases.append(_Base(api_origin, root, _API_ROOT_ROUTES))
        self._upstream = Upstream(primary=parsed[0], base_path=parsed[1], extras=tuple(extras))
        # Longest base path first, as the gateway's longest-prefix match; the sort is stable, so web before API.
        self._bases = tuple(sorted(bases, key=lambda base: len(base.base_path), reverse=True))

    @property
    def github_app(self) -> bool:
        """A GitHub App setting, which ``credential()`` refuses with ``github_app``."""
        return self._config.is_github_app

    def upstream(self) -> Upstream:
        return self._upstream

    def route(self, origin: Origin, path: str) -> Route | None:
        return self._route_of(path, origin)

    def classify(self, req: ApiRequest) -> Operation:
        if http_method_is_safe(req.method):
            return Operation("read")
        if self._route_of(req.path) == "git":
            verdict = smart_http_operation(req.method, req.path)
            if verdict == "read":
                return Operation("read")
            if verdict == "write":
                return Operation("push")
        return Operation("write")

    def credential_needs(self) -> CredentialNeeds:
        return _NEEDS

    def credential_kinds(self) -> frozenset[str]:
        return _KINDS

    def credential(self, facts: CredentialFacts, tokens: TokenSource) -> CredentialPlan | ConsentRequired | Refusal:
        del tokens  # a PAT needs no token source, and a GitHub App is not served here
        if facts.path is None:
            return Refusal("request path is required")
        route = self._route_of(facts.path)
        if route is None:
            return Refusal("request path is not served")
        if self.github_app:
            return Refusal(GITHUB_APP_REFUSAL)
        secret = require_secret(self._config.token, "token")
        if isinstance(secret, Refusal):
            return secret
        if route == "api":
            return CredentialPlan.bearer(secret)
        return CredentialPlan.basic(git_username(self._token_name), secret)

    def _route_of(self, path: str, origin: Origin | None = None) -> Route | None:
        """The route of an absolute path at ``origin`` (any origin when None), longer base path first."""
        bases = (base for base in self._bases if origin is None or base.origin == origin)
        return next((route for base in bases if (route := base.route_of(path)) is not None), None)
