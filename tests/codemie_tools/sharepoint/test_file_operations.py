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

import io
import json
from unittest.mock import Mock

import pytest
from docx import Document
from langchain_core.messages import AIMessage
from PIL import Image
from pypdf import PdfReader, PdfWriter
from requests import Response
from requests.structures import CaseInsensitiveDict

from codemie_tools.sharepoint.tools import SharePointTool

_ITEM_PATH = "/drives/b!library/items/file123"
_SOURCE_URL = "https://contoso.sharepoint.com/docs/file"


def _response(body=b"", status=200, headers=None):
    response = Response()
    response.status_code = status
    response.headers = CaseInsensitiveDict(headers or {})
    response.raw = io.BytesIO(body)
    return response


def _metadata(name, size):
    return _response(json.dumps({"name": name, "size": size, "file": {}, "webUrl": _SOURCE_URL}).encode())


def _image(image_format):
    stream = io.BytesIO()
    with Image.new("RGB", (40, 40), color="white") as image:
        image.save(stream, format=image_format)
    return stream.getvalue()


def _docx():
    stream = io.BytesIO()
    document = Document()
    document.add_paragraph("SharePoint document fixture")
    document.save(stream)
    return stream.getvalue()


def _text_pdf(text=b"SharePoint document fixture"):
    stream = b"BT /F1 12 Tf 10 50 Td (" + text + b") Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 100] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for index, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(b"%d 0 obj\n%s\nendobj\n" % (index, obj))
    xref_offset = len(pdf)
    pdf.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for offset in offsets:
        pdf.extend(b"%010d 00000 n \n" % offset)
    pdf.extend(b"trailer\n<< /Root 1 0 R /Size 6 >>\nstartxref\n%d\n%%%%EOF\n" % xref_offset)
    return bytes(pdf)


@pytest.fixture
def file_actions(sharepoint_config, monkeypatch):
    sharepoint_config.auth_type = "oauth"
    sharepoint_config.access_token = "user-graph-token"
    sharepoint_config.bind_delegated_user("requester")
    tool = SharePointTool(config=sharepoint_config)
    model = Mock()
    writer = Mock(return_value="sharepoint/unique/payload.zip")
    tool.bind_file_operations("requester", lambda: model, writer)
    graph = Mock()
    monkeypatch.setattr("codemie_tools.sharepoint.tools.requests.request", graph)
    return tool, graph, model, writer


def _invoke(tool, operation="analyze_file", path=_ITEM_PATH, *, error=None):
    message = tool.invoke(
        {
            "type": "tool_call",
            "name": tool.name,
            "id": "test-call",
            "args": {"method": "GET", "relative_url": path, "operation": operation},
        }
    )
    if error is not None:
        assert message.status == "error"
        assert error in message.content
        return message.content
    assert message.status == "success", message.content
    return json.loads(message.content)


@pytest.mark.parametrize(
    "name,content",
    [
        pytest.param("fixture.txt", "SharePoint document fixture — résumé".encode("utf-8-sig"), id="txt"),
        pytest.param("fixture.docx", _docx(), id="docx"),
        pytest.param("fixture.pdf", _text_pdf(), id="pdf"),
    ],
)
def test_extracts_documents_without_a_model_or_workspace_write(file_actions, name, content):
    tool, graph, model, writer = file_actions
    graph.side_effect = [_metadata(name, len(content)), _response(content)]

    result = _invoke(tool, path=f"{_ITEM_PATH}/content")

    assert "SharePoint document fixture" in result["text"]
    assert result["webUrl"] == _SOURCE_URL
    assert all(call.kwargs["headers"] == {"Authorization": "Bearer user-graph-token"} for call in graph.call_args_list)
    assert graph.call_args.args[1].endswith(f"{_ITEM_PATH}/content")
    model.invoke.assert_not_called()
    writer.assert_not_called()


def test_scanned_pdf_uses_ocr(file_actions):
    tool, graph, model, _ = file_actions
    content = _image("PDF")
    graph.side_effect = [_metadata("scan.pdf", len(content)), _response(content)]
    model.invoke.return_value = AIMessage(
        content='{"description":"A page", "ocr_status":"text_found","ocr_text":"Scanned invoice"}'
    )

    assert _invoke(tool)["text"] == "## Page 1\nScanned invoice"
    assert model.invoke.call_args.args[0][0].content[1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_pdf_preserves_page_order_with_searchable_and_scanned_pages(file_actions):
    tool, graph, model, _ = file_actions
    writer = PdfWriter()
    for content in (_text_pdf(b"First searchable page"), _image("PDF"), _text_pdf(b"Last searchable page")):
        writer.add_page(PdfReader(io.BytesIO(content)).pages[0])
    stream = io.BytesIO()
    writer.write(stream)
    content = stream.getvalue()
    graph.side_effect = [_metadata("mixed.pdf", len(content)), _response(content)]
    model.invoke.return_value = AIMessage(
        content='{"description":"Scanned page", "ocr_status":"text_found", "ocr_text":"Middle scanned page"}'
    )

    assert _invoke(tool)["text"] == (
        "## Page 1\nFirst searchable page\n\n" "## Page 2\nMiddle scanned page\n\n" "## Page 3\nLast searchable page"
    )
    model.invoke.assert_called_once()


@pytest.mark.parametrize(
    "name,image_format,status,ocr_text",
    [
        ("sign.JPG", "JPEG", "text_found", "Exit"),
        ("sign.png", "PNG", "text_found", "Exit"),
        ("blank.png", "PNG", "no_text", " \n"),
    ],
)
def test_image_description_and_explicit_ocr_state(file_actions, name, image_format, status, ocr_text):
    tool, graph, model, _ = file_actions
    content = _image(image_format)
    graph.side_effect = [_metadata(name, len(content)), _response(content)]
    model.invoke.return_value = AIMessage(
        content=json.dumps({"description": "The image", "ocr_status": status, "ocr_text": ocr_text})
    )

    result = _invoke(tool)

    assert (result["description"], result["ocr_status"], result["ocr_text"]) == (
        "The image",
        status,
        ocr_text if status == "text_found" else "",
    )
    assert (
        model.invoke.call_args.args[0][0]
        .content[1]["image_url"]["url"]
        .startswith(f"data:image/{image_format.lower()};base64,")
    )


@pytest.mark.parametrize("outcome", ["provider_error", "malformed_json", "truncated", "contradictory"])
def test_ocr_failure_is_not_reported_as_no_text(file_actions, outcome):
    tool, graph, model, writer = file_actions
    content = _image("PNG")
    graph.side_effect = [_metadata("photo.png", len(content)), _response(content)]
    if outcome == "provider_error":
        model.invoke.side_effect = RuntimeError("provider-secret")
    else:
        model.invoke.return_value = AIMessage(
            content="not JSON"
            if outcome == "malformed_json"
            else json.dumps(
                {
                    "description": "An image",
                    "ocr_status": "no_text",
                    "ocr_text": "Contradiction" if outcome == "contradictory" else "",
                }
            ),
            response_metadata={"finish_reason": "length"} if outcome == "truncated" else {},
        )

    message = _invoke(tool, error="OCR failed")
    assert "provider-secret" not in message
    writer.assert_not_called()


def test_download_follows_trusted_redirect_without_token_and_preserves_bytes(file_actions, monkeypatch):
    tool, graph, model, writer = file_actions
    content = b"\x00\xff\xfe binary file"
    location = "https://contoso.sharepoint.com/download?signature=private"
    graph.side_effect = [_metadata("payload.zip", len(content)), _response(status=302, headers={"Location": location})]
    transfer = Mock(return_value=_response(content))
    monkeypatch.setattr("codemie_tools.sharepoint.file_retrieval.requests.get", transfer)

    result = _invoke(tool, "download_to_workspace")

    assert result["workspace_path"] == "sharepoint/unique/payload.zip"
    assert "signature" not in str(result)
    assert tool.written_refs({"operation": "download_to_workspace"}, json.dumps(result)) == (result["workspace_path"],)
    assert not tool.is_safe({"operation": "download_to_workspace", "method": "GET"})
    assert tool.is_safe({"operation": "analyze_file", "method": "GET"})
    transfer.assert_called_once_with(location, timeout=60, stream=True, allow_redirects=False)
    writer.assert_called_once_with("payload.zip", content)
    model.invoke.assert_not_called()


@pytest.mark.parametrize("operation", ["analyze_file", "download_to_workspace"])
@pytest.mark.parametrize("auth_type,owner", [("app", "requester"), ("oauth", "someone-else"), ("oauth", None)])
def test_requires_requesters_own_delegated_integration(file_actions, sharepoint_config, operation, auth_type, owner):
    _, graph, _, writer = file_actions
    tool = SharePointTool(config=sharepoint_config.model_copy(update={"auth_type": auth_type}))
    if owner:
        tool.config.bind_delegated_user(owner)
    else:
        tool.config = type(sharepoint_config)(**sharepoint_config.model_dump())
    tool.bind_file_operations("requester", Mock(), writer)

    _invoke(tool, operation, error="your own personal SharePoint integration")
    graph.assert_not_called()
    writer.assert_not_called()


@pytest.mark.parametrize("operation", ["analyze_file", "download_to_workspace"])
def test_unbound_tool_reports_assistant_only(file_actions, sharepoint_config, operation):
    _, graph, _, _ = file_actions
    tool = SharePointTool(config=sharepoint_config.model_copy(update={"auth_type": "oauth"}))

    _invoke(tool, operation, error="available only in assistant runs")
    graph.assert_not_called()


@pytest.mark.parametrize(
    "case,expected",
    [
        ("permission", "permission"),
        ("redirect", "untrusted"),
        ("truncated", "incomplete"),
        ("workspace", "Workspace save failed: storage is unavailable"),
    ],
)
def test_download_failures_are_not_success(file_actions, monkeypatch, case, expected):
    tool, graph, _, writer = file_actions
    transfer = Mock()
    monkeypatch.setattr("codemie_tools.sharepoint.file_retrieval.requests.get", transfer)
    content_response = {
        "permission": _response(status=403),
        "redirect": _response(status=302, headers={"Location": "https://tenant.sharepoint.com.invalid/secret"}),
        "truncated": _response(b"1"),
        "workspace": _response(b"12"),
    }[case]
    graph.side_effect = [_metadata("payload.zip", 2), content_response]
    writer.side_effect = RuntimeError("storage unavailable")

    _invoke(tool, "download_to_workspace", error=expected)
    transfer.assert_not_called()
    if case != "workspace":
        writer.assert_not_called()


@pytest.mark.parametrize("operation", ["analyze_file", "download_to_workspace"])
@pytest.mark.parametrize("status", [403, 404])
def test_file_operations_stop_when_graph_denies_access(file_actions, operation, status):
    tool, graph, model, writer = file_actions
    graph.return_value = _response(status=status)

    _invoke(tool, operation, error="do not have permission")

    graph.assert_called_once()
    assert graph.call_args.kwargs["headers"] == {"Authorization": "Bearer user-graph-token"}
    assert graph.call_args.args[1].endswith(_ITEM_PATH)
    model.invoke.assert_not_called()
    writer.assert_not_called()


def test_workspace_download_requires_an_active_workspace(file_actions):
    tool, graph, _, _ = file_actions
    tool.bind_file_operations("requester", Mock(), None)

    _invoke(tool, "download_to_workspace", error="An active workspace is required")

    graph.assert_not_called()


def test_workspace_download_reports_access_denied_by_sharepoint_host(file_actions, monkeypatch):
    tool, graph, _, writer = file_actions
    graph.side_effect = [
        _metadata("payload.zip", 2),
        _response(status=302, headers={"Location": "https://contoso.sharepoint.com/download"}),
    ]
    monkeypatch.setattr(
        "codemie_tools.sharepoint.file_retrieval.requests.get", Mock(return_value=_response(status=403))
    )

    _invoke(tool, "download_to_workspace", error="do not have permission")

    writer.assert_not_called()


def test_unsupported_analysis_does_not_fetch_content(file_actions):
    tool, graph, model, writer = file_actions
    graph.return_value = _metadata("payload.zip", 4)

    _invoke(tool, error="Unsupported SharePoint analysis format")
    graph.assert_called_once()
    model.invoke.assert_not_called()
    writer.assert_not_called()


def test_analysis_output_limit_returns_an_error_not_truncated_text(file_actions):
    tool, graph, _, _ = file_actions
    tool.tokens_size_limit = 30
    content = b"word " * 100
    graph.side_effect = [_metadata("long.txt", len(content)), _response(content)]

    message = _invoke(tool, error="exceeds the analysis output limit")
    assert "word word" not in message


def test_streamed_size_limit_and_corrupt_document_fail_without_results(file_actions, monkeypatch):
    tool, graph, _, _ = file_actions
    monkeypatch.setattr("codemie_tools.sharepoint.tools._WORKSPACE_DOWNLOAD_LIMIT", 3)
    graph.side_effect = [_metadata("payload.zip", 2), _response(b"oversize")]
    _invoke(tool, "download_to_workspace", error="size limit")

    graph.side_effect = [_metadata("corrupt.docx", 3), _response(b"bad")]
    _invoke(tool, error="DOCX text extraction failed")
