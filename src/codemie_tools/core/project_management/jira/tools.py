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

import base64
import json
import logging
import re
import threading
from typing import Type, Optional, Any, Dict, Union

from atlassian import Jira
from pydantic import BaseModel, Field, PrivateAttr

from langchain_core.language_models import BaseChatModel

from langchain_core.tools import ToolException

from codemie_integrations.values import Refusal
from codemie_tools.base.codemie_tool import CodeMieTool
from codemie_tools.base.file_tool_mixin import FileToolMixin
from codemie_tools.base.http_result import HttpResult
from codemie_tools.base.image_constants import IMAGE_MIME_TYPES, MAX_IMAGE_SIZE_BYTES
from codemie_tools.base.script_result import ScriptResult
from codemie_tools.core.project_management.jira import core_target
from codemie_tools.core.project_management.jira.attachment_mixin import JiraAttachmentMixin
from codemie_tools.core.project_management.jira.models import JiraConfig
from codemie_tools.core.project_management.jira.tools_vars import (
    GENERIC_JIRA_TOOL,
    get_jira_tool_description,
)
from codemie_tools.core.project_management.jira.utils import (
    validate_jira_creds,
    parse_payload_params,
    process_search_response,
)

logger = logging.getLogger(__name__)

JIRA_TEST_URL: str = "/rest/api/2/myself"
JIRA_ERROR_MSG: str = "Access denied"

MAX_IMAGES_PER_RESPONSE: int = 5
SINGLE_ISSUE_PATTERN: str = r"/rest/api/\d+/issue/[A-Za-z]+-\d+$"


class JiraMultimodalResponse(BaseModel):
    """Container for Jira responses that include downloadable image attachments.

    Carries the textual API response alongside attachment metadata so that
    ``_post_process_output_content`` can lazily download and analyze images
    via a multimodal LLM, returning the analysis as text.
    """

    text: str
    image_attachments: list[dict]
    # Held privately: pydantic would coerce an `HttpResult` (a str subclass) in a field into a plain str.
    _http_result: HttpResult | None = PrivateAttr(default=None)

    def __str__(self) -> str:
        return self.text

    def to_script_result(self, max_bytes: int | None = None) -> ScriptResult:
        """Script-facing result: the HTTP result when it is known, else the text; never images."""
        if self._http_result is not None:
            return self._http_result.to_script_result(max_bytes)
        return ScriptResult(result=self.text)


class JiraInput(BaseModel):
    method: str = Field(
        ...,
        description="The HTTP method to use for the request (GET, POST, PUT, DELETE, etc.). Required parameter.",
    )
    relative_url: str = Field(
        ...,
        description="""
        Required parameter: The relative URI for JIRA REST API V2.
        URI must start with a forward slash and '/rest/api/2/...'.
        Do not include query parameters in the URL, they must be provided separately in 'params'.
        For search/read operations, you MUST always get "key", "summary", "status", "assignee", "issuetype" and
        set maxResult, until users ask explicitly for more fields.
        For single-issue GET requests, ALWAYS also include "attachment" in fields.
        """,
    )
    params: Union[str, Dict[str, Any], None] = Field(
        default=None,
        description="""
        Optional parameters to be sent in request body or query params.

        RECOMMENDED: Provide as a dictionary (dict) - this avoids JSON escaping issues with quotes, newlines, and HTML.
        LEGACY: Can also accept a JSON string, but this is error-prone for complex content.

        For search/read operations, you MUST always get "key", "summary", "status", "assignee", "issuetype" and
        set maxResult, until users ask explicitly for more fields.
        For single-issue GET requests, ALWAYS also include "attachment" in fields.
        For file attachments, specify the file name(s) to attach: {"file": "filename.ext"} for single file
        or {"files": ["file1.ext", "file2.ext"]} for multiple files.

        Dict format examples (RECOMMENDED):
        - Simple search: params={"jql": "project = PROJ", "fields": ["key", "summary"], "maxResults": 10}
        - Issue creation: params={"fields": {"project": {"key": "PROJ"}, "summary": "Title", "description": "Multi-line\\ntext"}}
        - With special fields: params={"jql": "project = X AND \\"epic link\\" = EPIC-123", "fields": ["key"]}

        JSON string format examples (LEGACY - only use if dict not available):
        - Status change by user: {"jql": "status CHANGED TO \\"Ready for Testing\\" BY \\"user@example.com\\" DURING (startOfMonth(-1), endOfMonth(-1))"}
        - Specific transition (only when user asks about FROM/TO): {"jql": "status CHANGED FROM \\"Open\\" TO \\"In Progress\\" BY \\"user@example.com\\" DURING (startOfWeek(), endOfWeek())"}
        - Date periods: this month (startOfMonth(), endOfMonth()), last month (startOfMonth(-1), endOfMonth(-1)), this week (startOfWeek(), endOfWeek()), last 2 weeks (startOfWeek(-1), endOfWeek()), specific dates with time ('2025/10/01 00:00', '2025/10/20 23:59')
        - Completed/done/developed/implemented tickets (CRITICAL - each status needs own BY, use THREE approaches): {"jql": "((status CHANGED TO \\"Closed\\" BY \\"user@example.com\\" DURING (startOfWeek(-1), endOfWeek(-1)) OR status CHANGED TO \\"Done\\" BY \\"user@example.com\\" DURING (startOfWeek(-1), endOfWeek(-1))) OR (assignee WAS \\"user@example.com\\" AND status IN (\\"Closed\\", \\"Done\\") AND updated >= -7d) OR (assignee = \\"user@example.com\\" AND status IN (\\"Closed\\", \\"Done\\") AND updated >= -7d)) AND project = PROJECTKEY"}
        - This captures: tickets user closed, tickets user worked on (was assignee), tickets user is responsible for (current assignee)
        - NOTE: Status names are case-sensitive. Use "Closed", "Done" (not "CLOSED", "DONE"). For updated field use relative dates like -7d, -30d
        """,
    )


# Paths of the calls written_refs recognises, after it normalises the URL (EPMCDME-16835)
_SEARCH_PATH = r"/rest/api/(\d+|latest)/search(/jql)?/?$"
_ISSUE_CREATE_PATH = r"/rest/api/(\d+|latest)/issue/?$"
_BULK_CREATE_PATH = r"/rest/api/(\d+|latest)/issue/bulk/?$"


class GenericJiraIssueTool(CodeMieTool, FileToolMixin, JiraAttachmentMixin):
    script_callable = True
    config: JiraConfig
    jira: Optional[Jira] = None
    chat_model: Optional[BaseChatModel] = None
    name: str = GENERIC_JIRA_TOOL.name
    description: str = GENERIC_JIRA_TOOL.description or ""
    args_schema: Type[BaseModel] = JiraInput
    issue_search_pattern: str = r"/rest/api/\d+/search"
    response_format: str = "content_and_artifact"
    # Two first calls at once (a script's parallel tool calls) must build the client once.
    _client_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)

    def is_safe(self, args: dict) -> bool:
        return core_target.is_safe(self.config, args)

    def written_refs(self, args: dict, output: str) -> tuple[str, ...] | None:
        """Issue keys a successful write call created or changed.

        Read calls (GET, HEAD, OPTIONS, and POST to a search endpoint) write nothing. An issue create names the key from the
        response body, a bulk create every key in its `issues`; any other write names the issue keys in its URL.
        A create whose response body cannot be read, or a POST to an endpoint not recognised here that names no
        key, returns None, so the caller falls back to the output itself.
        """
        if self.is_safe(args):
            return ()
        # The URL as the model may send it: with or without the leading slash, `latest` for the version, a query
        path = "/" + str(args.get("relative_url") or "").strip().split("?", 1)[0].lstrip("/")
        if re.match(_SEARCH_PATH, path):
            return ()
        method = str(args.get("method") or "").strip().upper()
        body = self._response_body(output)
        if method == "POST" and re.match(_ISSUE_CREATE_PATH, path):
            key = body.get("key") if isinstance(body, dict) else None
            # A create whose response cannot be read may still have created an issue: cannot tell, not "nothing"
            return (key,) if isinstance(key, str) and key else None
        if method == "POST" and re.match(_BULK_CREATE_PATH, path):
            issues = body.get("issues") if isinstance(body, dict) else None
            if not isinstance(issues, list):
                return None
            keys = [issue.get("key") for issue in issues if isinstance(issue, dict)]
            return tuple(key for key in keys if isinstance(key, str) and key)
        keys = tuple(dict.fromkeys(re.findall(r"\b[A-Z][A-Z0-9_]+-\d+\b", path)))
        return None if not keys and method == "POST" else keys

    @staticmethod
    def _response_body(output: str) -> Any:
        """The JSON body of an HttpResult text (`HTTP: METHOD url -> status reason {body}`), or None."""
        start = output.find("{")
        if start < 0:
            return None
        try:
            body, _ = json.JSONDecoder().raw_decode(output[start:])
        except ValueError:
            return None
        return body

    def __init__(self, config: JiraConfig):
        super().__init__(config=config)
        # Cloud integrations (OAuth 3LO or cloud PAT) use the Jira REST v3 JQL search endpoint and
        # the v3 tool description. The Jira client is built lazily (see _ensure_client) so that
        # constructing the tool during assembly does NOT resolve a per-user OAuth token — otherwise
        # an unconnected user would trip the connect gate at build time before the aggregate gate can
        # decide, and only for Jira (GitLab/Confluence already build their clients lazily).
        if self.config.auth_type == "oauth" or self.config.cloud:
            self.issue_search_pattern = r"/rest/api/3/search/jql"
            self.description = get_jira_tool_description(api_version=3)

    def _create_client(self) -> Jira:
        # OAuth-backed (Atlassian 3LO) settings authenticate with a per-user Bearer token against
        # https://api.atlassian.com/ex/jira/{cloudId}; PAT settings keep the existing basic auth.
        if self.config.auth_type == "oauth":
            access_token, base_url = self._resolve_oauth()
            jira = Jira(url=base_url, token=access_token, cloud=True)
            validate_jira_creds(jira)
            return jira

        api = core_target.core_api(self.config)
        if isinstance(api, Refusal):
            raise ToolException(f"Jira tool: the configuration is not usable: {api.reason}.")
        username, secret = core_target.credential_values(api)
        jira = Jira(
            url=self.config.url,
            username=username,
            token=None if self.config.cloud else secret,
            password=secret if self.config.cloud else None,
            cloud=self.config.cloud,
        )
        validate_jira_creds(jira)
        return jira

    def _ensure_client(self) -> Jira:
        """Build the Jira client on first use so per-user OAuth token resolution (and its connect
        gate) happens lazily at execution time, not at tool construction."""
        if self.jira is None:
            with self._client_lock:
                if self.jira is None:
                    self.jira = self._create_client()
        return self.jira

    def _resolve_oauth(self) -> tuple[str, str]:
        """Return (access_token, api_base_url) for an OAuth-backed Jira integration.

        Consults the Jira OAuth token manager so a rotated/refreshed token is picked up, and builds
        the Atlassian Cloud base URL from the acting user's cloud_id.
        """
        from langchain_core.tools import ToolException

        if not self.config.integration_id:
            raise ToolException("Jira OAuth configuration is incomplete: 'integration_id' is required.")
        from codemie.service.jira_oauth.constants import jira_api_base_url
        from codemie.service.jira_oauth.token_manager import JiraOAuthTokenManager

        manager = JiraOAuthTokenManager()
        access_token = manager.get_valid_access_token(self.config.integration_id, self.config.acting_user_id)
        cloud_id = self.config.cloud_id or manager.get_cloud_id(self.config.integration_id, self.config.acting_user_id)
        if not cloud_id:
            raise ToolException("Jira OAuth: no Atlassian site (cloud_id) is available for this account.")
        return access_token, jira_api_base_url(cloud_id)

    def execute(self, method: str, relative_url: str, params: Optional[str] = "", *args):
        return self._perform(method, relative_url, params, raise_for_status=True)

    def _execute_for_script(self, method: str, relative_url: str, params: Optional[str] = "", *args):
        """Script path: a non-2xx Jira response is returned as data with its ``http.status``, not raised."""
        return self._perform(method, relative_url, params, raise_for_status=False)

    def _perform(self, method: str, relative_url: str, params: Optional[str], *, raise_for_status: bool):
        """The request itself; ``raise_for_status`` says whether a non-2xx answer is an error (the model path)."""
        relative_url = self._checked_url(relative_url)
        self._ensure_client()
        if self._is_attachment_operation(relative_url):
            all_files = self._resolve_files()
            if all_files:
                payload_params = parse_payload_params(params)
                requested_files = self._filter_requested_files(all_files, payload_params)
                if requested_files:
                    return self._handle_file_attachments(relative_url, params, requested_files)

        payload_params = parse_payload_params(params)

        # Strip attachment-transfer control params before sending to Jira; copy first to avoid mutating caller's dict.
        # copy_attachments and ocr_images are explicit opt-ins so the tool never triggers cross-ticket copies
        # or vision-model calls unless the caller asks for them.
        source_issue_key: str | None = None
        copy_attachments = False
        ocr_images = False
        if isinstance(payload_params, dict):
            payload_params = dict(payload_params)
            source_issue_key = payload_params.pop("source_issue_key", None)
            copy_attachments = bool(payload_params.pop("copy_attachments", False))
            ocr_images = bool(payload_params.pop("ocr_images", False))

        if method == "GET":
            # Convert fields from list to comma-separated string for GET query params
            payload_params = self._normalize_fields_param(payload_params)
            response_text, response = self._handle_get_request(relative_url, payload_params, raise_for_status)
        else:
            # For POST/PUT/DELETE, keep fields as array in JSON body (Jira expects ArrayList)
            response_text, response = self._handle_non_get_request(
                method, relative_url, payload_params, raise_for_status
            )

        http_result = HttpResult(method, relative_url, response.status_code, response.reason, response_text, "spaced")
        logger.debug(str(http_result))

        if (
            method == "POST"
            and source_issue_key
            and copy_attachments
            and response.status_code in (200, 201)
            and self._is_issue_create_request(relative_url)
        ):
            new_issue_key = self._extract_created_issue_key(response_text)
            if new_issue_key:
                copy_results = self.copy_attachments_from_issue(source_issue_key, new_issue_key, run_ocr=ocr_images)
                if copy_results:
                    copied = sum(1 for r in copy_results if r["status"] == "copied")
                    ocr_count = sum(1 for r in copy_results if r.get("ocr_text"))
                    http_result = http_result.with_suffix(
                        f"\nAttachment transfer: {copied}/{len(copy_results)} copied."
                    )
                    if ocr_images:
                        http_result = http_result.with_suffix(f" {ocr_count} image(s) OCR'd.")

        if method == "GET" and self._is_single_issue_request(relative_url):
            image_attachments = self._extract_image_attachments(response)
            if image_attachments:
                multimodal = JiraMultimodalResponse(text=str(http_result), image_attachments=image_attachments)
                multimodal._http_result = http_result
                return multimodal

        return http_result

    def _checked_url(self, relative_url: str) -> str:
        """The URL to send: refuses an absolute URL on a foreign origin (a PAT setting; 3LO keeps its handling)."""
        return core_target.checked_url(self.config, relative_url)

    def _is_issue_create_request(self, relative_url: str) -> bool:
        """Check whether the URL targets issue creation (not a sub-resource or search)."""
        return bool(re.match(r"/rest/api/\d+/issue/?$", relative_url))

    def _extract_created_issue_key(self, response_text: str) -> str | None:
        """Parse the new issue key from a successful issue-create response body."""
        try:
            data = json.loads(response_text)
            return data.get("key")
        except (json.JSONDecodeError, TypeError):
            return None

    def _handle_get_request(self, relative_url, payload_params, raise_for_status: bool = True):
        response = self.jira.request(
            method="GET",
            path=relative_url,
            params=payload_params,
            advanced_mode=True,
            headers={"content-type": "application/json"},
        )
        if raise_for_status:
            self.jira.raise_for_status(response)
        if re.match(self.issue_search_pattern, relative_url):
            response_text = process_search_response(self.jira.url, response, payload_params)
        else:
            response_text = response.text
        return response_text, response

    def _handle_non_get_request(self, method, relative_url, payload_params, raise_for_status: bool = True):
        response = self.jira.request(method=method, path=relative_url, data=payload_params, advanced_mode=True)
        if raise_for_status:
            self.jira.raise_for_status(response)
        return response.text, response

    def _healthcheck(self):
        self._ensure_client()
        response = self.jira.request(
            method="GET",
            path=JIRA_TEST_URL,
            params={},
            advanced_mode=True,
            headers={"content-type": "application/json"},
        )
        if response.status_code != 200:
            raise AssertionError(JIRA_ERROR_MSG)
        try:
            data = json.loads(response.text)
        except (json.JSONDecodeError, TypeError):
            raise AssertionError(JIRA_ERROR_MSG)
        if "displayName" not in data:
            raise AssertionError(JIRA_ERROR_MSG)

    def _normalize_fields_param(self, payload_params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Normalize the 'fields' parameter to ensure it's in the format expected by Jira API.

        The Jira API expects 'fields' as a comma-separated string, but agents may pass it as a list.
        This method converts list format to string format while preserving string format.

        Args:
            payload_params: Dictionary of parameters that may contain 'fields'

        Returns:
            Dictionary with normalized 'fields' parameter
        """
        if "fields" in payload_params:
            fields = payload_params["fields"]

            # Convert list to comma-separated string
            if isinstance(fields, list):
                # Filter out non-string elements and strip whitespace
                field_strings = [str(field).strip() for field in fields if field]
                payload_params["fields"] = ",".join(field_strings)

            # Ensure string format is clean (strip whitespace from comma-separated values)
            elif isinstance(fields, str):
                # Split, strip, and rejoin to normalize whitespace
                field_list = [field.strip() for field in fields.split(",") if field.strip()]
                payload_params["fields"] = ",".join(field_list)

        return payload_params

    def _is_attachment_operation(self, relative_url: str) -> bool:
        """Check if the operation is for file attachments."""
        return "/attachments" in relative_url or "/attachment" in relative_url

    def _handle_file_attachments(
        self, relative_url: str, params: Optional[str], files_content: Dict[str, tuple]
    ) -> str:
        """
        Handle file attachment operations for Jira issues.

        Args:
            relative_url: The relative URL (used to extract issue key)
            params: Optional JSON params (can contain issue key)
            files_content: Dictionary mapping file names to (content, mime_type) tuples

        Returns:
            str: Response message indicating success or failure

        Raises:
            ToolException: If files cannot be loaded or attachment fails
        """
        from langchain_core.tools import ToolException
        import io

        issue_key = self._extract_issue_key(relative_url, params)

        try:
            results = []
            for file_name, (content, mime_type) in files_content.items():
                file_content = io.BytesIO(content)
                file_content.name = file_name

                self.jira.add_attachment_object(issue_key, file_content)

                results.append(f"Successfully attached '{file_name}' to issue {issue_key}")

            return "\n".join(results)

        except Exception as e:
            raise ToolException(f"Failed to attach files to issue {issue_key}: {str(e)}")

    def _extract_issue_key(self, relative_url: str, params: Optional[str]) -> str:
        """
        Extract issue key from relative_url or params.

        Args:
            relative_url: The relative URL (may contain issue key)
            params: Optional JSON params (may contain issue key)

        Returns:
            str: The issue key (e.g., "PROJ-123")

        Raises:
            ToolException: If issue key cannot be determined
        """
        from langchain_core.tools import ToolException

        match = re.search(r"/issue/([A-Z]+-\d+|\d+)", relative_url)
        if match:
            return match.group(1)

        if params:
            payload_params = parse_payload_params(params)
            if "issue_key" in payload_params:
                return payload_params["issue_key"]
            if "issueKey" in payload_params:
                return payload_params["issueKey"]

        raise ToolException(
            "issue_key is required for file attachment. "
            "Provide it either in the relative_url (e.g., /rest/api/{version}/issue/{issueKey}/attachments) "
            "or in params as 'issue_key'"
        )

    def _is_single_issue_request(self, relative_url: str) -> bool:
        """Check whether the URL targets a single Jira issue (not search / bulk)."""
        return bool(re.match(SINGLE_ISSUE_PATTERN, relative_url))

    def _extract_image_attachments(self, response) -> list[dict]:
        """Extract image attachment metadata from a single-issue Jira response."""
        try:
            response_json = response.json()
        except Exception as e:
            logger.warning(f"Failed to parse Jira issue response as JSON: {e}")
            return []

        fields = response_json.get("fields", {})
        if "attachment" not in fields:
            return []

        attachments = fields.get("attachment") or []
        if not attachments:
            return []

        image_attachments = []
        for att in attachments:
            mime_type = (att.get("mimeType") or "").lower()
            size = att.get("size", 0)
            content_url = att.get("content")

            if mime_type in IMAGE_MIME_TYPES and content_url and size <= MAX_IMAGE_SIZE_BYTES:
                image_attachments.append(
                    {
                        "filename": att.get("filename", "image"),
                        "content_url": content_url,
                        "mime_type": mime_type,
                        "size": size,
                    }
                )

        return image_attachments[:MAX_IMAGES_PER_RESPONSE]

    def _download_attachment_as_base64(self, content_url: str) -> str | None:
        """Download a Jira attachment using the authenticated session and return base64 data."""
        try:
            response = self.jira.request(
                method="GET",
                path=content_url,
                advanced_mode=True,
                absolute=True,
            )
            if response.status_code == 200 and response.content:
                return base64.b64encode(response.content).decode("utf-8")
        except Exception as e:
            logger.warning(f"Failed to download Jira attachment {content_url}: {e}")
        return None

    def _download_image_artifacts(self, image_attachments: list[dict]) -> list[dict] | None:
        """Download image attachments and return them as artifact dicts.

        Each artifact dict contains ``filename``, ``data`` (base64) and
        ``mime_type`` — ready to be stored on ``ToolMessage.artifact`` and
        later injected into the LLM context via a ``pre_model_hook``.
        """
        artifacts: list[dict] = []
        for att in image_attachments:
            base64_data = self._download_attachment_as_base64(att["content_url"])
            if base64_data:
                artifacts.append(
                    {
                        "filename": att["filename"],
                        "data": base64_data,
                        "mime_type": att["mime_type"],
                    }
                )
                logger.info("Downloaded Jira image artifact: %s (%d bytes)", att["filename"], att["size"])
            else:
                logger.warning("Skipping image %s - download failed", att["filename"])
        return artifacts or None

    def _limit_output_content(self, output: Any) -> Any:
        """Token-limit only the text portion; image metadata is lightweight."""
        if isinstance(output, JiraMultimodalResponse):
            limited_text, token_count = super()._limit_output_content(output.text)
            limited = JiraMultimodalResponse(
                text=limited_text if isinstance(limited_text, str) else str(limited_text),
                image_attachments=output.image_attachments,
            )
            limited._http_result = output._http_result
            return limited, token_count
        return super()._limit_output_content(output)

    def _post_process_output_content(self, mcp_tool_output: Any, *args, **kwargs) -> Any:
        """Return a ``(content, artifact)`` tuple for ``content_and_artifact``.

        When image attachments are present the artifact carries the
        downloaded base64 images; a ``pre_model_hook`` on the agent graph
        will inject them into the LLM context as ``HumanMessage`` content
        blocks.
        """
        if isinstance(mcp_tool_output, JiraMultimodalResponse) and mcp_tool_output.image_attachments:
            text = super()._post_process_output_content(mcp_tool_output.text, *args, **kwargs)
            artifacts = self._download_image_artifacts(mcp_tool_output.image_attachments)
            return text, artifacts
        if isinstance(mcp_tool_output, JiraMultimodalResponse):
            text = super()._post_process_output_content(mcp_tool_output.text, *args, **kwargs)
            return text, None
        text = super()._post_process_output_content(mcp_tool_output, *args, **kwargs)
        return text, None
