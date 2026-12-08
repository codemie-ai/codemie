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

"""Git smart-HTTP rules shared by the datasource loader and the integration gateway.

One place decides the Basic username a git credential travels under (the PAT's `token_name`, else `oauth2`; a GitHub
App token always `x-access-token`), the clone URL and `http.extraHeader` forms the loader uses, and which smart-HTTP
request is a read (`info/refs`, `git-upload-pack`) and which a write (`git-receive-pack`). Pure: no I/O, no logging.
"""

from __future__ import annotations

import base64
from typing import Literal
from urllib.parse import quote, urlparse, urlunparse

DEFAULT_GIT_USERNAME = "oauth2"
GITHUB_APP_GIT_USERNAME = "x-access-token"

GIT_UPLOAD_PACK = "git-upload-pack"
GIT_RECEIVE_PACK = "git-receive-pack"
_INFO_REFS = "info/refs"
_ADVERTISEMENT_METHODS = frozenset({"GET", "HEAD"})

SmartHttpOperation = Literal["read", "write"]


def git_username(token_name: str | None, *, github_app: bool = False) -> str:
    """The Basic username of a git credential: GitHub App `x-access-token`, else `token_name`, else `oauth2`."""
    if github_app:
        return GITHUB_APP_GIT_USERNAME
    return token_name or DEFAULT_GIT_USERNAME


def clone_url_with_credentials(link: str, username: str, token: str) -> str:
    """`link` with `username:token` as its userinfo (any existing userinfo replaced)."""
    parsed = urlparse(link)
    auth_part = f"{quote(username, safe='')}:{quote(token)}"
    host = parsed.netloc.split("@")[1] if "@" in parsed.netloc else parsed.netloc
    return urlunparse(parsed._replace(netloc=f"{auth_part}@{host}"))


def basic_auth_extra_header(token: str) -> str:
    """The git `http.extraHeader` option carrying `token` as Basic auth with an empty username."""
    b64_token = base64.b64encode(f":{token}".encode()).decode()
    return f"http.extraHeader=Authorization: Basic {b64_token}"


def smart_http_operation(method: str, path: str) -> SmartHttpOperation | None:
    """Read or write for a git smart-HTTP request on `path` (no query), or None when it is not one.

    `GET`/`HEAD` `info/refs` is a read whatever its `service` query (`git-receive-pack` included: it only advertises
    refs; the push is the receive-pack POST). A POST whose final segment is exactly `git-upload-pack` is a read,
    `git-receive-pack` a write. Methods are compared as sent (upper case) and a path holding a percent-escape is never
    one: callers fail closed.
    """
    if "%" in path:
        return None
    if method in _ADVERTISEMENT_METHODS and (path == _INFO_REFS or path.endswith("/" + _INFO_REFS)):
        return "read"
    if method != "POST":
        return None
    final = path.rsplit("/", 1)[-1]
    if final == GIT_UPLOAD_PACK:
        return "read"
    return "write" if final == GIT_RECEIVE_PACK else None
