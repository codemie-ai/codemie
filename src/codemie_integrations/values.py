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

"""The integration core's vocabulary: frozen values with no I/O.

Every ``IntegrationApi`` speaks in these values, and both adapters (assistant tools and the integration gateway)
translate them. Secret values never appear in ``repr`` or ``str``; a ``Refusal`` never holds a URL or a secret.
"""

from __future__ import annotations

import base64
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import ClassVar, Final, Literal, get_args
from urllib.parse import urlsplit

NO_SECRET_MARKER: Final = "<no-secret>"
"""Stands in for every sensitive field when a config is built without decrypting (the resolver's no-secret step)."""

OperationKind = Literal["read", "write", "push"]
Route = Literal["api", "git"]

_DEFAULT_PORTS: Final = {"https": 443, "http": 80}
_MAX_REASON_LENGTH: Final = 200

# What a refusal reason must not look like: a URL, an address or host, an auth scheme with a value, a known token
# prefix, or a long token-like run (one carrying a digit or an upper-case letter, so plain long words pass).
_URL_LIKE = re.compile(r"://|@|\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}\b", re.IGNORECASE)
_SECRET_LIKE = re.compile(
    r"\b(?:Bearer|Basic)\s+\S|\b(?:glpat-|gh[pousr]_|github_pat_|ATATT|xox[abps]-)"
    r"|(?=[A-Za-z0-9+/=_-]*[0-9A-Z])[A-Za-z0-9+/=_-]{20,}"
)


@dataclass(frozen=True)
class Refusal:
    """Why the core will not serve a config or a credential. The reason is a fixed phrase: no URL, no secret."""

    reason: str

    def __post_init__(self) -> None:
        reason = self.reason
        if not reason or len(reason) > _MAX_REASON_LENGTH or "\n" in reason or "\r" in reason:
            raise ValueError("refusal reason must be one short line")
        if _URL_LIKE.search(reason) or _SECRET_LIKE.search(reason):
            raise ValueError("refusal reason must not carry a URL or a secret")


@dataclass(frozen=True)
class Origin:
    """Scheme, host and port of an upstream, normalized: lower case, IPv6 without brackets, default port as None."""

    scheme: str
    host: str
    port: int | None = None

    def __post_init__(self) -> None:
        scheme = self.scheme.lower()
        if scheme not in _DEFAULT_PORTS:
            raise ValueError("origin scheme must be http or https")
        host = self.host.lower()
        if host.startswith("[") and host.endswith("]"):
            host = host[1:-1]
        if not host:
            raise ValueError("origin has no host")
        port = None if self.port == _DEFAULT_PORTS[scheme] else self.port
        object.__setattr__(self, "scheme", scheme)
        object.__setattr__(self, "host", host)
        object.__setattr__(self, "port", port)

    @property
    def effective_port(self) -> int:
        """The port a connection uses: the explicit one, else the scheme's default."""
        return self.port if self.port is not None else _DEFAULT_PORTS[self.scheme]

    def url(self) -> str:
        """``scheme://host[:port]``, with an IPv6 host in brackets."""
        host = f"[{self.host}]" if ":" in self.host else self.host
        port = f":{self.port}" if self.port is not None else ""
        return f"{self.scheme}://{host}{port}"


@dataclass(frozen=True)
class ExtraOrigin:
    """A named second origin of an Api (GitHub's API origin), with its own base path."""

    name: str
    origin: Origin
    base_path: str = ""


@dataclass(frozen=True)
class Upstream:
    """Where an Api's requests go: the primary origin and base path from the config, plus named extras."""

    primary: Origin
    base_path: str = ""
    extras: tuple[ExtraOrigin, ...] = ()

    def origins(self) -> tuple[Origin, ...]:
        """Every origin the Api serves, primary first."""
        return (self.primary, *(extra.origin for extra in self.extras))

    def extra(self, name: str) -> ExtraOrigin | None:
        return next((extra for extra in self.extras if extra.name == name), None)


@dataclass(frozen=True)
class ApiRequest:
    """A request as the core sees it: method, canonical path and raw query. Raw-HTTP hardening is the adapter's."""

    method: str
    path: str
    query: str = ""


@dataclass(frozen=True)
class Operation:
    """What a request does. Only ``kind`` is used in phase 1; ``action`` and ``resource`` are room for later."""

    kind: OperationKind
    action: str | None = None
    resource: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in get_args(OperationKind):
            raise ValueError("operation kind must be read, write or push")

    @property
    def is_read(self) -> bool:
        return self.kind == "read"


@dataclass(frozen=True)
class CredentialNeeds:
    """What the core must know about a request to authorize it: nothing for a token."""

    method: bool = False
    path: bool = False
    headers: frozenset[str] = frozenset()
    payload_hash: bool = False

    NONE: ClassVar[CredentialNeeds]

    def any(self) -> bool:
        return self.method or self.path or bool(self.headers) or self.payload_hash


CredentialNeeds.NONE = CredentialNeeds()


@dataclass(frozen=True)
class CredentialFacts:
    """The request facts an adapter collected for ``credential_needs()``. Header values stay out of ``repr``."""

    method: str | None = None
    path: str | None = None
    headers: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    payload_hash: str | None = None


def _pairs(value: Mapping[str, str] | tuple[tuple[str, str], ...]) -> tuple[tuple[str, str], ...]:
    pairs = tuple(value.items()) if isinstance(value, Mapping) else tuple(value)
    for name, item in pairs:
        if any(char in name or char in item for char in "\r\n"):
            raise ValueError("credential plan entries must not carry line breaks")
    return pairs


@dataclass(frozen=True)
class CredentialPlan:
    """A description of the credential change, never applied by the core: headers, query parameters, a client
    certificate reference. Values are secret: ``repr`` and ``str`` show names only."""

    headers: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    query: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    client_certificate: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "headers", _pairs(self.headers))
        object.__setattr__(self, "query", _pairs(self.query))

    @classmethod
    def bearer(cls, token: str) -> CredentialPlan:
        return cls(headers=(("Authorization", f"Bearer {token}"),))

    @classmethod
    def basic(cls, username: str, password: str) -> CredentialPlan:
        encoded = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
        return cls(headers=(("Authorization", f"Basic {encoded}"),))

    def header(self, name: str) -> str | None:
        """The value of a header, matched case-insensitively, or None."""
        wanted = name.lower()
        return next((value for key, value in self.headers if key.lower() == wanted), None)

    def kinds(self) -> frozenset[str]:
        """What the plan holds, by name: header names, ``query:<name>``, ``client_certificate``."""
        kinds = {name for name, _ in self.headers} | {f"query:{name}" for name, _ in self.query}
        if self.client_certificate is not None:
            kinds.add("client_certificate")
        return frozenset(kinds)

    def __repr__(self) -> str:
        headers = [name for name, _ in self.headers]
        query = [name for name, _ in self.query]
        certificate = "set" if self.client_certificate is not None else None
        return f"CredentialPlan(headers={headers}, query={query}, client_certificate={certificate})"

    __str__ = __repr__


@dataclass(frozen=True)
class ConsentRequired:
    """The OAuth consent for this integration is missing or revoked; a person must give it. ``detail`` may quote an
    upstream error, so it stays out of ``repr`` and ``str``."""

    provider: str
    integration_id: str
    detail: str = field(default="", repr=False)

    def __str__(self) -> str:
        return repr(self)


def parse_base_url(url: str | None) -> tuple[Origin, str] | Refusal:  # noqa: PLR0911 - flat guard clauses read better than a lookup
    """The origin and base path (no trailing slash, "" for the root) of a config URL, or why it cannot be one."""
    if url is None or not url.strip():
        return Refusal("missing or empty url")
    url = url.strip()
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return Refusal("url cannot be parsed")
    if parts.scheme.lower() not in _DEFAULT_PORTS:
        return Refusal("url scheme must be http or https")
    if not parts.hostname:
        return Refusal("url has no host")
    if "@" in parts.netloc:
        return Refusal("url must not carry userinfo")
    if parts.fragment or "#" in url:
        return Refusal("url must not carry a fragment")
    base_path = _base_path(parts.path)
    if base_path is None:
        return Refusal("url base path is not a normal path")
    return Origin(parts.scheme, parts.hostname, port), base_path


def _base_path(raw: str) -> str | None:
    """The base path with repeated slashes collapsed and no trailing slash; None for an escape, ';' or dot segment."""
    if "%" in raw or ";" in raw:
        return None
    if has_dot_segment(raw):
        return None
    segments = [segment for segment in raw.split("/") if segment]
    return "".join(f"/{segment}" for segment in segments)


def has_dot_segment(path: str) -> bool:
    """The one dot-segment rule: any segment that is `.` or `..`, with `%2e` read as a dot."""
    return any(segment.lower().replace("%2e", ".") in (".", "..") for segment in path.split("/"))


_ESCAPED_SEPARATORS = ("%2f", "%5c", "\\")


def request_path_allowed(path: str) -> bool:
    """Whether a request path stays a plain path under its base: segments only, no query.

    Refused: a ``.`` or ``..`` segment in any spelling (``%2e`` included), a ``;`` and an escaped or raw separator
    inside a segment (``%2f``, ``%5c``, ``\\``). Any other ``%`` escape is allowed.
    """
    lowered = path.lower()
    if ";" in path or any(token in lowered for token in _ESCAPED_SEPARATORS):
        return False
    return not has_dot_segment(path)


def require_secret(value: str | None, name: str) -> str | Refusal:
    """The secret value of a config field, or a refusal when it is blank or the resolver's no-secret marker.

    Every ``credential()`` reads its secrets through this, so a config built without decryption never yields a plan.
    """
    if value is None or not value.strip():
        return Refusal(f"{name} is missing")
    if value == NO_SECRET_MARKER:
        return Refusal(f"{name} is a no-secret marker")
    return value
