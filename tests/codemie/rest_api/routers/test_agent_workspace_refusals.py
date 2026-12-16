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

"""Workspace write refusals as HTTP errors (EPMCDME-18557, AC8b, AC18): panel routes call the panel methods and map
their errors through _as_http_error."""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import MagicMock, patch

import pytest

from codemie.core.exceptions import ExtendedHTTPException, ValidationException
from codemie.rest_api.models.agent_workspace import UpsertWorkspaceFileRequest, WorkspaceEditFileRequest
from codemie.rest_api.routers.agent_workspace import delete_workspace_file, edit_workspace_file, upsert_workspace_file
from codemie.rest_api.security.user import User
from codemie.service.workspace_source import PANEL_FILES_RESTART_MSG, SandboxFilesUnsupported

ROUTER = "codemie.rest_api.routers.agent_workspace"
USER = User(id="u1", username="u", name="u")


@pytest.fixture
def service() -> Iterator[MagicMock]:
    with patch(f"{ROUTER}.workspace_service") as mocked:
        yield mocked


def _assert_unsupported(exception: ExtendedHTTPException) -> None:
    assert exception.code == 422
    assert exception.message == PANEL_FILES_RESTART_MSG
    assert exception.details == {"reason": "unsupported", "refusal": "old_runtime"}


def test_upload_on_an_old_runtime_is_422_unsupported_and_calls_the_panel_method(service) -> None:
    service.panel_upsert_text_file.side_effect = SandboxFilesUnsupported("old runtime")
    request = UpsertWorkspaceFileRequest(file_path="a.txt", content="x")

    with pytest.raises(ExtendedHTTPException) as raised:
        upsert_workspace_file("ws-1", request, USER)

    _assert_unsupported(raised.value)
    service.panel_upsert_text_file.assert_called_once_with("ws-1", "a.txt", "x", USER)
    service.upsert_text_file.assert_not_called()


def test_delete_on_an_old_runtime_is_422_unsupported(service) -> None:
    service.panel_delete_file.side_effect = SandboxFilesUnsupported("old runtime")

    with pytest.raises(ExtendedHTTPException) as raised:
        delete_workspace_file("ws-1", file_path="a.txt", user=USER)

    _assert_unsupported(raised.value)
    service.delete_file.assert_not_called()


def test_a_refused_sandbox_row_edit_maps_to_400_through_the_existing_mapping(service) -> None:
    service.edit_file.side_effect = ValidationException("file_path is read-only in this workspace: 'a.txt'")
    request = WorkspaceEditFileRequest(file_path="a.txt", old_string="a", new_string="b")

    with pytest.raises(ExtendedHTTPException) as raised:
        edit_workspace_file("ws-1", request, USER)

    assert raised.value.code == 400
    assert "read-only" in raised.value.details


def test_upload_success_returns_the_panel_result(service) -> None:
    service.panel_upsert_text_file.return_value = "saved"

    assert upsert_workspace_file("ws-1", UpsertWorkspaceFileRequest(file_path="a.txt", content="x"), USER) == "saved"


def test_a_refused_delete_carries_its_own_help_not_the_size_hint() -> None:
    from codemie.rest_api.routers.agent_workspace import _as_http_error
    from codemie.service.workspace_source import WorkspaceFileRefused

    refused = WorkspaceFileRefused("no", {"reason": "unsupported", "refusal": "delete_not_allowed"})
    assert "file size" not in _as_http_error(refused).help
    assert "minion" in _as_http_error(refused).help
    oversize = WorkspaceFileRefused("big", {"reason": "size_limit", "limit_bytes": 104857600})
    assert "smaller file" in _as_http_error(oversize).help
