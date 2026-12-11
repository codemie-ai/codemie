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

"""The display-only `request` preview of an approval card.

Pure: no I/O, no logging. The preview is shown to the owner and never binds anything.
"""

from __future__ import annotations

from typing import Any

from codemie.service.integration_gateway.protocol import PREVIEW_BODY_BYTES, ProtocolRequest, RawFacts
from codemie.service.integration_gateway.protocol_git import GIT_SMART_HTTP

__all__ = ["PREVIEW_BODY_BYTES", "request_preview"]


def request_preview(  # noqa: PLR0913  # collaborators injected explicitly
    method: str,
    normalized_url: str,
    content_type: str | None,
    body_prefix: bytes,
    body_complete: bool,
    push: bool,
) -> dict[str, Any]:
    """The card's display-only `request`: {method, url, headers?, body?, body_truncated?}; never binds anything."""
    # kept for the existing tests; remove in F25
    request = ProtocolRequest(
        method,
        "",
        normalized_url,
        raw=RawFacts(body_complete=body_complete),
        content_type=content_type,
        body_prefix=body_prefix,
    )
    return GIT_SMART_HTTP.preview(request, "push" if push else "write")
