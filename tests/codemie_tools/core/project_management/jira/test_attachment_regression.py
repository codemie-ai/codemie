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

"""Cross-cutting regression checks for EPMCDME-13210 (AC12; AC7-AC10 message separation).

Existing flows (issue read, search, image artifacts, upload, copy) must behave as before the
`download_attachment` feature: nothing is downloaded or stored and outputs equal the pre-change shape.
"""

import base64
import json
from unittest.mock import MagicMock, patch

import pytest

from codemie_tools.base.http_result import HttpResult
from codemie_tools.core.project_management.jira.attachment_download import (
    AccessDenied,
    AuthenticationFailed,
    TooLarge,
    TransferFailed,
    UnsupportedType,
)
from codemie_tools.core.project_management.jira.tools import GenericJiraIssueTool, JiraMultimodalResponse

from .test_download_attachment_tool import (
    IMAGE_ATTACHMENT,
    ISSUE_URL,
    XLSX_ATTACHMENT,
    issue_response,
)


@pytest.fixture
def tool(jira_config, mock_jira):
    with patch("codemie_tools.core.project_management.jira.tools.validate_jira_creds"):
        t = GenericJiraIssueTool(config=jira_config)
    t.jira = mock_jira
    return t


@pytest.fixture
def writer(tool):
    w = MagicMock(side_effect=lambda path, content, mime: path)
    tool.bind_attachment_operations(w)
    return w


def test_issue_read_with_xlsx_and_image_returns_pre_change_text_and_images_only(tool, mock_jira, writer):
    response = issue_response([XLSX_ATTACHMENT, IMAGE_ATTACHMENT])
    image_response = MagicMock(status_code=200, content=b"png-bytes")
    mock_jira.request.side_effect = [response, image_response]

    result = tool.execute("GET", ISSUE_URL, {"fields": ["attachment"]})

    assert isinstance(result, JiraMultimodalResponse)
    assert result.text == str(HttpResult("GET", ISSUE_URL, 200, "OK", response.text, "spaced"))
    assert [a["filename"] for a in result.image_attachments] == ["shot.png"]

    artifacts = tool._download_image_artifacts(result.image_attachments)
    assert artifacts == [
        {
            "filename": "shot.png",
            "mime_type": "image/png",
            "data": base64.b64encode(b"png-bytes").decode("utf-8"),
        }
    ]
    writer.assert_not_called()
    mock_jira._session.request.assert_not_called()


def test_search_output_is_unchanged_and_stores_nothing(tool, mock_jira, writer):
    response = MagicMock(status_code=200, reason="OK", text="{}")
    mock_jira.request.return_value = response

    with patch(
        "codemie_tools.core.project_management.jira.tools.process_search_response", return_value="PROCESSED"
    ) as process:
        result = tool.execute("GET", "/rest/api/2/search", {"jql": "project = TEST", "fields": ["attachment"]})

    process.assert_called_once()
    assert str(result) == str(HttpResult("GET", "/rest/api/2/search", 200, "OK", "PROCESSED", "spaced"))
    assert mock_jira.request.call_count == 1
    writer.assert_not_called()
    mock_jira._session.request.assert_not_called()


def test_upload_flow_is_unchanged(tool, mock_jira, writer):
    files = {"report.pdf": (b"pdf-bytes", "application/pdf")}
    with (
        patch.object(tool, "_resolve_files", return_value=files),
        patch.object(tool, "_filter_requested_files", return_value=files),
    ):
        result = tool.execute("POST", "/rest/api/2/issue/PROJ-1/attachments", "{}")

    mock_jira.add_attachment_object.assert_called_once()
    assert result == "Successfully attached 'report.pdf' to issue PROJ-1"
    writer.assert_not_called()
    mock_jira._session.request.assert_not_called()


def test_copy_flow_is_unchanged_and_never_uses_the_download_path(tool, mock_jira, writer):
    created = MagicMock(status_code=201, reason="Created", text=json.dumps({"key": "NEW-1"}))
    mock_jira.request.return_value = created
    params = json.dumps({"fields": {"summary": "s"}, "source_issue_key": "SUP-1", "copy_attachments": True})

    with patch.object(
        GenericJiraIssueTool, "copy_attachments_from_issue", return_value=[{"status": "copied"}, {"status": "failed"}]
    ) as copy:
        result = tool.execute("POST", "/rest/api/2/issue", params)

    copy.assert_called_once_with("SUP-1", "NEW-1", run_ocr=False)
    # control params are stripped before the request reaches Jira
    assert mock_jira.request.call_args.kwargs["data"] == {"fields": {"summary": "s"}}
    expected = HttpResult("POST", "/rest/api/2/issue", 201, "Created", created.text, "spaced")
    assert str(result) == str(expected.with_suffix("\nAttachment transfer: 1/2 copied."))
    writer.assert_not_called()
    mock_jira._session.request.assert_not_called()


FAILURES = [
    AuthenticationFailed,
    AccessDenied,
    UnsupportedType,
    TooLarge,
    TransferFailed,
]


def test_failure_messages_are_distinct():
    messages = [str(cls()) for cls in FAILURES]

    assert len(set(messages)) == len(FAILURES)


@pytest.mark.parametrize("cls", FAILURES)
def test_failure_messages_do_not_share_a_class_message_with_another_kind(cls):
    others = [other for other in FAILURES if other is not cls]

    assert all(cls.message != other.message for other in others)
