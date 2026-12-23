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
import re
import zipfile
from unittest.mock import MagicMock

import pytest
import requests
from langchain_core.tools import ToolException
from requests.adapters import BaseAdapter

from codemie_tools.base.stored_file_types import STORED_FILE_TYPES
from codemie_tools.core.project_management.jira.attachment_download import (
    AccessDenied,
    AttachmentPolicy,
    AuthenticationFailed,
    EndpointUnavailable,
    TooLarge,
    TransferFailed,
    UnsupportedType,
    download_attachment,
)

BASE = "https://jira.example.com"
MAX_BYTES = 1000
MAX_UNCOMPRESSED = 5000


class FakeResponse:
    def __init__(self, status=200, body=b"", headers=None, chunks=None):
        self.status_code = status
        self.headers = headers or {}
        self._chunks = chunks if chunks is not None else [body]
        self.consumed = 0
        self.closed = False

    def iter_content(self, chunk_size=1):
        for chunk in self._chunks:
            self.consumed += len(chunk)
            yield chunk

    def close(self):
        self.closed = True


class RecordingAdapter(BaseAdapter):
    """Stands in for the transport: records each prepared request and what it was sent with."""

    def __init__(self):
        super().__init__()
        self.queue = []
        self.calls = []

    def send(self, request, **kwargs):
        self.calls.append((request, kwargs))
        item = self.queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        pass


def make_zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def issue(name="report.xlsx", att_id="10001", size=10, url=None, extra=None):
    att = {"id": att_id, "filename": name, "size": size, "content": url or f"{BASE}/secure/attachment/{att_id}/x"}
    return {"fields": {"attachment": [att] + (extra or [])}}


@pytest.fixture
def jira():
    client = MagicMock()
    client.url = BASE
    session = requests.Session()
    session.headers["Authorization"] = "Bearer secret-token"
    client.adapter = RecordingAdapter()
    session.mount("https://", client.adapter)
    client._session = session
    client.default_headers = {"Accept": "*/*"}
    client.proxies = {}
    client.verify_ssl = True
    client.cert = None
    return client


@pytest.fixture
def writer():
    return MagicMock(side_effect=lambda path, content, mime: path)


def run(jira, writer, issue_json, selector="10001", **kw):
    return download_attachment(
        jira,
        issue_json,
        selector,
        writer,
        AttachmentPolicy.of([BASE], kw.get("max_bytes", MAX_BYTES), kw.get("max_uncompressed", MAX_UNCOMPRESSED)),
    )


def respond(jira, *responses):
    jira.adapter.queue = list(responses)


@pytest.mark.parametrize("ext", sorted(STORED_FILE_TYPES))
def test_each_format_is_stored_and_returned(jira, writer, ext):
    name = f"file.{ext}"
    body = make_zip({"a": b"x"}) if STORED_FILE_TYPES[ext].zip_based else b"data-bytes"
    respond(jira, FakeResponse(200, body, {"Content-Type": "application/octet-stream"}))
    result = run(jira, writer, issue(name, size=len(body)))
    assert result == {"name": name, "workspace_path": result["workspace_path"], "size": len(body)}
    assert re.fullmatch(rf"attachments/10001/[0-9a-f]{{32}}/{re.escape(name)}", result["workspace_path"])
    writer.assert_called_once_with(result["workspace_path"], body, STORED_FILE_TYPES[ext].mime)


def test_request_is_streamed_with_timeouts_and_the_session_credentials(jira, writer):
    respond(jira, FakeResponse(200, b"abc"))
    run(jira, writer, issue("a.csv", size=3))
    prepared, kwargs = jira.adapter.calls[0]
    assert kwargs["stream"] is True
    assert kwargs["timeout"] == (10, 60)
    assert kwargs["verify"] is True
    assert prepared.headers["Authorization"] == "Bearer secret-token"


def test_selector_by_filename(jira, writer):
    respond(jira, FakeResponse(200, b"abc"))
    assert run(jira, writer, issue("a.csv", size=3), selector="a.csv")["workspace_path"].startswith(
        "attachments/10001/"
    )


def test_xls_is_unsupported_even_if_bytes_are_xlsx(jira, writer):
    with pytest.raises(UnsupportedType):
        run(jira, writer, issue("old.xls", size=10))
    assert jira.adapter.calls == []
    writer.assert_not_called()


def test_no_writer_means_no_conversation_message(jira):
    with pytest.raises(ToolException, match="conversation"):
        download_attachment(jira, issue("a.csv"), "10001", None, AttachmentPolicy.of([BASE], 1, 1))
    assert jira.adapter.calls == []


@pytest.mark.parametrize("name", ["..", "a/b.csv", "a\\b.csv", "a\x00b.csv"])
def test_unsafe_filename_refused_before_download(jira, writer, name):
    with pytest.raises(UnsupportedType):
        run(jira, writer, issue(name))
    assert jira.adapter.calls == []


def test_declared_size_over_cap_is_too_large_without_download(jira, writer):
    with pytest.raises(TooLarge):
        run(jira, writer, issue("a.csv", size=MAX_BYTES + 1))
    assert jira.adapter.calls == []


def test_foreign_link_refused_without_request(jira, writer):
    with pytest.raises(TransferFailed):
        run(jira, writer, issue("a.csv", url="https://jira.example.com.evil.net/x/a.csv"))
    assert jira.adapter.calls == []


def test_non_digit_id_refused(jira, writer):
    with pytest.raises(ToolException):
        run(jira, writer, issue("a.csv", att_id="../x"), selector="a.csv")
    assert jira.adapter.calls == []


def test_unknown_selector_and_duplicate_filename(jira, writer):
    with pytest.raises(ToolException, match="not found"):
        run(jira, writer, issue("a.csv"), selector="nope.csv")
    dup = issue("a.csv", extra=[{"id": "10002", "filename": "a.csv", "size": 3, "content": f"{BASE}/x"}])
    with pytest.raises(ToolException, match="more than one"):
        run(jira, writer, dup, selector="a.csv")
    writer.assert_not_called()


def test_every_download_gets_its_own_fresh_path(jira, writer):
    respond(jira, FakeResponse(200, b"abc"), FakeResponse(200, b"abd"))
    first = run(jira, writer, issue("a.csv", size=3))["workspace_path"]
    second = run(jira, writer, issue("a.csv", size=3))["workspace_path"]
    assert first != second
    assert writer.call_args_list[0].args[1] == b"abc"
    assert writer.call_args_list[1].args[1] == b"abd"


@pytest.mark.parametrize(
    "response, exc",
    [
        (FakeResponse(401), AuthenticationFailed),
        (FakeResponse(403), AccessDenied),
        (FakeResponse(404), EndpointUnavailable),
        (FakeResponse(410), EndpointUnavailable),
        (FakeResponse(503), EndpointUnavailable),
        (FakeResponse(400), TransferFailed),
        (FakeResponse(200, b"<html>login</html>", {"Content-Type": "text/html; charset=utf-8"}), AuthenticationFailed),
    ],
)
def test_status_classification(jira, writer, response, exc):
    respond(jira, response)
    with pytest.raises(exc):
        run(jira, writer, issue("a.xlsx", size=18))
    writer.assert_not_called()
    assert response.closed


@pytest.mark.parametrize("error", [requests.exceptions.ReadTimeout(), requests.exceptions.ConnectionError()])
def test_timeout_and_connection_errors_are_transfer_failures(jira, writer, error):
    jira.adapter.queue = [error]
    with pytest.raises(TransferFailed):
        run(jira, writer, issue("a.csv", size=3))
    writer.assert_not_called()


def test_same_host_login_redirect_is_authentication_failure(jira, writer):
    respond(jira, FakeResponse(302, headers={"Location": "/login.jsp?os_destination=x"}))
    with pytest.raises(AuthenticationFailed):
        run(jira, writer, issue("a.csv", size=3))
    assert len(jira.adapter.calls) == 1


def test_same_host_other_redirect_followed_once(jira, writer):
    respond(jira, FakeResponse(302, headers={"Location": f"{BASE}/other/a.csv"}), FakeResponse(200, b"abc"))
    run(jira, writer, issue("a.csv", size=3))
    assert len(jira.adapter.calls) == 2
    assert jira.adapter.calls[-1][0].url == f"{BASE}/other/a.csv"
    writer.assert_called_once()


def test_second_redirect_is_not_followed(jira, writer):
    respond(
        jira,
        FakeResponse(302, headers={"Location": f"{BASE}/b"}),
        FakeResponse(302, headers={"Location": f"{BASE}/c"}),
    )
    with pytest.raises(TransferFailed):
        run(jira, writer, issue("a.csv", size=3))
    assert len(jira.adapter.calls) == 2


def test_foreign_host_redirect_is_transfer_failure_and_second_request_never_made(jira, writer):
    respond(jira, FakeResponse(302, headers={"Location": "https://media.evil.net/a.csv"}))
    with pytest.raises(TransferFailed, match="redirect"):
        run(jira, writer, issue("a.csv", size=3))
    assert len(jira.adapter.calls) == 1
    writer.assert_not_called()


def test_stream_aborts_once_cap_is_crossed(jira, writer):
    resp = FakeResponse(200, chunks=[b"x" * 400] * 10)
    respond(jira, resp)
    with pytest.raises(TooLarge):
        run(jira, writer, issue("a.csv", size=MAX_BYTES))
    assert resp.consumed == 1200
    assert resp.closed
    writer.assert_not_called()


def test_short_body_is_transfer_failure(jira, writer):
    respond(jira, FakeResponse(200, b"ab"))
    with pytest.raises(TransferFailed):
        run(jira, writer, issue("a.csv", size=3))
    writer.assert_not_called()


@pytest.mark.parametrize("declared, body", [(0, b"abc"), (3, b"")])
def test_zero_byte_mismatch_is_transfer_failure(jira, writer, declared, body):
    respond(jira, FakeResponse(200, body))
    with pytest.raises(TransferFailed):
        run(jira, writer, issue("a.csv", size=declared))
    writer.assert_not_called()


def test_high_ratio_zip_over_uncompressed_ceiling_is_too_large(jira, writer):
    body = make_zip({"big.xml": b"0" * 200_000})
    assert len(body) < MAX_BYTES
    respond(jira, FakeResponse(200, body))
    with pytest.raises(TooLarge):
        run(jira, writer, issue("a.xlsx", size=len(body)))
    writer.assert_not_called()


def test_corrupt_zip_is_unsupported(jira, writer):
    respond(jira, FakeResponse(200, b"not a zip"))
    with pytest.raises(UnsupportedType):
        run(jira, writer, issue("a.xlsx", size=9))
    writer.assert_not_called()


def test_six_user_messages_are_distinct():
    classes = (AuthenticationFailed, AccessDenied, UnsupportedType, TooLarge, EndpointUnavailable, TransferFailed)
    assert len({cls.message for cls in classes}) == 6


def test_ambiguous_404_does_not_claim_an_authorization_failure():
    assert "denied" not in EndpointUnavailable.message.lower()
    assert "authentication" not in EndpointUnavailable.message.lower()
    assert "does not say whether access" in EndpointUnavailable.message


@pytest.mark.parametrize("location", ["/sso-report.csv", "/glossary/a.csv", "/secure/blogin/a.csv"])
def test_same_origin_redirect_with_login_like_substring_is_followed(jira, writer, location):
    respond(jira, FakeResponse(302, headers={"Location": location}), FakeResponse(200, b"abc"))
    assert run(jira, writer, issue("a.csv", size=3))["size"] == 3


def test_empty_attachment_is_reported_as_empty_not_as_transfer_failure(jira, writer):
    respond(jira, FakeResponse(200, b""))
    with pytest.raises(ToolException, match="empty") as exc:
        run(jira, writer, issue("a.csv", size=0))
    assert not isinstance(exc.value, TransferFailed)
    writer.assert_not_called()


@pytest.mark.parametrize("limits", [{"max_bytes": 0}, {"max_bytes": -1}])
def test_non_positive_size_limit_means_unlimited(jira, writer, limits):
    respond(jira, FakeResponse(200, b"x" * (MAX_BYTES + 10)))
    assert run(jira, writer, issue("a.csv", size=MAX_BYTES + 10), **limits)["size"] == MAX_BYTES + 10


def test_non_positive_uncompressed_limit_means_unlimited(jira, writer):
    body = make_zip({"big.xml": b"0" * 200_000})
    respond(jira, FakeResponse(200, body))
    assert run(jira, writer, issue("a.xlsx", size=len(body)), max_uncompressed=0)["size"] == len(body)


def test_malformed_attachment_entries_are_ignored(jira, writer):
    with pytest.raises(ToolException, match="not found"):
        run(jira, writer, {"fields": {"attachment": ["junk", None]}})


# ── origin and path rules on the link and on every hop ────────────────────────


@pytest.mark.parametrize(
    "path",
    [
        "/secure/attachment/../../admin/a.csv",
        "/secure/attachment/%2e%2e/%2e%2e/a.csv",
        "/secure/attachment/..%2fa.csv",
        "/secure//attachment/1/a.csv",
        "/secure/attachment%5c1/a.csv",
        r"/secure/attachment\1/a.csv",
    ],
)
def test_attachment_link_with_a_normalizable_path_is_refused_without_request(jira, writer, path):
    with pytest.raises(TransferFailed):
        run(jira, writer, issue("a.csv", url=f"{BASE}{path}"))
    assert jira.adapter.calls == []


@pytest.mark.parametrize("location", ["/secure/%2e%2e/admin/a.csv", f"{BASE}/a/../../b.csv", "/x//y.csv"])
def test_redirect_with_a_normalizable_path_is_not_followed(jira, writer, location):
    first = FakeResponse(302, headers={"Location": location})
    respond(jira, first, FakeResponse(200, b"abc"))
    with pytest.raises(TransferFailed):
        run(jira, writer, issue("a.csv", size=3))
    assert len(jira.adapter.calls) == 1
    assert first.closed


def test_foreign_redirect_never_receives_a_second_request_or_credentials(jira, writer):
    respond(jira, FakeResponse(302, headers={"Location": "https://media.evil.net/a.csv"}), FakeResponse(200, b"abc"))
    with pytest.raises(TransferFailed):
        run(jira, writer, issue("a.csv", size=3))
    assert [call[0].url for call in jira.adapter.calls] == [f"{BASE}/secure/attachment/10001/x"]


@pytest.mark.parametrize(
    "location",
    [
        "https://sso.corp.example/login?next=x",
        "https://id.example.net/sso/start",
        "https://login.corp.example/a",
        f"{BASE}/login.jsp?os_destination=x",
    ],
)
def test_configured_sign_in_redirect_is_recognised_even_on_a_foreign_host_and_not_followed(jira, writer, location):
    first = FakeResponse(302, headers={"Location": location})
    respond(jira, first, FakeResponse(200, b"abc"))
    with pytest.raises(AuthenticationFailed):
        run(jira, writer, issue("a.csv", size=3))
    assert len(jira.adapter.calls) == 1
    assert first.closed


def test_redirect_response_is_closed_unread_before_following(jira, writer):
    first = FakeResponse(302, headers={"Location": f"{BASE}/other/a.csv"}, chunks=[b"x" * 100])
    respond(jira, first, FakeResponse(200, b"abc"))
    run(jira, writer, issue("a.csv", size=3))
    assert first.closed
    assert first.consumed == 0


def test_interrupted_stream_is_a_transfer_failure(jira, writer):
    class Broken(FakeResponse):
        def iter_content(self, chunk_size=1):
            yield b"ab"
            raise requests.exceptions.ChunkedEncodingError

    respond(jira, Broken(200))
    with pytest.raises(TransferFailed):
        run(jira, writer, issue("a.csv", size=3))
    writer.assert_not_called()


# ── a large redirect body is never buffered (real socket) ─────────────────────


def test_large_redirect_body_is_not_buffered():
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from codemie_tools.core.project_management.jira import attachment_download

    body_size = 200 * 1024 * 1024
    sent = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(302)
            self.send_header("Location", "/ok")
            self.send_header("Content-Length", str(body_size))
            self.end_headers()
            total = 0
            try:
                while total < body_size:
                    self.wfile.write(b"x" * 65536)
                    total += 65536
            except OSError:
                pass
            sent.append(total)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = MagicMock()
    client._session = requests.Session()
    client.default_headers = {}
    client.proxies = {}
    client.verify_ssl = True
    client.cert = None
    try:
        response = attachment_download._request(client, f"http://127.0.0.1:{server.server_port}/a")
        assert response.status_code == 302
        assert response._content_consumed is False
        response.close()
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
    assert sent and sent[0] < body_size


# ── Jira Cloud: signed media redirects are avoided by fetching the attachment id from the authenticated API ──


def run_cloud(jira, writer, issue_json, base=BASE, selector="10001"):
    policy = AttachmentPolicy.of([base], MAX_BYTES, MAX_UNCOMPRESSED, cloud=True)
    return download_attachment(jira, issue_json, selector, writer, policy)


def test_cloud_fetches_by_id_with_redirect_false_and_the_session_credentials(jira, writer):
    respond(jira, FakeResponse(200, b"abc"))
    run_cloud(jira, writer, issue("a.csv", size=3))
    prepared, _ = jira.adapter.calls[0]
    assert prepared.url == f"{BASE}/rest/api/3/attachment/content/10001?redirect=false"
    assert prepared.headers["Authorization"] == "Bearer secret-token"
    writer.assert_called_once()


def test_cloud_gateway_base_keeps_its_cloud_id_path(jira, writer):
    gateway = "https://api.atlassian.com/ex/jira/cloud-1"
    jira.url = gateway
    attachment = issue("a.csv", size=3, url=f"{gateway}/rest/api/3/attachment/content/10001")
    respond(jira, FakeResponse(200, b"abc"))
    run_cloud(jira, writer, attachment, base=gateway)
    assert jira.adapter.calls[0][0].url == f"{gateway}/rest/api/3/attachment/content/10001?redirect=false"


def test_cloud_signed_media_redirect_is_still_refused_without_a_second_request_or_credentials(jira, writer):
    respond(jira, FakeResponse(303, headers={"Location": "https://media.atlassian.com/file/x?token=signed"}))
    with pytest.raises(TransferFailed, match="redirect"):
        run_cloud(jira, writer, issue("a.csv", size=3))
    assert len(jira.adapter.calls) == 1
    writer.assert_not_called()


def test_cloud_downloads_by_id_when_the_metadata_link_is_on_the_tenant_site_not_the_gateway(jira, writer):
    gateway = "https://api.atlassian.com/ex/jira/cloud-1"
    jira.url = gateway
    attachment = issue("a.csv", size=3, url="https://tenant.atlassian.net/rest/api/3/attachment/content/10001")
    respond(jira, FakeResponse(200, b"abc"))
    run_cloud(jira, writer, attachment, base=gateway)
    assert jira.adapter.calls[0][0].url == f"{gateway}/rest/api/3/attachment/content/10001?redirect=false"
    writer.assert_called_once()


def test_cloud_never_requests_the_metadata_link_even_when_it_is_foreign(jira, writer):
    respond(jira, FakeResponse(200, b"abc"))
    run_cloud(jira, writer, issue("a.csv", size=3, url="https://media.evil.net/a.csv"))
    assert [call[0].url for call in jira.adapter.calls] == [
        f"{BASE}/rest/api/3/attachment/content/10001?redirect=false"
    ]


def test_cloud_still_refuses_a_content_endpoint_outside_the_connected_jira(jira, writer):
    jira.url = "https://other.example.net"
    with pytest.raises(TransferFailed, match="does not belong"):
        run_cloud(jira, writer, issue("a.csv", size=3))
    assert jira.adapter.calls == []
    writer.assert_not_called()


def test_cloud_keeps_the_size_bound_and_the_id_check(jira, writer):
    respond(jira, FakeResponse(200, b"abcdef"))
    with pytest.raises(TooLarge):
        download_attachment(
            jira,
            issue("a.csv", size=3),
            "10001",
            writer,
            AttachmentPolicy.of([BASE], 4, MAX_UNCOMPRESSED, cloud=True),
        )
    with pytest.raises(ToolException, match="not numeric"):
        run_cloud(jira, writer, issue("a.csv", att_id="abc", size=3), selector="abc")
    writer.assert_not_called()


def test_non_cloud_still_fetches_the_attachment_link_itself(jira, writer):
    respond(jira, FakeResponse(200, b"abc"))
    run(jira, writer, issue("a.csv", size=3))
    assert jira.adapter.calls[0][0].url == f"{BASE}/secure/attachment/10001/x"
