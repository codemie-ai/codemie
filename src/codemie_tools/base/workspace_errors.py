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

import errno
import json
import logging
import traceback
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from uuid import uuid4

from azure.core.exceptions import HttpResponseError, ServiceRequestError, ServiceResponseError
from botocore.exceptions import (
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    CredentialRetrievalError,
    EndpointConnectionError,
    NoCredentialsError,
    NoRegionError,
    PartialCredentialsError,
    ReadTimeoutError,
)
from google.api_core.exceptions import GoogleAPICallError, ResourceExhausted, RetryError
from google.auth.exceptions import DefaultCredentialsError, RefreshError, TransportError
from langchain_core.tools import ToolException
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import Timeout as RequestsTimeout
from sqlalchemy.exc import IntegrityError, OperationalError, TimeoutError as DatabaseTimeout

_default_logger = logging.getLogger(__name__)


class WorkspaceError(ToolException):
    """A classified workspace failure with a safe user-facing message."""


_PROVIDER_REASONS = {
    HTTPStatus.UNAUTHORIZED: "storage provider authorization was denied",
    HTTPStatus.FORBIDDEN: "storage provider authorization was denied",
    HTTPStatus.NOT_FOUND: "the storage location was not found",
    HTTPStatus.REQUEST_TIMEOUT: "the storage provider timed out",
    HTTPStatus.GATEWAY_TIMEOUT: "the storage provider timed out",
    HTTPStatus.TOO_MANY_REQUESTS: "the storage provider rate limit was reached",
}
_ERROR_REASONS = (
    (PermissionError, "storage permission was denied"),
    (FileNotFoundError, "the storage location was not found"),
    (
        TimeoutError | DatabaseTimeout | ConnectTimeoutError | ReadTimeoutError | RequestsTimeout,
        "the operation timed out",
    ),
    (
        ConnectionError
        | RequestsConnectionError
        | ServiceRequestError
        | ServiceResponseError
        | EndpointConnectionError
        | ConnectionClosedError
        | TransportError,
        "the storage connection failed",
    ),
    (
        NoCredentialsError | PartialCredentialsError | DefaultCredentialsError,
        "storage provider credentials are missing or incomplete",
    ),
    (CredentialRetrievalError | RefreshError, "storage provider credentials could not be refreshed"),
    (NoRegionError, "the storage provider region is not configured"),
    (IntegrityError, "the database rejected a conflicting workspace change"),
    (OperationalError, "the workspace database is unavailable"),
)
_HTTP_STATUS_LIMIT = 600
_MAX_GOOGLE_ERROR_BYTES = 64 * 1024
_QUOTA_REASON = "the storage provider quota or capacity was exceeded"
_RATE_REASON = "the storage provider rate limit was reached"
_GOOGLE_REASON_CODES = {
    "quotaExceeded": _QUOTA_REASON,
    "storageQuotaExceeded": _QUOTA_REASON,
    "dailyLimitExceeded": _QUOTA_REASON,
    "QUOTA_EXCEEDED": _QUOTA_REASON,
    "rateLimitExceeded": _RATE_REASON,
    "userRateLimitExceeded": _RATE_REASON,
    "RATE_LIMIT_EXCEEDED": _RATE_REASON,
}
_AWS_REASON_CODES = {
    "AccessDenied": "storage provider authorization was denied",
    "AllAccessDisabled": "storage provider authorization was denied",
    "InvalidAccessKeyId": "storage provider credentials were rejected",
    "InvalidToken": "storage provider credentials were rejected",
    "ExpiredToken": "storage provider credentials have expired",
    "NoSuchBucket": "the storage location was not found",
    "NoSuchKey": "the storage location was not found",
    "SlowDown": _RATE_REASON,
    "Throttling": _RATE_REASON,
    "ThrottlingException": _RATE_REASON,
    "TooManyRequestsException": _RATE_REASON,
    "RequestLimitExceeded": _RATE_REASON,
    "QuotaExceeded": _QUOTA_REASON,
    "TooManyBuckets": _QUOTA_REASON,
    "BucketLimitExceeded": _QUOTA_REASON,
    "RequestTimeout": "the storage provider timed out",
}


def _provider_reason(status: object) -> str:
    if not isinstance(status, int):
        return "the storage provider returned an unclassified error"
    if status in _PROVIDER_REASONS:
        return _PROVIDER_REASONS[status]
    if HTTPStatus.INTERNAL_SERVER_ERROR <= status < _HTTP_STATUS_LIMIT:
        return "the storage provider is unavailable"
    if HTTPStatus.BAD_REQUEST <= status < HTTPStatus.INTERNAL_SERVER_ERROR:
        return f"the storage provider rejected the request (HTTP {status})"
    return "the storage provider returned an unclassified error"


def _google_response_reason(error: GoogleAPICallError) -> str | None:
    response = error.response
    body = getattr(response, "content", None)
    if not isinstance(body, bytes) or len(body) > _MAX_GOOGLE_ERROR_BYTES:
        return None
    try:
        data = json.loads(body)
    except (ValueError, UnicodeError):
        return None
    item = data.get("error") if isinstance(data, dict) else None
    if not isinstance(item, dict):
        return None
    details = item.get("errors", [])
    if not isinstance(details, list):
        return None
    for detail in details:
        if isinstance(detail, dict):
            reason = detail.get("reason")
            if isinstance(reason, str) and reason in _GOOGLE_REASON_CODES:
                return _GOOGLE_REASON_CODES[reason]
    return None


def _google_reason(error: GoogleAPICallError) -> str:
    reason = error.reason
    if isinstance(reason, str) and reason in _GOOGLE_REASON_CODES:
        return _GOOGLE_REASON_CODES[reason]
    for detail in error.errors:
        if isinstance(detail, dict):
            reason = detail.get("reason")
            if isinstance(reason, str) and reason in _GOOGLE_REASON_CODES:
                return _GOOGLE_REASON_CODES[reason]
    response_reason = _google_response_reason(error)
    if response_reason:
        return response_reason
    if isinstance(error, ResourceExhausted):
        return _QUOTA_REASON
    return _provider_reason(error.code)


def _aws_reason(error: ClientError) -> str:
    response = error.response
    details = response.get("Error")
    code = details.get("Code") if isinstance(details, dict) else None
    if isinstance(code, str) and code in _AWS_REASON_CODES:
        return _AWS_REASON_CODES[code]
    metadata = response.get("ResponseMetadata")
    status = metadata.get("HTTPStatusCode") if isinstance(metadata, dict) else None
    return _provider_reason(status)


def _cloud_provider_reason(error: HttpResponseError | GoogleAPICallError | ClientError) -> str:
    if isinstance(error, HttpResponseError):
        return _provider_reason(error.status_code)
    if isinstance(error, GoogleAPICallError):
        return _google_reason(error)
    return _aws_reason(error)


def _retry_reason(error: RetryError) -> str:
    cause = error.cause
    if isinstance(cause, Exception) and not isinstance(cause, RetryError):
        reason = _failure_reason(cause)
        if reason != "the cause could not be safely classified":
            return reason
    return "the storage provider retries were exhausted"


def _failure_reason(error: Exception) -> str:
    if isinstance(error, RetryError):
        return _retry_reason(error)
    for error_type, reason in _ERROR_REASONS:
        if isinstance(error, error_type):
            return reason
    if isinstance(error, HttpResponseError | GoogleAPICallError | ClientError):
        return _cloud_provider_reason(error)
    if isinstance(error, OSError) and error.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", -1)):
        return "storage is full or its quota was exceeded"
    if type(error) is RuntimeError and str(error).strip().casefold() == "storage unavailable":
        return "storage is unavailable"
    return "the cause could not be safely classified"


@dataclass(frozen=True)
class WorkspaceContext:
    """Who reports a workspace failure: the vendor name, and optionally its log sink, noun and error class."""

    vendor: str
    logger: logging.Logger | None = None
    subject: str | None = None
    error_class: type[WorkspaceError] = WorkspaceError


def workspace_error(
    stage: str,
    error: Exception,
    context: WorkspaceContext,
    *,
    reason: str | None = None,
) -> WorkspaceError:
    """Classify a failure of a workspace stage (creation, save, verification, cleanup) for ``context.vendor``.

    ``context.subject`` overrides the user-facing noun ("<vendor> workspace" by default); ``context.logger`` the sink.
    """
    if isinstance(error, WorkspaceError):
        return error
    reference = uuid4().hex
    safe_reason = reason or _failure_reason(error)
    frames = traceback.extract_tb(error.__traceback__)
    stack = (
        " > ".join(f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}" for frame in frames[-8:]) or "unavailable"
    )
    (context.logger or _default_logger).error(
        f"{context.vendor.replace('%', '%%')} workspace failure: stage=%s reason=%s error_type=%s reference=%s stack=%s",
        stage,
        safe_reason,
        type(error).__name__,
        reference,
        stack,
    )
    noun = context.subject or f"{context.vendor} workspace"
    return context.error_class(f"{noun} {stage} failed: {safe_reason}. Reference: {reference}.")
