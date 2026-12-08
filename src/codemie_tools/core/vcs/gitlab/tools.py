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
import logging
from dataclasses import dataclass
from typing import Type, Any, Union
from urllib.parse import urlsplit

import requests
from langchain_core.tools import ToolException
from pydantic import BaseModel, Field

from codemie_tools.base.codemie_tool import CodeMieTool
from codemie_integrations.api import IntegrationApi
from codemie_integrations.rules.http_methods import http_method_is_safe
from codemie_integrations.registry import api_for
from codemie_integrations.values import (
    ConsentRequired,
    CredentialFacts,
    CredentialPlan,
    Origin,
    Refusal,
)
from codemie_tools.base.http_result import HttpResult
from codemie_tools.core.vcs.utils import _merge_custom_headers
from .image_download import GitlabMultimodalResponse, build_image_response, detect_image_mime
from .models import GitlabConfig
from .tools_vars import GITLAB_TOOL

logger = logging.getLogger(__name__)

GITLAB_DEFAULT_HEADERS = {"Accept": "application/json"}


@dataclass(frozen=True)
class _Target:
    """A request target: the full URL to call, and its path and query at the origin."""

    url: str
    path: str
    query: str


class _ManagerTokenSource:
    """The core's ``TokenSource`` over ``GitLabOAuthTokenManager``, which reads the token once, maps TMS errors to
    HTTP errors and raises ``GitLabAuthRequiredException`` when consent is missing."""

    def access_token(self, *, provider: str, integration_id: str, user_id: str) -> str | ConsentRequired:  # noqa: ARG002 - signature fixed by the protocol or callback
        from codemie.service.gitlab_oauth.token_manager import GitLabOAuthTokenManager

        return GitLabOAuthTokenManager().get_valid_access_token(integration_id, user_id)


class GitlabInput(BaseModel):
    query: Union[str, dict[str, Any]] = Field(
        description="""
        JSON containing the GitLab API request specification. Must be valid JSON with no comments allowed.

        Required JSON structure:
        {
            "method": "GET|POST|PUT|DELETE|PATCH",
            "url": "/api/v4/...",
            "method_arguments": {method_dependent_request_data}
        }

        Optional with custom headers:
        {
            "method": "GET|POST|PUT|DELETE|PATCH",
            "url": "/api/v4/...",
            "method_arguments": {method_dependent_request_data},
            "custom_headers": {additional_http_headers}
        }

        Field Requirements:
        - method: HTTP method (GET, POST, PUT, DELETE, PATCH) - REQUIRED
        - url: GitLab API endpoint starting with "/api/v4/" (relative to GitLab server) - REQUIRED
        - method_arguments: Object with method-dependent request data - REQUIRED (can be empty {})
        - custom_headers: Optional dictionary of additional HTTP headers - OPTIONAL

        Important Notes:
        - GitLab Personal Access Token is automatically added to Authorization header
        - custom_headers cannot override authorization headers (protected for security)
        - GET requests: method_arguments sent as query parameters
        - POST/PUT/PATCH requests: method_arguments sent as JSON request body
        - DELETE requests: method_arguments sent using the existing request-body behavior
        - Response is formatted string: "HTTP: {method} {url} -> {status} {reason} {body}"
        - The entire query must pass json.loads() validation

        Examples:
        Get user: {"method": "GET", "url": "/api/v4/user", "method_arguments": {}}
        List issues: {"method": "GET", "url": "/api/v4/projects/123/issues", "method_arguments": {"state": "opened"}}
        Create MR: {"method": "POST", "url": "/api/v4/projects/123/merge_requests", "method_arguments": {"source_branch": "feature", "target_branch": "main", "title": "New feature"}}
        """
    )


class GitlabTool(CodeMieTool):
    script_callable = True
    name: str = GITLAB_TOOL.name
    response_format: str = "content_and_artifact"
    args_schema: Type[BaseModel] = GitlabInput
    config: GitlabConfig
    description: str = GITLAB_TOOL.description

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
        api = api_for(self.config)
        if isinstance(api, Refusal):
            return False
        target = self._target(api, str(query.get("url") or ""))
        if isinstance(target, str):
            return False
        return http_method_is_safe(method.strip().upper())

    def _parse_input(self, tool_input: str | dict, tool_call_id: str | None = None):
        """Treat a dict without ``query`` as the request itself, so ``execute`` reports what is wrong with it.

        Some models send the request specification at the top level, which would fail ``GitlabInput`` validation
        ("query: Field required") with a pydantic error instead of the tool's own message.
        """
        if isinstance(tool_input, dict) and "query" not in tool_input:
            tool_input = {"query": tool_input}
        return super()._parse_input(tool_input, tool_call_id)

    def _make_request(
        self, method: str, url: str, headers: dict[str, str], method_arguments: dict, stream: bool = False
    ) -> requests.Response:
        """
        Make HTTP request with appropriate parameters based on method.

        Args:
            method: HTTP method
            url: Request URL
            headers: Request headers
            method_arguments: Request parameters/data
            stream: Defer reading a GET body, so an image body can be read with a size bound

        Returns:
            Response object
        """
        if method == "GET":
            if stream:
                return requests.request(method=method, url=url, headers=headers, params=method_arguments, stream=True)
            return requests.request(method=method, url=url, headers=headers, params=method_arguments)
        if method in {"POST", "PUT", "PATCH"}:
            return requests.request(method=method, url=url, headers=headers, json=method_arguments)
        return requests.request(method=method, url=url, headers=headers, data=method_arguments)

    def _target(self, api: IntegrationApi, raw_url: str) -> "_Target | str":
        """Resolve a relative or absolute URL against the configured GitLab URL.

        Returns the request target, or a message when an absolute URL carries userinfo or its origin is none of the
        Api's origins, so the credential is never sent to a foreign origin.
        """
        if not raw_url.lower().startswith(("http://", "https://")):
            url = f"{self.config.url.rstrip('/')}/{raw_url.lstrip('/')}"
            parts = urlsplit(url)
            return _Target(url, parts.path, parts.query)
        try:
            parts = urlsplit(raw_url)
            origin = Origin(parts.scheme, parts.hostname or "", parts.port)
        except ValueError:
            return "GitLab tool: absolute URL rejected, it cannot be parsed."
        if "@" in parts.netloc:
            return "GitLab tool: absolute URL rejected, it must not carry userinfo."
        if origin not in api.upstream().origins():
            return (
                f"GitLab tool: absolute URL rejected, origin {origin.url()} "
                f"does not match the configured GitLab origin {api.upstream().primary.url()}. "
                "Use a relative URL or an absolute URL on the configured GitLab host."
            )
        url = f"{origin.url()}{parts.path}"
        return _Target(f"{url}?{parts.query}" if parts.query else url, parts.path, parts.query)

    def _validate_config(self) -> None:
        """Require `token` for PAT auth, but waive it for OAuth-backed configs.

        OAuth configs (`auth_type == "oauth"`) get their access token from the token
        manager at request time, so an empty `token` field is expected there; all other
        required-at-runtime fields (e.g. `url`) are still enforced.
        """
        if self.config.auth_type == "oauth":
            missing = [field for field in self._get_missing_required_fields() if field != "token"]
            if missing:
                raise ValueError(f"Tool config is not set. Please provide {', '.join(missing)} before using the tool.")
            return
        super()._validate_config()

    def _credential(self, api: IntegrationApi) -> CredentialPlan:
        """The credential plan of the tool: a Bearer token, as for the API route, on every path of the origin.

        The tool also fetches same-origin non-API paths (``/group/proj/uploads/...`` images) with that token, so the
        plan is asked for the API route, not for the request path. The OAuth token comes through the token manager.
        """
        api_path = f"{api.upstream().base_path}/api/v4/"
        plan = api.credential(CredentialFacts(path=api_path), _ManagerTokenSource())
        if isinstance(plan, ConsentRequired):
            from codemie.core.exceptions import GitLabAuthRequiredException

            raise GitLabAuthRequiredException(plan.integration_id)
        if isinstance(plan, Refusal):
            raise ToolException(f"GitLab tool: no credential for this request: {plan.reason}.")
        return plan

    def execute(self, query: Union[str, dict[str, Any]], *args) -> str:
        """
        Execute GitLab API request with optional custom headers.

        Args:
            query: JSON containing request details
            *args: Additional arguments

        Returns:
            String response from GitLab API

        Raises:
            ToolException: If credentials are missing or request fails
        """
        try:
            if isinstance(query, str):
                query = json.loads(query)
        except json.JSONDecodeError as e:
            raise ValueError(f"Query must be a JSON string: {e}")

        # Some smaller models double-wrap the payload as {"query": {"method": ..., "url": ...}}
        # despite the schema showing a flat shape. Unwrap once so the request still succeeds
        # instead of failing deep inside `requests` with an opaque AttributeError.
        if isinstance(query, dict) and 'method' not in query and isinstance(query.get('query'), dict):
            query = query['query']

        try:
            method = query.get('method')
            if not method:
                raise ToolException(
                    "GitLab tool: 'method' is required. Provide a payload of the shape "
                    "{\"method\": \"GET|POST|PUT|DELETE|PATCH\", \"url\": \"/api/v4/...\", \"method_arguments\": {}}."
                )
            if not query.get('url'):
                raise ToolException(
                    "GitLab tool: 'url' is required. Example: {\"method\": \"GET\", \"url\": \"/api/v4/user\", \"method_arguments\": {}}."
                )
            api = api_for(self.config)
            if isinstance(api, Refusal):
                raise ToolException(f"GitLab tool: the configuration is not usable: {api.reason}.")
            target = self._target(api, str(query.get('url')))
            if isinstance(target, str):
                return target
            url = target.url
            method_arguments = query.get("method_arguments", {})

            custom_headers = query.get('custom_headers')
            plan = self._credential(api)
            headers = {**GITLAB_DEFAULT_HEADERS, **_merge_custom_headers(custom_headers), **dict(plan.headers)}
            response = self._make_request(method, url, headers, method_arguments, stream=method == "GET")

            image_mime = self._image_mime_for(method, response, url)
            if image_mime:
                return self._image_response(url, response, image_mime)

            http_result = HttpResult(method, url, response.status_code, response.reason, response.text, "spaced")
            logger.debug(str(http_result))
            return http_result

        except (TypeError, json.JSONDecodeError) as e:
            logger.error(f"Failed to parse GitLab response: {e}")
            raise ToolException(f"Failed to parse GitLab response: {e}")

    def _image_mime_for(self, method: str, response: requests.Response, url: str) -> str | None:
        """The image MIME type of a successful GET response, or ``None`` when it is not an image."""
        status_code = response.status_code
        if method != "GET" or not isinstance(status_code, int) or not 200 <= status_code < 300:
            return None
        return detect_image_mime(response, url)

    def _image_response(self, url: str, response: requests.Response, mime: str) -> GitlabMultimodalResponse:
        """Wrap an image body as a base64 artifact, or a skip notice when it cannot be attached."""
        status_line = f"HTTP: GET {url} -> {response.status_code} {response.reason}"
        return build_image_response(status_line, response, mime)

    def _limit_output_content(self, output: Any) -> Any:
        """Token-limit only the text of an image response; the artifacts pass through unchanged."""
        if isinstance(output, GitlabMultimodalResponse):
            limited_text, token_count = super()._limit_output_content(output.text)
            limited = GitlabMultimodalResponse(text=str(limited_text), image_artifacts=output.image_artifacts)
            return limited, token_count
        return super()._limit_output_content(output)

    def _post_process_output_content(self, mcp_tool_output: Any, *args, **kwargs) -> Any:
        """Return the ``(content, artifact)`` tuple that ``content_and_artifact`` requires."""
        if isinstance(mcp_tool_output, GitlabMultimodalResponse):
            text = super()._post_process_output_content(mcp_tool_output.text, *args, **kwargs)
            return text, mcp_tool_output.image_artifacts or None
        return super()._post_process_output_content(mcp_tool_output, *args, **kwargs), None
