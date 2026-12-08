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

import json
from typing import Type, Any, Union
from urllib.parse import urlsplit

from langchain_core.tools import ToolException
from pydantic import BaseModel, Field, create_model

from codemie_integrations.api import IntegrationApi
from codemie_integrations.rules.http_methods import http_method_is_safe
from codemie_integrations.apis.github import API_EXTRA, GITHUB_APP_REFUSAL
from codemie_integrations.registry import api_for
from codemie_integrations.values import CredentialFacts, CredentialPlan, Origin, Refusal
from codemie_tools.base.codemie_tool import CodeMieTool
from codemie_tools.core.vcs.utils import _merge_custom_headers, file_response_handler
from .github_client import GithubClient
from .models import GithubConfig
from .tools_vars import GITHUB_API_BASE, GITHUB_TOOL, github_tool_description

GITHUB_DEFAULT_HEADERS = {"Accept": "application/vnd.github+json"}


def _with_scheme(config: GithubConfig) -> GithubConfig:
    """The config with ``https://`` in front of a bare hostname URL (``ghe.corp.com``); any other config unchanged."""
    url = (config.url or "").strip()
    if not url or "://" in url:
        return config
    return config.model_copy(update={"url": f"https://{url}"})


class _NoTokenSource:
    """The ``TokenSource`` of a GitHub setting: neither a PAT nor a GitHub App reads an OAuth token."""

    def access_token(self, *, provider: str, integration_id: str, user_id: str) -> str:  # noqa: ARG002 - signature fixed by the protocol or callback
        raise ToolException("GitHub tool: OAuth access tokens are not supported.")


class GithubInput(BaseModel):
    query: Union[str, dict[str, Any]] = Field(
        description="""
        JSON containing the GitHub API request specification. Must be valid JSON with no comments allowed.

        Required JSON structure:
        {
            "method": "GET|POST|PUT|DELETE|PATCH",
            "url": "https://api.github.com/...",
            "method_arguments": {request_parameters_or_body_data}
        }

        Optional with custom headers:
        {
            "method": "GET|POST|PUT|DELETE|PATCH",
            "url": "https://api.github.com/...",
            "method_arguments": {request_parameters_or_body_data},
            "custom_headers": {additional_http_headers}
        }

        Field Requirements:
        - method: HTTP method (GET, POST, PUT, DELETE, PATCH) - REQUIRED
        - url: Complete GitHub API URL starting with "https://api.github.com" - REQUIRED
        - method_arguments: Object with request data (query params, body data, etc.) - REQUIRED (can be empty {})
        - custom_headers: Optional dictionary of additional HTTP headers - OPTIONAL

        Important Notes:
        - GitHub Personal Access Token is automatically added to Authorization header
        - custom_headers cannot override authorization headers (protected for security)
        - All request data goes in method_arguments regardless of HTTP method
        - Response will be raw JSON from GitHub API with automatic Base64 file decoding
        - The entire query must pass json.loads() validation

        Examples:
        Get user: {"method": "GET", "url": "https://api.github.com/user", "method_arguments": {}}
        Get repo file: {"method": "GET", "url": "https://api.github.com/repos/owner/repo/contents/file.py", "method_arguments": {}}
        Create issue: {"method": "POST", "url": "https://api.github.com/repos/owner/repo/issues", "method_arguments": {"title": "Bug", "body": "Description"}}
        """
    )


def github_input_for(api_base: str) -> type[BaseModel]:
    """``GithubInput`` with its ``query`` text naming ``api_base``; ``GithubInput`` itself is left as it is."""
    field = GithubInput.model_fields["query"]
    description = (field.description or "").replace(GITHUB_API_BASE, api_base)
    return create_model(
        GithubInput.__name__,
        __base__=GithubInput,
        query=(field.annotation, Field(description=description)),
    )


def _api_base_of(config: GithubConfig) -> str | None:
    """The REST API base the configuration points at (``https://ghe.corp.com/api/v3``), None when it has no Api."""
    api = api_for(_with_scheme(config))
    if isinstance(api, Refusal):
        return None
    extra = next((one for one in api.upstream().extras if one.name == API_EXTRA), None)
    return f"{extra.origin.url()}{extra.base_path}" if extra else None


class GithubTool(CodeMieTool):
    script_callable = True
    name: str = GITHUB_TOOL.name
    description: str = GITHUB_TOOL.description
    args_schema: Type[BaseModel] = GithubInput
    config: GithubConfig

    # High value to support large source files.
    tokens_size_limit: int = 70_000

    def is_safe(self, args: dict) -> bool:
        query = args.get("query") or {}
        if isinstance(query, str):
            try:
                query = json.loads(query)
            except Exception:
                return False
        if not isinstance(query, dict):
            return False
        method = query.get("method")
        if not isinstance(method, str) or not method.strip():
            return False
        api = api_for(_with_scheme(self.config))
        if isinstance(api, Refusal):
            return False
        raw_url = str(query.get("url") or "")
        if raw_url.lower().startswith(("http://", "https://")):
            try:
                self._target(api, raw_url)
            except ToolException:
                return False
        return http_method_is_safe(method.strip().upper())

    @staticmethod
    def _target(api: IntegrationApi, raw_url: str) -> str:
        """The URL to call, on one of the Api's origins; raises when it carries userinfo or its origin is foreign,
        so neither the PAT nor a minted App token is sent to a foreign origin."""
        try:
            parts = urlsplit(raw_url)
            origin = Origin(parts.scheme, parts.hostname or "", parts.port)
        except ValueError:
            raise ToolException("GitHub tool: URL rejected, it must be an absolute http(s) URL.")
        if "@" in parts.netloc:
            raise ToolException("GitHub tool: URL rejected, it must not carry userinfo.")
        if origin not in api.upstream().origins():
            allowed = ", ".join(sorted({o.url() for o in api.upstream().origins()}))
            raise ToolException(
                f"GitHub tool: URL rejected, origin {origin.url()} is not a configured GitHub origin ({allowed})."
            )
        url = f"{origin.url()}{parts.path}"
        return f"{url}?{parts.query}" if parts.query else url

    @staticmethod
    def _credential(api: IntegrationApi, url: str) -> CredentialPlan | None:
        """The core's credential plan for the request path, or None for a GitHub App, whose token the client mints."""
        plan = api.credential(CredentialFacts(path=urlsplit(url).path or "/"), _NoTokenSource())
        if isinstance(plan, Refusal):
            if plan.reason == GITHUB_APP_REFUSAL:
                return None
            raise ToolException(f"GitHub tool: no credential for this request: {plan.reason}.")
        if not isinstance(plan, CredentialPlan):
            raise ToolException("GitHub tool: no credential for this request.")
        return plan

    def __init__(self, **data):
        """Initialize tool with lazy client creation."""
        super().__init__(**data)
        self._client: Union[GithubClient, None] = None
        api_base = _api_base_of(self.config)
        if api_base and api_base != GITHUB_API_BASE:
            self.description = github_tool_description(api_base)
            self.args_schema = github_input_for(api_base)

    @property
    def client(self) -> GithubClient:
        """Lazy-load GitHub client."""
        if self._client is None:
            self._client = GithubClient(self.config)
        return self._client

    @file_response_handler
    def execute(self, query: Union[str, dict[str, Any]], *args):
        """
        Execute GitHub API request with optional custom headers.

        Supports both PAT and GitHub App authentication automatically.

        Args:
            query: JSON containing request details

        Returns:
            JSON response from GitHub API

        Raises:
            ToolException: If credentials are missing or request fails
        """
        try:
            if isinstance(query, str):
                query = json.loads(query)
        except json.JSONDecodeError as e:
            raise ValueError(f"Query must be a JSON string: {e}") from e

        # Build headers with custom headers support
        headers = GITHUB_DEFAULT_HEADERS.copy()
        custom_headers = query.get('custom_headers')
        if custom_headers:
            headers.update(_merge_custom_headers(custom_headers))

        method: str = (query.get('method') or '').upper()
        method_args: dict[str, Any] = query.get('method_arguments') or {}

        api = api_for(_with_scheme(self.config))
        if isinstance(api, Refusal):
            raise ToolException(f"GitHub tool: the configuration is not usable: {api.reason}.")
        url = self._target(api, str(query.get('url') or ''))
        credential = self._credential(api, url)

        # GET/HEAD/DELETE: arguments go in the URL query string.
        # POST/PUT/PATCH: arguments go in the JSON request body.
        # Sending a body on GET is silently ignored by GitHub, so /search/issues
        # would never receive the required `q` parameter, causing 422.
        if method in ('GET', 'HEAD', 'DELETE'):
            return self.client.make_request(
                method=method,
                url=url,
                headers=headers,
                params=method_args or None,
                credential=credential,
            )
        return self.client.make_request(
            method=method,
            url=url,
            headers=headers,
            data=json.dumps(method_args) if method_args else None,
            credential=credential,
        )
