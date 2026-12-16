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


"""The host restart and the first message with files, as the chat sees them (EPMCDME-18557)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from codemie.service.codeminions_chat.user_sessions import CodeMinionUserSessions


def _sessions(binding) -> CodeMinionUserSessions:
    sessions = CodeMinionUserSessions.__new__(CodeMinionUserSessions)
    sessions._repo = MagicMock()
    sessions._repo.binding.return_value = binding
    return sessions


@pytest.mark.parametrize(
    ("start_id", "mirrored", "expected"),
    [("b", "a", True), ("a", "a", False), (None, "a", False), ("b", None, False)],
)
def test_a_changed_start_id_is_a_restart_and_an_unknown_one_is_not(start_id, mirrored, expected):
    binding = SimpleNamespace(id="b-1", start_id=start_id, mirrored_start_id=mirrored)

    assert _sessions(binding).host_restarted("s-1") is expected


def test_no_binding_is_not_a_restart_and_marking_it_does_nothing():
    sessions = _sessions(None)

    assert sessions.host_restarted("s-1") is False
    sessions.mark_mirrored("s-1")
    sessions._repo.mark_mirrored.assert_not_called()


def test_marking_the_mirror_goes_to_the_binding():
    sessions = _sessions(SimpleNamespace(id="b-1", start_id="b", mirrored_start_id="a"))

    sessions.mark_mirrored("s-1")

    sessions._repo.mark_mirrored.assert_called_once_with("b-1")


def _waiting(state, binding) -> CodeMinionUserSessions:
    sessions = CodeMinionUserSessions.__new__(CodeMinionUserSessions)
    sessions._repo = MagicMock()
    sessions._repo.get.return_value = SimpleNamespace(state=state) if state else None
    sessions._repo.open_binding.return_value = binding
    return sessions


@pytest.mark.parametrize(
    ("state", "binding", "expected"),
    [
        ("starting", SimpleNamespace(claimed_at="t"), True),  # the sandbox said hello
        ("work", SimpleNamespace(claimed_at=None), True),
        ("starting", SimpleNamespace(claimed_at=None), False),  # no hello within the wait
        ("starting", None, False),
        ("failed", SimpleNamespace(claimed_at="t"), False),
        (None, None, False),
    ],
)
@pytest.mark.asyncio
async def test_a_session_takes_files_once_its_sandbox_has_said_hello(state, binding, expected):
    assert await _waiting(state, binding).wait_accepting("s-1", timeout_s=0.1) is expected


@pytest.mark.asyncio
async def test_releasing_the_first_task_goes_to_the_repository():
    sessions = _waiting("starting", None)

    await sessions.release_first_task("s-1", "task")

    sessions._repo.release_first_task.assert_called_once_with("s-1", "task")
