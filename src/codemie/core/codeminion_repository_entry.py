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

"""One check of a repository entry (name, url, branch), shared by the session start and the CodeMinion config.

The runtime clones each repository, so a value that could be read as a git option, carry credentials or escape its
directory is refused before anything is stored or started. The message names the position and the field only, never
the value: a refused URL may hold a secret. Imports nothing from ``rest_api``.

The session start keeps its contract: a name with a leading '-' (a directory, not a git argument) is refused only in
strict mode. ``strict`` is the CodeMinion config rule: http(s) URLs only and no leading '-' in a name. In both modes
ssh URLs (``ssh://...`` and scp-like ``host:path``) are refused with a readable message that names no value.
"""

from __future__ import annotations

from typing import Any

from codemie.core.text_redaction import has_userinfo

_ENTRY_KEYS = frozenset({"name", "url", "branch"})
_NAME_FORBIDDEN = ("/", "\\", "\x00")
# Scheme prefixes a repository URL may start with; a pattern to recognise, no request is made here.
_URL_SCHEMES = ("http://", "https://")  # NOSONAR(S5332)
_SSH_MESSAGE = "ssh is not supported; use the https address of the repository"


def _text(value: Any) -> bool:
    return isinstance(value, str) and value != "" and "\x00" not in value and not value.startswith("-")


def _name_ok(value: Any, strict: bool) -> bool:
    return (
        isinstance(value, str)
        and value not in ("", ".", "..")
        and not (strict and value.startswith("-"))
        and not any(char in value for char in _NAME_FORBIDDEN)
    )


def _is_ssh(value: Any) -> bool:
    if not _text(value):
        return False
    if "://" in value:
        return value.lower().startswith("ssh://")
    head = value.split("/", 1)[0]
    if ":" not in head:
        return False
    return head.split(":", 1)[0].lower() not in ("http", "https")


def _url_ok(value: Any, strict: bool) -> bool:
    if not _text(value):
        return False
    if strict and not value.lower().startswith(_URL_SCHEMES):
        return False
    if has_userinfo(value):  # the redaction rule's detector, so a nested URL in the query counts too
        return False
    if "://" in value:
        authority = value.split("://", 1)[1].split("/", 1)[0]
        return "@" not in authority
    # scp-like or malformed forms: any '@' before the path counts as userinfo.
    return "@" not in value.split("/", 1)[0]


def _branch_ok(value: Any) -> bool:
    return _text(value)


def _field_refusal(entry: dict, strict: bool) -> str | None:
    if not _name_ok(entry.get("name"), strict):
        return "name is not allowed"
    if _is_ssh(entry.get("url")):
        return _SSH_MESSAGE
    if not _url_ok(entry.get("url"), strict):
        return "url is not allowed"
    if "branch" in entry and not _branch_ok(entry["branch"]):
        return "branch is not allowed"
    return None


def check_repository_entry(entry: Any, index: int, *, strict: bool = False) -> str | None:
    """Return the refusal message for a repository entry, or ``None`` when it may be used."""
    if not isinstance(entry, dict):
        return f"repository {index}: must be an object"
    for key in entry:
        if key not in _ENTRY_KEYS:
            # The key is client-supplied text; the message names only the position.
            return f"repository {index}: unknown field is not allowed"
    reason = _field_refusal(entry, strict)
    return None if reason is None else f"repository {index}: {reason}"
