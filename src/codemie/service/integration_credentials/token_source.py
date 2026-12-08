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

"""`PortTokenSource`: the core's `TokenSource` over `ToolOAuthTokenPort`, the one tool OAuth token reader.

The TMS refreshes an expired token under its own single-flight (Redis lock or compare-and-swap). After a lost refresh
race or an empty read the port is read exactly once more; every other TMS error (a refresh timeout included) raises
for the caller to map. No usable token after that is `ConsentRequired`. Blocking: callers on the event loop run it in a
thread. Logs carry the setting id and a cause code only.
"""

from __future__ import annotations

from typing import Any

from codemie.configs.logger import logger
from codemie.service.oauth.token_port import ToolOAuthTokenPort
from codemie_integrations.values import ConsentRequired

_NO_TOKEN = "no usable OAuth token for this user"  # noqa: S105 - not a credential


def lost_refresh_race(error: Exception) -> bool:
    """Whether `error` is the TMS reason a refresh loser gets while the winner rotates the token."""
    try:
        from codemie_enterprise.mcp_auth import TMSFailureReason, TokenRefreshError
    except ImportError:
        return False
    # The reason is the exception's message.
    return isinstance(error, TokenRefreshError) and error.args[:1] == (TMSFailureReason.CONCURRENT_REFRESH_LOST.value,)


def _secret(token: Any) -> str | None:
    value = getattr(token, "access_token", None) if token is not None else None
    return value if isinstance(value, str) and value else None


class PortTokenSource:
    """`TokenSource` over `ToolOAuthTokenPort`: one re-read after a lost refresh race or an empty read, never more."""

    def access_token(self, *, provider: str, integration_id: str, user_id: str) -> str | ConsentRequired:
        for attempt in (1, 2):
            try:
                token = ToolOAuthTokenPort.get_oauth2_token_or_none(user_id=user_id, integration_id=integration_id)
            except Exception as e:
                if attempt == 1 and lost_refresh_race(e):
                    logger.info(f"OAuth token re-read: setting={integration_id} cause=refresh_race_lost")
                    continue
                raise
            secret = _secret(token)
            if secret is not None:
                return secret
            if attempt == 1:
                logger.info(f"OAuth token re-read: setting={integration_id} cause=empty_oauth_read")
        return ConsentRequired(provider, integration_id, _NO_TOKEN)
