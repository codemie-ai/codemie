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
import mimetypes
import re
from typing import Optional, Type, Any, Dict, Union

from atlassian import Confluence
from markdownify import markdownify
from pydantic import BaseModel, Field

from codemie_tools.base.codemie_tool import DEFAULT_LIMIT_SOURCE, CodeMieTool
from codemie_tools.base.file_tool_mixin import FileToolMixin
from codemie_tools.base.generated_files import AttachmentCandidate, GeneratedFileSource, match_attachment
from codemie_tools.base.http_result import HttpResult
from codemie_tools.core.project_management.confluence.models import ConfluenceConfig
from codemie_tools.core.project_management.confluence.tools_vars import (
    CONFLUENCE_CLOUD_TOOL_DESCRIPTION,
    GENERIC_CONFLUENCE_TOOL,
)
from codemie_tools.core.project_management.confluence.utils import (
    cloud_v2_replacement,
    validate_creds,
    validate_url,
    prepare_page_payload,
    parse_payload_params,
)

logger = logging.getLogger(__name__)

# Url that is used for testing confluence integration
CONFLUENCE_TEST_URL: str = "/rest/api/user/current"
CONFLUENCE_ERROR_MSG: str = "Access denied"
ATTACHMENT_UPLOAD_URL_PATTERN: str = r"/child/attachment/?(\?.*)?$"


class ConfluenceInput(BaseModel):
    method: str = Field(
        ...,
        description="The HTTP method to use for the request (GET, POST, PUT, DELETE, etc.). Required parameter.",
    )
    relative_url: str = Field(
        ...,
        description="""
        Required parameter: The relative URI for Confluence API.
        URI must start with a forward slash and follow the API paths given in the tool description
        (e.g. '/rest/api/content/...' for Confluence Server, '/api/v2/pages' for Confluence Cloud).
        Do not include query parameters in the URL, they must be provided separately in 'params'.
        For search/read operations, you MUST always get minimum fields and set max results, until users ask explicitly for more fields.
        """.strip(),
    )
    params: Union[str, Dict[str, Any], None] = Field(
        default=None,
        description="""
        Optional parameters to be sent in request body or query params.

        RECOMMENDED: Provide as a dictionary (dict) - this avoids JSON escaping issues with quotes, newlines, and HTML.
        LEGACY: Can also accept a JSON string, but this is error-prone for complex content.

        For search/read operations, you MUST always get minimum fields and set max results, until users ask explicitly for more fields.
        For search/read operations you must generate CQL query string and pass it as params.
        For file attachments (POST/PUT to .../child/attachment), specify the exact bare name(s) or exact workspace
        path(s) (e.g. "reports/q1/out.json") of uploaded files or files generated in this conversation:
        {"file": "report.json"} for single file
        or {"files": ["file1.ext", "file2.ext"]} for multiple files. Names must match exactly.

        Dict format examples (RECOMMENDED):
        - Simple search: params={"cql": "space = DEV", "limit": 10}
        - Page creation: params={"title": "Page Title", "content": "Multi-line\\ntext with <p>HTML</p>"}

        JSON string format (LEGACY - only use if dict not available):
        - Must properly escape all quotes and special characters
        """.strip(),
    )
    is_markdown: bool = Field(
        default=False,
        description="""
        Optional boolean to indicate if the payload main content is in Markdown format.
        If true, the payload will be converted to HTML before sending to Confluence.
        """.strip(),
    )


# Output cap of a page read while no tool output limit is configured (other calls keep the shared default).
PAGE_READ_TOKENS_LIMIT = 20000


class GenericConfluenceTool(CodeMieTool, FileToolMixin):
    script_callable = True
    config: ConfluenceConfig
    name: str = GENERIC_CONFLUENCE_TOOL.name
    description: str = GENERIC_CONFLUENCE_TOOL.description
    args_schema: Type[BaseModel] = ConfluenceInput
    page_search_pattern: str = r"/rest/api/content/\d+|/api/v2/pages/\d+/?$"
    throw_truncated_error: bool = False
    page_action_prefixes: tuple[str, ...] = ("/rest/api/content", "/api/v2/pages", "/api/v2/footer-comments")
    # Injected by the toolkit service, bound to the current conversation and user; None where there is no conversation.
    generated_files: GeneratedFileSource | None = None

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        if self._is_cloud:
            self.description = CONFLUENCE_CLOUD_TOOL_DESCRIPTION

    @property
    def _is_cloud(self) -> bool:
        return self.config.auth_type == "oauth" or bool(self.config.cloud)

    def is_safe(self, args: dict) -> bool:
        return self._http_method_is_safe(args)

    def _create_client(self, url_only: bool = False) -> Confluence:
        # OAuth-backed (Atlassian 3LO) settings authenticate with a per-user Bearer token against
        # https://api.atlassian.com/ex/confluence/{cloudId}; PAT settings keep the existing basic auth.
        # url_only: the Integrations test keeps the origin/main check (URL only), so it is not blocked by token rules.
        if self.config.auth_type == "oauth":
            access_token, base_url = self._resolve_oauth()
            confluence = Confluence(url=base_url, token=access_token, cloud=True)
            if url_only:
                validate_url(confluence)
            else:
                validate_creds(confluence, oauth=True)
            return confluence

        confluence = Confluence(
            url=self.config.url,
            username=self.config.username if self.config.username else None,
            token=self.config.token if not self.config.cloud else None,
            password=self.config.token if self.config.cloud else None,
            cloud=self.config.cloud,
        )
        if url_only:
            validate_url(confluence)
        else:
            validate_creds(
                confluence,
                cloud=self.config.cloud,
                token=self.config.token,
                username=self.config.username,
            )
        return confluence

    def _resolve_oauth(self) -> tuple[str, str]:
        """Return (access_token, api_base_url) for an OAuth-backed Confluence integration."""
        from langchain_core.tools import ToolException

        if not self.config.integration_id:
            raise ToolException("Confluence OAuth configuration is incomplete: 'integration_id' is required.")
        from codemie.service.confluence_oauth.constants import confluence_api_base_url
        from codemie.service.confluence_oauth.token_manager import ConfluenceOAuthTokenManager

        manager = ConfluenceOAuthTokenManager()
        access_token = manager.get_valid_access_token(self.config.integration_id, self.config.acting_user_id)
        cloud_id = self.config.cloud_id or manager.get_cloud_id(self.config.integration_id, self.config.acting_user_id)
        if not cloud_id:
            raise ToolException("Confluence OAuth: no Atlassian site (cloud_id) is available for this account.")
        return access_token, confluence_api_base_url(cloud_id)

    def execute(
        self,
        method: str,
        relative_url: str,
        params: Optional[str] = "",
        is_markdown: bool = False,
        *args,
    ):
        return self._perform(method, relative_url, params, is_markdown)

    def _perform(self, method: str, relative_url: str, params: Optional[str], is_markdown: bool):
        confluence = self._create_client()

        if self._is_attachment_operation(method, relative_url):
            return self._handle_file_attachments(confluence, relative_url, params)

        payload_params = parse_payload_params(params)
        if method == "GET":
            response = confluence.request(method=method, path=relative_url, params=payload_params, advanced_mode=True)
            response_text = self.process_search_response(relative_url, response)
        else:
            if relative_url.startswith(self.page_action_prefixes) and is_markdown:
                payload_params = prepare_page_payload(payload_params)
            response = confluence.request(
                method=method,
                path=relative_url,
                data=payload_params,
                advanced_mode=True,
            )
            response_text = response.text
        self._raise_on_removed_cloud_endpoint(method, relative_url, response.status_code)
        http_result = HttpResult(method, relative_url, response.status_code, response.reason, response_text, "compact")
        logger.debug(str(http_result))
        return http_result

    def _raise_on_removed_cloud_endpoint(self, method: str, relative_url: str, status_code: int) -> None:
        """Atlassian removed the v1 page endpoints on Cloud (410 Gone); name the v2 call so the model can retry."""
        if status_code != 410 or not self._is_cloud:
            return
        if replacement := cloud_v2_replacement(method, relative_url):
            from langchain_core.tools import ToolException

            raise ToolException(
                f"{method} {relative_url} -> 410 Gone: Atlassian removed this v1 endpoint on Confluence Cloud. "
                f"Use the v2 API instead: {replacement}. "
                'v2 pages take "spaceId" (numeric, not the space key) and "body": '
                '{"representation": "storage", "value": "..."}; updates also need "version": {"number": <current + 1>}.'
            )

    def _limit_output_content(self, output: Any) -> Any:
        """A page read is cut at ``PAGE_READ_TOKENS_LIMIT`` while no limit is configured; any other call keeps the
        shared default, and a configured limit applies to every call. The tool's own limit is never changed."""
        if self.tokens_size_limit_source == DEFAULT_LIMIT_SOURCE and self._is_page_read(output):
            return self._truncate_to_limit(output, min(self.tokens_size_limit, PAGE_READ_TOKENS_LIMIT))
        return super()._limit_output_content(output)

    def _is_page_read(self, output: Any) -> bool:
        return (
            isinstance(output, HttpResult)
            and output.method == "GET"
            and bool(re.match(self.page_search_pattern, output.url))
        )

    def process_search_response(self, relative_url: str, response) -> str:
        if re.match(self.page_search_pattern, relative_url):
            body = markdownify(response.text, heading_style="ATX")
            return body
        return response.text

    def _healthcheck(self):
        confluence = self._create_client(url_only=True)
        response = confluence.request(method="GET", path=CONFLUENCE_TEST_URL, params={}, advanced_mode=True)
        if response.status_code != 200:
            raise AssertionError(CONFLUENCE_ERROR_MSG)
        try:
            data = json.loads(response.text)
        except (json.JSONDecodeError, TypeError):
            raise AssertionError(CONFLUENCE_ERROR_MSG)
        if "type" not in data:
            raise AssertionError(CONFLUENCE_ERROR_MSG)

    def _is_attachment_operation(self, method: str, relative_url: str) -> bool:
        """An upload is a POST/PUT to `.../child/attachment`, query string allowed."""
        return method.upper() in ("POST", "PUT") and bool(re.search(ATTACHMENT_UPLOAD_URL_PATTERN, relative_url))

    def _attachment_candidates(self) -> list[AttachmentCandidate]:
        candidates: list[AttachmentCandidate] = []
        source = self.generated_files
        uploads = list(getattr(self.config, "input_files", None) or [])
        # An upload is also registered as a workspace row pointing at the same blob; it counts as the upload only.
        upload_blobs = {(getattr(f, "owner", None), f.name, f.mime_type) for f in uploads}
        if source is not None:
            for info in source.list_generated():
                if info.blob in upload_blobs:
                    continue
                candidates.append(
                    AttachmentCandidate(
                        "generated",
                        info.name,
                        lambda info=info: source.read_generated(info),
                        info.path or info.name,
                        info.checksum,
                        info.size,
                    )
                )
        for file_obj in uploads:
            candidates.append(AttachmentCandidate("uploaded", file_obj.name, file_obj.bytes_content))
        return candidates

    @staticmethod
    def _requested_file_names(payload_params: dict[str, Any], candidates: list[AttachmentCandidate]) -> list[str]:
        from langchain_core.tools import ToolException

        raw = payload_params.get("files") or payload_params.get("file")
        names = [raw] if isinstance(raw, str) else raw
        if not names or not isinstance(names, list) or not all(isinstance(n, str) and n for n in names):
            available = ", ".join(sorted({str(c.path) for c in candidates})) or "none"
            raise ToolException(
                'Name the file(s) to attach in params: {"file": "name.ext"} or {"files": ["a.ext", "b.ext"]}. '
                f"Available files: {available}."
            )
        return names

    def _handle_file_attachments(self, confluence: Confluence, relative_url: str, params: str | None) -> str:
        """Attach uploaded or conversation-generated files, matched by exact path or bare name, to a Confluence page.

        Never reports success for a failure and never falls back to a plain request.
        """
        from langchain_core.tools import ToolException

        page_id = self._extract_page_id(relative_url, params)
        try:
            candidates = self._attachment_candidates()
        except ToolException:
            raise
        except Exception as e:
            raise ToolException(f"Could not list files available to attach: {e}") from e
        names = list(dict.fromkeys(self._requested_file_names(parse_payload_params(params), candidates)))

        matched = []
        for name in names:
            try:
                matched.append(match_attachment(name, candidates))
            except ToolException:
                if self.generated_files is None and not any(c.name == name for c in candidates):
                    raise ToolException(
                        f"File '{name}' was not found among the uploaded files, and generated files are not "
                        "available here."
                    ) from None
                raise

        # One candidate can be reached by several names (bare name and path); upload it once.
        matched = list({id(c): c for c in matched}.values())
        by_basename: dict[str, AttachmentCandidate] = {}
        for candidate in matched:
            if candidate.name in by_basename:
                raise ToolException(
                    f"Files '{by_basename[candidate.name].path or candidate.name}' and "
                    f"'{candidate.path or candidate.name}' share the name '{candidate.name}' and would overwrite "
                    "each other on the page. Attach them one at a time."
                )
            by_basename[candidate.name] = candidate

        results: list[str] = []
        for index, candidate in enumerate(matched):
            name = candidate.name
            try:
                content = candidate.load()
                if not content:
                    raise ToolException(f"File '{name}' is empty and was not attached.")
                response = self._upload_attachment(confluence, page_id, name, content)
                if not response:
                    raise ToolException(
                        f"Failed to attach file '{name}' to page {page_id}: no response from Confluence API."
                    )
            except ToolException as e:
                raise ToolException(f"{e}{self._attach_outcome(results, matched[index + 1 :])}") from e
            except Exception as e:
                raise ToolException(
                    f"Failed to attach file '{name}' to page {page_id}: {e}."
                    f"{self._attach_outcome(results, matched[index + 1 :])}"
                ) from e
            results.append(
                (
                    name,
                    f"Successfully attached file '{response.get('title', name)}' "
                    f"(ID: {response.get('id', 'unknown')}) to page {page_id}",
                )
            )

        return "\n".join(r[1] for r in results)

    def _upload_attachment(self, confluence: Confluence, page_id: str, name: str, content: bytes) -> dict | None:
        content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
        if not self._is_cloud:
            return confluence.attach_content(
                content=content, name=name, content_type=content_type, page_id=page_id, comment=None
            )
        # attach_content first reads child/attachment, removed on Cloud (410); this PUT creates or versions in one call.
        response = confluence.put(
            path=f"rest/api/content/{page_id}/child/attachment",
            data={"comment": f"Uploaded {name}.", "minorEdit": "true"},
            headers={"X-Atlassian-Token": "no-check", "Accept": "application/json"},
            files={"file": (name, content, content_type)},
        )
        return (response.get("results") or [response])[0] if response else None

    @staticmethod
    def _attach_outcome(done: list[tuple[str, str]], remaining: list[AttachmentCandidate]) -> str:
        """What a failed multi-file call already attached and never tried, so a retry covers only the rest."""
        note = f" Already attached: {', '.join(name for name, _ in done)}." if done else ""
        if remaining:
            note += f" Not attempted: {', '.join(c.name for c in remaining)}."
        return note

    def _extract_page_id(self, relative_url: str, params: Optional[str]) -> str:
        """
        Extract page_id from relative_url or params.

        Args:
            relative_url: The relative URL (may contain page_id)
            params: Optional JSON params (may contain page_id)

        Returns:
            str: The page_id

        Raises:
            ToolException: If page_id cannot be determined
        """
        from langchain_core.tools import ToolException

        # Try to extract from URL: /rest/api/content/{pageId}/child/attachment
        match = re.search(r"/content/(\d+)", relative_url)
        if match:
            return match.group(1)

        # Try to extract from params
        if params:
            payload_params = parse_payload_params(params)
            if "page_id" in payload_params:
                return payload_params["page_id"]
            if "pageId" in payload_params:
                return payload_params["pageId"]

        raise ToolException(
            "page_id is required for file attachment. "
            "Provide it either in the relative_url (e.g., /rest/api/content/{pageId}/child/attachment) "
            "or in params as 'page_id'"
        )
