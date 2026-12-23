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

"""Authenticated, bounded download of one Jira attachment into the conversation workspace.

Storage is injected (``writer``) so this module stays free of ``codemie.*`` imports. Nothing is written on any
failure; every failure is one of six user-facing ``ToolException`` classes.
"""

import logging
import uuid
import zipfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

import requests
from langchain_core.tools import ToolException

from codemie_tools.base.stored_file_types import (
    ZipTooLarge,
    check_zip_uncompressed,
    lookup,
    validate_stored_filename,
)
from codemie_tools.core.project_management.jira.origin import same_origin

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT_SECONDS = 10
READ_TIMEOUT_SECONDS = 60
CHUNK_SIZE = 64 * 1024
HTTP_OK_MIN, HTTP_OK_MAX = 200, 299
HTTP_REDIRECT_MIN, HTTP_REDIRECT_MAX = 300, 399
HTTP_UNAUTHORIZED, HTTP_FORBIDDEN = 401, 403
HTTP_NOT_FOUND, HTTP_GONE, HTTP_SERVER_ERROR_MIN = 404, 410, 500
LOGIN_MARKERS = ("login", "sso")
STORED_PATH_PREFIX = "attachments"
CLOUD_CONTENT_PATH = "/rest/api/3/attachment/content"


class _AttachmentError(ToolException):
    message = ""

    def __init__(self, detail: str = ""):
        super().__init__(f"{self.message} {detail}".strip())


class AuthenticationFailed(_AttachmentError):
    message = "Jira authentication failed: the credentials were rejected or have expired. Nothing was stored."


class AccessDenied(_AttachmentError):
    message = "Jira access denied: you are not allowed to open this issue or attachment. Nothing was stored."


class UnsupportedType(_AttachmentError):
    message = "Unsupported attachment: only pptx, docx, xlsx, xlsb, pdf and csv files can be retrieved."


class TooLarge(_AttachmentError):
    message = "Attachment too large: it exceeds the configured size limit. Nothing was stored."


class EndpointUnavailable(_AttachmentError):
    message = (
        "Jira could not serve this request: the issue or file was not found, was removed, or Jira is unavailable. "
        "Jira does not say whether access is the reason. Nothing was stored."
    )


class TransferFailed(_AttachmentError):
    message = "Attachment retrieval failed: the file could not be fetched completely from Jira. Nothing was stored."


@dataclass(frozen=True)
class AttachmentPolicy:
    """What a download may touch and how much of it: the connected Jira's bases and the size limits (0 = none)."""

    allowed_bases: tuple[str, ...]
    max_bytes: int
    max_uncompressed: int
    # Jira Cloud answers the attachment ``content`` link with a redirect to a signed media host that rejects the
    # Jira credentials; the file is then fetched by its id from the authenticated API, which can return it directly.
    cloud: bool = False

    @classmethod
    def of(
        cls, allowed_bases: Iterable[str], max_bytes: int, max_uncompressed: int, *, cloud: bool = False
    ) -> "AttachmentPolicy":
        return cls(tuple(allowed_bases), max_bytes, max_uncompressed, cloud)


def raise_for_api_status(status: int) -> None:
    """Map a non-2xx Jira status to the matching typed error; returns for a 2xx."""
    if status == HTTP_UNAUTHORIZED:
        raise AuthenticationFailed
    if status == HTTP_FORBIDDEN:
        raise AccessDenied
    if status in (HTTP_NOT_FOUND, HTTP_GONE) or status >= HTTP_SERVER_ERROR_MIN:
        raise EndpointUnavailable(f"(HTTP {status}).")
    if not HTTP_OK_MIN <= status <= HTTP_OK_MAX:
        raise TransferFailed(f"(HTTP {status}).")


def _resolve_attachment(issue_json: dict, selector: str) -> dict:
    fields = issue_json.get("fields") if isinstance(issue_json, dict) else None
    attachments = (fields.get("attachment") if isinstance(fields, dict) else None) or []
    attachments = [a for a in attachments if isinstance(a, dict)]
    by_id = [a for a in attachments if str(a.get("id")) == selector]
    matches = by_id or [a for a in attachments if a.get("filename") == selector]
    if not matches:
        raise ToolException(f"Jira attachment '{selector}' was not found on this issue (use its id or exact filename).")
    if len(matches) > 1:
        raise ToolException(f"Jira attachment name '{selector}' matches more than one attachment; use its id.")
    return matches[0]


def _is_login_redirect(url: str) -> bool:
    """A sign-in page: a path segment named like a login endpoint ("login", "login.jsp", "sso") or a login host label.

    Never a substring ("glossary", "blogin"). Recognised on any host, because single sign-on is usually elsewhere;
    recognising it is all that is done, the redirect is never followed.
    """
    parsed = urlparse(url)
    segments = parsed.path.lower().split("/")
    host_label = (parsed.hostname or "").lower().split(".", 1)[0]
    return host_label in LOGIN_MARKERS or any(segment.split(".", 1)[0] in LOGIN_MARKERS for segment in segments)


def _request(tool_jira, url: str) -> requests.Response:
    # `Session.send(stream=True, allow_redirects=False)` still reads a redirect response's whole body
    # (`resolve_redirects` calls `resp.content` to free the socket), so a hostile redirect body would be buffered
    # without a limit. The prepared request is therefore handed to the transport adapter directly: the client
    # session still supplies its auth, cookies and headers, and the adapter returns the response unread.
    session = tool_jira._session
    try:
        prepared = session.prepare_request(requests.Request("GET", url, headers=tool_jira.default_headers))
        settings = session.merge_environment_settings(
            prepared.url, tool_jira.proxies, True, tool_jira.verify_ssl, tool_jira.cert
        )
        return session.get_adapter(prepared.url).send(
            prepared, timeout=(CONNECT_TIMEOUT_SECONDS, READ_TIMEOUT_SECONDS), **settings
        )
    except requests.exceptions.RequestException as e:
        logger.warning(f"Jira attachment request failed: {type(e).__name__}")
        raise TransferFailed(f"({type(e).__name__}).") from e


def _redirect_target(response: requests.Response, url: str, allowed_bases: tuple[str, ...]) -> str:
    """The same-origin location of a redirect, or the typed error; the response is closed unread either way."""
    location = urljoin(url, response.headers.get("Location") or "")
    response.close()
    # A sign-in redirect is recognised before the origin check: single sign-on is usually on another host.
    if _is_login_redirect(location):
        raise AuthenticationFailed
    if not same_origin(location, allowed_bases):
        raise TransferFailed("Jira redirected the download to another host or path, which is not followed.")
    return location


def _open_response(tool_jira, url: str, allowed_bases: tuple[str, ...]) -> requests.Response:
    """Open the download, following at most one redirect that stays on the connected Jira."""
    response = _request(tool_jira, url)
    if not HTTP_REDIRECT_MIN <= response.status_code <= HTTP_REDIRECT_MAX:
        return response
    response = _request(tool_jira, _redirect_target(response, url, allowed_bases))
    if HTTP_REDIRECT_MIN <= response.status_code <= HTTP_REDIRECT_MAX:
        response.close()
        raise TransferFailed("Jira redirected the download more than once.")
    return response


def is_web_page(response: requests.Response) -> bool:
    return "html" in (response.headers.get("Content-Type") or "").lower()


def raise_for_issue_response(response: requests.Response) -> None:
    """A non-2xx issue read keeps its typed error; a sign-in page answered in place of the issue is an auth failure."""
    raise_for_api_status(response.status_code)
    redirected_to_sign_in = bool(response.history) and _is_login_redirect(response.url)
    if redirected_to_sign_in or is_web_page(response):
        raise AuthenticationFailed("Jira returned a sign-in page instead of the issue.")


def _check_status(response: requests.Response) -> None:
    raise_for_api_status(response.status_code)
    if is_web_page(response):
        raise AuthenticationFailed("Jira returned a web page instead of the file.")


def _read_body(response: requests.Response, max_bytes: int) -> bytes:
    buffer = bytearray()
    for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
        buffer.extend(chunk)
        if 0 < max_bytes < len(buffer):
            raise TooLarge
    return bytes(buffer)


def _check_uncompressed(content: bytes, max_uncompressed: int) -> None:
    try:
        check_zip_uncompressed(content, max_uncompressed)
    except zipfile.BadZipFile as e:
        raise UnsupportedType("The file is not a valid Office document.") from e
    except ZipTooLarge as e:
        raise TooLarge("(uncompressed content).") from e


def _checked_attachment(attachment: dict, policy: AttachmentPolicy):
    """(name, stored type, declared size, metadata link) of an attachment that may be downloaded, else the typed error.

    The metadata link is not checked here: ``_fetch_url`` checks the URL that is actually requested."""
    name = attachment.get("filename") or ""
    stored_type = lookup(name)
    if stored_type is None:
        raise UnsupportedType
    try:
        validate_stored_filename(name)
    except ValueError as e:
        raise UnsupportedType(f"({e}).") from e

    declared = attachment.get("size")
    if not isinstance(declared, int) or isinstance(declared, bool) or declared < 0:
        raise TransferFailed("Jira did not report a valid attachment size.")
    if 0 < policy.max_bytes < declared:
        raise TooLarge

    url = attachment.get("content") or ""
    attachment_id = str(attachment.get("id"))
    if not attachment_id.isascii() or not attachment_id.isdigit():
        raise ToolException("Jira attachment id is not numeric; it cannot be stored.")
    return name, stored_type, declared, url


def _fetch_url(tool_jira, attachment_id: str, content_url: str, policy: AttachmentPolicy) -> str:
    """The URL to GET: the attachment's own link, or on Jira Cloud its id on the authenticated content endpoint.

    Only the URL that is requested is checked: the metadata link for Server and Data Center, the built endpoint for
    Cloud (whose metadata link is never requested). The id is already known to be numeric, and either URL goes through
    the same origin and path check, so credentials are only ever sent to the connected Jira.
    """
    if policy.cloud:
        url = f"{str(tool_jira.url).rstrip('/')}{CLOUD_CONTENT_PATH}/{attachment_id}?redirect=false"
    else:
        url = content_url
    if not same_origin(url, policy.allowed_bases):
        raise TransferFailed("The attachment link does not belong to the connected Jira.")
    return url


def _fetch(tool_jira, url: str, policy: AttachmentPolicy) -> bytes:
    response = _open_response(tool_jira, url, policy.allowed_bases)
    try:
        _check_status(response)
        return _read_body(response, policy.max_bytes)
    except requests.exceptions.RequestException as e:
        logger.warning(f"Jira attachment stream failed: {type(e).__name__}")
        raise TransferFailed(f"({type(e).__name__}).") from e
    finally:
        response.close()


def download_attachment(
    tool_jira,
    issue_json: dict,
    selector: str,
    writer: Callable[[str, bytes, str], str] | None,
    policy: AttachmentPolicy,
) -> dict:
    """Store one attachment of ``issue_json`` and return ``{"name", "workspace_path", "size"}``.

    Every download is stored under its own fresh path, so a file that was replaced, another Jira site's attachment
    with the same id, or an earlier reference can never be returned or overwritten. A ``max_bytes`` or
    ``max_uncompressed`` of 0 or less means no limit.
    """
    if writer is None:
        raise ToolException("Jira attachment retrieval needs a conversation workspace; none is available here.")
    attachment = _resolve_attachment(issue_json, selector)
    name, stored_type, declared, url = _checked_attachment(attachment, policy)
    content = _fetch(tool_jira, _fetch_url(tool_jira, str(attachment.get("id")), url, policy), policy)

    if declared == 0 and not content:
        raise ToolException("The attachment is empty; there is nothing to read. Nothing was stored.")
    if len(content) != declared:
        raise TransferFailed(f"(received {len(content)} bytes, expected {declared}).")
    if stored_type.zip_based:
        _check_uncompressed(content, policy.max_uncompressed)

    path = f"{STORED_PATH_PREFIX}/{attachment.get('id')}/{uuid.uuid4().hex}/{name}"
    stored_path = writer(path, content, stored_type.mime)
    return {"name": name, "workspace_path": stored_path, "size": len(content)}
