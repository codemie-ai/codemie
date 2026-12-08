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

"""GitHub API client: sends a request with the core's credential plan, or with a minted GitHub App token."""

import logging
import time
from datetime import datetime
from typing import Any, Dict, Optional

import requests
from langchain_core.tools import ToolException

from codemie_integrations.values import CredentialPlan
from codemie_tools.git.github.custom_github_api_wrapper import _normalize_github_base_url

from .models import GithubConfig

logger = logging.getLogger(__name__)

# Token expiration buffer (60 seconds before actual expiration)
TOKEN_EXPIRATION_BUFFER = 60


class GithubClient:
    """
    GitHub API transport.

    A PAT request carries the credential plan of the integration core; a GitHub App request, which the core refuses
    with ``github_app``, carries an installation token minted here, cached and refreshed once on an auth error.
    """

    def __init__(self, config: GithubConfig):
        """
        Initialize GitHub client with configuration.

        Args:
            config: GithubConfig with either PAT or GitHub App credentials
        """
        self.config = config
        self._installation_token: Optional[str] = None
        self._token_expires_at: Optional[float] = None

    def get_auth_token(self) -> str:
        """
        Get the GitHub App installation token, minted or cached.

        A PAT is not served here: its credential comes from the integration core's plan.

        Returns:
            str: Bearer token for GitHub API authentication

        Raises:
            ToolException: If the config is not a GitHub App, or token generation fails
        """
        if not self.config.is_github_app:
            raise ToolException("GitHub API request failed with status 401: Bad credentials")
        return self._get_github_app_token()

    def _get_github_app_token(self) -> str:
        """
        Get GitHub App installation token with caching.

        Caches token until the expiry time returned by GitHub (falling back to 1 hour)
        and auto-refreshes when expired.

        Returns:
            str: Installation access token

        Raises:
            ToolException: If token generation fails
        """
        current_time = time.time()

        # Check if cached token is still valid
        if (
            self._installation_token
            and self._token_expires_at
            and current_time < (self._token_expires_at - TOKEN_EXPIRATION_BUFFER)
        ):
            logger.debug("Using cached GitHub App installation token")
            return self._installation_token

        # Generate new token using PyGithub
        try:
            import github

            logger.info("Generating new GitHub App installation token")

            # Create GithubIntegration instance
            integration_kwargs = {
                "integration_id": self.config.app_id,
                "private_key": self.config.private_key,
            }
            base_url = _normalize_github_base_url(self.config.url)
            if base_url:
                integration_kwargs["base_url"] = base_url
            integration = github.GithubIntegration(**integration_kwargs)

            # Get installation ID
            installation_id = self.config.installation_id
            if installation_id is None:
                # Auto-fetch first installation
                installations = integration.get_installations()
                try:
                    first_installation = next(iter(installations))
                    installation_id = first_installation.id
                except StopIteration:
                    raise ToolException(
                        "No GitHub App installations found. Please install the app "
                        "or provide installation_id in configuration"
                    )

            # Get access token for the installation
            access_token = integration.get_access_token(installation_id)
            token = access_token.token

            # Use actual expiry from GitHub response; fall back to 1 hour
            expires_at = getattr(access_token, "expires_at", None)
            if isinstance(expires_at, datetime):
                self._token_expires_at = expires_at.timestamp()
            else:
                self._token_expires_at = current_time + 3600
            self._installation_token = token

            logger.info("Successfully generated GitHub App installation token")
            return token

        except ImportError:
            raise ToolException(
                "PyGithub library is required for GitHub App authentication. Please install it: pip install PyGithub"
            )
        except github.GithubException as e:
            raise ToolException(f"Failed to generate GitHub App token: {e.data.get('message', str(e))}")
        except ToolException:
            raise
        except Exception as e:
            raise ToolException(f"Unexpected error generating GitHub App token: {str(e)}")

    @staticmethod
    def _is_auth_error(response: requests.Response) -> bool:
        """
        Return True when the response indicates an authentication failure.

        GitHub returns 401 for invalid tokens on public resources, but 404 for
        private repos with expired tokens to avoid leaking repo existence.
        Auth-driven 404s can be distinguished from genuine ones: GitHub rejects
        the request before the resource layer, so no rate-limit headers are set.
        """
        if response.status_code == 401:
            return True
        if response.status_code == 404:
            try:
                msg = response.json().get("message", "")
                return msg == "Not Found" and "X-RateLimit-Limit" not in response.headers
            except Exception:
                return False
        return False

    def make_request(  # noqa: PLR0913 - explicit collaborators and keyword options, no natural parameter object
        self,
        method: str,
        url: str,
        headers: Dict[str, str],
        data: Optional[str] = None,
        params: Optional[Dict[str, Any]] = None,
        credential: CredentialPlan | None = None,
    ) -> Any:
        """
        Make authenticated request to GitHub API.

        The credential plan's headers are applied when given; without a plan a GitHub App token is minted.

        Args:
            method: HTTP method (GET, POST, PUT, DELETE, PATCH)
            url: Complete GitHub API URL
            headers: Request headers (Authorization will be added/overridden)
            data: Optional JSON string for request body (POST/PUT/PATCH)
            params: Optional dict of URL query parameters (GET/HEAD/DELETE)
            credential: The core's credential plan; None for a GitHub App

        Returns:
            JSON response from GitHub API

        Raises:
            ToolException: If request fails or authentication fails
        """
        try:
            headers = headers.copy()
            if credential is not None:
                headers.update(dict(credential.headers))
            else:
                headers["Authorization"] = f"Bearer {self.get_auth_token()}"

            # Make request
            response = requests.request(method=method, url=url, headers=headers, data=data, params=params)

            # Handle auth errors for GitHub App — refresh and retry once.
            # GitHub returns 401 for invalid tokens but 404 for private repos with
            # expired tokens (to avoid leaking repo existence). Only retry a 404 when
            # it looks auth-driven: "Not Found" body with no rate-limit headers means
            # the request was rejected before reaching the resource layer.
            if credential is None and self._is_auth_error(response):
                logger.info(f"Received {response.status_code} error, refreshing GitHub App token")
                self._installation_token = None
                self._token_expires_at = None
                token = self.get_auth_token()
                headers["Authorization"] = f"Bearer {token}"

                response = requests.request(method=method, url=url, headers=headers, data=data, params=params)

            # Raise for HTTP errors
            response.raise_for_status()

            return response.json()

        except requests.exceptions.HTTPError as e:
            error_msg = f"GitHub API request failed with status {e.response.status_code}"
            try:
                error_data = e.response.json()
                if "message" in error_data:
                    error_msg = f"{error_msg}: {error_data['message']}"
            except Exception:
                error_msg = f"{error_msg}: {e.response.text}"

            raise ToolException(error_msg)
        except requests.exceptions.RequestException as e:
            raise ToolException(f"Failed to connect to GitHub API: {str(e)}")
        except ToolException:
            raise
        except Exception as e:
            raise ToolException(f"Unexpected error making GitHub API request: {str(e)}")
