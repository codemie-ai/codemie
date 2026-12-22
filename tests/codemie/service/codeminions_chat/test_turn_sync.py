# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

"""The turn's sync-in pump: one reader of the sandbox events per turn, the snapshot after a resume, and the sender's
wiring (EPMCDME-18557, AC2, AC2e, AC13, D21).

The sandbox is a fake that records the file messages and appends the events it is told to; the blob store is an
in-memory fake; rows live in a sqlite repository. Nothing sleeps: the pump is driven by ``drain`` calls.
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import time
from unittest.mock import patch

from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool

from codemie.rest_api.models.codeminions import SessionState
from codemie.rest_api.models.agent_workspace import AgentWorkspace, AgentWorkspaceFile
from codemie.repository.agent_workspace_repository import AgentWorkspaceRepository
from codemie.service.codeminions.channel import files_contract as fc
from codemie.service.codeminions.channel.content import MessageContent
from codemie.service.codeminions_chat import turn_sender
from codemie.service.codeminions_chat.turn_sender import MinionTurnSender
from codemie.service.codeminions_chat.workspace_delivery import SandboxEvent, SendOutcome
from codemie.service.codeminions_chat import workspace_sync
from codemie.service.codeminions_chat.workspace_sync import TurnSync
from tests.codemie.repository.test_agent_workspace_repository import _create_schema, _patch_engine
from tests.codemie.service.codeminions_chat.test_turn_sender import FakeUserSessions, _message, _pick, _view

ROOT = fc.WORKSPACE_ROOT
CONVERSATION = "conv-turn"
USER = "u-turn"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Blobs:
    def __init__(self) -> None:
        self.store: dict[tuple[str, str], bytes] = {}

    def write(self, *, owner: str, name: str, mime_type: str, data: bytes) -> None:
        self.store[(owner, name)] = data

    def read(self, *, owner: str, name: str, mime_type: str) -> bytes:
        return self.store[(owner, name)]


@pytest.fixture()
def sqlite_engine() -> Engine:
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool, connect_args={"check_same_thread": False})
    _create_schema(engine)
    return engine


@pytest.fixture()
def repository(sqlite_engine):
    patches = _patch_engine(sqlite_engine)
    for active in patches:
        active.start()
    try:
        yield AgentWorkspaceRepository()
    finally:
        for active in patches:
            active.stop()


@pytest.fixture()
def workspace_id(repository: AgentWorkspaceRepository) -> str:
    return repository.save_workspace(AgentWorkspace(conversation_id=CONVERSATION, user_id=USER)).id


class FakeOps:
    """The sandbox side of one session: the test appends events; a snapshot request appends ``snapshot_parts``."""

    def __init__(self) -> None:
        self.events: list[SandboxEvent] = []
        self.sent: list[str] = []
        self.snapshot_parts: list[dict] = []
        self.snapshot_outcome = SendOutcome.SENT
        self.snapshot_request_id: str | None = None

    def emit(self, kind: str, payload: dict) -> None:
        self.events.append(SandboxEvent(len(self.events) + 1, kind, payload))

    def cursor(self) -> int:
        return len(self.events)

    def events_after(self, after: int) -> list[SandboxEvent]:
        return [event for event in self.events if event.ordinal > after]

    async def send(self, kind: str, payload: dict) -> SendOutcome:
        self.sent.append(kind)
        if kind == fc.SNAPSHOT and self.snapshot_outcome is SendOutcome.SENT:
            self.snapshot_request_id = f"req-{len(self.sent)}"
            for part in self.snapshot_parts:
                self.emit(fc.EVENT_SNAPSHOT, {**part, "request_id": self.snapshot_request_id})
        return self.snapshot_outcome


def _changed(path: str, content: bytes) -> dict:
    return {
        "path": f"{ROOT}/{path}",
        "size": len(content),
        "sha256": _sha(content),
        "part": 0,
        "parts": 1,
        "data": base64.b64encode(gzip.compress(content, mtime=0)).decode("ascii"),
    }


def _entry(path: str, content: bytes) -> dict:
    return {"path": f"{ROOT}/{path}", "size": len(content), "sha256": _sha(content)}


def _part(entries: list[dict], part: int, parts: int) -> dict:
    return {"files": entries, "part": part, "parts": parts}


def _file(repository, workspace_id: str, path: str, content: bytes, state: str, confirmed: str | None = None):
    return repository.save_file(
        AgentWorkspaceFile(
            workspace_id=workspace_id,
            path=path,
            blob_owner=f"workspace-{workspace_id}",
            blob_name=path,
            mime_type="text/plain",
            checksum=_sha(content),
            size=len(content),
            version=1,
            sync_state=state,
            confirmed_sha256=confirmed,
        )
    )


async def _bound(repository, ops: FakeOps, *, resumed: bool = False, cursor: int | None = None) -> TurnSync:
    turn = TurnSync(CONVERSATION, USER, repository=repository, blobs=Blobs())
    await turn.bind(ops, resumed=resumed, cursor=cursor)
    return turn


# --- the pump (gap B) --------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_turn_with_no_workspace_stays_inactive_and_reads_nothing(repository):
    ops = FakeOps()
    turn = TurnSync("other-conv", USER, repository=repository, blobs=Blobs())

    await turn.bind(ops, resumed=True)
    await turn.drain()

    assert not turn.active
    assert ops.sent == [] and ops.events == []


@pytest.mark.asyncio
async def test_drain_applies_each_sandbox_change_once_and_skips_what_came_before_the_bind(repository, workspace_id):
    ops = FakeOps()
    ops.emit(fc.EVENT_CHANGED, _changed("before.txt", b"old"))  # before the turn: never applied by this turn
    turn = await _bound(repository, ops)
    ops.emit(fc.EVENT_CHANGED, _changed("a.txt", b"one"))

    await turn.drain()
    first = repository.get_file(workspace_id, "a.txt")
    await turn.drain()

    assert repository.get_file(workspace_id, "before.txt") is None
    assert first is not None and first.confirmed_sha256 == _sha(b"one") and first.source == "sandbox"
    again = repository.get_file(workspace_id, "a.txt")
    assert (again.version, again.confirmed_sha256) == (first.version, first.confirmed_sha256)
    assert ops.sent == []


@pytest.mark.asyncio
async def test_a_resumed_turn_asks_the_snapshot_once_and_settles_the_rows(repository, workspace_id):
    _file(repository, workspace_id, "arrived.txt", b"a", "pending_put")
    _file(repository, workspace_id, "gone.txt", b"g", "synced", confirmed=_sha(b"g"))
    ops = FakeOps()
    ops.snapshot_parts = [_part([_entry("arrived.txt", b"a")], 0, 1)]
    turn = await _bound(repository, ops, resumed=True)

    await turn.drain()
    await turn.drain()

    assert ops.sent == [fc.SNAPSHOT]
    assert repository.get_file(workspace_id, "arrived.txt").sync_state == "synced"
    assert repository.get_file(workspace_id, "gone.txt").sync_state == "pending_put"


@pytest.mark.asyncio
async def test_a_snapshot_split_over_drains_settles_only_once_it_is_complete(repository, workspace_id):
    _file(repository, workspace_id, "gone.txt", b"g", "synced", confirmed=_sha(b"g"))
    ops = FakeOps()
    ops.snapshot_parts = [_part([], 0, 2)]
    turn = await _bound(repository, ops, resumed=True)

    await turn.drain()
    assert repository.get_file(workspace_id, "gone.txt").sync_state == "synced"  # part 1 not yet here
    ops.emit(fc.EVENT_SNAPSHOT, {**_part([], 1, 2), "request_id": ops.snapshot_request_id})
    await turn.drain()

    assert repository.get_file(workspace_id, "gone.txt").sync_state == "pending_put"
    assert ops.sent == [fc.SNAPSHOT]


@pytest.mark.asyncio
async def test_a_turn_that_was_not_resumed_sends_no_snapshot(repository, workspace_id):
    _file(repository, workspace_id, "gone.txt", b"g", "synced", confirmed=_sha(b"g"))
    ops = FakeOps()
    turn = await _bound(repository, ops, resumed=False)

    await turn.drain()

    assert ops.sent == []
    assert repository.get_file(workspace_id, "gone.txt").sync_state == "synced"


@pytest.mark.asyncio
async def test_a_snapshot_request_not_sent_changes_no_row(repository, workspace_id):
    _file(repository, workspace_id, "gone.txt", b"g", "synced", confirmed=_sha(b"g"))
    ops = FakeOps()
    ops.snapshot_outcome = SendOutcome.NOT_SENT
    turn = await _bound(repository, ops, resumed=True)

    await turn.drain()

    assert ops.sent == [fc.SNAPSHOT]
    assert repository.get_file(workspace_id, "gone.txt").sync_state == "synced"


# --- the resumed turn's reconcile (EPMCDME-18557, CR-022) -----------------------------------------------------------


@pytest.mark.asyncio
async def test_a_resumed_turn_settles_the_snapshot_before_its_first_message_is_delivered(repository, workspace_id):
    # The file is missing in the restored sandbox: it must be marked for the put before the delivery that runs first.
    _file(repository, workspace_id, "gone.txt", b"g", "synced", confirmed=_sha(b"g"))
    ops = FakeOps()
    ops.snapshot_parts = [_part([], 0, 1)]
    turn = await _bound(repository, ops, resumed=True)

    await turn.settle_resume()

    assert ops.sent == [fc.SNAPSHOT]
    assert repository.get_file(workspace_id, "gone.txt").sync_state == "pending_put"


@pytest.mark.asyncio
async def test_a_turn_that_was_not_resumed_settles_nothing_before_its_message(repository, workspace_id):
    _file(repository, workspace_id, "gone.txt", b"g", "synced", confirmed=_sha(b"g"))
    ops = FakeOps()
    turn = await _bound(repository, ops, resumed=False)

    await turn.settle_resume()

    assert ops.sent == []


@pytest.mark.asyncio
async def test_a_stopped_session_turn_asks_the_snapshot_like_a_suspended_one(repository, monkeypatch):
    captured: dict[str, bool] = {}

    async def bind(self, ops, *, resumed, cursor=None, user=None):
        captured["resumed"] = resumed

    turn = TurnSync(CONVERSATION, USER, repository=repository, blobs=Blobs())
    with patch.object(TurnSync, "bind", bind):
        await MinionTurnSender._deliver(FakeUserSessions([_view(state="stopped")]), _message(), None, turn, _pick())

    assert captured == {"resumed": True}


@pytest.mark.asyncio
async def test_a_snapshot_with_no_answer_is_asked_again_after_its_timeout(repository, workspace_id, monkeypatch):
    now = {"t": 0.0}
    monkeypatch.setattr(time, "monotonic", lambda: now["t"])
    _file(repository, workspace_id, "gone.txt", b"g", "synced", confirmed=_sha(b"g"))
    ops = FakeOps()  # the request is sent and never answered
    turn = await _bound(repository, ops, resumed=True)

    await turn.drain()
    now["t"] += workspace_sync.RECONCILE_DEADLINE_S + 1
    await turn.drain()

    assert ops.sent == [fc.SNAPSHOT, fc.SNAPSHOT]


@pytest.mark.asyncio
async def test_a_snapshot_request_not_sent_is_asked_again_at_the_next_drain(repository, workspace_id):
    _file(repository, workspace_id, "gone.txt", b"g", "synced", confirmed=_sha(b"g"))
    ops = FakeOps()
    ops.snapshot_outcome = SendOutcome.NOT_SENT
    turn = await _bound(repository, ops, resumed=True)
    await turn.drain()

    ops.snapshot_outcome = SendOutcome.SENT
    ops.snapshot_parts = [_part([], 0, 1)]
    await turn.drain()

    assert ops.sent == [fc.SNAPSHOT, fc.SNAPSHOT]
    assert repository.get_file(workspace_id, "gone.txt").sync_state == "pending_put"


@pytest.mark.asyncio
async def test_a_synced_file_missing_from_the_sandbox_is_named_in_the_turn_notices(repository, workspace_id):
    _file(repository, workspace_id, "gone.txt", b"g", "synced", confirmed=_sha(b"g"))
    ops = FakeOps()
    ops.snapshot_parts = [_part([], 0, 1)]
    turn = await _bound(repository, ops, resumed=True)

    await turn.drain()

    assert any("gone.txt" in notice for notice in turn.take_notices())


@pytest.mark.asyncio
async def test_a_missing_file_over_the_put_limit_is_not_put_again_and_is_named(repository, workspace_id):
    content = b"big"
    repository.save_file(
        AgentWorkspaceFile(
            workspace_id=workspace_id,
            path="big.txt",
            blob_owner=f"workspace-{workspace_id}",
            blob_name="big.txt",
            mime_type="text/plain",
            checksum=_sha(content),
            size=fc.LIMITS.put_max_bytes + 1,
            version=1,
            sync_state="synced",
            confirmed_sha256=_sha(content),
        )
    )
    ops = FakeOps()
    ops.snapshot_parts = [_part([], 0, 1)]
    turn = await _bound(repository, ops, resumed=True)

    await turn.drain()

    assert repository.get_file(workspace_id, "big.txt").sync_state == "synced"
    assert any("big.txt" in notice and "limit" in notice for notice in turn.take_notices())


# --- the sender's wiring -------------------------------------------------------------------------------------------------


class FakeTurn:
    """Records the calls the sender makes on the turn: drains and closes in order, and the binds."""

    def __init__(self) -> None:
        self.log: list[str] = []
        self.binds: list[tuple[bool, int | None]] = []
        self.active = True

    async def drain(self) -> None:
        self.log.append("drain")

    def close(self) -> None:
        self.log.append("close")

    async def bind(self, ops, *, resumed: bool, cursor: int | None = None, user=None) -> None:
        self.binds.append((resumed, cursor))

    async def settle_resume(self) -> None:
        self.log.append("settle")

    def sink(self, workspace_id: str):
        async def apply(event) -> list[str]:
            return []

        return apply

    def cursor(self) -> int | None:
        return None

    def advance(self, cursor: int | None) -> None:
        return None

    def add_notices(self, notices: list[str]) -> None:
        return None

    def take_notices(self) -> list[str]:
        return []


@pytest.mark.asyncio
async def test_the_stream_drains_the_turn_before_each_line_and_closes_it_at_the_end():
    turn = FakeTurn()

    async def lines():
        yield "a"
        yield "b"

    streamed = [line async for line in MinionTurnSender._pumped(lines(), turn)]

    assert streamed == ["a", "b"]
    assert turn.log == ["drain", "drain", "close"]


@pytest.mark.asyncio
async def test_a_stream_the_client_leaves_still_closes_the_turn():
    turn = FakeTurn()

    async def lines():
        yield "a"
        yield "b"

    stream = MinionTurnSender._pumped(lines(), turn)
    await anext(stream)
    await stream.aclose()

    assert turn.log[-1] == "close"


@pytest.mark.asyncio
async def test_a_resumed_session_binds_the_turn_as_resumed_before_delivery(monkeypatch):
    async def fake_delivery(user_sessions, user, session_id, conversation_id, text, **_):
        return MessageContent.of_text(text)

    monkeypatch.setattr(turn_sender, "deliver_before_message", fake_delivery)
    service = FakeUserSessions([_view(state=SessionState.SUSPENDED.value)])
    turn = FakeTurn()
    sender = MinionTurnSender(user_sessions=lambda message: service, shutdown=asyncio.Event)

    await sender._deliver(service, _message(), None, turn, _pick())

    assert turn.binds == [(True, None)]


@pytest.mark.asyncio
async def test_a_new_session_binds_the_turn_from_ordinal_zero(monkeypatch):
    service = FakeUserSessions([])
    turn = FakeTurn()
    # the engine is mocked in this module; the minion-notes read is not what this test checks
    monkeypatch.setattr(AgentWorkspaceRepository, "take_minion_notes", lambda self, workspace_id: [])

    await MinionTurnSender._deliver(service, _message(), None, turn, _pick())

    assert turn.binds == [(False, 0)]


@pytest.mark.asyncio
async def test_a_turn_with_no_workspace_initialises_the_conversation_workspace_and_binds(repository, monkeypatch):
    """AC2: the first sandbox message of a chat makes its workspace, so the files the sandbox writes from now on are
    synced to it, whether or not the panel was opened before (the events of the turn are not lost)."""
    from codemie.service.agent_workspace_service import AgentWorkspaceService  # noqa: PLC0415

    created: list[tuple[str, str]] = []

    def fake_get_or_create(self, conversation_id, user):
        created.append((conversation_id, user.id))
        return repository.save_workspace(AgentWorkspace(conversation_id=conversation_id, user_id=user.id))

    monkeypatch.setattr(AgentWorkspaceService, "get_or_create_workspace_for_conversation", fake_get_or_create)
    ops = FakeOps()
    turn = TurnSync("new-conv", USER, repository=repository, blobs=Blobs())

    await turn.bind(ops, resumed=False, user=SimpleNamespace(id=USER))

    assert created == [("new-conv", USER)]
    assert turn.active


class RestartedOps(FakeOps):
    """A session whose host process restarted since the workspace was mirrored, though it never slept."""

    def __init__(self, restarted: bool = True) -> None:
        super().__init__()
        self.restarted = restarted
        self.mirrored = 0

    def host_restarted(self) -> bool:
        return self.restarted

    def mark_mirrored(self) -> None:
        self.mirrored += 1


@pytest.mark.asyncio
async def test_a_host_restart_that_is_not_a_sleep_asks_the_snapshot_and_marks_the_mirror(repository, workspace_id):
    _file(repository, workspace_id, "gone.txt", b"g", "synced", confirmed=_sha(b"g"))
    ops = RestartedOps()
    ops.snapshot_parts = [_part([], 0, 1)]
    turn = await _bound(repository, ops, resumed=False)

    await turn.drain()
    await turn.drain()

    assert ops.sent == [fc.SNAPSHOT]
    assert repository.get_file(workspace_id, "gone.txt").sync_state == "pending_put"  # put again after the restart
    assert ops.mirrored == 1  # the mirror now stands under the new start id


@pytest.mark.asyncio
async def test_a_host_that_did_not_restart_sends_no_snapshot(repository, workspace_id):
    ops = RestartedOps(restarted=False)
    turn = await _bound(repository, ops, resumed=False)

    await turn.drain()

    assert ops.sent == [] and ops.mirrored == 0


@pytest.mark.asyncio
async def test_a_failing_restart_check_is_not_a_restart(repository, workspace_id):
    ops = RestartedOps()
    ops.host_restarted = lambda: (_ for _ in ()).throw(RuntimeError("db"))  # type: ignore[method-assign]
    turn = await _bound(repository, ops, resumed=False)

    await turn.drain()

    assert ops.sent == []
