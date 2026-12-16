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

"""Whether a conversation's sandbox takes file parts: only a sandbox that said hello without the file part is refused
(EPMCDME-18557, AC18, CR-025)."""

from types import SimpleNamespace

import pytest

from codemie.service import workspace_source


class _Repo:
    def __init__(self, sessions: list, binding) -> None:
        self._sessions, self._binding = sessions, binding

    def list(self, conversation_id: str):
        return self._sessions

    def binding(self, session_id: str):
        return self._binding


def _use(monkeypatch, *, sessions: list, binding) -> None:
    monkeypatch.setattr(workspace_source, "CodeMinionsSessionRepository", lambda: _Repo(sessions, binding))


SESSION = [SimpleNamespace(id="s-1")]


def test_a_conversation_with_no_session_takes_files(monkeypatch):
    _use(monkeypatch, sessions=[], binding=None)
    assert workspace_source.sandbox_takes_files("c-1") is True


def test_a_binding_not_heard_from_yet_is_not_refused(monkeypatch):
    _use(monkeypatch, sessions=SESSION, binding=SimpleNamespace(contract_version=None, supports_files=False))
    assert workspace_source.sandbox_takes_files("c-1") is True
    workspace_source.refuse_panel_file_write_if_unsupported("c-1")  # no raise


def test_a_sandbox_that_said_hello_without_the_file_part_is_refused(monkeypatch):
    _use(monkeypatch, sessions=SESSION, binding=SimpleNamespace(contract_version=1, supports_files=False))
    assert workspace_source.sandbox_takes_files("c-1") is False
    with pytest.raises(workspace_source.SandboxFilesUnsupported):
        workspace_source.refuse_panel_file_write_if_unsupported("c-1")


def test_a_sandbox_that_advertised_the_file_part_takes_files(monkeypatch):
    _use(monkeypatch, sessions=SESSION, binding=SimpleNamespace(contract_version=1, supports_files=True))
    assert workspace_source.sandbox_takes_files("c-1") is True
