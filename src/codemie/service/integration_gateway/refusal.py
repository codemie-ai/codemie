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

"""Refusal text for an unknown host: the host, why it is refused and what to ask, one line, bounded."""

from __future__ import annotations

import re
from typing import Literal

# A DNS name is at most 253 characters; the placeholder stands in for any character outside the host form.
_MAX_HOST_LENGTH = 253
_NON_HOST = re.compile(r"[^A-Za-z0-9.\-:\[\]]")
_PLACEHOLDER = "?"
_TEXTS = {
    "no_integration": (
        "{host} is not reachable from this session: there is no integration for it and it is not a public host for "
        "this session. To reach it, add an integration for {host}, or add {host} as a public host to the session's "
        "configuration."
    ),
    "outside_groups": (
        "{host} is a public host outside this session's groups, so the session cannot reach it. To reach it, add "
        "{host} to a public host group in the session's configuration."
    ),
}


def unknown_host_refusal(kind: Literal["no_integration", "outside_groups"], host: str) -> str:
    """The one-line refusal for `host`: non-host characters become `?`, the host is cut at 253 characters."""
    safe = _NON_HOST.sub(_PLACEHOLDER, host)[:_MAX_HOST_LENGTH] or _PLACEHOLDER
    return _TEXTS[kind].format(host=safe)
