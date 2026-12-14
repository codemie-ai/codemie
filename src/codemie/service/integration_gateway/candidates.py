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

"""Candidates: the upstreams a request address can reach, and the longest-prefix match that picks one.

A candidate is owned by an allowed integration setting (one per origin of its Api) or by a public host of the caller's
current-phase groups (`PublicHost`). Its address prefix comes from `address_prefix`, nothing else renders one. A
request address is `host[:port]/path` as normalized by `normalize_path` (the `/i/` remainder, no scheme).
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass

from codemie.configs import logger
from codemie.service.integration_gateway.callers import AllowedIntegration
from codemie.service.integration_gateway.refusal import unknown_host_refusal
from codemie.service.integration_gateway.types import Deny, DenyReason
from codemie.service.integration_gateway.urls import address_prefix
from codemie_integrations.values import Origin


@dataclass(frozen=True)
class PublicHost:
    """A public host of the customer config's `public_host_groups`: it reserves its whole `host[:port]`, served over
    https at the root with no credential."""

    name: str  # the host key, `host[:port]` in address form
    origin: Origin
    base_path: str = ""  # always the root


@dataclass(frozen=True)
class Candidate:
    """One upstream origin and base path a request may reach at `prefix`; what it serves there is the owner's."""

    prefix: str
    owner: AllowedIntegration | PublicHost
    origin: Origin
    base_path: str


@dataclass(frozen=True)
class Conflict:
    """Two owners claiming the same address: `first` and `second` name them (setting id or host key)."""

    first: str
    second: str
    address: str


def owner_name(owner: AllowedIntegration | PublicHost) -> str:
    """The setting id of an integration, the host key of a public host."""
    return owner.setting_id if isinstance(owner, AllowedIntegration) else owner.name


def candidates_of(integration: AllowedIntegration) -> tuple[Candidate, ...]:
    """One candidate per origin of the integration's Api: the primary at the config's base path, then each extra.

    Two origins of one Api at the same address (a config URL that is the API origin itself) give two candidates at
    one prefix, so that address stays `no_integration`, as before.
    """
    upstream = integration.api.upstream()
    return (
        candidate_at(integration, upstream.primary, upstream.base_path),
        *(candidate_at(integration, extra.origin, extra.base_path) for extra in upstream.extras),
    )


def candidate_at(owner: AllowedIntegration | PublicHost, origin: Origin, base_path: str) -> Candidate:
    """The candidate of `owner` at `origin` and `base_path`, at the address prefix they render."""
    return Candidate(
        address_prefix(origin.scheme, host_of(origin), origin.effective_port, base_path), owner, origin, base_path
    )


def host_of(origin: Origin) -> str:
    """The origin's host as an address or upstream host: an IPv6 literal in brackets."""
    return f"[{origin.host}]" if ":" in origin.host else origin.host


def match(candidates: Sequence[Candidate], address: str) -> tuple[Candidate, str] | Deny:
    """`(candidate, rest)` whose prefix is the longest prefix of `address` on a segment boundary.

    No candidate gives `Deny(no_integration)`; two with that same prefix give it too, logged with both owners.
    """
    best: list[tuple[Candidate, str]] = []
    for candidate in candidates:
        rest = _rest_under(candidate, address)
        if rest is None:
            continue
        if not best or len(candidate.prefix) > len(best[0][0].prefix):
            best = [(candidate, rest)]
        elif len(candidate.prefix) == len(best[0][0].prefix):
            best.append((candidate, rest))
    if not best:
        host = address.partition("/")[0].lower()
        return Deny(DenyReason.NO_INTEGRATION, unknown_host_refusal("no_integration", host))
    if len(best) > 1:
        first, second = best[0][0], best[1][0]
        logger.warning(
            "integration gateway address matches two candidates first=%s second=%s address=%s",
            owner_name(first.owner),
            owner_name(second.owner),
            first.prefix,
        )
        return Deny(DenyReason.NO_INTEGRATION, "more than one integration at this address")
    return best[0]


def host_under(address: str, hosts: Collection[str]) -> str | None:
    """The host key among `hosts` (keys of `public_hosts.host_key`) that the address's `host[:port]` is, or None.

    `address` is `host[:port][/path]`; its host is read as an https one, as `match` reads a public host's. The one home
    of public host ownership.
    """
    key = _host_as("https", address.partition("/")[0])
    return key if key in hosts else None


def find_conflict(candidates: Sequence[Candidate]) -> Conflict | None:
    """The first clash: two candidates with the same prefix."""
    seen: dict[str, Candidate] = {}
    for candidate in candidates:
        earlier = seen.setdefault(candidate.prefix, candidate)
        if earlier is not candidate:
            return Conflict(owner_name(earlier.owner), owner_name(candidate.owner), candidate.prefix)
    return None


def _rest_under(candidate: Candidate, address: str) -> str | None:
    """The rest of `address` under the candidate's prefix, or None; the address host is read as the candidate's."""
    host_port, _, path = address.partition("/")
    key = f"{_host_as(candidate.origin.scheme, host_port)}/{path}"
    if key.startswith(candidate.prefix):
        return key[len(candidate.prefix) :]
    return "" if f"{key}/" == candidate.prefix else None


def _host_as(scheme: str, host_port: str) -> str:
    """`host[:port]` of the address, lower-case, the port dropped when it is `scheme`'s default."""
    host, sep, port = host_port.rpartition(":")
    if not sep or not port.isdigit():
        return host_port.lower()
    return address_prefix(scheme, host, int(port), "")[:-1]
