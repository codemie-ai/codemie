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

"""Answer text for a minion: a Markdown link to a workspace file is shown as its label (EPMCDME-18557).

The files of a turn are shown as cards under the answer, so a link the minion writes to a file path would lead nowhere.
Pure: no read, no state."""

from __future__ import annotations

import re

# A Markdown link: ``[label](destination)``, the destination an angle-bracket form or one without spaces or parentheses.
# An image (``![alt](...)``) is not matched.
_MARKDOWN_LINK = re.compile(r"(?<!!)\[(?P<label>[^\]\n]*)\]\((?P<dest><[^<>\n]*>|[^()\s]+)\)")
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*:")
_FILES_API = "/v1/files/"


def _is_file_path(dest: str) -> bool:
    """A destination that names a file by path: no scheme (``https:``, ``mailto:``, ``sandbox:``), not an anchor, not
    protocol-relative and not the files API link."""
    inner = dest[1:-1] if dest.startswith("<") else dest
    if not inner or inner.startswith(("#", "//", _FILES_API)):
        return False
    return _SCHEME.match(inner) is None


def drop_file_links(text: str) -> str:
    """``text`` with each Markdown link to a file path rendered as its label; any other link and bare paths stay."""
    if not text or "](" not in text:
        return text

    def label_of(match: re.Match[str]) -> str:
        return match.group("label") if _is_file_path(match.group("dest")) else match.group(0)

    return _MARKDOWN_LINK.sub(label_of, text)
