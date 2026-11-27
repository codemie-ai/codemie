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

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from http import HTTPStatus
from time import monotonic
from urllib.parse import urlsplit

import requests
from langchain_core.tools import ToolException

_ID = r"[A-Za-z0-9_!.-]+"
_SITE_ID = r"[A-Za-z0-9_.,-]+"
_ITEM_PATH = re.compile(rf"(?:/sites/{_SITE_ID}/drive|/drives/{_ID})/items/{_ID}")
_METADATA_LIMIT = 64 * 1024
_DOWNLOAD_TIMEOUT = 60
_REDIRECTS = {301, 302, 303, 307, 308}
_RETRIEVAL_ERROR = "SharePoint file retrieval failed. Check the file and try again."
_ACCESS_ERROR = "SharePoint file was not found or you do not have permission to access it."


@dataclass(frozen=True)
class DriveFile:
    path: str
    name: str
    size: int
    web_url: str | None


def _is_sharepoint_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        return bool(
            parsed.scheme == "https"
            and parsed.hostname
            and parsed.hostname.endswith(".sharepoint.com")
            and parsed.port in (None, 443)
            and parsed.username is None
            and parsed.password is None
            and not parsed.fragment
            and not any(char.isspace() or char == "\\" for char in url)
        )
    except ValueError:
        return False


def _check_status(response: requests.Response) -> None:
    if response.status_code == HTTPStatus.UNAUTHORIZED:
        raise ToolException("SharePoint sign-in expired. Reconnect the integration in Settings and try again.")
    if response.status_code in (403, 404):
        raise ToolException(_ACCESS_ERROR)
    if response.status_code != HTTPStatus.OK:
        raise ToolException(f"SharePoint file retrieval failed (HTTP {response.status_code}).")


def _read_body(response: requests.Response, limit: int) -> bytes:
    advertised_size = response.headers.get("Content-Length", "")
    if advertised_size.isascii() and advertised_size.isdecimal() and int(advertised_size) > limit:
        raise ToolException("SharePoint file retrieval exceeded the size limit.")
    deadline = monotonic() + _DOWNLOAD_TIMEOUT
    body = bytearray()
    for chunk in response.iter_content(chunk_size=64 * 1024):
        if monotonic() >= deadline:
            raise ToolException("SharePoint file retrieval timed out.")
        if len(body) + len(chunk) > limit:
            raise ToolException("SharePoint file retrieval exceeded the size limit.")
        body.extend(chunk)
    return bytes(body)


def resolve_file(send: Callable[..., requests.Response], path: str) -> DriveFile:
    path = path.removesuffix("/content")
    if not _ITEM_PATH.fullmatch(path) or any(segment in {".", ".."} for segment in path.split("/")):
        raise ToolException("Use a Graph drive-item path, such as /drives/{drive-id}/items/{item-id}.")
    try:
        with send(
            "GET",
            path,
            {"params": {"$select": "name,file,size,webUrl"}, "stream": True, "allow_redirects": False},
        ) as response:
            _check_status(response)
            item = json.loads(_read_body(response, _METADATA_LIMIT))
    except (requests.RequestException, ValueError):
        raise ToolException(_RETRIEVAL_ERROR) from None
    if not isinstance(item, dict) or not isinstance(item.get("file"), dict):
        raise ToolException("The selected SharePoint item is not a file.")
    name, size, web_url = item.get("name"), item.get("size"), item.get("webUrl")
    if not isinstance(name, str) or not name.strip() or type(size) is not int or size < 0:
        raise ToolException("SharePoint returned invalid file metadata.")
    return DriveFile(path, name, size, web_url if isinstance(web_url, str) and _is_sharepoint_url(web_url) else None)


def fetch_file(send: Callable[..., requests.Response], file: DriveFile, limit: int) -> bytes:
    if file.size > limit:
        raise ToolException(f"SharePoint file exceeds the {limit // (1024 * 1024)} MiB limit for this operation.")
    try:
        with send("GET", f"{file.path}/content", {"stream": True, "allow_redirects": False}) as response:
            if response.status_code in _REDIRECTS:
                location = response.headers.get("Location", "")
                if not _is_sharepoint_url(location):
                    raise ToolException("SharePoint returned an untrusted file download URL.")
                with requests.get(location, timeout=_DOWNLOAD_TIMEOUT, stream=True, allow_redirects=False) as download:
                    if download.status_code in (403, 404):
                        raise ToolException(_ACCESS_ERROR)
                    if download.status_code != HTTPStatus.OK:
                        raise ToolException(f"SharePoint file transfer failed (HTTP {download.status_code}).")
                    body = _read_body(download, limit)
            else:
                _check_status(response)
                body = _read_body(response, limit)
    except requests.RequestException:
        raise ToolException(_RETRIEVAL_ERROR) from None
    if len(body) != file.size:
        raise ToolException("SharePoint file size changed or the transfer was incomplete. Try again.")
    return body
