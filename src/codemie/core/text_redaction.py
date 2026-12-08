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

"""Shared redaction of URLs and free text shown to users, written to audit, or bound into approvals.

One rule set, two entry points: ``redact_url`` for one isolated URL and ``redact_text`` for free text that may hold
several. A URL loses its userinfo, every query value becomes ``***`` (names in ``kept_query`` keep theirs), and known
token shapes become ``***``. ``has_userinfo`` and ``has_token`` detect the same shapes without masking.

A ``://`` run that ends with the cut mark ``…`` before its authority ends (no ``/``, ``?`` or ``#`` after ``://``) is
masked whole in ``redact_text``: the cut may fall inside userinfo, so nothing in it can be shown. This rule masks only;
no detector reports it.

Only string operations and regexes run here, so no ``str`` input raises. Every pattern starts at a literal anchor
(``://``, ``bearer``, a token prefix) and its runs are possessive, so a large or hostile input stays linear.
"""

from __future__ import annotations

import re
from typing import Any

_MASK = "***"  # the same mask as codemie.core.utils
_CUT_MARK = "…"  # the runtime cuts a ``$`` line at 1 KB and appends this mark

# A URL inside free text: from ``://`` up to whitespace or a quote, so shell-quoted URLs end at their quote.
_TEXT_URL = re.compile(r"://[^\s'\"]*+")
# Userinfo for detection: ``://`` then an authority run that reaches an ``@`` before ``/``, ``?``, ``#`` or whitespace.
_USERINFO = re.compile(r"://[^/?#@\s]*+@")

_TOKEN_RUN = r"[A-Za-z0-9_-]"  # noqa: S105 - not a credential
_BEARER_RUN = r"[A-Za-z0-9_~+/=-]++"
# ``Bearer`` and its optional quote stay; the token, dotted runs included, is masked. A trailing ``.`` is not a run.
_BEARER = re.compile(rf"\b(bearer\s++[\"']?){_BEARER_RUN}(?:\.++{_BEARER_RUN})*+", re.IGNORECASE)
_TOKEN = re.compile(
    rf"\b(?:glpat-{_TOKEN_RUN}++(?:\.{_TOKEN_RUN}++)*+"
    rf"|github_pat_{_TOKEN_RUN}++"
    rf"|ghp_{_TOKEN_RUN}++"
    rf"|sk-{_TOKEN_RUN}{{16}}{_TOKEN_RUN}*+)"
)


def redact_url(url: str, *, kept_query: frozenset[str] = frozenset()) -> str:
    """*url* (one isolated URL, may be relative) without userinfo and with every query value replaced by ``***``.

    Userinfo runs from ``://`` (or a leading ``//``) to the last ``@`` before the first ``/``, ``?`` or ``#``. The
    query starts at the first ``?`` and splits on ``&``: ``name=value`` becomes ``name=***`` unless *name* is in
    *kept_query*, and a segment without ``=`` becomes ``***``. The token rule runs on the query only, never on the path.
    """
    url = _strip_userinfo(url)
    head, separator, query = url.partition("?")
    if not separator:
        return url
    return f"{head}?{_mask_tokens(_mask_query(query, kept_query))}"


def redact_text(text: str, *, kept_query: frozenset[str] = frozenset()) -> str:
    """*text* with every ``://`` URL passed through ``redact_url`` and the token rule applied to the whole text.

    A ``://`` run cut by ``…`` inside its authority becomes ``://***…``.
    """
    text = _TEXT_URL.sub(lambda match: _redact_text_url(match[0], kept_query), text)
    return _mask_tokens(text)


def _redact_text_url(run: str, kept_query: frozenset[str]) -> str:
    if run.endswith(_CUT_MARK) and not any(delimiter in run[3:] for delimiter in "/?#"):
        return "://" + _MASK + _CUT_MARK
    return redact_url(run, kept_query=kept_query)


def has_userinfo(text: str) -> bool:
    """Whether a ``://`` URL in *text* carries userinfo, by the authority bound of ``redact_url``."""
    return _USERINFO.search(text) is not None


def has_token(text: str) -> bool:
    """Whether *text* holds a token shape that ``redact_text`` masks, with the same minimum lengths."""
    return _BEARER.search(text) is not None or _TOKEN.search(text) is not None


def redact_values(value: Any) -> Any:
    """*value* with ``redact_text`` applied to every string inside it, walking nested dicts and lists."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {key: redact_values(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_values(item) for item in value]
    return value


def _strip_userinfo(url: str) -> str:
    if url.startswith("//"):  # a scheme-relative URL: its authority starts right after the ``//``
        start = 2
    else:
        start = url.find("://")
        if start < 0:
            return url
        start += 3
    end = len(url)
    for delimiter in "/?#":
        found = url.find(delimiter, start, end)
        if found >= 0:
            end = found
    at = url.rfind("@", start, end)
    if at < 0:
        return url
    return url[:start] + url[at + 1 :]


def _mask_query(query: str, kept_query: frozenset[str]) -> str:
    return "&".join(_mask_segment(segment, kept_query) for segment in query.split("&"))


def _mask_segment(segment: str, kept_query: frozenset[str]) -> str:
    if not segment:
        return segment
    name, separator, _ = segment.partition("=")
    if not separator:
        return _MASK
    if name in kept_query:
        return segment
    return f"{name}={_MASK}"


def _mask_tokens(text: str) -> str:
    text = _BEARER.sub(lambda match: f"{match[1]}{_MASK}", text)
    return _TOKEN.sub(_MASK, text)
