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

"""URL normalization of the gateway core, the address prefix, and the URL forms audited and shown to an approver.

Normalization runs once on the raw path and fails closed with `Deny(bad_path)`. Only unreserved percent-escapes are
decoded; reserved ones such as `%2F` stay encoded (with upper-case hex) so path-encoded project ids survive.
"""

from __future__ import annotations

import re
import string
from urllib.parse import unquote

from codemie.core.text_redaction import redact_url
from codemie.service.integration_gateway.types import Deny, DenyReason

_UNRESERVED = frozenset(string.ascii_letters + string.digits + "-._~")
# RFC 3986 pchar and "/", minus the raw "," the gateway refuses; "%" is checked as an escape.
_ALLOWED = _UNRESERVED | frozenset("!$&'()*+;=:@/%")
# RFC 3986 query characters ("?" and "/" included), plus the "[" and "]" clients send raw in array params.
_QUERY_ALLOWED = _ALLOWED | frozenset(",?[]")
_ESCAPE = re.compile(r"%([0-9A-Fa-f]{2})")
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _bad(message: str) -> Deny:
    return Deny(DenyReason.BAD_PATH, message)


def _decode_unreserved(path: str) -> str | None:
    """Decode unreserved escapes and upper-case the rest; None when a "%" does not start a valid escape."""
    if path.count("%") != len(_ESCAPE.findall(path)):
        return None

    def repl(match: re.Match[str]) -> str:
        char = chr(int(match.group(1), 16))
        return char if char in _UNRESERVED else f"%{match.group(1).upper()}"

    return _ESCAPE.sub(repl, path)


def _has_dot_segment(path: str) -> bool:
    """True when any segment, fully decoded (so "%2F..%2F" counts), contains a "." or ".." segment."""
    return any(part in (".", "..") for part in unquote(path).split("/"))


def normalize_path(raw: str) -> str | Deny:
    """Normalized path of a raw request path, or `Deny(bad_path)`."""
    if not raw.startswith("/"):
        return _bad("path must start with '/'")
    if any(char not in _ALLOWED for char in raw):
        return _bad("path contains a character outside RFC 3986 pchar")
    decoded = _decode_unreserved(raw)
    if decoded is None:
        return _bad("path contains a malformed percent-escape")
    if _has_dot_segment(decoded):
        return _bad("path contains a '.' or '..' segment")
    return re.sub(r"/{2,}", "/", decoded)


def check_query(raw_query: str | None) -> Deny | None:
    """`Deny(bad_path)` when the raw query holds a character outside RFC 3986 query or a malformed escape."""
    if not raw_query:
        return None
    if any(char not in _QUERY_ALLOWED for char in raw_query):
        return _bad("query contains a character outside RFC 3986 query")
    if raw_query.count("%") != len(_ESCAPE.findall(raw_query)):
        return _bad("query contains a malformed percent-escape")
    return None


def under_prefix(path: str, prefix: str) -> str | None:
    """Remainder of a normalized path after `prefix` (which ends with "/"), or None when the path is not under it."""
    return path[len(prefix) :] if path.startswith(prefix) else None


def normalized_url(upstream_base: str, remainder: str, raw_query: str | None) -> str:
    """`upstream_base + remainder`, plus `?raw_query` when the query is present and non-empty."""
    url = upstream_base + remainder
    return f"{url}?{raw_query}" if raw_query else url


def _host_port(scheme: str, host: str, port: int) -> str:
    """`host[:port]`, the port left out when it is the scheme's default."""
    return host if _DEFAULT_PORTS.get(scheme) == port else f"{host}:{port}"


def address_prefix(scheme: str, host: str, port: int, base_path: str) -> str:
    """`host[:port]<base_path>/`: lower-case host, port dropped when it is the scheme's default.

    The only renderer of an address prefix: the matcher, the duplicate checks and the catalogue all call it.
    """
    return f"{_host_port(scheme, host.lower(), port)}{base_path}/"


def audit_url(url: str, kept: frozenset[str]) -> str:
    """URL as audited (E7): the `redact_url` form, with the values of the query names in `kept` left readable.

    Userinfo is removed, every other query value becomes `***`, and a segment with no name becomes `***`.
    """
    return redact_url(url, kept_query=kept)


def url_for_audit(url: str, path_class: str | None, credential_hit: bool) -> str:
    """URL as audited: the `redact_url` form, with the values an allowed path class's handler keeps left readable.

    On a credential hit, or with no path class, every value is masked.
    """
    if credential_hit or not path_class:  # before the registry import: no handler is consulted
        return audit_url(url, frozenset())
    from codemie.service.integration_gateway.protocol_registry import PROTOCOLS

    handler = PROTOCOLS.handler_for(path_class)
    return audit_url(url, handler.audit_query_values if handler is not None else frozenset())


def approval_url(normalized_url: str) -> str:
    """The URL an approval shows and binds: userinfo stripped, query values dropped (names kept).

    It feeds `scope_hash`, so names are kept verbatim: the token rule of `redact_url` never runs over them.
    """
    base, sep, query = normalized_url.partition("?")
    base = redact_url(base)  # no query left, so only userinfo is stripped
    if not sep:
        return base
    names = [segment.partition("=")[0] for segment in query.split("&") if "=" in segment]
    return f"{base}?{'&'.join(names)}" if names else base
