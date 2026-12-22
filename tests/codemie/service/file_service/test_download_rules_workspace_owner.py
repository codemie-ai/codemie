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

"""Rule D of the download rules: the owner of a workspace reads its live files, and a blob no workspace row points at
(a script artifact) stays the owner's; a soft-deleted row is refused (EPMCDME-18557, D22, CR-024)."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from codemie_tools.base.file_object import FileObject

from codemie.rest_api.security.user import User
from codemie.service.file_service import download_rules
from codemie.service.file_service.download_rules import can_download

USER = User(id="u-1", username="u1", name="U1")
FILE = FileObject(name="a.txt", mime_type="text/plain", owner="workspace-w-1", path="a.txt")


class _Repo:
    def __init__(self, *, owned: bool = True, live: object | None = None, any_row: object | None = None) -> None:
        self.owned, self.live, self.any_row = owned, live, any_row

    def get_by_id_for_user(self, workspace_id: str, user_id: str):
        return object() if self.owned else None

    def find_live_by_blob(self, workspace_id: str, blob_owner: str, blob_name: str, mime_type=None):
        return self.live

    def find_by_blob(self, workspace_id: str, blob_owner: str, blob_name: str, mime_type=None):
        return self.any_row


def test_the_owner_reads_a_live_workspace_file():
    assert download_rules._owns_workspace_blob(FILE, USER, _Repo(live=object(), any_row=object())) is True


def test_the_owner_reads_a_blob_no_workspace_row_points_at():
    assert download_rules._owns_workspace_blob(FILE, USER, _Repo(live=None, any_row=None)) is True


def test_a_soft_deleted_workspace_file_is_refused_until_its_path_is_written_again():
    assert download_rules._owns_workspace_blob(FILE, USER, _Repo(live=None, any_row=object())) is False


def test_another_users_workspace_is_refused():
    assert download_rules._owns_workspace_blob(FILE, USER, _Repo(owned=False, live=object())) is False


# --- a share after a Clear of the chat ---------------------------------------------------------------------------------

_SHARER = "sharer-1"
_HOLDER = User(id="holder-1", username="holder", name="Holder")


class _SharerWorkspace:
    """The sharer's workspace of the shared chat: its live files, as ``(owner, name)`` pairs."""

    def __init__(self, live: set[tuple[str, str]]) -> None:
        self.live = live

    def get_by_id_for_user(self, workspace_id: str, user_id: str):
        return SimpleNamespace(id=workspace_id) if user_id == _SHARER else None  # the holder owns no workspace

    def find_live_by_blob_for_user(self, user_id: str, blob_owner: str, blob_name: str, mime_type=None):
        return None

    def get_by_conversation_for_user(self, conversation_id: str, user_id: str):
        return SimpleNamespace(id="ws-1") if user_id == _SHARER else None

    def find_live_by_blob(self, workspace_id: str, blob_owner: str, blob_name: str, mime_type=None):
        return object() if (blob_owner, blob_name) in self.live else None


def _shared_after_a_clear(history_tokens: set[str]):
    """The share of a chat that was cleared: its stored history now holds only the messages after the Clear."""
    shared = SimpleNamespace(conversation_id="conv-1", shared_by_user_id=_SHARER)
    return (
        patch.object(download_rules.SharedConversation, "get_by_fields", return_value=shared),
        patch.object(download_rules.Conversation, "find_by_id", return_value=MagicMock(history=[MagicMock()])),
        patch.object(download_rules, "collect_message_file_tokens", return_value=history_tokens),
    )


def test_a_share_holder_still_downloads_a_workspace_file_after_the_chat_was_cleared():
    repo = _SharerWorkspace({("workspace-ws-1", "reports/a.md")})
    file = FileObject(name="reports/a.md", mime_type="text/markdown", owner="workspace-ws-1")
    first, second, third = _shared_after_a_clear(set())  # the cleared messages held no reference to it

    with first, second, third:
        assert can_download(file, _HOLDER, "share-token", "tok-workspace", repo) is True


def test_a_share_holder_is_refused_a_file_only_a_cleared_message_referenced():
    repo = _SharerWorkspace(set())
    file = FileObject(name="old.pdf", mime_type="application/pdf", owner=_SHARER)
    first, second, third = _shared_after_a_clear({"tok-after-the-clear"})  # the cleared message's token is gone

    with first, second, third:
        assert can_download(file, _HOLDER, "share-token", "tok-cleared", repo) is False
        assert can_download(file, _HOLDER, "share-token", "tok-after-the-clear", repo) is True
