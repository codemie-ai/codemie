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
from unittest.mock import patch

from requests import Response
from requests.exceptions import ConnectTimeout, ConnectionError as RequestsConnectionError, ReadTimeout, Timeout

import pytest
from azure.core.exceptions import HttpResponseError
from botocore.exceptions import ClientError, EndpointConnectionError, NoCredentialsError
from google.api_core import exceptions as google_errors

from codemie_tools.sharepoint.workspace_errors import workspace_error


@pytest.mark.parametrize(
    "error,expected",
    [
        (RuntimeError("storage unavailable"), "storage is unavailable"),
        (PermissionError("password=private"), "storage permission was denied"),
        (FileNotFoundError("https://private.example/?token=private"), "storage location was not found"),
        (TimeoutError("private"), "operation timed out"),
        (ConnectionError("private"), "storage connection failed"),
        (OSError(errno.ENOSPC, "private"), "storage is full or its quota was exceeded"),
        (RuntimeError("private provider response"), "cause could not be safely classified"),
    ],
)
def test_classifies_failures_without_exposing_raw_messages(error, expected):
    try:
        raise error
    except Exception as caught:
        with patch("codemie_tools.sharepoint.workspace_errors.logger") as logger:
            result = workspace_error("save", caught)

    assert expected in str(result)
    assert "private" not in str(result)
    logger.error.assert_called_once()
    assert "private" not in str(logger.error.call_args)
    assert logger.error.call_args.args[4] in str(result)
    assert "test_workspace_errors.py" in logger.error.call_args.args[5]


@pytest.mark.parametrize("stage", ["save", "verification"])
@pytest.mark.parametrize(
    "error,expected",
    [
        (RequestsConnectionError("private"), "the storage connection failed"),
        (Timeout("private"), "the operation timed out"),
        (ReadTimeout("private"), "the operation timed out"),
        (ConnectTimeout("private"), "the operation timed out"),
        (google_errors.RetryError("private", RequestsConnectionError("private")), "the storage connection failed"),
        (google_errors.RetryError("private", ReadTimeout("private")), "the operation timed out"),
        (
            google_errors.RetryError("private", google_errors.Forbidden("private")),
            "storage provider authorization was denied",
        ),
        (google_errors.RetryError("private", None), "the storage provider retries were exhausted"),
    ],
)
def test_classifies_storage_network_failures_without_exposing_details(stage, error, expected):
    with patch("codemie_tools.sharepoint.workspace_errors.logger") as logger:
        result = workspace_error(stage, error)

    assert f"Workspace {stage} failed: {expected}" in str(result)
    assert "private" not in str(result)
    assert "private" not in str(logger.error.call_args)
    assert logger.error.call_args.args[4] in str(result)


@pytest.mark.parametrize(
    "status,expected", [(403, "authorization was denied"), (429, "rate limit"), (503, "unavailable")]
)
def test_classifies_azure_status_without_exposing_response(status, expected):
    error = HttpResponseError(message="private-response")
    error.status_code = status
    with patch("codemie_tools.sharepoint.workspace_errors.logger") as logger:
        result = workspace_error("save", error)

    assert expected in str(result)
    assert "private-response" not in str(result)
    assert "private-response" not in str(logger.error.call_args)


def _aws_error(code, status):
    return ClientError(
        {
            "Error": {"Code": code, "Message": "private-provider-message"},
            "ResponseMetadata": {"HTTPStatusCode": status},
        },
        "PutObject",
    )


@pytest.mark.parametrize(
    "error,expected",
    [
        (google_errors.Forbidden("private"), "authorization was denied"),
        (google_errors.Unauthorized("private"), "authorization was denied"),
        (google_errors.NotFound("private"), "storage location was not found"),
        (google_errors.ResourceExhausted("private"), "quota or capacity"),
        (google_errors.Forbidden("private", errors=[{"reason": "quotaExceeded", "message": "private"}]), "quota"),
        (google_errors.TooManyRequests("private"), "rate limit"),
        (google_errors.ServiceUnavailable("private"), "storage provider is unavailable"),
        (_aws_error("AccessDenied", 403), "authorization was denied"),
        (_aws_error("NoSuchBucket", 404), "storage location was not found"),
        (_aws_error("SlowDown", 503), "rate limit"),
        (_aws_error("QuotaExceeded", 403), "quota"),
        (NoCredentialsError(), "credentials are missing"),
        (EndpointConnectionError(endpoint_url="https://private.example"), "storage connection failed"),
    ],
)
def test_classifies_google_and_aws_failures_without_disclosing_provider_details(error, expected):
    with patch("codemie_tools.sharepoint.workspace_errors.logger") as logger:
        result = workspace_error("save", error)
    assert expected in str(result)
    assert "private" not in str(result)
    assert "private" not in str(logger.error.call_args)
    assert logger.error.call_args.args[4] in str(result)


def test_google_storage_quota_response_is_classified_without_echoing_its_body():
    response = Response()
    response.status_code = 403
    response._content = json.dumps(
        {"error": {"message": "private-token", "errors": [{"reason": "quotaExceeded", "message": "private-token"}]}}
    ).encode()
    error = google_errors.from_http_status(403, "private-token", response=response)

    with patch("codemie_tools.sharepoint.workspace_errors.logger") as logger:
        result = workspace_error("save", error)

    assert "quota" in str(result)
    assert "private-token" not in str(result)
    assert "private-token" not in str(logger.error.call_args)


@pytest.mark.parametrize("body", [b"not-json", b"x" * (64 * 1024 + 1), b'[]', b'{"error":{"errors":"bad"}}'])
def test_invalid_google_response_details_fall_back_to_safe_status(body):
    response = Response()
    response.status_code = 403
    response._content = body
    error = google_errors.from_http_status(403, "private-token", response=response)
    with patch("codemie_tools.sharepoint.workspace_errors.logger") as logger:
        result = workspace_error("save", error)
    assert "authorization was denied" in str(result)
    assert "private-token" not in str(result)
    assert "private-token" not in str(logger.error.call_args)


def test_unknown_provider_codes_never_echo_untrusted_details():
    error = _aws_error("private-injected-code", 418)
    with patch("codemie_tools.sharepoint.workspace_errors.logger") as logger:
        result = workspace_error("save", error)
    assert "HTTP 418" in str(result)
    assert "private" not in str(result)
    assert "private" not in str(logger.error.call_args)
