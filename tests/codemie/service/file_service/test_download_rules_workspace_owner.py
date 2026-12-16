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

from codemie_tools.base.file_object import FileObject

from codemie.rest_api.security.user import User
from codemie.service.file_service import download_rules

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
