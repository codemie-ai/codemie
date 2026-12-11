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

"""DB-free helpers for the E7 audit rows: fingerprint, the bounded fields copied from a request, and `audit_record`.

`audit_record` is the one builder of an E7 row (AR-8): the decision path and the alerts endpoint both use it, so the
id, method, request-id and trace-id rules live here only.
"""

from __future__ import annotations

import re
from hashlib import sha256
from typing import TYPE_CHECKING
from uuid import uuid4

if TYPE_CHECKING:
    from codemie.service.integration_gateway.seams import AuditCaller, AuditRecord

_TRACEPARENT = re.compile(r"00-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}")
_REQUEST_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_METHOD = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]{1,16}")


def credential_fingerprint(secret: str) -> str:
    """`sha256:` plus 16 hex chars of the delivered credential value (the plan's `Authorization` header value)."""
    return "sha256:" + sha256(secret.encode()).hexdigest()[:16]


def trace_id_from(traceparent: str | None) -> str | None:
    """The 32-hex trace id of a valid W3C traceparent, None when malformed or all zero."""
    match = _TRACEPARENT.fullmatch(traceparent or "")
    if match is None or match.group(1) == "0" * 32:
        return None
    return match.group(1)


def bounded_id(value: str | None) -> str | None:
    """The value when it is 1 to 128 chars of `[A-Za-z0-9._:-]`, else None."""
    return value if value is not None and _REQUEST_ID.fullmatch(value) else None


def request_id_for_audit(value: str | None) -> str | None:
    """The request id when it is at most 128 chars of `[A-Za-z0-9._:-]`, else None."""
    return bounded_id(value)


def method_for_audit(value: str | None) -> str | None:
    """The method when it is an HTTP token of at most 16 chars, else None."""
    return value if value is not None and _METHOD.fullmatch(value) else None


# keyword-only params that mirror a stored row
def audit_record(  # noqa: PLR0913
    decision: str,  # NOSONAR(S107)
    *,
    time: str,
    source: str,
    caller: AuditCaller | None,
    method: str | None = None,
    url: str | None = None,
    route: str | None = None,
    request_id: str | None = None,
    traceparent: str | None = None,
    reason: str | None = None,
    approval_id: str | None = None,
    credential_id: str | None = None,
    credential_fp: str | None = None,
    tool_call_id: str | None = None,
) -> AuditRecord:
    """One E7 row with a fresh id. `url` must already be in its audit form; `method`, `request_id`, `tool_call_id` and
    `traceparent` are taken raw and bounded here (an invalid value is stored as null)."""
    from codemie.service.integration_gateway.seams import AuditRecord

    return AuditRecord(
        id=uuid4().hex,
        time=time,
        source=source,
        caller=caller,
        method=method_for_audit(method),
        url=url,
        route=route,
        request_id=request_id_for_audit(request_id),
        trace_id=trace_id_from(traceparent),
        decision=decision,
        reason=reason,
        approval_id=approval_id,
        credential_id=credential_id,
        credential_fp=credential_fp,
        tool_call_id=bounded_id(tool_call_id),
    )
