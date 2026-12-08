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

"""The Jira tool's side of the integration core: the request target, its safety and the credential values.

A PAT setting's Api is built from its configured URL: an absolute URL is accepted only on that origin, without
userinfo and under its base path, and a relative one is relative to the configured URL. A 3LO setting sends its
requests to ``https://api.atlassian.com/ex/jira/<cloud id>``, so it is exempt from the origin check (the tool keeps
its own URL handling at execution) but not from classification: the core classifies its request path with an Api at
the Atlassian API origin, an absolute URL's path read under its ``/ex/jira/<cloud id>`` lead when it has one.
"""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlsplit

from langchain_core.tools import ToolException

from codemie_integrations.api import IntegrationApi
from codemie_integrations.rules.http_methods import http_method_is_safe
from codemie_integrations.registry import api_for
from codemie_integrations.values import (
    ConsentRequired,
    CredentialFacts,
    CredentialPlan,
    Origin,
    Refusal,
    request_path_allowed,
)
from codemie_tools.core.project_management.jira.models import JiraConfig

OAUTH_AUTH_TYPE: Final = "oauth"
_ATLASSIAN_API: Final = "https://api.atlassian.com"
_OAUTH_LEAD: Final = re.compile(r"/ex/jira/[^/]+(?=/)")
_ABSOLUTE: Final = ("http://", "https://")
_NOT_PLAIN_PATH: Final = "Jira tool: URL rejected, its path must not contain dot segments, ';' or escaped separators."


@dataclass(frozen=True)
class Target:
    """A request target: its absolute path at the origin (for the core) and the path the Jira client is given."""

    path: str
    client_path: str
    query: str


class NoTokens:
    """The core's ``TokenSource`` for a PAT setting, which needs none; 3LO keeps ``JiraOAuthTokenManager``."""

    def access_token(self, *, provider: str, integration_id: str, user_id: str) -> ConsentRequired:  # noqa: ARG002 - signature fixed by the protocol or callback
        return ConsentRequired(provider, integration_id)


def is_oauth(config: JiraConfig) -> bool:
    return config.auth_type == OAUTH_AUTH_TYPE


def core_api(config: JiraConfig) -> IntegrationApi | Refusal:
    """The core Api of the setting: at its configured URL, or for 3LO at the Atlassian API origin (classify only)."""
    if is_oauth(config):
        return api_for(config.model_copy(update={"url": _ATLASSIAN_API}))
    return api_for(config)


def resolve_target(api: IntegrationApi, raw_url: str) -> Target | str:
    """Resolve the model's URL against the configured Jira URL of a PAT setting; a message for a refused URL."""
    raw = raw_url.strip()
    base = api.upstream().base_path
    if not raw.lower().startswith(_ABSOLUTE):
        return _relative_target(base, raw)
    return _absolute_target(api, base, raw)


def _absolute_target(api: IntegrationApi, base: str, raw: str) -> Target | str:
    """An absolute URL on one of the Api's origins, with a plain path under the base; a message when refused."""
    try:
        parts = urlsplit(raw)
        origin = Origin(parts.scheme, parts.hostname or "", parts.port)
    except ValueError:
        return "Jira tool: absolute URL rejected, it cannot be parsed."
    if "@" in parts.netloc:
        return "Jira tool: absolute URL rejected, it must not carry userinfo."
    if origin not in api.upstream().origins():
        return (
            f"Jira tool: absolute URL rejected, origin {origin.url()} does not match the configured "
            f"Jira origin {api.upstream().primary.url()}. Use a relative URL."
        )
    if not request_path_allowed(parts.path):
        return _NOT_PLAIN_PATH
    if not parts.path.startswith(f"{base}/"):
        return "Jira tool: absolute URL rejected, its path is outside the configured Jira URL."
    client_path = parts.path[len(base) :] + (f"?{parts.query}" if parts.query else "")
    return Target(parts.path, client_path, parts.query)


def _relative_target(base: str, raw: str) -> Target | str:
    """A relative URL under the configured base: its path is checked, then rebuilt with the original query."""
    path_part, _, query = raw.partition("?")
    if not request_path_allowed(path_part):
        return _NOT_PLAIN_PATH
    client_path = f"/{path_part.lstrip('/')}" + (f"?{query}" if query else "")
    return Target(f"{base}/{path_part.lstrip('/')}", client_path, query)


def _oauth_target(raw_url: str) -> Target | str:
    """The 3LO request path as the core reads it: no origin check, an absolute URL's path without its cloud lead."""
    raw = raw_url.strip()
    if not raw.lower().startswith(_ABSOLUTE):
        path_part, _, query = raw.partition("?")
        return Target(f"/{path_part.lstrip('/')}", raw_url, query)
    try:
        parts = urlsplit(raw)
    except ValueError:
        return "Jira tool: absolute URL rejected, it cannot be parsed."
    lead = _OAUTH_LEAD.match(parts.path)
    return Target(parts.path[lead.end() :] if lead else parts.path, raw_url, parts.query)


def is_safe(config: JiraConfig, args: dict) -> bool:
    """Whether the call is safe: a GET, HEAD or OPTIONS, as on main, on a URL and config the core can read.

    The path is not looked at (a POST search or a `git-upload-pack` POST needs confirmation); the core's path-aware
    `classify` serves the integration gateway only."""
    method = str(args.get("method") or "").strip().upper()
    api = core_api(config)
    if isinstance(api, Refusal) or not method:
        return False
    raw_url = str(args.get("relative_url") or "")
    target = _oauth_target(raw_url) if is_oauth(config) else resolve_target(api, raw_url)
    if isinstance(target, str):
        return False
    return http_method_is_safe(method)


def checked_url(config: JiraConfig, relative_url: str) -> str:
    """The URL to send: refuses an absolute URL on a foreign origin (a PAT setting; 3LO keeps its handling)."""
    if is_oauth(config):
        return relative_url
    api = core_api(config)
    if isinstance(api, Refusal):
        raise ToolException(f"Jira tool: the configuration is not usable: {api.reason}.")
    target = resolve_target(api, str(relative_url))
    if isinstance(target, str):
        raise ToolException(target)
    return target.client_path


def credential_values(api: IntegrationApi) -> tuple[str | None, str]:
    """The (username, secret) the credential plan proves: Server sends the PAT as Bearer, Cloud username and token as
    Basic. The ``atlassian`` client keeps building the header itself from those values, so the transport is
    unchanged."""
    plan = api.credential(CredentialFacts(path=f"{api.upstream().base_path}/rest/api/"), NoTokens())
    if isinstance(plan, ConsentRequired):
        raise ToolException("Jira tool: no credential for this request: consent is required.")
    if isinstance(plan, Refusal):
        raise ToolException(f"Jira tool: no credential for this request: {plan.reason}.")
    return _plan_values(plan)


def _plan_values(plan: CredentialPlan) -> tuple[str | None, str]:
    scheme, _, value = (plan.header("Authorization") or "").partition(" ")
    if scheme == "Bearer":
        return None, value
    if scheme == "Basic":
        username, _, secret = base64.b64decode(value).decode().partition(":")
        return username, secret
    raise ToolException("Jira tool: the credential plan carries no usable Authorization.")
