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

"""The configured repository a gateway record's URL falls under: the record URL against each configured repository
URL in the origin form the gateway builds for a setting (``integration_gateway.urls.setting_url``). Pure, no I/O."""

from __future__ import annotations

from collections.abc import Iterable
from urllib.parse import urlsplit

from codemie.core.text_redaction import redact_url

_DEFAULT_PORTS = {"http": 80, "https": 443}  # as integration_gateway.urls drops them from a setting's origin


def matching_repository(url: str, repositories: Iterable[tuple[str, str]]) -> str | None:
    """The name of the one ``(name, url)`` repository *url* falls under by the longest match (equal, or a prefix
    ending at ``/``); ``None`` when none matches or the longest match is a tie."""
    record = _lower_origin(url)
    best, names = -1, set()
    for name, configured in repositories:
        base = _configured_origin(configured)
        if base is None or not (record == base or record.startswith(f"{base}/")):
            continue
        if len(base) > best:
            best, names = len(base), {name}
        elif len(base) == best:
            names.add(name)
    return names.pop() if len(names) == 1 else None


def _lower_origin(url: str) -> str:
    """*url* with its scheme and authority lower-cased; the rest as written."""
    scheme, separator, rest = url.partition("://")
    if not separator:
        return url
    end = min((index for index in (rest.find(mark) for mark in "/?#") if index >= 0), default=len(rest))
    return f"{scheme.lower()}://{rest[:end].lower()}{rest[end:]}"


def _configured_origin(url: str) -> str | None:
    """A configured repository URL in the origin form the gateway builds for a setting (``urls.setting_url``):
    scheme and host lower-cased, the default port dropped, the path as typed without a trailing ``/``; then
    ``redact_url``. ``None`` when it is no absolute URL."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    scheme, host = parts.scheme.lower(), parts.hostname
    if not scheme or not host:
        return None
    host = f"[{host}]" if ":" in host else host
    origin = f"{scheme}://{host}" if port is None or _DEFAULT_PORTS.get(scheme) == port else f"{scheme}://{host}:{port}"
    return redact_url(f"{origin}{parts.path.rstrip('/')}")
