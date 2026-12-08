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

from __future__ import annotations

from urllib.parse import urlparse

_GITHUB_COM_HOSTS = frozenset({"github.com", "api.github.com"})
_GHE_CLOUD_SUFFIX = ".ghe.com"


def github_api_base_url(value: str | None) -> str | None:
    """Normalize a GHE hostname or URL to the PyGithub-compatible base URL.

    Returns None only for missing/blank input. For github.com hosts returns
    the canonical 'https://api.github.com'; for any other host returns
    'https://{host}[:port]/api/v3' (GHE Server requires the /api/v3 suffix,
    and a trailing slash would break every request path). The contract is
    self-contained — callers do not need to know PyGithub's internal default.
    For the API origin of a ``*.ghe.com`` host use ``github_api_origin``.
    """
    if value is None:
        return None
    trimmed = value.strip()
    if not trimmed:
        return None
    parsed = urlparse(trimmed if "://" in trimmed else f"https://{trimmed}")
    host = (parsed.hostname or "").lower()
    if not host:
        return None
    if host in _GITHUB_COM_HOSTS:
        return "https://api.github.com"
    scheme = parsed.scheme or "https"
    try:
        port = parsed.port
    except ValueError:
        # Non-numeric port token (e.g. "https://ghe.corp.com:bad/") — drop it.
        port = None
    port_suffix = f":{port}" if port else ""
    return f"{scheme}://{host}{port_suffix}/api/v3"


def github_api_origin(value: str | None) -> str | None:
    """The API base URL of a GitHub setting: ``https://api.<tenant>.ghe.com`` for a ``*.ghe.com`` host (an ``api.``
    host is kept as is), else
    ``github_api_base_url``."""
    if value is None:
        return None
    trimmed = value.strip()
    parsed = urlparse(trimmed if "://" in trimmed else f"https://{trimmed}")
    host = (parsed.hostname or "").lower()
    if host.endswith(_GHE_CLOUD_SUFFIX):
        try:
            port = parsed.port
        except ValueError:
            port = None
        tenant = host.removeprefix("api.")
        return f"{parsed.scheme or 'https'}://api.{tenant}{f':{port}' if port else ''}"
    return github_api_base_url(value)
