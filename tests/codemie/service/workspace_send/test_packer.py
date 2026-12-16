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

"""Selection and packing rules for a workspace send (EPMCDME-17250)."""

from __future__ import annotations

import io
import zipfile
from datetime import datetime

import pytest

from codemie.core.exceptions import ValidationException
from codemie.rest_api.models.agent_workspace import AgentWorkspaceFile
from codemie.service.workspace_send.packer import pack_zip, select_entries


def _row(path: str, deleted: bool = False) -> AgentWorkspaceFile:
    return AgentWorkspaceFile(
        workspace_id="ws",
        path=path,
        blob_owner="o",
        blob_name=path,
        mime_type="text/plain",
        checksum="c",
        size=1,
        version=1,
        deleted_at=datetime(2026, 1, 1) if deleted else None,
    )


ROWS = [_row(p) for p in ("docs/index.html", "docs/css/a.css", "docs2/x.html", "top.html", "docs/.DS_Store")]


def test_folder_paths_are_relative_to_the_folder():
    entries, excluded = select_entries(ROWS, "docs", ["docs/index.html", "docs/css/a.css"])
    assert [name for name, _ in entries] == ["css/a.css", "index.html"]
    assert excluded == []


def test_root_keeps_workspace_paths():
    entries, _ = select_entries(ROWS, "", ["top.html", "docs/index.html"])
    assert [name for name, _ in entries] == ["docs/index.html", "top.html"]


@pytest.mark.parametrize("path", ["../x", "/abs.html", "docs2/x.html", "missing.html"])
def test_bad_paths_are_refused(path):
    with pytest.raises(ValidationException):
        select_entries(ROWS, "docs", [path])


def test_deleted_file_is_refused():
    with pytest.raises(ValidationException):
        select_entries([_row("docs/a.html", deleted=True)], "docs", ["docs/a.html"])


def test_case_collision_is_refused():
    rows = [_row("docs/A.html"), _row("docs/a.html")]
    with pytest.raises(ValidationException, match="letter case"):
        select_entries(rows, "docs", ["docs/A.html", "docs/a.html"])


@pytest.mark.parametrize(
    "path",
    ["docs/.DS_Store", "docs/__MACOSX/x", "docs/app.js.map", "docs/.hidden/a.js", "docs/.env"],
)
def test_validator_rejects_are_excluded_and_listed(path):
    rows = [_row("docs/index.html"), _row(path)]
    entries, excluded = select_entries(rows, "docs", ["docs/index.html", path])
    assert [name for name, _ in entries] == ["index.html"]
    assert excluded == [path]


def test_reserved_workspace_path_is_excluded():
    from codemie_tools.data_management.code_executor.reserved_paths import RUNTIME_SDK_FILE_NAME

    rows = [_row("index.html"), _row(RUNTIME_SDK_FILE_NAME)]
    entries, excluded = select_entries(rows, "", ["index.html", RUNTIME_SDK_FILE_NAME])
    assert [name for name, _ in entries] == ["index.html"]
    assert excluded == [RUNTIME_SDK_FILE_NAME]


def test_pack_zip_is_deterministic_and_flat():
    first = pack_zip([("b.txt", b"2"), ("a/x.html", b"1")])
    second = pack_zip([("a/x.html", b"1"), ("b.txt", b"2")])
    assert first == second
    with zipfile.ZipFile(io.BytesIO(first)) as archive:
        assert archive.namelist() == ["a/x.html", "b.txt"]
        assert archive.read("b.txt") == b"2"
        assert all(i.date_time == (1980, 1, 1, 0, 0, 0) for i in archive.infolist())
