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

"""The reconcile pass's notice gate (EPMCDME-17754 AR-2, AC7): ``approval_notices`` asks the bridge's gate before it
writes a notice for a session in a conversation. A session with no conversation gets its notice without the gate, a
deferred notice waits for a later pass, an error on one approval is logged and the loop goes on, and an unset slot is
skipped."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from codemie.rest_api.models.codeminions import SessionState
from codemie.service.codeminions import approvals as approvals_module
from codemie.service.codeminions.sessions import reconcile_channel
from codemie.service.codeminions.sessions.reconcile_channel import ChannelSteps

pytestmark = pytest.mark.asyncio


class _Repo:
    def __init__(self, sessions: dict[str, str | None], state: str = SessionState.WORK) -> None:
        self._sessions = sessions
        self._state = state

    def get(self, session_id: str):
        return SimpleNamespace(id=session_id, conversation_id=self._sessions[session_id], state=self._state, version=1)


class _Approvals:
    def __init__(self, decided, kept=()) -> None:
        self._decided = decided
        self._kept = kept

    def decided_without_notice(self, _states):
        return list(self._decided)

    def pending_notice_since_suspended(self):
        return list(self._kept)


class _Notices:
    def __init__(self) -> None:
        self.written: list[str] = []
        self.resumed: list[str] = []

    def write(self, view) -> bool:
        self.written.append(view.id)
        return True

    async def resume(self, session_id: str) -> None:
        self.resumed.append(session_id)


@pytest.fixture(autouse=True)
def _plain_views(monkeypatch):
    monkeypatch.setattr(approvals_module.ApprovalView, "build", staticmethod(lambda approval, stored: approval))


def _steps(sessions: dict[str, str | None], decided) -> tuple[ChannelSteps, _Notices]:
    notices = _Notices()
    steps = ChannelSteps(_Repo(sessions), None, None, notices=notices, approvals=_Approvals(decided))
    return steps, notices


def _approval(approval_id: str, session_id: str):
    return SimpleNamespace(id=approval_id, session_id=session_id)


async def test_a_notice_is_deferred_while_the_gate_says_another_turn_holds_the_row(monkeypatch):
    asked = []

    def gate(conversation_id: str) -> bool:
        asked.append(conversation_id)
        return conversation_id != "c-busy"

    monkeypatch.setattr(reconcile_channel, "_notice_gate", gate)
    steps, notices = _steps({"s-1": "c-busy", "s-2": "c-free"}, [_approval("ap-1", "s-1"), _approval("ap-2", "s-2")])

    await steps.approval_notices()

    assert notices.written == ["ap-2"]
    assert asked == ["c-busy", "c-free"]


async def test_a_session_with_no_conversation_gets_its_notice_without_the_gate(monkeypatch):
    asked = []
    monkeypatch.setattr(reconcile_channel, "_notice_gate", lambda conversation_id: asked.append(conversation_id))
    steps, notices = _steps({"s-1": None}, [_approval("ap-1", "s-1")])

    await steps.approval_notices()

    assert notices.written == ["ap-1"]
    assert asked == []


async def test_an_error_on_one_approval_is_logged_and_the_loop_goes_on(monkeypatch):
    def gate(conversation_id: str) -> bool:
        if conversation_id == "c-broken":
            raise RuntimeError("database gone")
        return True

    monkeypatch.setattr(reconcile_channel, "_notice_gate", gate)
    warnings = []
    monkeypatch.setattr(reconcile_channel.logger, "warning", warnings.append)
    steps, notices = _steps({"s-1": "c-broken", "s-2": "c-free"}, [_approval("ap-1", "s-1"), _approval("ap-2", "s-2")])

    await steps.approval_notices()

    assert notices.written == ["ap-2"]
    assert len(warnings) == 1
    assert "ap-1" in warnings[0] and "RuntimeError" in warnings[0]
    assert "database gone" not in warnings[0]


async def test_an_unset_notice_gate_is_skipped(monkeypatch):
    monkeypatch.setattr(reconcile_channel, "_notice_gate", None)
    steps, notices = _steps({"s-1": "c-1"}, [_approval("ap-1", "s-1")])

    await steps.approval_notices()

    assert notices.written == ["ap-1"]


async def test_set_notice_gate_fills_the_slot(monkeypatch):
    monkeypatch.setattr(reconcile_channel, "_notice_gate", None)

    def gate(conversation_id: str) -> bool:
        return True

    reconcile_channel.set_notice_gate(gate)

    assert reconcile_channel._notice_gate is gate  # noqa: SLF001


def _suspended_steps(kept=()) -> tuple[ChannelSteps, _Notices]:
    notices = _Notices()
    repo = _Repo({"s-1": "c-1"}, state=SessionState.SUSPENDED)
    steps = ChannelSteps(repo, None, None, notices=notices, approvals=_Approvals([], kept))
    return steps, notices


async def test_a_refused_gate_defers_the_wake_of_a_suspended_session(monkeypatch):
    """AC9: another source's turn holds the chat, so the session is not resumed now."""
    monkeypatch.setattr(reconcile_channel, "_notice_gate", lambda conversation_id: False)
    infos = []
    monkeypatch.setattr(reconcile_channel.logger, "info", infos.append)
    steps, notices = _suspended_steps()

    await steps._wake_suspended("s-1")  # noqa: SLF001

    assert notices.resumed == []
    assert any("deferred the wake" in line and "s-1" in line for line in infos)


async def test_an_allowing_gate_wakes_the_suspended_session_once(monkeypatch):
    asked = []
    monkeypatch.setattr(
        reconcile_channel, "_notice_gate", lambda conversation_id: asked.append(conversation_id) or True
    )
    steps, notices = _suspended_steps()

    await steps._wake_suspended("s-1")  # noqa: SLF001

    assert notices.resumed == ["s-1"]
    assert asked == ["c-1"]


async def test_a_notice_kept_since_the_suspend_wakes_through_the_same_gate(monkeypatch):
    """The ``pending_notice_since_suspended`` path asks the gate too."""
    monkeypatch.setattr(reconcile_channel, "_notice_gate", lambda conversation_id: False)
    steps, notices = _suspended_steps(kept=[_approval("ap-1", "s-1")])

    await steps.approval_notices()

    assert notices.resumed == []
