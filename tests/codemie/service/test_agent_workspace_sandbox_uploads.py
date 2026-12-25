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

"""Panel uploads and deletes of a sandbox-backed workspace (EPMCDME-18557, AC5, AC7, AC8, AC8a).

An upload to a path that already has a live file is not an edit: it is staged as its own pending row beside the live
one, under a blob name that does not overwrite the live file's blob; the free name is chosen at delivery (AC7). A
delete of an upload a delivery already named is queued, not refused as busy (comments 2618630-2618633). An upload over
a deleted row revives that row (its path is unique) and keeps the identity it stood for, so history cannot re-create
the old upload (AC8a).
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from codemie.rest_api.models.agent_workspace import AgentWorkspaceFile
from codemie.rest_api.security.user import User
from codemie.service.agent_workspace_service import AgentWorkspaceService
from codemie.service.workspace_source import WorkspaceFileRefused

WORKSPACE_ID = "ws-1"
CONVERSATION_ID = "conv-1"
PATH = "report.md"


def _user() -> User:
    return User(id="user-1", username="u", name="U")


def _row(**overrides) -> AgentWorkspaceFile:
    values = {
        "id": "row-live",
        "workspace_id": WORKSPACE_ID,
        "path": PATH,
        "blob_owner": f"workspace-{WORKSPACE_ID}",
        "blob_name": PATH,
        "mime_type": "text/markdown",
        "checksum": "aa",
        "size": 3,
        "version": 1,
        "sync_state": "synced",
    }
    values.update(overrides)
    return AgentWorkspaceFile(**values)


@pytest.fixture
def service() -> AgentWorkspaceService:
    svc = AgentWorkspaceService.__new__(AgentWorkspaceService)
    svc.repository = MagicMock()
    svc.repository.get_folder_owner.return_value = None
    svc.file_repository = MagicMock()
    svc.get_workspace = MagicMock(  # type: ignore[method-assign]
        return_value=MagicMock(id=WORKSPACE_ID, conversation_id=CONVERSATION_ID)
    )
    svc.repository.get_by_id.return_value = MagicMock(conversation_id=CONVERSATION_ID)
    svc.repository.save_file.side_effect = lambda workspace_file: workspace_file
    svc.repository.get_file.return_value = None
    return svc


@pytest.fixture
def sandbox_workspace():
    """A feature-on workspace whose conversation has a sandbox binding that takes files."""
    with (
        patch("codemie.service.agent_workspace_service.feature") as feature,
        patch("codemie.service.agent_workspace_service.CodeMinionsSessionRepository") as sessions,
        patch("codemie.service.agent_workspace_service.refuse_panel_file_write_if_unsupported"),
    ):
        feature.codeminions_enabled.return_value = True
        feature.codeminions_enabled_fresh.return_value = True
        sessions.return_value.list.return_value = [MagicMock(id="session-1")]
        yield


class TestStagedUploadBesideALiveFile:
    def test_upload_over_a_live_sandbox_file_is_staged_as_its_own_pending_row(self, service, sandbox_workspace):
        live = _row()
        service.repository.list_files.return_value = [live]

        response = service.panel_upsert_text_file(WORKSPACE_ID, PATH, "new text", _user())

        staged = service.repository.save_file.call_args.args[0]
        assert staged.id != live.id
        assert staged.path == PATH
        assert staged.sync_state == "pending_put"
        assert response.sync_state == "pending_put"

    def test_the_staged_blob_never_overwrites_the_live_files_blob(self, service, sandbox_workspace):
        service.repository.list_files.return_value = [_row()]

        service.panel_upsert_text_file(WORKSPACE_ID, PATH, "new text", _user())

        written = service.file_repository.write_file.call_args.kwargs
        assert written["name"] != PATH
        staged = service.repository.save_file.call_args.args[0]
        assert staged.blob_name == written["name"]

    def test_the_live_file_is_not_transitioned_by_the_upload(self, service, sandbox_workspace):
        service.repository.list_files.return_value = [_row()]

        service.panel_upsert_text_file(WORKSPACE_ID, PATH, "new text", _user())

        service.repository.mark_pending_put.assert_not_called()

    def test_an_unsent_earlier_upload_of_the_path_is_withdrawn_not_delivered_twice(self, service, sandbox_workspace):
        earlier = _row(id="row-earlier", sync_state="pending_put", file_id=None, version=2)
        service.repository.list_files.return_value = [earlier]

        service.panel_upsert_text_file(WORKSPACE_ID, PATH, "newer", _user())

        service.repository.cancel_pending_put.assert_called_once_with("row-earlier", 2)


class TestUserDeleteInASandboxChat:
    def test_a_delete_of_a_queued_or_live_file_is_refused_and_nothing_changes(self, service, sandbox_workspace):
        service.repository.list_files.return_value = [_row(sync_state="pending_put", file_id=None)]

        with pytest.raises(WorkspaceFileRefused) as refused:
            service.panel_delete_file(WORKSPACE_ID, PATH, _user())

        assert refused.value.details["refusal"] == "delete_not_allowed"
        service.repository.cancel_pending_put.assert_not_called()
        service.repository.request_delete_in_flight.assert_not_called()
        service.repository.soft_delete_file.assert_not_called()


class TestUploadOverADeletedRowRevivesIt:
    """The row at a path is unique, deleted or not: an upload over a tombstone revives that row (as the target branch
    does) and keeps the identity of the blob it stood for, so history still suppresses the old attachment (AC8a)."""

    def test_upload_over_a_deleted_row_revives_the_row_at_its_path(self, service):
        deleted = _row(id="row-deleted", deleted_at="2026-12-01T10:00:00", blob_owner="user-1", blob_name="old-upload")
        service.repository.get_file.side_effect = lambda workspace_id, path, include_deleted=False: (
            deleted if include_deleted else None
        )

        with patch("codemie.service.agent_workspace_service.feature") as feature:
            feature.codeminions_enabled.return_value = False
            feature.codeminions_enabled_fresh.return_value = False
            service.panel_upsert_text_file(WORKSPACE_ID, PATH, "again", _user())

        saved = service.repository.save_file.call_args.args[0]
        assert saved.id == "row-deleted"
        assert saved.deleted_at is None
        assert saved.blob_name == PATH
        assert saved.version == 2

    def test_the_tombstones_old_blob_identity_is_kept_on_the_revived_row(self, service):
        deleted = _row(id="row-deleted", deleted_at="2026-12-01T10:00:00", blob_owner="user-1", blob_name="old-upload")
        service.repository.get_file.side_effect = lambda workspace_id, path, include_deleted=False: (
            deleted if include_deleted else None
        )

        with patch("codemie.service.agent_workspace_service.feature") as feature:
            feature.codeminions_enabled.return_value = False
            feature.codeminions_enabled_fresh.return_value = False
            service.panel_upsert_text_file(WORKSPACE_ID, PATH, "again", _user())

        saved = service.repository.save_file.call_args.args[0]
        assert (saved.origin_blob_owner, saved.origin_blob_name) == ("user-1", "old-upload")
        old_upload = AgentWorkspaceService._blob_identity_key("user-1", "old-upload", saved.mime_type)
        assert old_upload in AgentWorkspaceService._known_blob_keys(saved)


class TestAttachmentWithCodeMinionsOff:
    def test_an_attachment_of_a_conversation_with_a_minion_session_stays_local_when_the_feature_is_off(self, service):
        workspace = SimpleNamespace(id=WORKSPACE_ID, conversation_id=CONVERSATION_ID)
        local = _row(id="row-local", sync_state="synced")

        with (
            patch("codemie.service.agent_workspace_service.feature") as feature,
            patch.object(service, "_get_or_create_workspace", return_value=workspace),
            patch.object(service, "_is_sandbox_backed", return_value=True),
            patch.object(service, "_decode_workspace_file_url", return_value=MagicMock()),
            patch.object(service, "_user_can_open", return_value=True),
            patch.object(service, "_is_registrable_blob_ref", return_value=True),
            patch.object(service, "_try_normalize_uploaded_file_path", return_value=PATH),
            patch.object(service, "_skip_reserved", return_value=False),
            patch.object(service, "_skip_artifact", return_value=False),
            patch.object(service, "_upsert_workspace_file_reference", return_value=local) as upsert,
            patch.object(service, "_queue_put_for_sandbox", return_value=local) as queue,
        ):
            feature.codeminions_enabled.return_value = False
            feature.codeminions_enabled_fresh.return_value = False
            service.sync_uploaded_files(CONVERSATION_ID, ["encoded-url"], _user())

        assert upsert.call_args.kwargs["stage"] is False
        queue.assert_not_called()


class TestStagingOverATombstone:
    def test_a_staged_upload_revives_the_deleted_row_at_its_path(self, service, sandbox_workspace):
        from datetime import UTC, datetime

        tombstone = _row(id="row-gone", deleted_at=datetime.now(UTC), sync_state="synced", source="sandbox")
        service.repository.list_files.return_value = []
        service.repository.get_file.return_value = tombstone

        saved = service._stage_sandbox_upload(WORKSPACE_ID, PATH, "new bytes")

        assert saved is tombstone
        assert (saved.deleted_at, saved.sync_state, saved.source, saved.version) == (None, "pending_put", "chat", 2)
        assert saved.origin_blob_name == PATH
        service.repository.save_file.assert_called_once_with(tombstone)


class TestWorkspaceResponseWithCodeminionsOff:
    def test_it_shows_a_chat_workspace_that_takes_files(self):
        with (
            patch("codemie.service.agent_workspace_service.feature") as feature,
            patch("codemie.service.agent_workspace_service.CodeMinionsSessionRepository") as sessions,
            patch("codemie.service.agent_workspace_service.sandbox_takes_files", return_value=False),
        ):
            feature.codeminions_enabled.return_value = False
            feature.codeminions_enabled_fresh.return_value = False
            sessions.return_value.list.return_value = [MagicMock()]
            workspace = SimpleNamespace(conversation_id=CONVERSATION_ID)
            with patch("codemie.service.agent_workspace_service.AgentWorkspaceResponse") as response:
                AgentWorkspaceService._workspace_response(workspace)

        assert response.from_model.call_args.kwargs == {"source": "chat", "supports_files": True}


class TestFilesAddedBeforeTheFirstMessage:
    def test_a_never_delivered_local_file_is_queued_and_a_confirmed_one_is_not(self, service):
        local = _row(id="row-local", confirmed_sha256=None)
        known = _row(id="row-known", path="old.md", confirmed_sha256="aa")
        card = _row(id="row-card", path="artifacts/t1/a.md", reference_path="a.md")
        service.repository.get_by_conversation_for_user.return_value = MagicMock(id=WORKSPACE_ID)
        service.repository.list_files.return_value = [local, known, card]

        queued = service.queue_local_files_for_sandbox(CONVERSATION_ID, "user-1")

        assert queued == 1
        service.repository.mark_pending_put.assert_called_once_with("row-local", 1)
