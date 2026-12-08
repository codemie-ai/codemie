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

"""``JiraApi``: the REST API at ``rest/**`` on the one origin of the config, Server/DC or Cloud.

Paths are absolute paths at the origin (``/jira/rest/api/2/search``); the Api strips the config's base path and serves
``rest/**`` as ``api``. A safe method is a read. A POST is a read only on the exact canonical search path
``rest/api/(<digits>|latest)/search`` or ``.../search/jql``: a dot segment, a percent-escape, ``;``, ``//`` or a
trailing slash never matches, so it stays a write. Everything else is a write.

Server/DC sends the PAT as ``Bearer``; Cloud sends ``Basic`` with the stored username and the API token, and is
refused without a username. A 3LO (OAuth) setting is classified, but ``credential()`` refuses it without asking the
``TokenSource``: its API lives at the Atlassian API origin, not the config's, and phase 1 does not serve it.
"""

from __future__ import annotations

import re
from typing import Final

from codemie_integrations.config import JiraConfig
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

_OAUTH_AUTH_TYPE: Final = "oauth"
_REST: Final = re.compile(r"rest/.*", re.DOTALL)
_SEARCH: Final = re.compile(r"rest/api/(?:\d+|latest)/search(?:/jql)?")
_NEEDS: Final = CredentialNeeds(path=True)
_KINDS: Final = frozenset({"Authorization"})


class JiraApi:
    """The Jira Api of one ``JiraConfig``: ``cloud`` picks Basic over Bearer, ``oauth`` marks a 3LO setting."""

    def __init__(self, config: JiraConfig) -> None:
        parsed = parse_base_url(config.url)
        if isinstance(parsed, Refusal):
            raise ValueError("JiraApi needs a config with a valid url; build it through the registry")
        self._config = config
        self._upstream = Upstream(primary=parsed[0], base_path=parsed[1])

    @property
    def cloud(self) -> bool:
        """Jira Cloud (``jira-cloud``, Basic) rather than Server/DC (``jira``, Bearer)."""
        return bool(self._config.cloud)

    @property
    def oauth(self) -> bool:
        """An Atlassian 3LO setting, which ``credential()`` refuses."""
        return self._config.auth_type == _OAUTH_AUTH_TYPE

    @property
    def username_missing(self) -> bool:
        """A Jira Cloud setting without a username, which ``credential()`` refuses."""
        username = self._config.username
        return self.cloud and (username is None or not username.strip())

    def upstream(self) -> Upstream:
        return self._upstream

    def route(self, origin: Origin, path: str) -> Route | None:
        if origin != self._upstream.primary:
            return None
        return "api" if self._rest_of(path) is not None else None

    def classify(self, req: ApiRequest) -> Operation:
        if http_method_is_safe(req.method):
            return Operation("read")
        rest = self._rest_of(req.path)
        if req.method == "POST" and rest is not None and _SEARCH.fullmatch(rest):
            return Operation("read")
        return Operation("write")

    def credential_needs(self) -> CredentialNeeds:
        return _NEEDS

    def credential_kinds(self) -> frozenset[str]:
        return _KINDS

    def credential(self, facts: CredentialFacts, tokens: TokenSource) -> CredentialPlan | ConsentRequired | Refusal:  # noqa: PLR0911 - flat guard clauses read better than a lookup
        del tokens  # 3LO is not served here, and a PAT needs no token source
        if facts.path is None:
            return Refusal("request path is required")
        if self._rest_of(facts.path) is None:
            return Refusal("request path is not served")
        if self.oauth:
            return Refusal("jira oauth setting is not served")
        if not self.cloud:
            secret = require_secret(self._config.token, "token")
            return secret if isinstance(secret, Refusal) else CredentialPlan.bearer(secret)
        if self.username_missing:
            return Refusal("jira cloud username is missing")
        username = self._config.username or ""
        if ":" in username:
            return Refusal("jira cloud username cannot be delivered")
        secret = require_secret(self._config.token, "token")
        return secret if isinstance(secret, Refusal) else CredentialPlan.basic(username, secret)

    def _rest_of(self, path: str) -> str | None:
        """The path under the base path when ``rest/**`` serves it, else None."""
        prefix = f"{self._upstream.base_path}/"
        if not path.startswith(prefix):
            return None
        rest = path[len(prefix) :]
        return rest if _REST.fullmatch(rest) else None
