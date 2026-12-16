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

"""The binary upload route ``POST /v1/workspaces/{workspace_id}/files`` (EPMCDME-18557, decision 1).

The file is the multipart field ``file``; ``file_path`` is an optional form field that defaults to the upload's
filename. Refusals are HTTP 422 with ``details`` naming the reason (decision 3).
"""

from __future__ import annotations

import io
from collections.abc import Iterator
from unittest.mock import MagicMock, patch

import pytest
from fastapi import UploadFile

from codemie.core.exceptions import ExtendedHTTPException, ValidationException
from codemie.rest_api.models.agent_workspace import WorkspaceFileItemResponse
from codemie.rest_api.routers import agent_workspace as router_module
from codemie.rest_api.routers.agent_workspace import get_workspace_file_content, upload_workspace_file
from codemie.rest_api.security.user import User
from codemie.service.workspace_source import PANEL_FILES_RESTART_MSG, SandboxFilesUnsupported, WorkspaceFileRefused

ROUTER = "codemie.rest_api.routers.agent_workspace"
USER = User(id="u1", username="u", name="u")


@pytest.fixture
def service() -> Iterator[MagicMock]:
    with patch(f"{ROUTER}.workspace_service") as mocked:
        yield mocked


def _upload(filename: str | None, data: bytes = b"hello") -> UploadFile:
    return UploadFile(file=io.BytesIO(data), filename=filename)


def _item(path: str = "a.txt", sync_state: str = "pending_put") -> WorkspaceFileItemResponse:
    return WorkspaceFileItemResponse(
        path=path, mime_type="text/plain", checksum="aa", size=5, version=1, sync_state=sync_state
    )


def test_the_route_is_registered_as_a_post_on_the_workspace_files_path():
    routes = [
        route
        for route in router_module.router.routes
        if getattr(route, "path", None) == "/v1/workspaces/{workspace_id}/files" and "POST" in route.methods
    ]

    assert len(routes) == 1


def test_the_upload_is_passed_to_the_panel_path_with_the_filename_as_the_default_path(service):
    service.panel_upload_file.return_value = _item("a.txt")

    response = upload_workspace_file("ws-1", file=_upload("a.txt", b"hello"), file_path=None, user=USER)

    service.panel_upload_file.assert_called_once_with("ws-1", "a.txt", b"hello", USER)
    assert response.sync_state == "pending_put"


def test_a_file_path_form_field_overrides_the_filename(service):
    service.panel_upload_file.return_value = _item("notes/b.txt")

    upload_workspace_file("ws-1", file=_upload("a.txt"), file_path="notes/b.txt", user=USER)

    assert service.panel_upload_file.call_args.args[1] == "notes/b.txt"


def test_an_upload_without_a_filename_or_a_file_path_is_400(service):
    with pytest.raises(ExtendedHTTPException) as raised:
        upload_workspace_file("ws-1", file=_upload(None), file_path=None, user=USER)

    assert raised.value.code == 400
    service.panel_upload_file.assert_not_called()


def test_the_read_is_capped_one_byte_past_the_upload_limit(service):
    service.panel_upload_file.return_value = _item()
    upload = MagicMock(filename="a.txt")
    upload.file.read.return_value = b"1234"
    with patch(f"{ROUTER}.config") as config:
        config.FILES_STORAGE_MAX_UPLOAD_SIZE = 3
        upload_workspace_file("ws-1", file=upload, file_path=None, user=USER)

    upload.file.read.assert_called_once_with(4)
    assert service.panel_upload_file.call_args.args[2] == b"1234"


def test_a_size_refusal_is_422_with_the_size_limit_details(service):
    details = {"reason": "size_limit", "limit_bytes": 3, "file_path": "a.txt"}
    service.panel_upload_file.side_effect = WorkspaceFileRefused("File is over the upload size limit", details)

    with pytest.raises(ExtendedHTTPException) as raised:
        upload_workspace_file("ws-1", file=_upload("a.txt"), file_path=None, user=USER)

    assert raised.value.code == 422
    assert raised.value.details == details


def test_an_old_runtime_refusal_is_422_unsupported(service):
    service.panel_upload_file.side_effect = SandboxFilesUnsupported("old runtime")

    with pytest.raises(ExtendedHTTPException) as raised:
        upload_workspace_file("ws-1", file=_upload("a.txt"), file_path=None, user=USER)

    assert raised.value.code == 422
    assert raised.value.message == PANEL_FILES_RESTART_MSG
    assert raised.value.details == {"reason": "unsupported", "refusal": "old_runtime"}


def test_a_refused_sync_row_read_is_422_with_its_reason(service):
    details = {"reason": "sync_limit", "limit_bytes": 32, "file_path": "big.bin"}
    service.get_file_content.side_effect = WorkspaceFileRefused("File is over the sync limit", details)

    with pytest.raises(ExtendedHTTPException) as raised:
        get_workspace_file_content("ws-1", file_path="big.bin", user=USER)

    assert raised.value.code == 422
    assert raised.value.details == details


def test_a_validation_error_is_still_400(service):
    service.panel_upload_file.side_effect = ValidationException("File 'a.txt' is busy; try again")

    with pytest.raises(ExtendedHTTPException) as raised:
        upload_workspace_file("ws-1", file=_upload("a.txt"), file_path=None, user=USER)

    assert raised.value.code == 400


def test_an_oversized_upload_is_refused_from_its_declared_size_before_the_body_is_read():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from codemie.configs import config
    from codemie.core.exceptions import ExtendedHTTPException
    from codemie.rest_api.routers.agent_workspace import router

    app = FastAPI()
    app.include_router(router)
    oversized = str(config.FILES_STORAGE_MAX_UPLOAD_SIZE + 2 * 1024 * 1024)

    with TestClient(app) as client:
        with pytest.raises(ExtendedHTTPException) as refused:
            client.post("/v1/workspaces/w1/files", content=b"x", headers={"content-length": oversized})

    assert refused.value.code == 422
    assert refused.value.details["reason"] == "size_limit"
    assert refused.value.details["limit_bytes"] == config.FILES_STORAGE_MAX_UPLOAD_SIZE
