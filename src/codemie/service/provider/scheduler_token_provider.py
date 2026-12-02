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

import threading
import time

import httpx

from codemie.configs import config


class SchedulerTokenProvider:
    """Issues the token of scheduled provider calls through the OAuth2 client credentials grant.

    Scheduled runs have no request context, so no user token is available to them.
    The token is cached and requested again shortly before it expires.
    """

    _EXPIRY_BUFFER_SECONDS = 30
    _DEFAULT_EXPIRES_IN_SECONDS = 300
    _REQUEST_TIMEOUT_SECONDS = 10

    _lock = threading.Lock()
    _token: str | None = None
    _expires_at: float = 0.0

    @staticmethod
    def is_configured() -> bool:
        return bool(
            config.PROVIDER_SCHEDULER_TOKEN_URL
            and config.PROVIDER_SCHEDULER_CLIENT_ID
            and config.PROVIDER_SCHEDULER_CLIENT_SECRET
        )

    @classmethod
    def get_token(cls) -> str:
        """Return a valid token; raises ``ValueError`` when one cannot be obtained."""
        with cls._lock:
            if cls._token and time.monotonic() < cls._expires_at:
                return cls._token

            cls._token, expires_in = cls._request_token()
            cls._expires_at = time.monotonic() + expires_in - cls._EXPIRY_BUFFER_SECONDS
            return cls._token

    @classmethod
    def _request_token(cls) -> tuple[str, int]:
        try:
            response = httpx.post(
                config.PROVIDER_SCHEDULER_TOKEN_URL,
                data={
                    "grant_type": "client_credentials",
                    "client_id": config.PROVIDER_SCHEDULER_CLIENT_ID,
                    "client_secret": config.PROVIDER_SCHEDULER_CLIENT_SECRET,
                },
                timeout=cls._REQUEST_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("token response is not a JSON object")
            token = data.get("access_token")
            if not isinstance(token, str) or not token:
                raise ValueError("token response has no access_token")
            return token, cls._parse_expires_in(data.get("expires_in"))
        except httpx.HTTPStatusError as e:
            raise ValueError(f"Scheduler token request failed with HTTP {e.response.status_code}") from None
        except (httpx.RequestError, KeyError, TypeError, ValueError) as e:
            raise ValueError(f"Scheduler token request failed: {type(e).__name__}") from None

    @classmethod
    def _parse_expires_in(cls, value: object) -> int:
        """Lifetime in seconds; a missing or malformed value falls back to the default."""
        try:
            return int(value)
        except (TypeError, ValueError):
            return cls._DEFAULT_EXPIRES_IN_SECONDS
