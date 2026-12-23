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

"""The HTTP answer of a refused CodeMinion user request: the user session routes' and the conversation send's.

A typed ``CodeMinionsSessionError`` becomes an ``ExtendedHTTPException`` with ``details={"reason": ...}`` when the
error names a reason; ``CodeMinionsUnavailable`` is a 503, an unmapped error a 500.
"""

from __future__ import annotations

from codemie.configs.logger import logger
from codemie.core.exceptions import ExtendedHTTPException
from codemie.service.codeminions.sessions.errors import (
    CodeMinionsSessionError,
    CodeMinionsUnavailable,
    MessageInvalid,
    MessageTooBig,
    SessionConflict,
    SessionNotFound,
)
from codemie.service.codeminions.sessions.refusals import (
    AdmissionBusy,
    MemberConcurrency,
    MemberQuota,
    ProjectConcurrency,
    ProjectNotEnabled,
    ProjectQuota,
    RetentionOver,
    TooManySessions,
)
from codemie.service.codeminions.sessions.service import InvalidStartSetup, SessionTooLarge
from codemie.service.codeminions_chat.user_sessions import ConversationOfAnotherAssistant

_STATUS_BY_ERROR: tuple[tuple[type[Exception], int], ...] = (
    (SessionNotFound, 404),
    (SessionConflict, 409),
    (RetentionOver, 410),
    (TooManySessions, 422),
    (ProjectConcurrency, 422),
    (MemberConcurrency, 422),
    (ProjectQuota, 422),
    (MemberQuota, 422),
    (AdmissionBusy, 503),
    (ProjectNotEnabled, 403),
    (MessageTooBig, 413),
    (MessageInvalid, 422),
    (ConversationOfAnotherAssistant, 422),
    (SessionTooLarge, 422),
    (InvalidStartSetup, 422),
)
_DEFAULT_MESSAGES = {
    404: "Not found",
    403: "Forbidden",
    409: "Session state conflict",
    410: "Session can no longer be continued",
    413: "Message is too large",
    422: "Request is invalid",
    503: "CodeMinions is busy, try again",
}


_UNAVAILABLE_MESSAGE = "CodeMinions is not available right now"


def http_error(exc: CodeMinionsSessionError) -> ExtendedHTTPException:
    reason = getattr(exc, "reason", None)
    details = {"reason": reason} if reason else None
    if isinstance(exc, CodeMinionsUnavailable):
        logger.warning(f"CodeMinions unavailable for a user request: {exc.detail}")
        return ExtendedHTTPException(code=503, message=_UNAVAILABLE_MESSAGE, details=details)
    for error_type, code in _STATUS_BY_ERROR:
        if isinstance(exc, error_type):
            return ExtendedHTTPException(
                code=code, message=str(exc) or _DEFAULT_MESSAGES.get(code, "Request refused"), details=details
            )
    return ExtendedHTTPException(code=500, message="CodeMinions request failed")
