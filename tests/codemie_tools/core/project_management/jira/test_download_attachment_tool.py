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

"""GenericJiraIssueTool: opt-in `download_attachment` retrieval into the conversation workspace (EPMCDME-13210)."""

import io
import json
import zipfile
from unittest.mock import MagicMock, patch

import pytest
import requests
from langchain_core.tools import ToolException
from requests.adapters import BaseAdapter

from codemie_tools.core.project_management.jira.attachment_download import AccessDenied, AuthenticationFailed
from codemie_tools.core.project_management.jira.tools import JiraInput, JiraMultimodalResponse

BASE = "https://jira.example.com"
ISSUE_URL = "/rest/api/2/issue/TEST-1"


def make_xlsx() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/workbook.xml", "<workbook/>")
    return buf.getvalue()


XLSX = make_xlsx()


class RecordingAdapter(BaseAdapter):
    def __init__(self, response):
        super().__init__()
        self.response = response
        self.calls = []

    def send(self, request, **kwargs):
        self.calls.append(request)
        return self.response

    def close(self):
        pass


class FakeResponse:
    def __init__(self, status=200, body=b"", headers=None):
        self.status_code = status
        self.headers = headers or {}
        self._body = body

    def iter_content(self, chunk_size=1):
        yield self._body

    def close(self):
        pass


def issue_response(attachments, status=200):
    response = MagicMock()
    response.status_code = status
    response.reason = "OK"
    payload = {"key": "TEST-1", "fields": {"attachment": attachments}}
    response.json.return_value = payload
    response.text = json.dumps(payload)
    response.url = f"{BASE}{ISSUE_URL}"
    response.history = []
    response.headers = {"Content-Type": "application/json;charset=UTF-8"}
    return response


XLSX_ATTACHMENT = {
    "id": "10001",
    "filename": "report.xlsx",
    "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "size": len(XLSX),
    "content": f"{BASE}/secure/attachment/10001/report.xlsx",
}
IMAGE_ATTACHMENT = {
    "id": "10002",
    "filename": "shot.png",
    "mimeType": "image/png",
    "size": 10,
    "content": f"{BASE}/secure/attachment/10002/shot.png",
}


@pytest.fixture
def jira_tool(jira_config, mock_jira):
    with patch("codemie_tools.core.project_management.jira.tools.validate_jira_creds"):
        from codemie_tools.core.project_management.jira.tools import GenericJiraIssueTool

        tool = GenericJiraIssueTool(config=jira_config)
        tool.jira = mock_jira
        mock_jira.request.return_value = issue_response([XLSX_ATTACHMENT, IMAGE_ATTACHMENT])
        session = requests.Session()
        mock_jira.adapter = RecordingAdapter(FakeResponse(200, XLSX))
        session.mount("https://", mock_jira.adapter)
        mock_jira._session = session
        mock_jira.default_headers = {}
        mock_jira.proxies = {}
        mock_jira.verify_ssl = True
        mock_jira.cert = None
        return tool


@pytest.fixture
def writer():
    return MagicMock(side_effect=lambda path, content, mime: path)


@pytest.fixture
def bound_tool(jira_tool, writer):
    jira_tool.bind_attachment_operations(writer)
    return jira_tool


def test_args_schema_declares_download_attachment():
    assert JiraInput.model_fields["download_attachment"].default is None


def test_plain_issue_get_downloads_and_stores_nothing(bound_tool, writer, mock_jira):
    bound_tool.execute("GET", ISSUE_URL, {"fields": ["attachment"]})

    writer.assert_not_called()
    assert mock_jira.adapter.calls == []


def test_search_with_attachments_downloads_and_stores_nothing(bound_tool, writer, mock_jira):
    mock_jira.request.return_value = issue_response([XLSX_ATTACHMENT])

    bound_tool.execute("GET", "/rest/api/2/search", {"jql": "project = TEST", "fields": ["attachment"]})

    writer.assert_not_called()
    assert mock_jira.adapter.calls == []


def test_download_returns_only_name_path_and_size(bound_tool, writer):
    output = bound_tool.execute("GET", ISSUE_URL, {}, download_attachment="10001")

    assert json.loads(output) == {
        "name": "report.xlsx",
        "workspace_path": json.loads(output)["workspace_path"],
        "size": len(XLSX),
    }
    path, content, mime = writer.call_args.args
    assert path.startswith("attachments/10001/") and path.endswith("/report.xlsx")
    assert content == XLSX
    assert mime.endswith("spreadsheetml.sheet")


def test_download_selects_by_filename(bound_tool):
    output = bound_tool.execute("GET", ISSUE_URL, {}, download_attachment="report.xlsx")

    assert json.loads(output)["workspace_path"].endswith("/report.xlsx")


def test_download_marks_call_unsafe_and_names_the_stored_path(bound_tool):
    args = {"method": "GET", "relative_url": ISSUE_URL, "download_attachment": "10001"}
    output = bound_tool.execute("GET", ISSUE_URL, {}, download_attachment="10001")

    assert bound_tool.is_safe(args) is False
    assert bound_tool.written_refs(args, output) == (json.loads(output)["workspace_path"],)


def test_plain_get_stays_safe_and_writes_nothing(bound_tool):
    args = {"method": "GET", "relative_url": ISSUE_URL}

    assert bound_tool.is_safe(args) is True
    assert bound_tool.written_refs(args, "{}") == ()


def test_download_without_conversation_says_so(jira_tool, mock_jira):
    with pytest.raises(ToolException, match="conversation"):
        jira_tool.execute("GET", ISSUE_URL, {}, download_attachment="10001")

    assert mock_jira.adapter.calls == []


def test_repeat_download_never_reuses_an_earlier_path(bound_tool, writer):
    first = json.loads(bound_tool.execute("GET", ISSUE_URL, {}, download_attachment="10001"))["workspace_path"]
    second = json.loads(bound_tool.execute("GET", ISSUE_URL, {}, download_attachment="10001"))["workspace_path"]

    assert first != second
    assert writer.call_count == 2


def test_limits_come_from_the_host_not_from_a_host_import(bound_tool, writer):
    bound_tool.attachment_max_bytes = len(XLSX) - 1

    with pytest.raises(ToolException, match="too large"):
        bound_tool.execute("GET", ISSUE_URL, {}, download_attachment="10001")
    writer.assert_not_called()


def test_tools_module_does_not_import_host_settings():
    import codemie_tools.core.project_management.jira.tools as tools_module

    assert not hasattr(tools_module, "app_config")


@pytest.mark.parametrize("key", ["TEAM2-123", "AB_C1-7", "PROJ-1", "10001"])
def test_single_issue_requests_accept_supported_keys_and_ids(bound_tool, key):
    assert bound_tool._is_single_issue_request(f"/rest/api/2/issue/{key}")


@pytest.mark.parametrize(
    "url",
    [
        "/rest/api/2/issue/TEAM2-123/comment",
        "/rest/api/2/issue/2TEAM-1",
        "/rest/api/2/issue/TEAM-",
        "/rest/api/2/search",
        "/rest/api/2/issue/TEAM-1/../TEAM-2x",
    ],
)
def test_single_issue_requests_reject_unrelated_paths(bound_tool, url):
    assert not bound_tool._is_single_issue_request(url)


def test_download_works_for_a_key_with_a_digit(bound_tool):
    output = bound_tool.execute("GET", "/rest/api/2/issue/TEAM2-123", {}, download_attachment="10001")

    assert json.loads(output)["name"] == "report.xlsx"


def _binary_response(content_type, url_text="PKworkbook-bytes"):
    response = MagicMock()
    response.status_code = 200
    response.reason = "OK"
    response.headers = {"Content-Type": content_type}
    response.text = url_text
    return response


@pytest.mark.parametrize(
    "url, content_type",
    [
        ("/secure/attachment/10001/report.xlsx", ""),
        ("/some/other/path", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        ("/some/other/path", "application/octet-stream"),
        ("/secure/attachment/10001/spec.pdf", "application/pdf"),
    ],
)
def test_generic_get_refuses_binary_attachment_before_text_reaches_the_model(bound_tool, mock_jira, url, content_type):
    response = _binary_response(content_type)
    mock_jira.request.return_value = response

    with pytest.raises(ToolException, match="download_attachment") as exc:
        bound_tool.execute("GET", url, {})

    assert "workbook-bytes" not in str(exc.value)
    assert response.text  # never read by the tool: refusal comes from headers and link only


def test_generic_get_returns_a_plain_text_attachment_from_its_link(bound_tool, mock_jira):
    mock_jira.request.return_value = _binary_response("text/plain; charset=utf-8", "release notes 1.2")

    result = bound_tool.execute("GET", "/secure/attachment/10001/notes.txt", {})

    assert "release notes 1.2" in str(result)


@pytest.mark.parametrize(
    "url, content_type",
    [
        ("/secure/attachment/10001/notes.txt", "application/octet-stream"),
        ("/rest/api/2/attachment/content/10001", "application/octet-stream"),
    ],
)
def test_attachment_link_refuses_undeclared_bodies(bound_tool, mock_jira, url, content_type):
    mock_jira.request.return_value = _binary_response(content_type, "<html>login</html>")

    with pytest.raises(ToolException, match="download_attachment"):
        bound_tool.execute("GET", url, {})


@pytest.mark.parametrize("url", ["/secure/attachment/10001/notes.txt", "/rest/api/2/attachment/content/10001"])
def test_attachment_link_answered_with_a_web_page_is_an_authentication_failure(bound_tool, mock_jira, writer, url):
    mock_jira.request.return_value = _binary_response("text/html; charset=utf-8", "<html>Sign in</html>")

    with pytest.raises(AuthenticationFailed) as exc:
        bound_tool.execute("GET", url, {})

    assert "Sign in" not in str(exc.value)
    assert "web page" in str(exc.value)


@pytest.mark.parametrize(
    "url, content_type, body",
    [
        ("/secure/attachment/10001/spec.json", "application/json", '{"id": "10001"}'),
        ("/rest/api/2/attachment/content/10001", "application/json;charset=UTF-8", '{"id": "10001"}'),
        ("/secure/attachment/10001/payload.xml", "application/xml", "<payload><id>1</id></payload>"),
        ("/secure/attachment/10001/README.md", "text/markdown", "# Release notes"),
    ],
)
def test_generic_get_returns_json_xml_and_markdown_attachments_as_text(bound_tool, mock_jira, url, content_type, body):
    mock_jira.request.return_value = _binary_response(content_type, body)

    result = bound_tool.execute("GET", url, {})

    assert body in str(result)


@pytest.mark.parametrize("status", [404, 410])
def test_script_get_of_missing_attachment_returns_its_status_not_a_binary_error(bound_tool, mock_jira, status):
    response = _binary_response("text/html;charset=UTF-8", "<html>gone</html>")
    response.status_code = status
    mock_jira.request.return_value = response

    result = bound_tool._execute_for_script("GET", "/secure/attachment/10001/report.xlsx", {})

    assert result.status == status
    assert result.body == "<html>gone</html>"


def test_script_get_of_a_text_attachment_returns_body_with_status(bound_tool, mock_jira):
    mock_jira.request.return_value = _binary_response("application/json", '{"id": "10001"}')

    result = bound_tool._execute_for_script("GET", "/secure/attachment/10001/spec.json", {})

    assert result.status == 200
    assert result.body == '{"id": "10001"}'


@pytest.mark.parametrize(
    "url",
    [
        "/secure/attachment/10001/report.xlsx",
        "/secure/attachment/10001/deck.pptx",
        "/secure/attachment/10001/spec.pdf",
        "/secure/attachment/10001/My%20Report.XLSX",
    ],
)
def test_plain_text_label_does_not_pass_a_binary_filename_through_the_model(bound_tool, mock_jira, url):
    mock_jira.request.return_value = _binary_response("text/plain", "release notes")

    with pytest.raises(ToolException, match="download_attachment"):
        bound_tool.execute("GET", url, {})


def test_plain_text_label_does_not_pass_a_binary_body_through_the_model(bound_tool, mock_jira):
    mock_jira.request.return_value = _binary_response("text/plain", "PK\x03\x04\x00\x00\x08\x00workbook")

    with pytest.raises(ToolException, match="download_attachment"):
        bound_tool.execute("GET", "/secure/attachment/10001/notes.txt", {})


def test_plain_text_csv_attachment_is_still_returned_as_text(bound_tool, mock_jira):
    mock_jira.request.return_value = _binary_response("text/plain", "id,total\n1,2")

    result = bound_tool.execute("GET", "/secure/attachment/10001/data.csv", {})

    assert "id,total" in str(result)


def test_generic_get_keeps_json_metadata(bound_tool, mock_jira):
    response = _binary_response("application/json;charset=UTF-8", '{"id": "10001"}')
    mock_jira.request.return_value = response

    result = bound_tool.execute("GET", "/rest/api/2/attachment/10001", {})

    assert '{"id": "10001"}' in str(result)


def test_download_requires_a_single_issue_get(bound_tool):
    with pytest.raises(ToolException, match="single"):
        bound_tool.execute("GET", "/rest/api/2/search", {}, download_attachment="10001")


def test_not_found_issue_is_unavailable_not_an_authorization_failure(bound_tool, mock_jira, writer):
    from codemie_tools.core.project_management.jira.attachment_download import EndpointUnavailable

    mock_jira.request.return_value = issue_response([], status=404)

    with pytest.raises(EndpointUnavailable):
        bound_tool.execute("GET", ISSUE_URL, {}, download_attachment="10001")
    writer.assert_not_called()


def test_forbidden_issue_is_access_denied(bound_tool, mock_jira, writer):
    mock_jira.request.return_value = issue_response([], status=403)

    with pytest.raises(AccessDenied):
        bound_tool.execute("GET", ISSUE_URL, {}, download_attachment="10001")

    writer.assert_not_called()


def test_image_extraction_of_the_same_issue_is_unchanged(bound_tool, writer):
    result = bound_tool.execute("GET", ISSUE_URL, {"fields": ["attachment"]})

    assert isinstance(result, JiraMultimodalResponse)
    assert [a["filename"] for a in result.image_attachments] == ["shot.png"]
    writer.assert_not_called()


def test_unreadable_issue_response_is_a_tool_exception_not_a_value_error(bound_tool, mock_jira, writer):
    from codemie_tools.core.project_management.jira.attachment_download import TransferFailed

    response = issue_response([XLSX_ATTACHMENT])
    response.json.side_effect = ValueError("not json")
    mock_jira.request.return_value = response

    with pytest.raises(TransferFailed):
        bound_tool.execute("GET", ISSUE_URL, {}, download_attachment="10001")
    writer.assert_not_called()


def _sign_in_page_after_redirect():
    redirect = MagicMock()
    redirect.url = f"{BASE}{ISSUE_URL}"
    response = issue_response([XLSX_ATTACHMENT])
    response.url = f"{BASE}/login.jsp?os_destination=%2Frest%2Fapi%2F2%2Fissue%2FTEST-1"
    response.history = [redirect]
    response.headers = {"Content-Type": "text/html;charset=UTF-8"}
    response.json.side_effect = ValueError("not json")
    response.text = "<html><form>Sign in with your password</form></html>"
    return response


def test_issue_read_redirected_to_sign_in_page_is_an_authentication_failure(bound_tool, mock_jira, writer):
    mock_jira.request.return_value = _sign_in_page_after_redirect()

    with pytest.raises(AuthenticationFailed) as exc:
        bound_tool.execute("GET", ISSUE_URL, {}, download_attachment="10001")

    writer.assert_not_called()
    message = str(exc.value)
    assert "authentication failed" in message
    assert "unreadable" not in message
    assert "login.jsp" not in message
    assert "Sign in" not in message


def test_issue_read_answered_with_a_web_page_is_an_authentication_failure(bound_tool, mock_jira, writer):
    response = _sign_in_page_after_redirect()
    response.url = f"{BASE}{ISSUE_URL}"
    response.history = []
    mock_jira.request.return_value = response

    with pytest.raises(AuthenticationFailed):
        bound_tool.execute("GET", ISSUE_URL, {}, download_attachment="10001")

    writer.assert_not_called()


@pytest.mark.parametrize(
    "url", ["/rest/api/2/issue/TEAM2-5", "/rest/api/2/issue/10001", "/rest/api/latest/issue/TEST-1"]
)
def test_ordinary_read_of_digit_key_or_numeric_id_does_not_download_images(bound_tool, url):
    result = bound_tool.execute("GET", url, {"fields": ["attachment"]})

    assert not isinstance(result, JiraMultimodalResponse)


@pytest.mark.parametrize(
    "url", ["/rest/api/2/issue/TEAM2-5", "/rest/api/2/issue/10001", "/rest/api/latest/issue/TEST-1"]
)
def test_download_attachment_still_accepts_the_broader_issue_forms(bound_tool, url):
    assert bound_tool._is_single_issue_request(url)


@pytest.mark.parametrize(
    "cloud, auth_type, expected", [(True, "basic", True), (False, "oauth", True), (False, "basic", False)]
)
def test_policy_is_cloud_for_cloud_and_oauth_integrations(bound_tool, mock_jira, cloud, auth_type, expected):
    bound_tool.config.cloud = cloud
    bound_tool.config.auth_type = auth_type
    mock_jira.url = BASE
    with patch(
        "codemie_tools.core.project_management.jira.tools.attachment_download.download_attachment",
        return_value={"name": "report.xlsx", "workspace_path": "p", "size": 1},
    ) as download:
        bound_tool.execute("GET", ISSUE_URL, {}, download_attachment="10001")

    assert download.call_args.args[4].cloud is expected


# ── Shared workflow: the tool is built from the owner's OAuth integration but runs for another user ──


@pytest.fixture
def oauth_tool():
    from codemie_tools.core.project_management.jira.models import JiraConfig
    from codemie_tools.core.project_management.jira.tools import GenericJiraIssueTool

    config = JiraConfig(url="", auth_type="oauth", integration_id="setting-1", acting_user_id="owner", cloud=True)
    return GenericJiraIssueTool(config=config)


def _runner_client():
    client = MagicMock()
    client.url = "https://api.atlassian.com/ex/jira/cloud-1"
    client.request.return_value = issue_response(
        [{**XLSX_ATTACHMENT, "content": f"{client.url}/rest/api/3/attachment/content/10001"}]
    )
    session = requests.Session()
    client.adapter = RecordingAdapter(FakeResponse(200, XLSX))
    session.mount("https://", client.adapter)
    client._session = session
    client.default_headers = {}
    client.proxies = {}
    client.verify_ssl = True
    client.cert = None
    return client


def test_runner_attachment_retrieval_uses_the_runner_connection_not_the_owner(oauth_tool, writer):
    oauth_tool.bind_attachment_operations(writer, "runner")
    client = _runner_client()
    with (
        patch.object(type(oauth_tool), "_resolve_oauth", return_value=("runner-token", client.url)) as resolve,
        patch("codemie_tools.core.project_management.jira.tools.Jira", return_value=client) as jira_cls,
        patch("codemie_tools.core.project_management.jira.tools.validate_jira_creds"),
    ):
        oauth_tool.execute("GET", ISSUE_URL, download_attachment="10001")

    resolve.assert_called_once_with("runner")
    assert jira_cls.call_args.kwargs["token"] == "runner-token"
    assert oauth_tool.jira is None, "the owner's client must never be built for the retrieval"
    writer.assert_called_once()


def test_runner_without_a_jira_connection_gets_nothing_even_when_the_owner_has_one(oauth_tool, writer):
    oauth_tool.bind_attachment_operations(writer, "runner")

    def token_for(_self, acting_user_id=None):
        if (acting_user_id or "owner") == "owner":
            return "owner-token", "https://api.atlassian.com/ex/jira/cloud-1"
        raise ToolException("Jira connection required")

    with (
        patch.object(type(oauth_tool), "_resolve_oauth", autospec=True, side_effect=token_for) as resolve,
        patch("codemie_tools.core.project_management.jira.tools.Jira") as jira_cls,
        patch("codemie_tools.core.project_management.jira.tools.validate_jira_creds"),
        pytest.raises(ToolException, match="connection required"),
    ):
        oauth_tool.execute("GET", ISSUE_URL, download_attachment="10001")

    assert [call.args[1:] for call in resolve.call_args_list] == [("runner",)]
    jira_cls.assert_not_called()
    writer.assert_not_called()


def test_owner_running_their_own_oauth_tool_keeps_the_configured_client(oauth_tool, writer):
    oauth_tool.bind_attachment_operations(writer, "owner")
    oauth_tool.jira = MagicMock()
    with patch.object(type(oauth_tool), "_resolve_oauth") as resolve:
        assert oauth_tool._attachment_client() is oauth_tool.jira
    resolve.assert_not_called()


def test_pat_integration_attachment_client_is_unchanged_for_any_runner(bound_tool, mock_jira):
    bound_tool.bind_attachment_operations(MagicMock(), "runner")
    assert bound_tool._attachment_client() is mock_jira
