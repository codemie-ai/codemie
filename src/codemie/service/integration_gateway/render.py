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

"""Caller's answer: renders an Allow/Deny decision as an HttpAnswer. Adapters only carry it on their wire."""

from __future__ import annotations

import json

from codemie.service.integration_gateway.protocol_registry import PROTOCOLS
from codemie.service.integration_gateway.types import Allow, Deny, DenyReason, HttpAnswer

_JSON = "application/json"
_TEXT = "text/plain; charset=utf-8"
_NO_STORE = ("Cache-Control", "no-store")
# Seconds an `unavailable` answer asks the client to wait before it retries (HTTP Retry-After).
RETRY_AFTER_SECONDS = 1
# Reasons that are not a policy decision (AR-2): rendered 503 with Retry-After, never 403.
_NOT_POLICY = frozenset({DenyReason.UNAVAILABLE, DenyReason.INTERNAL})


def render(decision: Allow | Deny, raw_path: str | None) -> HttpAnswer:
    """Allow -> 200 with Authorization (kind `allow+credential` only) and the allow's neutral upstream (if any).

    Deny -> 403, never Authorization, never cached; only a policy deny is a 403. `unavailable` (overload, the decision
    budget, a failed audit write) and `internal` (a seam that raised, an undeliverable credential, a failed commit) are
    not policy denies (AR-2): 503 with `Retry-After: RETRY_AFTER_SECONDS`, otherwise rendered as a deny.

    A deny body is JSON, or one text line when a protocol handler's `text_deny_path` matches the raw request path,
    whatever the route or integration (its clients print the line verbatim): "<reason>: <message>" plus
    " (approval_id: <id>)" when an approval exists. The match is type-blind: a deny can come before any integration
    (and its path class) is selected, so every handler of the default registry is asked. With no path: JSON.
    """
    if isinstance(decision, Allow):
        credential = (("Authorization", decision.authorization),) if decision.authorization is not None else ()
        return HttpAnswer(200, (*credential, _NO_STORE), None, b"", decision.upstream)
    status = 403
    headers = [_NO_STORE]
    if decision.reason in _NOT_POLICY:
        status = 503
        headers.append(("Retry-After", str(RETRY_AFTER_SECONDS)))
    if decision.approval_id is not None:
        headers.append(("x-codemie-approval-id", decision.approval_id))
    if raw_path is not None and _text_deny(raw_path):
        return HttpAnswer(status, tuple(headers), _TEXT, _text_line(decision).encode("utf-8"))
    body = json.dumps(decision.to_json(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return HttpAnswer(status, tuple(headers), _JSON, body)


def _text_deny(raw_path: str) -> bool:
    """Whether any handler of the default registry renders a deny of this raw path as one text line."""
    return any(
        handler.text_deny_path is not None and handler.text_deny_path.search(raw_path) is not None
        for handler in PROTOCOLS.handlers.values()
    )


def _text_line(deny: Deny) -> str:
    suffix = f" (approval_id: {deny.approval_id})" if deny.approval_id is not None else ""
    return f"{deny.reason.value}: {deny.message}{suffix}\n"
