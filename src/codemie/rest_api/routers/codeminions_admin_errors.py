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

"""Shared HTTP error mapping for CodeMinions admin routers."""

from __future__ import annotations

from codemie.core.exceptions import ExtendedHTTPException
from codemie.service.codeminions.sessions.errors import (
    AdminForbidden,
    BulkOperationConflict,
    BulkOperationNotFound,
    SnapshotDeleteFailed,
)
from codemie.service.codeminions.sessions.messages import InvalidCursor, MessageInvalid, MessageTooBig
from codemie.service.codeminions.sessions.refusals import RetentionOver
from codemie.service.codeminions.sessions.service import (
    CodeMinionsSessionError,
    CodeMinionsUnavailable,
    InvalidStartSetup,
    SessionConflict,
    SessionNotFound,
    SessionTooLarge,
    SnapshotNotFound,
)

_SESSION_ERROR_MAP: tuple[tuple[type[CodeMinionsSessionError], int, str, str], ...] = (
    (SessionNotFound, 404, "Session not found", "not_found"),
    (SnapshotNotFound, 404, "Snapshot not found", "not_found"),
    (SessionConflict, 409, "Session state conflict", "conflict"),
    (RetentionOver, 410, "Session can no longer be continued", "retention_over"),
    (MessageTooBig, 413, "Message is too large", "message_too_big"),
    (SessionTooLarge, 422, "Request is too large or invalid", "invalid_request"),
    (InvalidStartSetup, 422, "Request is too large or invalid", "invalid_request"),
    (MessageInvalid, 422, "Message is invalid", "invalid_request"),
    (InvalidCursor, 422, "Invalid cursor", "invalid_cursor"),
)


def map_codeminions_admin_http_error(
    exc: CodeMinionsSessionError,
    *,
    snapshot_context: bool = False,
) -> ExtendedHTTPException:
    """Map domain errors from CodeMinions admin services to ``ExtendedHTTPException``."""
    if isinstance(exc, CodeMinionsUnavailable):
        return ExtendedHTTPException(
            code=503,
            message="CodeMinions provider is unavailable",
            details={"code": "provider_unavailable"},
            expected=True,
        )
    if isinstance(exc, SnapshotDeleteFailed):
        return ExtendedHTTPException(
            code=503,
            message="Snapshot deletion failed",
            details={"code": "delete_failed"},
            expected=True,
        )
    if isinstance(exc, AdminForbidden):
        return ExtendedHTTPException(code=403, message="Access denied", details={"code": "forbidden"})
    if isinstance(exc, BulkOperationNotFound):
        return ExtendedHTTPException(code=404, message="Bulk operation not found", details={"code": "not_found"})
    if isinstance(exc, BulkOperationConflict):
        return ExtendedHTTPException(
            code=409,
            message=str(exc) or "Bulk operation conflict",
            details={"code": exc.code},
        )
    if snapshot_context:
        if isinstance(exc, SessionNotFound | SnapshotNotFound):
            return ExtendedHTTPException(code=404, message="Snapshot not found", details={"code": "not_found"})
        if isinstance(exc, SessionConflict):
            return ExtendedHTTPException(code=409, message="Snapshot state conflict", details={"code": "conflict"})
    for error_type, code, message, err_code in _SESSION_ERROR_MAP:
        if isinstance(exc, error_type):
            return ExtendedHTTPException(code=code, message=message, details={"code": err_code})
    return ExtendedHTTPException(code=500, message="CodeMinions request failed")
