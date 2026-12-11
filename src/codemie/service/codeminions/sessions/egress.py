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

"""The E4 ``egress`` object of ``session.start`` (contract ``e4-settings.schema.json``).

The object carries the gateway and LLM base URLs from configuration, the LLM key as the contract's fixed placeholder
(the gateway injects the real one), and one git rewrite per git integration of the session (address by host,
EPMCDME-17754): ``url.<gateway>/i/<host>[:port]/.insteadOf <scheme>://<host>[:port]/`` with the placeholder bearer as
that target's ``extraHeader``, so git sends an ``Authorization`` header the platform egress replaces. A session also
gets one package mirror per host of its public host groups (setup and work, resolved from the customer config at start)
that ``PACKAGE_MANAGER_HOSTS`` maps to a package manager, at ``<gateway>/i/<host>[:port]/``. No CLIs yet.
Unset settings are an error, never a silent gap.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Literal
from urllib.parse import urlsplit

from codemie.configs import config
from codemie.service.integration_gateway.public_hosts import (
    PUBLIC_HOST_SCHEME,
    PublicHostGroups,
    customer_public_hosts,
    origin_of,
)
from codemie.service.integration_gateway.urls import address_prefix

LLM_KEY_PLACEHOLDER = "placeholder"  # the contract's const: never a real key
GIT_EXTRA_HEADER = "Authorization: Bearer placeholder"  # the contract's const: never a real token
INTEGRATION_ROUTE = "i"  # the gateway's catch-all route: <gateway>/i/<host>[:port]/<real path>
# Public host -> the package manager whose registry it is, for the session's package mirrors. npm only. Removable once
# the sandbox reverse proxy lands: the sandbox then reaches public hosts through it with no per-manager configuration.
PACKAGE_MANAGER_HOSTS = {"registry.npmjs.org": "npm"}
_PHASES = ("setup", "work")


GATEWAY_SETTING = "CODEMINIONS_GATEWAY_BASE_URL"
LLM_SETTING = "CODEMINIONS_LLM_BASE_URL"
ALLOW_HTTP_SETTING = "CODEMINIONS_ALLOW_HTTP_EGRESS"
GATEWAY_AUDIENCE = "codemie-integrations"
LLM_AUDIENCE = "codemie-llm"
POLICY_EXPIRATION_SECONDS = 900
CREDENTIAL_HEADER = "Authorization"
CREDENTIAL_PREFIX = "Bearer "
_DEFAULT_PORTS = {"http": 80, "https": 443}
# RFC 1123: a host name is at most 253 characters.
_MAX_HOST_LENGTH = 253
_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


class EgressNotConfigured(Exception):
    """A setting the egress object or policy needs is unset or invalid; ``settings`` names them (never their values)."""

    def __init__(self, settings: list[str], reason: str = "unset") -> None:
        super().__init__(f"CodeMinions egress is not configured: {', '.join(settings)} {reason}")
        self.settings = settings


@dataclass(frozen=True)
class EgressRule:
    """One destination the actor may reach, with the credential the sandbox platform injects (provider-neutral)."""

    host: str
    port: int
    scheme: Literal["http", "https"]
    audience: str
    header: str = CREDENTIAL_HEADER
    prefix: str = CREDENTIAL_PREFIX


@dataclass(frozen=True)
class EgressPolicy:
    """The actor's whole egress policy: the gateway rule and the LLM rule, one credential lifetime."""

    rules: tuple[EgressRule, ...]
    expiration_seconds: int = POLICY_EXPIRATION_SECONDS


@dataclass(frozen=True)
class GitIntegration:
    """A git integration setting of the session: its id and the scheme, host and port its repositories live on."""

    setting_id: str
    scheme: str
    host: str
    port: int


def _gateway_url(gateway_base: str, prefix: str) -> str:
    """``<gateway>/i/<address prefix>``: the one rendering of a catch-all route URL."""
    return f"{gateway_base.rstrip('/')}/{INTEGRATION_ROUTE}/{prefix}"


def integration_target(gateway_base: str, scheme: str, host: str, port: int) -> str:
    """``<gateway>/i/<host>[:port]/``: the gateway URL a host's requests are rewritten to."""
    return _gateway_url(gateway_base, address_prefix(scheme, host, port, ""))


def git_rewrites(gateway_base: str, integrations: Iterable[GitIntegration]) -> list[dict[str, Any]]:
    """One E4 ``git.rewrites`` entry per distinct ``<scheme>://<host>[:port]/``, in order, naming the first integration
    on that host."""
    rewrites = []
    seen: set[tuple[str, str]] = set()
    for integration in integrations:
        prefix = address_prefix(integration.scheme, integration.host, integration.port, "")
        if (integration.scheme, prefix) in seen:
            continue
        seen.add((integration.scheme, prefix))
        target = integration_target(gateway_base, integration.scheme, integration.host, integration.port)
        rewrites.append(
            {
                "integration": integration.setting_id,
                "url": target,
                "instead_of": f"{integration.scheme}://{prefix}",
                "extra_header": {"url": target, "value": GIT_EXTRA_HEADER},
            }
        )
    return rewrites


def start_egress(
    gateway_base: str,
    llm_base: str,
    git: Iterable[GitIntegration] = (),
    mirrors: Iterable[tuple[str, str]] = (),
) -> dict[str, Any]:
    """The ``egress`` object for these base URLs, git integrations and ``(manager, address prefix)`` mirrors; raises
    ``EgressNotConfigured`` naming each blank base URL."""
    missing = [
        name
        for name, value in (("CODEMINIONS_GATEWAY_BASE_URL", gateway_base), ("CODEMINIONS_LLM_BASE_URL", llm_base))
        if not value.strip()
    ]
    if missing:
        raise EgressNotConfigured(missing)
    return {
        "gateway_base": gateway_base,
        "llm": {"base": llm_base, "key": LLM_KEY_PLACEHOLDER},
        "git": {"rewrites": git_rewrites(gateway_base, git)},
        "clis": [],
        "mirrors": [{"manager": manager, "url": _gateway_url(gateway_base, prefix)} for manager, prefix in mirrors],
    }


def package_mirrors(
    groups: PublicHostGroups, public_hosts: Mapping[str, Sequence[str]] | None
) -> list[tuple[str, str]]:
    """``(manager, address prefix)`` of each host of the session's setup and work groups that ``PACKAGE_MANAGER_HOSTS``
    maps, sorted by host and once each; a group id ``groups`` does not hold adds nothing."""
    stored = public_hosts or {}
    ids = [group_id for phase in _PHASES for group_id in stored.get(phase) or ()]
    mirrors = []
    for key in sorted(groups.hosts_of(ids)):
        origin = origin_of(key)
        manager = PACKAGE_MANAGER_HOSTS.get(origin.host) if origin.port is None else None
        if manager is not None:
            mirrors.append((manager, address_prefix(PUBLIC_HOST_SCHEME, origin.host, origin.effective_port, "")))
    return mirrors


def egress_from_config(
    git: Iterable[GitIntegration] = (), public_hosts: Mapping[str, Sequence[str]] | None = None
) -> dict[str, Any]:
    """``start_egress`` over ``CODEMINIONS_GATEWAY_BASE_URL``, ``CODEMINIONS_LLM_BASE_URL``, these integrations and the
    package mirrors of the session's public host group ids (``{"setup": [...], "work": [...]}``), resolved from the
    customer config now."""
    mirrors = package_mirrors(customer_public_hosts(), public_hosts)
    return start_egress(config.CODEMINIONS_GATEWAY_BASE_URL, config.CODEMINIONS_LLM_BASE_URL, git, mirrors)


def _rule(url: str, audience: str, allow_http: bool = False) -> EgressRule | None:
    """The rule for one base URL, or ``None`` when the URL is not an https URL (http only with ``allow_http``) with a
    lowercase RFC 1123 host name (an IP address, userinfo, a bad port (port 0 included) or a bad label all refuse)."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme
    if scheme not in _DEFAULT_PORTS or (scheme == "http" and not allow_http) or "@" in parts.netloc or port == 0:
        return None
    host = parts.netloc.rpartition(":")[0] if port is not None else parts.netloc
    if not host or len(host) > _MAX_HOST_LENGTH or host.startswith("["):
        return None
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return None
    if not all(_LABEL.match(label) for label in host.split(".")):
        return None
    return EgressRule(host, port if port is not None else _DEFAULT_PORTS[scheme], scheme, audience)  # type: ignore[arg-type]


def egress_policy(gateway_base: str, llm_base: str, *, allow_http: bool = False) -> EgressPolicy:
    """The policy for these base URLs; ``EgressNotConfigured`` names each unset or invalid setting (an ``http`` URL is
    invalid unless ``allow_http``), or both when the two rules would share one host and port."""
    inputs = ((GATEWAY_SETTING, gateway_base, GATEWAY_AUDIENCE), (LLM_SETTING, llm_base, LLM_AUDIENCE))
    unset = [name for name, value, _ in inputs if not value.strip()]
    if unset:
        raise EgressNotConfigured(unset)
    rules = [(name, _rule(value, audience, allow_http)) for name, value, audience in inputs]
    invalid = [name for name, rule in rules if rule is None]
    if invalid:
        # The http prefix only names why a setting was refused (http without the opt-in); no request is made here.
        refused_http = not allow_http and any(  # NOSONAR(S5332)
            value.strip().lower().startswith("http://")  # NOSONAR(S5332)
            for name, value, _ in inputs
            if name in invalid
        )
        raise EgressNotConfigured(invalid, f"invalid (http needs {ALLOW_HTTP_SETTING})" if refused_http else "invalid")
    gateway, llm = (rule for _, rule in rules if rule is not None)
    if (gateway.host, gateway.port) == (llm.host, llm.port):
        raise EgressNotConfigured([GATEWAY_SETTING, LLM_SETTING], "invalid (the same host and port)")
    return EgressPolicy((gateway, llm))


def egress_policy_from_config() -> EgressPolicy:
    """``egress_policy`` over ``CODEMINIONS_GATEWAY_BASE_URL`` and ``CODEMINIONS_LLM_BASE_URL``."""
    return egress_policy(
        config.CODEMINIONS_GATEWAY_BASE_URL,
        config.CODEMINIONS_LLM_BASE_URL,
        allow_http=config.CODEMINIONS_ALLOW_HTTP_EGRESS,
    )
