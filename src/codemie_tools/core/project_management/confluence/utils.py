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
import re
from json import JSONDecodeError
from typing import Dict, Any, Union

from atlassian import Confluence
from langchain_core.tools import ToolException
from markdown import markdown

try:
    # Try using the direct imports first (for production)
    from codemie_tools.base.utils import clean_json_string
except ModuleNotFoundError:
    # Fall back to relative imports (for tests)
    from src.codemie_tools.base.utils import clean_json_string

logger = logging.getLogger(__name__)


def validate_url(confluence: Confluence) -> None:
    """URL-only check (the origin/main behaviour); used by the Integrations test, which must stay unchanged."""
    if confluence.url is None or confluence.url == "":
        logger.error("Confluence URL is required. Seems there no Confluence credentials provided.")
        raise ToolException("Confluence URL is required. You should provide Confluence credentials in 'Integrations'.")


def validate_creds(
    confluence: Confluence,
    *,
    oauth: bool = False,
    cloud: bool = False,  # noqa: ARG001  # kept: callers pass it; the credential checks that used it are gone
    token: str | None = None,
    username: str | None = None,
) -> None:
    if confluence.url is None or confluence.url == "":
        # Credentials configured: the URL is the only thing missing, so say that. Nothing configured: say both.
        if oauth or token or username:
            validate_url(confluence)
        logger.error("Confluence URL and credentials are missing. Seems there no Confluence credentials provided.")
        raise ToolException("Confluence URL and credentials are missing. You should provide them in 'Integrations'.")


def prepare_page_payload(payload: dict) -> dict:
    """Convert Confluence payload from Markdown to HTML.

    Handles the v1 shape (body.storage.value) and the v2 shape (body.value with representation "storage").
    """
    body = payload.get("body")
    if not isinstance(body, dict):
        return payload

    if isinstance(body.get("storage"), dict) and (value := body["storage"].get("value")):
        body["storage"]["value"] = markdown(value)  # convert markdown to HTML
    elif (value := body.get("value")) and body.get("representation", "storage") == "storage":
        body["value"] = markdown(value)
        body.setdefault("representation", "storage")

    return payload


# v1 endpoints Atlassian still serves on Cloud: CQL search and page restrictions (attachment upload is handled apart).
_V1_KEPT_ON_CLOUD = re.compile(r"^/rest/api/content/(?:search|\d+/restriction)(?:/|$)")
_V1_PAGE_CHILD_TO_V2 = {"child/attachment": "attachments", "child/comment": "footer-comments", "label": "labels"}


def cloud_v2_replacement(method: str, path: str) -> str | None:
    """The Confluence Cloud v2 call that replaces a removed v1 content/space endpoint, None when v1 is still served."""
    path = "/" + path.split("?", 1)[0].strip("/")
    if not path.startswith(("/rest/api/content", "/rest/api/space")) or _V1_KEPT_ON_CLOUD.match(path):
        return None

    method = method.upper()
    if path.startswith("/rest/api/space"):
        return 'GET /api/v2/spaces (params {"keys": "SPACEKEY"} finds one space and returns its numeric id)'
    if path == "/rest/api/content":
        return (
            "POST /api/v2/pages (a comment: POST /api/v2/footer-comments)" if method == "POST" else "GET /api/v2/pages"
        )

    if match := re.fullmatch(r"/rest/api/content/(\d+)(?:/(.+))?", path):
        page_id, child = match.groups()
        if child is None:
            if method in ("PUT", "DELETE"):
                return f"{method} /api/v2/pages/{page_id}"
            return f'GET /api/v2/pages/{page_id} (params {{"body-format": "storage"}} returns the body)'
        if child == "child/comment" and method == "POST":
            return f'POST /api/v2/footer-comments (with "pageId": "{page_id}")'
        if child in _V1_PAGE_CHILD_TO_V2 and method == "GET":
            return f"GET /api/v2/pages/{page_id}/{_V1_PAGE_CHILD_TO_V2[child]}"
        return None  # v2 has no known equivalent: leave the 410 as it is
    return "/api/v2/pages or /api/v2/spaces"


def parse_payload_params(params: Union[str, Dict[str, Any], None]) -> Dict[str, Any]:
    """
    Parse Confluence payload parameters.

    Accepts either a dictionary (recommended) or a JSON string (legacy).
    Using a dictionary is preferred as it avoids JSON escaping issues.

    Args:
        params: Dictionary of parameters (recommended) or JSON string (legacy), or None

    Returns:
        Dictionary representation of the parameters

    Raises:
        ToolException: If the params format is invalid
    """
    if not params:
        return {}

    # Handle dict directly (no serialization/parsing round-trip needed)
    if isinstance(params, dict):
        return params

    # Handle string for backward compatibility
    if isinstance(params, str):
        try:
            return json.loads(clean_json_string(params))
        except JSONDecodeError as e:
            error_detail = f"at line {e.lineno}, column {e.colno}" if hasattr(e, "lineno") else ""
            logger.error(f"Confluence tool: JSON parsing failed {error_detail}: {e.msg}")

            # Sanitize params for logging (truncate long strings)
            params_preview = params[:200] + "..." if len(params) > 200 else params

            raise ToolException(
                f"Confluence tool exception. Passed 'params' string is not valid JSON.\n"
                f"Error: {e.msg} {error_detail}\n"
                f"Preview: {params_preview}\n"
                f"Tip: Use dict format instead of JSON string to avoid escaping issues.\n"
                f"Example: params={{'title': 'Page Title', 'content': 'Multi-line\\ntext'}}\n"
                f"Please correct and send again."
            )

    raise ToolException(
        f"Invalid params type: {type(params).__name__}. Expected dict (recommended), str (legacy), or None."
    )
