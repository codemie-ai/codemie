# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

from http import HTTPStatus
from urllib.parse import urlparse

from codemie_tools.base.errors import InvalidCredentialsError

BITBUCKET_CLOUD_HOST = "bitbucket.org"
BITBUCKET_CLOUD_API_URL = "https://api.bitbucket.org"
MIN_PATH_SEGMENTS = 2  # workspace/repo


class BitbucketUnsupportedHostError(InvalidCredentialsError):
    """The repo link does not point to Bitbucket Cloud."""


def derive_bitbucket_cloud_target(repo_link: str) -> tuple[str, str, str]:
    """Return (api_url, project, slug) for a bitbucket.org link; the only place that decides "is Cloud"."""
    parsed = urlparse(repo_link or "")
    host = parsed.hostname or ""
    segments = [s for s in parsed.path.split("/") if s]
    if parsed.scheme != "https" or host != BITBUCKET_CLOUD_HOST or len(segments) < MIN_PATH_SEGMENTS:
        raise BitbucketUnsupportedHostError(
            "Bitbucket Server/Data Center and other non-bitbucket.org hosts are not supported; "
            f"host {host or 'unknown'}"
        )
    slug = segments[1].removesuffix(".git")
    return BITBUCKET_CLOUD_API_URL, segments[0], slug


class BitbucketApiError(InvalidCredentialsError):
    """The Git provider API rejected or failed the request; the message holds no secrets."""


def build_api_error(status: int | str, api_host: str, provider: str, auth_hint: str = "") -> BitbucketApiError:
    """Build a typed error from HTTP status (or "timeout"/"connection"), API host and a hint; never from str(exception)."""
    if status == HTTPStatus.UNAUTHORIZED:
        hint = (
            f"the token type or credentials may not be accepted by the {provider} API"
            f"{' (' + auth_hint + ')' if auth_hint else ''}; a missing scope is only one possible cause"
        )
    elif status == HTTPStatus.FORBIDDEN:
        hint = "the credential lacks repository read/write permission"
    elif status == HTTPStatus.NOT_FOUND:
        hint = "wrong project/repository or no access to it"
    elif status == HTTPStatus.TOO_MANY_REQUESTS:
        hint = "rate limit exceeded, retry later"
    elif isinstance(status, int) and status >= HTTPStatus.INTERNAL_SERVER_ERROR:
        hint = f"the {provider} API is failing, retry later"
    elif status == "timeout":
        hint = f"the {provider} API did not answer in time"
    elif status == "connection":
        hint = f"could not connect to the {provider} API"
    else:
        hint = "unexpected response"
    code = f"HTTP {status}" if isinstance(status, int) else status
    return BitbucketApiError(f"{provider} API request to {api_host} failed ({code}): {hint}")
