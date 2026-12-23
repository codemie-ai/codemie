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


from collections.abc import Iterable
from urllib.parse import urlparse

from codemie_integrations.values import request_path_allowed


def same_host(url: str, allowed_bases: Iterable[str]) -> bool:
    """Return True when url's (scheme, netloc) equals that of any allowed base; the path is not looked at.

    This is the boundary of the copy-attachments operation. startswith() is unsafe: "https://jira.example.com" also
    prefixes https://jira.example.com.attacker.com/..., so parsed origins are compared. Unparseable URLs are refused.
    """
    try:
        parsed = urlparse(url)
        origin = (parsed.scheme, parsed.netloc)
        if not all(origin):
            return False
        return any(origin == (b.scheme, b.netloc) for b in map(urlparse, allowed_bases))
    except ValueError:
        return False


def same_origin(url: str, allowed_bases: Iterable[str]) -> bool:
    """Return True when url is on an allowed base's origin, under its path, and the path is a plain one.

    A base with a path (a context path, or the cloud gateway ``/ex/jira/<cloud-id>``) also pins the url to that
    path, so a link to another cloud id on the same gateway host is refused. A path a client or proxy could
    normalize out of that context (dot segments in any spelling, ``;``, escaped or raw separators, ``//``) is
    refused, so the request the server sees is the one checked here.
    """
    try:
        parsed = urlparse(url)
        if not _plain_path(parsed.path):
            return False
        origin = (parsed.scheme, parsed.netloc)
        if not all(origin):
            return False
        for base in allowed_bases:
            parsed_base = urlparse(base)
            if origin == (parsed_base.scheme, parsed_base.netloc) and _under_path(parsed.path, parsed_base.path):
                return True
    except ValueError:
        return False
    return False


def _plain_path(path: str) -> bool:
    return request_path_allowed(path) and "//" not in path


def _under_path(path: str, base_path: str) -> bool:
    prefix = base_path.rstrip("/")
    return not prefix or path == prefix or path.startswith(prefix + "/")
