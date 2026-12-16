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

"""Workspace snapshot for a hosted-application send (EPMCDME-17250)."""

from __future__ import annotations

import hashlib
import io
import zipfile
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

from codemie.core.exceptions import ValidationException
from codemie.rest_api.models.agent_workspace import AgentWorkspace, AgentWorkspaceFile
from codemie.rest_api.security.user import User
from codemie.service.agent_workspace_service import AgentWorkspaceService
from codemie.service.workspace_send import snapshot as snap
from codemie.service.workspace_send.snapshot import SendSelection

USER = User(id="u1", username="u", name="U")
CONVERSATION = "conv-1"


def _row(path: str, size: int = 1, checksum: str = "c") -> AgentWorkspaceFile:
    return AgentWorkspaceFile(
        workspace_id="ws",
        path=path,
        blob_owner="o",
        blob_name=path,
        mime_type="text/plain",
        checksum=checksum,
        size=size,
        version=1,
    )


class _Env:
    def __init__(self, rows, blobs):
        self.rows = rows
        self.blobs = blobs
        self.reads: list[str] = []
        self.service = AgentWorkspaceService.__new__(AgentWorkspaceService)
        repo = MagicMock()
        repo.get_by_conversation_for_user.side_effect = lambda conv, uid: (
            AgentWorkspace(id="ws", conversation_id=CONVERSATION, user_id="u1") if conv == CONVERSATION else None
        )
        self.service.repository = repo
        self.deleted_requested: list[bool] = []

        def source_files(ws, include_deleted=False):
            self.deleted_requested.append(include_deleted)
            return self.rows

        self.service._workspace_source_files = source_files  # type: ignore[method-assign]
        self.service.file_repository = MagicMock()
        self.service.file_repository.read_file.side_effect = self._read

    def _read(self, file_name, owner, mime_type):
        self.reads.append(file_name)
        return MagicMock(bytes_content=lambda: self.blobs[file_name])

    def run(self, **kwargs):
        selection = SendSelection(conversation_id=kwargs.pop("conversation_id", CONVERSATION), **kwargs)
        with patch.object(snap, "ensure_conversation_readable"):
            return snap.snapshot_for_send(self.service, USER, selection)

    def prepare(self, **kwargs):
        selection = SendSelection(conversation_id=kwargs.pop("conversation_id", CONVERSATION), **kwargs)
        with patch.object(snap, "ensure_conversation_readable"):
            return snap.prepare_send(self.service, USER, selection)


def test_single_html_keeps_exact_bytes():
    env = _Env([_row("site/page.html")], {"site/page.html": b"<html>x</html>"})
    result = env.run(mode="file", paths=["site/page.html"])
    assert (result.artifact_kind, result.filename, result.data) == ("html", "page.html", b"<html>x</html>")
    assert result.sha256 == hashlib.sha256(b"<html>x</html>").hexdigest()


@pytest.mark.parametrize("path", ["a.zip", "a.txt"])
def test_non_html_single_file_is_refused(path):
    env = _Env([_row(path)], {path: b"x"})
    with pytest.raises(ValidationException):
        env.run(mode="file", paths=[path])
    assert env.reads == []


def test_empty_selection_is_refused():
    env = _Env([_row("a.html")], {"a.html": b"x"})
    with pytest.raises(ValidationException):
        env.run(mode="folder", folder="", paths=[])


def test_folder_send_zips_selected_paths_relative_to_folder():
    env = _Env(
        [_row("docs/index.html"), _row("docs/a/b.css"), _row("other.txt")],
        {"docs/index.html": b"i", "docs/a/b.css": b"b", "other.txt": b"o"},
    )
    result = env.run(mode="folder", folder="docs", paths=["docs/index.html", "docs/a/b.css"])
    assert result.artifact_kind == "zip" and result.filename == "docs.zip"
    with zipfile.ZipFile(io.BytesIO(result.data)) as archive:
        assert sorted(archive.namelist()) == ["a/b.css", "index.html"]
    assert result.sha256 == hashlib.sha256(result.data).hexdigest()


def test_all_excluded_selection_is_refused():
    env = _Env([_row(".DS_Store")], {".DS_Store": b"x"})
    with pytest.raises(ValidationException):
        env.run(mode="folder", folder="", paths=[".DS_Store"])
    assert env.reads == []


def test_excluded_files_are_reported():
    env = _Env([_row("a.html"), _row(".DS_Store")], {"a.html": b"a", ".DS_Store": b"x"})
    result = env.run(mode="folder", folder="", paths=["a.html", ".DS_Store"])
    assert result.excluded == [".DS_Store"]


@pytest.mark.parametrize(
    ("rows", "paths", "match"),
    [
        ([_row("big.bin", size=snap.FILE_BYTES + 1)], ["big.bin"], "50 MiB"),
        (
            [_row(f"f{i}.txt") for i in range(snap.MAX_FILES + 1)],
            [f"f{i}.txt" for i in range(snap.MAX_FILES + 1)],
            "5000",
        ),
        (
            [_row(f"f{i}.bin", size=snap.FILE_BYTES) for i in range(11)],
            [f"f{i}.bin" for i in range(11)],
            "500 MiB",
        ),
    ],
)
def test_metadata_limits_refuse_before_any_read(rows, paths, match):
    env = _Env(rows, {})
    with pytest.raises(ValidationException, match=match):
        env.run(mode="folder", folder="", paths=paths)
    assert env.reads == []


def test_html_over_limit_by_metadata_refused_without_read():
    env = _Env([_row("a.html", size=snap.HTML_BYTES + 1)], {})
    with pytest.raises(ValidationException, match="20 MiB"):
        env.run(mode="file", paths=["a.html"])
    assert env.reads == []


def test_chat_upload_with_unknown_size_is_refused_by_real_bytes():
    env = _Env([_row("up.html", size=0, checksum="")], {"up.html": b"x" * (snap.HTML_BYTES + 1)})
    with pytest.raises(ValidationException, match="20 MiB"):
        env.run(mode="file", paths=["up.html"])


def test_zip_over_limit_is_refused(monkeypatch):
    monkeypatch.setattr(snap, "ZIP_BYTES", 10)
    env = _Env([_row("a.txt")], {"a.txt": b"x" * 1000})
    with pytest.raises(ValidationException, match="ZIP"):
        env.run(mode="folder", folder="", paths=["a.txt"])


def test_other_users_conversation_is_a_missing_workspace():
    env = _Env([_row("a.html")], {"a.html": b"x"})
    with pytest.raises(ValidationException, match="not found"):
        env.run(mode="file", paths=["a.html"], conversation_id="someone-elses")


def test_overwrite_after_snapshot_does_not_change_data():
    env = _Env([_row("a.html")], {"a.html": b"v1"})
    result = env.run(mode="file", paths=["a.html"])
    env.blobs["a.html"] = b"v2"
    assert result.data == b"v1"


def test_limits_match_capabilities_route():
    # Read as text: importing the router needs fcntl, which does not exist on every platform.
    from pathlib import Path

    import codemie.rest_api.routers as routers

    source = (Path(routers.__file__).parent / "hosted_applications.py").read_text(encoding="utf-8")
    for literal in ("20 * 1024**2", "100 * 1024**2", "500 * 1024**2", "50 * 1024**2", "5000"):
        assert literal in source
    assert (snap.HTML_BYTES, snap.ZIP_BYTES, snap.EXPANDED_BYTES, snap.FILE_BYTES, snap.MAX_FILES) == (
        20 * 1024**2,
        100 * 1024**2,
        500 * 1024**2,
        50 * 1024**2,
        5000,
    )


def test_folder_send_stops_reading_once_the_archive_passes_the_zip_limit(monkeypatch):
    import os

    monkeypatch.setattr(snap, "ZIP_BYTES", 1000)
    names = [f"f{i}.bin" for i in range(5)]
    env = _Env([_row(n, size=0) for n in names], {n: os.urandom(600) for n in names})
    with pytest.raises(ValidationException, match="ZIP"):
        env.run(mode="folder", folder="", paths=names)
    assert len(env.reads) < len(names)


def test_prepare_reads_nothing_and_reports_a_recorded_html_size():
    env = _Env([_row("page.html", size=7)], {"page.html": b"<html>"})
    prepared = env.prepare(mode="file", paths=["page.html"])
    assert (prepared.artifact_kind, prepared.min_bytes) == ("html", 7)
    assert env.reads == []
    assert prepared.read().data == b"<html>" and env.reads == ["page.html"]


def test_prepare_has_no_known_size_for_a_chat_upload():
    env = _Env([_row("page.html", size=0)], {"page.html": b"x"})
    assert env.prepare(mode="file", paths=["page.html"]).min_bytes is None


def test_prepare_gives_a_folder_the_size_of_its_mandatory_zip_records_and_reads_nothing():
    env = _Env([_row("site/a.html"), _row("site/img/b.png")], {"site/a.html": b"y", "site/img/b.png": b"z"})
    folder = env.prepare(mode="folder", folder="site", paths=["site/a.html", "site/img/b.png"])
    names = len("a.html") + len("img/b.png")
    assert (folder.artifact_kind, folder.min_bytes, env.reads) == ("zip", 22 + 2 * 76 + 2 * names, [])


def test_the_zip_lower_bound_is_never_above_the_real_archive():
    rows = [_row("site/a.html"), _row("site/img/b.png"), _row("site/é.css")]
    blobs = {"site/a.html": b"<p>" * 500, "site/img/b.png": bytes(range(256)) * 4, "site/é.css": b"a{}"}
    env = _Env(rows, blobs)
    selection = {"mode": "folder", "folder": "site", "paths": [row.path for row in rows]}
    prepared = env.prepare(**selection)
    assert prepared.min_bytes <= len(prepared.read().data)


def test_prepare_applies_the_metadata_limits_without_a_read():
    env = _Env([_row("big.html", size=snap.HTML_BYTES + 1)], {})
    with pytest.raises(ValidationException, match="20 MiB"):
        env.prepare(mode="file", paths=["big.html"])
    assert env.reads == []


def test_send_asks_for_deleted_rows_so_they_stay_visible_to_the_selection():
    env = _Env([_row("a.html")], {"a.html": b"x"})
    env.prepare(mode="file", paths=["a.html"])
    assert env.deleted_requested == [True]


def _service_with(db_rows, attachments):
    service = AgentWorkspaceService.__new__(AgentWorkspaceService)
    repo = MagicMock()
    repo.get_by_conversation_for_user.return_value = AgentWorkspace(id="ws", conversation_id=CONVERSATION, user_id="u1")
    repo.list_files.side_effect = lambda ws, include_deleted=False: [
        r for r in db_rows if include_deleted or r.deleted_at is None
    ]
    service.repository = repo
    service._get_conversation_uploaded_files = lambda conversation_id: attachments  # type: ignore[method-assign]
    service.file_repository = MagicMock()
    return service


def _deleted(path: str) -> AgentWorkspaceFile:
    row = _row(path)
    row.deleted_at = datetime(2026, 12, 1)
    return row


def test_a_deleted_workspace_file_is_not_replaced_by_the_chat_attachment_at_its_path():
    service = _service_with([_deleted("report.html")], [_row("report.html", size=0)])
    selection = SendSelection(conversation_id=CONVERSATION, mode="file", paths=["report.html"])
    with patch.object(snap, "ensure_conversation_readable"), pytest.raises(ValidationException, match="not found"):
        snap.snapshot_for_send(service, USER, selection)
    service.file_repository.read_file.assert_not_called()


def test_a_folder_send_refuses_a_deleted_file_instead_of_the_attachment_at_its_path():
    service = _service_with([_deleted("site/a.html")], [_row("site/a.html", size=0)])
    selection = SendSelection(conversation_id=CONVERSATION, mode="folder", folder="site", paths=["site/a.html"])
    with patch.object(snap, "ensure_conversation_readable"), pytest.raises(ValidationException, match="not found"):
        snap.prepare_send(service, USER, selection)


def test_the_listing_still_shows_the_attachment_after_the_workspace_file_is_deleted():
    deleted = _deleted("report.html")
    service = _service_with([deleted], [_row("report.html", size=0)])
    workspace = AgentWorkspace(id="ws", conversation_id=CONVERSATION, user_id="u1")
    assert [r.path for r in service._workspace_source_files(workspace)] == ["report.html"]
    assert service._workspace_source_files(workspace, include_deleted=True) == [deleted]


def test_a_file_over_the_sync_limit_and_its_card_are_not_sent():
    refused = _row("report.html")
    refused.sync_state = "refused"
    card = _row("artifacts/t1/report.html")
    card.reference_path = "report.html"
    env = _Env([refused, card], {"report.html": b"old", "artifacts/t1/report.html": b"old"})

    for path in ("report.html", "artifacts/t1/report.html"):
        with pytest.raises(ValidationException):
            env.run(mode="file", paths=[path])
    assert env.reads == []


def test_a_staged_upload_beside_a_live_file_is_not_the_one_sent():
    live = _row("page.html")
    staged = _row("page.html")
    staged.sync_state = "pending_put"
    staged.blob_name = "staged"
    env = _Env([live, staged], {"page.html": b"live", "staged": b"new"})

    assert env.run(mode="file", paths=["page.html"]).data == b"live"
    assert env.run(mode="folder", paths=["page.html"]).artifact_kind == "zip"
    assert env.reads == ["page.html", "page.html"]
