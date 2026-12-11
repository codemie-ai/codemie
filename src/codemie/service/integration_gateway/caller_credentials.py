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

"""Method-override check (C133): a request may not ask the upstream to run another method than the one classified.

Caller credentials follow one rule (§5.8) with no name list: the caller's `Authorization` is never forwarded, for
every integration type. The override names are not here: the catalogue owns them (`Catalogue.method_overrides`,
type-neutral). Names match whole and case-folded over the query, the body prefix and the header names. Only names are
inspected: values are never searched, and nothing here logs.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from functools import cache
from urllib.parse import unquote

from codemie.service.integration_gateway.catalogue import NameList
from codemie.service.integration_gateway.types import E5Request

_SEPARATORS = re.compile(r"[&;]")
_DISPOSITION_LINE = re.compile(r"content-disposition:([^\r\n]*)", re.IGNORECASE)
# A `name` or RFC 2231 `name*` parameter, quoted or a bare token, with optional whitespace around "=".
_NAME_PARAM = re.compile(r'(?:^|;)\s*name\*?\s*=\s*(?:"([^"\r\n]*)"|([^;\s]+))', re.IGNORECASE)
# A JSON string followed by ":", i.e. an object key, escapes included.
_JSON_KEY = re.compile(r'"(?:[^"\\\r\n]|\\.)*"\s*:')
_FORM = "application/x-www-form-urlencoded"
_MULTIPART = "multipart/form-data"


def _normalize(name: str) -> str:
    """Field name as compared: percent-decoded once, `[..]` suffixes dropped, case-folded."""
    return unquote(name).partition("[")[0].casefold()


def _hit(names: Iterable[str], listed: frozenset[str]) -> bool:
    return any(_normalize(name) in listed for name in names)


def _param_names(text: str) -> list[str]:
    """Names of `&`/`;`-separated parameters: the part before `=`."""
    return [param.partition("=")[0] for param in _SEPARATORS.split(text) if param]


def _media_type(content_type: str | None) -> str:
    return (content_type or "").partition(";")[0].strip().lower()


def _json_keys(document: object) -> Iterable[str]:
    """Object keys at any depth, walked iteratively so nesting depth never raises."""
    stack = [document]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            yield from node
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)


def _parse_json(body: bytes) -> tuple[bool, object]:
    try:
        return True, json.loads(body.decode("utf-8"))
    except (ValueError, RecursionError):
        return False, None


def _disposition_names(text: str) -> list[str]:
    """Every `name`/`name*` parameter of every Content-Disposition line; an RFC 2231 charset'lang' prefix dropped."""
    names = []
    for line in _DISPOSITION_LINE.findall(text):
        for quoted, token in _NAME_PARAM.findall(line):
            names.append((quoted or token).rpartition("'")[2])
    return names


def _json_quoted_keys(text: str) -> list[str]:
    """Quoted keys of JSON-shaped text, string escapes decoded (`"private\\u005ftoken"` is `private_token`)."""
    keys = []
    for match in _JSON_KEY.finditer(text):
        try:
            key = json.loads(match.group(0).rstrip()[:-1].rstrip())
        except ValueError:
            continue
        keys.append(key)
    return keys


@cache
def _parameter_shaped(listed: frozenset[str]) -> re.Pattern[str]:
    names = "|".join(re.escape(name) for name in sorted(listed))
    return re.compile(rf"(?:^|[&;])(?:{names})[=\[]", re.IGNORECASE)


def _body_hit(request: E5Request, listed: frozenset[str]) -> bool:
    body = request.body_prefix
    if not body:
        return False
    media = _media_type(request.content_type)
    if request.body_complete and (media == "application/json" or media.endswith("+json")):
        parsed, document = _parse_json(body)
        if parsed:
            return _hit(_json_keys(document), listed)
    text = body.decode("latin-1")
    if media == _FORM:
        return _hit(_param_names(text), listed)
    if media == _MULTIPART:
        return _hit(_disposition_names(text), listed)
    return (
        _parameter_shaped(listed).search(text) is not None
        or _hit(_json_quoted_keys(text), listed)
        or _hit(_disposition_names(text), listed)
    )


def find_method_override(request: E5Request, listed: NameList) -> bool:
    """True when the request carries a header or a parameter/body field name of `listed`."""
    names, headers = listed.params, listed.headers
    if any(header.lower() in headers for header in request.header_names):
        return True
    if not names:
        return False
    if request.raw_query and _hit(_param_names(request.raw_query), names):
        return True
    return _body_hit(request, names)
