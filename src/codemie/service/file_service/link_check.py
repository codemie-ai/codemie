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


"""Warn-only check for a file link in a final answer that looks like an altered tool link.

The answer is never rewritten; at most one fixed line is appended after a blank line. Any failure
returns the answer unchanged. A link that is not identical to a tool-produced link is flagged when:
- it decodes to the same file name and type as a tool link (an altered owner or other part), or
- it does not decode but is within two edits of a tool token (a typo that corrupted the token), or
- it decodes to a name or type within two edits of a tool link's, under the same owner, and that file
  does not exist in storage (a typo that still decodes, an inserted or deleted character).
A near-match that points at a file that exists is a different file, not an altered link.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable

from codemie.service.file_service.sandbox_links import SANDBOX_FILE_RE, SANDBOX_FILE_PREFIX
from codemie_tools.base.file_object import FileObject

logger = logging.getLogger(__name__)

WARNING_MARKER = "Warning (link check):"
WARNING_LINE = (
    f"{WARNING_MARKER} a file link in this answer differs from a file link produced by a tool in this "
    "conversation; it may not open."
)

MAX_DISTANCE = 2
MAX_ANSWER_LINKS = 50
MAX_TOOL_TOKENS = 200
MAX_TOKEN_LENGTH = 2048

# (file name, owner, mime type) -> True when the file exists in storage.
FileExists = Callable[[str, str, str], bool]


def _bounded_distance(a: str, b: str, cutoff: int) -> int:
    """Levenshtein distance, or `cutoff + 1` as soon as it is known to exceed `cutoff`."""
    if abs(len(a) - len(b)) > cutoff:
        return cutoff + 1
    if len(a) < len(b):
        a, b = b, a
    previous = list(range(len(b) + 1))
    for i, char_a in enumerate(a, start=1):
        current = [i]
        for j, char_b in enumerate(b, start=1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (char_a != char_b)))
        if min(current) > cutoff:
            return cutoff + 1
        previous = current
    return min(previous[-1], cutoff + 1)


def _decode(token: str) -> FileObject | None:
    """The file a token names, or None when the token does not decode to name, type and owner."""
    try:
        return FileObject.from_encoded_url(token)
    except Exception:  # noqa: BLE001 - a corrupted token is an expected input
        return None


def storage_file_exists(name: str, owner: str, mime_type: str) -> bool:
    """True unless the current file repository confirms the file is missing.

    Any other outcome (a storage error, a backend that signals a miss differently) reads as "exists":
    the check is warn-only and must not warn on what it could not verify.
    """
    from codemie.repository.repository_factory import FileRepositoryFactory  # lazy: keeps this module a leaf

    try:
        FileRepositoryFactory().get_current_repository().read_file(name, owner, mime_type)
    except FileNotFoundError:
        return False
    except Exception:  # noqa: BLE001
        logger.debug("File existence check inconclusive", exc_info=True)
    return True


def _near(a: str, b: str) -> bool:
    return _bounded_distance(a, b, MAX_DISTANCE) <= MAX_DISTANCE


def _is_altered(token: str, tool_tokens: list[str], file_exists: FileExists | None) -> bool:
    if token in tool_tokens:
        return False
    decoded = _decode(token)
    if decoded is None:
        return any(_near(token, tool_token) for tool_token in tool_tokens)
    for tool_token in tool_tokens:
        tool_file = _decode(tool_token)
        if tool_file is None:
            continue
        if decoded.name == tool_file.name and decoded.mime_type == tool_file.mime_type:
            return True
        if file_exists is None or decoded.owner != tool_file.owner:
            continue
        name_gap = _bounded_distance(decoded.name, tool_file.name, MAX_DISTANCE)
        type_gap = _bounded_distance(decoded.mime_type, tool_file.mime_type, MAX_DISTANCE)
        if name_gap + type_gap <= MAX_DISTANCE and not file_exists(decoded.name, decoded.owner, decoded.mime_type):
            return True
    return False


def _answer_tokens(answer: str) -> list[str]:
    links = SANDBOX_FILE_RE.findall(answer)[:MAX_ANSWER_LINKS]
    return [link[len(SANDBOX_FILE_PREFIX) :] for link in links]


def append_link_warning(
    answer: str,
    tool_tokens: Iterable[str],
    user_tokens: Iterable[str] = (),
    file_exists: FileExists | None = None,
) -> str:
    """Append one warning line when an answer link looks like an altered tool-produced link."""
    try:
        if not isinstance(answer, str) or SANDBOX_FILE_PREFIX not in answer:
            return answer
        known = [t for t in tool_tokens if isinstance(t, str) and len(t) <= MAX_TOKEN_LENGTH][:MAX_TOOL_TOKENS]
        if not known:
            return answer
        user_known = {t for t in user_tokens if isinstance(t, str)}
        for token in _answer_tokens(answer):
            if token in user_known:
                continue
            if len(token) <= MAX_TOKEN_LENGTH and _is_altered(token, known, file_exists):
                return f"{answer}\n\n{WARNING_LINE}"
        return answer
    except Exception:  # noqa: BLE001 - warn-only check must never break the run
        logger.debug("Link check failed, answer left unchanged", exc_info=True)
        return answer
