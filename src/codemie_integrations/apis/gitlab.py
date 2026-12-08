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

"""``GitLabApi``: the REST API at ``api/v4/**`` and git smart HTTP, on the one origin of the config.

Paths are absolute paths at the origin (``/gl/api/v4/projects``); the Api strips the config's base path and matches the
rest, anchored: ``api/v4/**`` is ``api``, then ``**/info/refs``, ``**/git-upload-pack`` and ``**/git-receive-pack``
are ``git`` (``*`` stays in one segment, ``**`` crosses them, every other character is literal, so ``%2F`` is text).
A safe method is a read; on a git path the shared smart-HTTP rule makes an upload-pack POST a read and a receive-pack
POST a push; everything else is a write. The credential is the PAT, or the user's OAuth token from ``TokenSource``:
``Bearer`` on an API path, ``Basic`` with the git username on a git path.
"""

from __future__ import annotations

import re
from typing import Final

from codemie_integrations.config import GitlabConfig
from codemie_integrations.rules.git_http import git_username, smart_http_operation
from codemie_integrations.rules.http_methods import http_method_is_safe
from codemie_integrations.token_source import TokenSource
from codemie_integrations.values import (
    ApiRequest,
    ConsentRequired,
    CredentialFacts,
    CredentialNeeds,
    CredentialPlan,
    Operation,
    Origin,
    Refusal,
    Route,
    Upstream,
    parse_base_url,
    require_secret,
)

OAUTH_PROVIDER: Final = "gitlab"
_OAUTH_AUTH_TYPE: Final = "oauth"

# The gateway catalogue's GitLab globs, in order (the first match wins): `**` is `.*`, the rest literal.
_ROUTES: Final[tuple[tuple[re.Pattern[str], Route], ...]] = (
    (re.compile(r"api/v4/.*", re.DOTALL), "api"),
    (re.compile(r".*/(?:info/refs|git-upload-pack|git-receive-pack)", re.DOTALL), "git"),
)
_NEEDS: Final = CredentialNeeds(path=True)
_KINDS: Final = frozenset({"Authorization"})


class GitLabApi:
    """The GitLab Api of one ``GitlabConfig``; ``token_name`` is the PAT's name, the git username when set."""

    def __init__(self, config: GitlabConfig, *, token_name: str | None = None) -> None:
        parsed = parse_base_url(config.url)
        if isinstance(parsed, Refusal):
            raise ValueError("GitLabApi needs a config with a valid url; build it through the registry")
        self._config = config
        self._token_name = token_name
        self._upstream = Upstream(primary=parsed[0], base_path=parsed[1])

    def upstream(self) -> Upstream:
        return self._upstream

    def route(self, origin: Origin, path: str) -> Route | None:
        if origin != self._upstream.primary:
            return None
        return self._route_of(path)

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
        if facts.path is None:
            return Refusal("request path is required")
        route = self._route_of(facts.path)
        if route is None:
            return Refusal("request path is not served")
        if self._config.auth_type == _OAUTH_AUTH_TYPE:
            secret = self._oauth_token(tokens)
            username = git_username(None)
        else:
            secret = require_secret(self._config.token, "token")
            username = git_username(self._token_name)
        if isinstance(secret, Refusal | ConsentRequired):
            return secret
        return CredentialPlan.bearer(secret) if route == "api" else CredentialPlan.basic(username, secret)

    def _oauth_token(self, tokens: TokenSource) -> str | ConsentRequired | Refusal:
        integration_id = self._config.integration_id
        if not integration_id:
            return Refusal("oauth integration id is missing")
        token = tokens.access_token(
            provider=OAUTH_PROVIDER, integration_id=integration_id, user_id=self._config.acting_user_id
        )
        if isinstance(token, ConsentRequired):
            return token
        return require_secret(token, "access token")

    def _route_of(self, path: str) -> Route | None:
        """The route of an absolute path under the base path, or None when no glob serves it."""
        prefix = f"{self._upstream.base_path}/"
        if not path.startswith(prefix):
            return None
        rest = path[len(prefix) :]
        return next((route for pattern, route in _ROUTES if pattern.fullmatch(rest)), None)
