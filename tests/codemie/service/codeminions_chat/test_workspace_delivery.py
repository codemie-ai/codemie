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

"""Delivery of pending workspace files before a message (EPMCDME-18557, AC4-AC8, AC15).

The sandbox is a fake: it records each file message, confirms or refuses it, and emits the events the runtime emits.
The clock is injected, so the 120 s deadline runs in fake time. Rows live in a sqlite repository.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool

from codemie.repository.agent_workspace_repository import AgentWorkspaceRepository
from codemie.rest_api.models.agent_workspace import AgentWorkspace, AgentWorkspaceFile
from codemie.service.codeminions.channel import files_contract as fc
from codemie.service.codeminions.channel.content import FilePart
from codemie.rest_api.security.user import User
from codemie.service.codeminions.channel.delivery import DeliveryResult
from codemie.service.codeminions_chat.workspace_sync import TurnSync
from codemie.service.codeminions_chat.workspace_delivery import (
    PUT_DEADLINE_S,
    SendOutcome,
    SessionFileOps,
    WorkspaceFileDelivery,
    deliver_before_message,
)
from tests.codemie.repository.test_agent_workspace_repository import _create_schema, _patch_engine

ROOT = fc.WORKSPACE_ROOT
CONVERSATION = "conv-1"
USER = "u-1"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture()
def sqlite_engine() -> Engine:
    # The delivery runs its database calls in worker threads: one shared in-memory database for all of them.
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


class FakeClock:
    """Injected time: ``sleep`` advances it and lets the sandbox act on each tick."""

    def __init__(self, sandbox: FakeSandbox | None = None) -> None:
        self.now = 0.0
        self.sandbox = sandbox
        self.sleeps = 0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        self.sleeps += 1
        if self.sandbox is not None:
            self.sandbox.tick()


class FakeSandbox:
    """The runtime's side of the file messages: every message is recorded; a put or delete is answered by the test
    through ``confirm``, ``refuse_paths`` or the ``on_tick`` policy, and its events are what the runtime would emit."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict]] = []
        self.events: list[tuple[int, str, dict]] = []
        self.refuse_paths: set[str] = set()
        self.not_sent_paths: set[str] = set()
        self.open_puts: list[str] = []  # file ids sent and not yet confirmed, oldest first
        self.max_open = 0
        self.on_tick_policy = None  # callable(sandbox): acts on each clock tick
        self.put_messages: dict[str, str] = {}  # message id of each put chunk -> its file id
        self.refused_messages: set[str] = set()

    def tick(self) -> None:
        if self.on_tick_policy is not None:
            self.on_tick_policy(self)

    def file_of(self, message_id: str) -> str | None:
        return self.put_messages.get(message_id)

    def refuse_put_message(self, message_id: str, *, body_file_id: bool = False) -> None:
        """The runtime's ``message.refused`` put_failed for the put chunk ``message_id``: the error carries no file id
        unless ``body_file_id`` says so; the message id names the put."""
        error = {"code": "put_failed", "message": "refused", "retryable": False}
        if body_file_id:
            error["file_id"] = self.put_messages[message_id]
        self.refused_messages.add(message_id)
        self.emit("message.refused", {"message_id": message_id, "error": error})

    def cursor(self) -> int:
        return self.events[-1][0] if self.events else 0

    def events_after(self, after: int) -> list:
        from codemie.service.codeminions_chat.workspace_delivery import SandboxEvent

        return [SandboxEvent(ordinal, kind, payload) for ordinal, kind, payload in self.events if ordinal > after]

    async def send(self, kind: str, payload: dict) -> SendOutcome:
        self.sent.append((kind, payload))
        if kind == fc.PUT:
            self.put_messages[f"msg-{len(self.put_messages) + 1}"] = payload["file_id"]
            if payload["path"] in self.not_sent_paths:
                return SendOutcome.NOT_SENT
            if payload["path"] in self.refuse_paths:
                return SendOutcome.REFUSED
            if payload["file_id"] not in self.open_puts:
                self.open_puts.append(payload["file_id"])
                self.max_open = max(self.max_open, len(self.open_puts))
        return SendOutcome.SENT

    def emit(self, kind: str, payload: dict) -> None:
        self.events.append((self.cursor() + 1, kind, payload))

    def confirm_put(self, file_id: str, *, path: str | None = None, sha256: str | None = None) -> None:
        """The runtime's ``workspace.file.put`` for ``file_id``: the final absolute path and the sha256 it stored."""
        sent = next(p for k, p in self.sent if k == fc.PUT and p["file_id"] == file_id)
        self.open_puts = [f for f in self.open_puts if f != file_id]
        self.emit(
            fc.EVENT_PUT,
            {
                "file_id": file_id,
                "path": path or f"{ROOT}/{sent['path']}",
                "sha256": sha256 or sent["sha256"],
            },
        )

    def confirm_oldest(self) -> None:
        if self.open_puts:
            self.confirm_put(self.open_puts[0])

    def puts_for(self, path: str) -> list[dict]:
        return [p for k, p in self.sent if k == fc.PUT and p["path"] == path]


def _changed_event(path: str, content: bytes) -> dict:
    gz = gzip.compress(content, mtime=0)
    return {
        "path": f"{ROOT}/{path}",
        "size": len(content),
        "sha256": _sha(content),
        "part": 0,
        "parts": 1,
        "data": base64.b64encode(gz).decode("ascii"),
    }


def _workspace(repository: AgentWorkspaceRepository) -> str:
    workspace = repository.save_workspace(AgentWorkspace(conversation_id=CONVERSATION, user_id=USER))
    return workspace.id


def _row(
    repository: AgentWorkspaceRepository,
    workspace_id: str,
    path: str,
    content: bytes,
    *,
    sync_state: str = "pending_put",
    date_offset: int = 0,
    confirmed: str | None = None,
    size: int | None = None,
) -> AgentWorkspaceFile:
    base = datetime(2026, 12, 14, 10, 0, 0) + timedelta(seconds=date_offset)
    return repository.save_file(
        AgentWorkspaceFile(
            workspace_id=workspace_id,
            path=path,
            blob_owner=f"workspace-{workspace_id}",
            blob_name=path,
            mime_type="text/plain",
            checksum=_sha(content),
            size=len(content) if size is None else size,
            version=1,
            sync_state=sync_state,
            confirmed_sha256=confirmed,
            date=base,
        )
    )


def _contents(*pairs: tuple[str, bytes]) -> dict[str, bytes]:
    return dict(pairs)


def _delivery(repository, contents, clock, **overrides) -> WorkspaceFileDelivery:
    options = {
        "read": lambda row: contents[row.path],
        "clock": clock,
        "sleep": clock.sleep,
        "deadline_s": PUT_DEADLINE_S,
        "poll_s": 0.5,
    }
    options.update(overrides)
    return WorkspaceFileDelivery(repository, **options)


def _state(repository, workspace_id, path):
    return repository.get_file(workspace_id, path, include_deleted=True)


# --- confirmation -------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_confirmed_put_gives_the_final_path_and_marks_the_row_synced(repository):
    workspace_id = _workspace(repository)
    content = b"hello"
    _row(repository, workspace_id, "notes/a.txt", content)
    sandbox = FakeSandbox()
    clock = FakeClock(sandbox)
    sandbox.on_tick_policy = lambda s: s.confirm_oldest()

    report = await _delivery(repository, _contents(("notes/a.txt", content)), clock).run(sandbox, workspace_id)

    assert report.file_parts == [FilePart(path=f"{ROOT}/notes/a.txt", name="a.txt")]
    row = _state(repository, workspace_id, "notes/a.txt")
    assert row.sync_state == "synced"
    assert row.confirmed_sha256 == _sha(content)
    assert row.delivered_path == f"{ROOT}/notes/a.txt"
    assert row.file_id is not None


@pytest.mark.asyncio
async def test_confirmed_put_at_a_free_name_records_the_name_the_sandbox_used(repository):
    workspace_id = _workspace(repository)
    content = b"report"
    _row(repository, workspace_id, "a.txt", content)
    sandbox = FakeSandbox()
    clock = FakeClock(sandbox)
    sandbox.on_tick_policy = lambda s: s.confirm_put(s.open_puts[0], path=f"{ROOT}/a (1).txt") if s.open_puts else None

    report = await _delivery(repository, _contents(("a.txt", content)), clock).run(sandbox, workspace_id)

    assert report.file_parts == [FilePart(path=f"{ROOT}/a (1).txt", name="a.txt")]
    renamed = _state(repository, workspace_id, "a (1).txt")  # the row follows its sandbox name
    assert renamed.delivered_path == f"{ROOT}/a (1).txt"
    assert _state(repository, workspace_id, "a.txt") is None


@pytest.mark.asyncio
async def test_nothing_pending_sends_nothing(repository):
    workspace_id = _workspace(repository)
    _row(repository, workspace_id, "a.txt", b"x", sync_state="synced")
    sandbox = FakeSandbox()
    clock = FakeClock(sandbox)

    report = await _delivery(repository, {}, clock).run(sandbox, workspace_id)

    assert sandbox.sent == []
    assert report.file_parts == []
    assert clock.sleeps == 0


# --- refusal and restage ------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_put_failed_refusal_keeps_the_row_pending_and_names_the_file(repository):
    workspace_id = _workspace(repository)
    _row(repository, workspace_id, "notes/a.txt", b"hello")
    sandbox = FakeSandbox()
    sandbox.refuse_paths = {"notes/a.txt"}
    clock = FakeClock(sandbox)

    report = await _delivery(repository, _contents(("notes/a.txt", b"hello")), clock).run(sandbox, workspace_id)

    row = _state(repository, workspace_id, "notes/a.txt")
    assert row.sync_state == "pending_put"
    assert row.file_id is not None
    assert report.file_parts == []
    assert any("notes/a.txt" in note and "refused" in note for note in report.notes)
    assert clock.sleeps == 0  # a refusal is final for the attempt: no wait for a confirmation


@pytest.mark.asyncio
async def test_restage_after_refusal_resends_under_the_same_file_id(repository):
    workspace_id = _workspace(repository)
    content = b"hello"
    _row(repository, workspace_id, "notes/a.txt", content)
    contents = _contents(("notes/a.txt", content))
    sandbox = FakeSandbox()
    sandbox.refuse_paths = {"notes/a.txt"}
    await _delivery(repository, contents, FakeClock(sandbox)).run(sandbox, workspace_id)
    first_id = _state(repository, workspace_id, "notes/a.txt").file_id

    sandbox.refuse_paths = set()
    sandbox.on_tick_policy = lambda s: s.confirm_oldest()
    clock = FakeClock(sandbox)
    report = await _delivery(repository, contents, clock).run(sandbox, workspace_id)

    ids = {p["file_id"] for p in sandbox.puts_for("notes/a.txt")}
    assert ids == {first_id}
    assert len(report.file_parts) == 1
    assert _state(repository, workspace_id, "notes/a.txt").sync_state == "synced"


def _refuse_first_put_once(sandbox: FakeSandbox) -> None:
    if sandbox.put_messages and not sandbox.refused_messages:
        sandbox.refuse_put_message(next(iter(sandbox.put_messages)))


@pytest.mark.asyncio
async def test_put_failed_event_refuses_the_file_of_the_message_it_names_without_a_body_file_id(repository):
    workspace_id = _workspace(repository)
    _row(repository, workspace_id, "notes/a.txt", b"hello")
    sandbox = FakeSandbox()
    sandbox.on_tick_policy = _refuse_first_put_once
    clock = FakeClock(sandbox)

    report = await _delivery(repository, _contents(("notes/a.txt", b"hello")), clock).run(sandbox, workspace_id)

    row = _state(repository, workspace_id, "notes/a.txt")
    assert row.sync_state == "pending_put"
    assert row.file_id is not None
    assert report.file_parts == []
    assert any("notes/a.txt" in note and "refused" in note for note in report.notes)
    assert not any("late" in note for note in report.notes)


@pytest.mark.asyncio
async def test_a_refused_put_message_restages_its_file_under_the_same_file_id(repository):
    workspace_id = _workspace(repository)
    content = b"hello"
    _row(repository, workspace_id, "notes/a.txt", content)
    contents = _contents(("notes/a.txt", content))
    sandbox = FakeSandbox()
    sandbox.on_tick_policy = _refuse_first_put_once
    await _delivery(repository, contents, FakeClock(sandbox)).run(sandbox, workspace_id)
    first_id = _state(repository, workspace_id, "notes/a.txt").file_id

    sandbox.on_tick_policy = lambda s: s.confirm_oldest()
    report = await _delivery(repository, contents, FakeClock(sandbox)).run(sandbox, workspace_id)

    ids = {p["file_id"] for p in sandbox.puts_for("notes/a.txt")}
    assert ids == {first_id}
    assert len(report.file_parts) == 1
    assert _state(repository, workspace_id, "notes/a.txt").sync_state == "synced"


@pytest.mark.asyncio
async def test_put_failed_naming_no_outstanding_put_refuses_no_file(repository):
    workspace_id = _workspace(repository)
    _row(repository, workspace_id, "notes/a.txt", b"hello")
    sandbox = FakeSandbox()
    unmatched_sent = False

    def unmatched_then_confirm(s: FakeSandbox) -> None:
        nonlocal unmatched_sent
        if s.open_puts and not unmatched_sent:
            unmatched_sent = True
            s.emit(
                "message.refused",
                {"message_id": "msg-unknown", "error": {"code": "put_failed", "message": "x", "retryable": False}},
            )
            s.confirm_oldest()

    sandbox.on_tick_policy = unmatched_then_confirm
    clock = FakeClock(sandbox)

    report = await _delivery(repository, _contents(("notes/a.txt", b"hello")), clock).run(sandbox, workspace_id)

    assert _state(repository, workspace_id, "notes/a.txt").sync_state == "synced"
    assert len(report.file_parts) == 1
    assert not any("refused" in note for note in report.notes)


@pytest.mark.asyncio
async def test_a_file_the_host_never_received_is_not_waited_for(repository):
    workspace_id = _workspace(repository)
    _row(repository, workspace_id, "a.txt", b"x")
    sandbox = FakeSandbox()
    sandbox.not_sent_paths = {"a.txt"}
    clock = FakeClock(sandbox)

    report = await _delivery(repository, _contents(("a.txt", b"x")), clock).run(sandbox, workspace_id)

    assert clock.sleeps == 0
    assert _state(repository, workspace_id, "a.txt").sync_state == "pending_put"
    assert any("a.txt" in note and "late" in note for note in report.notes)


# --- deadline ------------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deadline_expiry_keeps_rows_pending_and_names_the_late_files(repository):
    workspace_id = _workspace(repository)
    _row(repository, workspace_id, "a.txt", b"x")
    sandbox = FakeSandbox()  # never confirms
    clock = FakeClock(sandbox)

    report = await _delivery(repository, _contents(("a.txt", b"x")), clock).run(sandbox, workspace_id)

    assert PUT_DEADLINE_S <= clock.now < PUT_DEADLINE_S + 1
    assert report.file_parts == []
    assert _state(repository, workspace_id, "a.txt").sync_state == "pending_put"
    assert any("a.txt" in note and "late" in note for note in report.notes)


# --- window ----------------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_in_flight_puts_never_exceed_the_limit_and_the_next_starts_on_confirmation(repository):
    workspace_id = _workspace(repository)
    names = [f"f{i}.txt" for i in range(6)]
    contents = {}
    for i, name in enumerate(names):
        contents[name] = f"content {i}".encode()
        _row(repository, workspace_id, name, contents[name], date_offset=i)
    sandbox = FakeSandbox()
    sandbox.on_tick_policy = lambda s: s.confirm_oldest()
    clock = FakeClock(sandbox)

    report = await _delivery(repository, contents, clock).run(sandbox, workspace_id)

    assert sandbox.max_open == fc.LIMITS.max_incomplete_puts == 4
    assert [part.name for part in report.file_parts] == names
    started = []
    for kind, payload in sandbox.sent:
        if kind == fc.PUT and payload["path"] not in started:
            started.append(payload["path"])
    assert started == names  # oldest first


@pytest.mark.asyncio
async def test_a_whole_window_confirmed_in_one_event_page_still_sends_the_queued_rest(repository):
    workspace_id = _workspace(repository)
    names = [f"batch{i}.txt" for i in range(5)]
    contents = {}
    for i, name in enumerate(names):
        contents[name] = f"batch {i}".encode()
        _row(repository, workspace_id, name, contents[name], date_offset=i)
    sandbox = FakeSandbox()
    # The first page confirms the whole four-file window at once; the fifth file is still queued behind it.
    sandbox.on_tick_policy = lambda s: [s.confirm_put(file_id) for file_id in list(s.open_puts)]
    clock = FakeClock(sandbox)

    report = await _delivery(repository, contents, clock).run(sandbox, workspace_id)

    assert [part.name for part in report.file_parts] == names
    assert not [note for note in report.notes if "late" in note]
    assert len(sandbox.puts_for("batch4.txt")) == 1


# --- delete ----------------------------------------------------------------------------------------------------------------


# --- limits ----------------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_file_over_the_put_limit_is_skipped_and_named_and_the_others_go(repository):
    workspace_id = _workspace(repository)
    _row(repository, workspace_id, "big.bin", b"0123456789", date_offset=0)
    _row(repository, workspace_id, "small.txt", b"ab", date_offset=1)
    contents = _contents(("big.bin", b"0123456789"), ("small.txt", b"ab"))
    sandbox = FakeSandbox()
    sandbox.on_tick_policy = lambda s: s.confirm_oldest()
    clock = FakeClock(sandbox)
    limits = replace(fc.LIMITS, put_max_bytes=4)

    report = await _delivery(repository, contents, clock, limits=limits).run(sandbox, workspace_id)

    assert sandbox.puts_for("big.bin") == []
    assert len(sandbox.puts_for("small.txt")) == 1
    assert _state(repository, workspace_id, "big.bin").sync_state == "pending_put"
    assert any("big.bin" in note and "4-byte" in note for note in report.notes)
    assert [part.name for part in report.file_parts] == ["small.txt"]


@pytest.mark.asyncio
async def test_a_file_past_the_file_count_limit_is_skipped_and_named(repository):
    workspace_id = _workspace(repository)
    _row(repository, workspace_id, "a.txt", b"a", date_offset=0)
    _row(repository, workspace_id, "b.txt", b"b", date_offset=1)
    contents = _contents(("a.txt", b"a"), ("b.txt", b"b"))
    sandbox = FakeSandbox()
    sandbox.on_tick_policy = lambda s: s.confirm_oldest()
    clock = FakeClock(sandbox)
    limits = replace(fc.LIMITS, max_files=1)

    report = await _delivery(repository, contents, clock, limits=limits).run(sandbox, workspace_id)

    assert sandbox.puts_for("b.txt") == []
    assert _state(repository, workspace_id, "b.txt").sync_state == "pending_put"
    assert any("b.txt" in note and "1 files" in note for note in report.notes)


# --- chunks and order ---------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_multi_chunk_file_sends_its_parts_under_one_file_id(repository):
    workspace_id = _workspace(repository)
    content = bytes(range(256)) * 8
    _row(repository, workspace_id, "big.txt", content)
    sandbox = FakeSandbox()
    sandbox.on_tick_policy = lambda s: s.confirm_oldest()
    clock = FakeClock(sandbox)

    await _delivery(repository, _contents(("big.txt", content)), clock, chunk_bytes=64).run(sandbox, workspace_id)

    puts = sandbox.puts_for("big.txt")
    assert len(puts) > 1
    assert len({p["file_id"] for p in puts}) == 1
    assert [p["part"] for p in puts] == list(range(len(puts)))
    assert all(p["parts"] == len(puts) for p in puts)
    assert all(p["sha256"] == _sha(content) for p in puts)
    gz = b"".join(base64.b64decode(p["data"]) for p in puts)
    assert gzip.decompress(gz) == content


@pytest.mark.asyncio
async def test_current_message_files_go_before_older_pending_files(repository):
    workspace_id = _workspace(repository)
    _row(repository, workspace_id, "older.txt", b"o", date_offset=0)
    _row(repository, workspace_id, "current.txt", b"c", date_offset=5)
    contents = _contents(("older.txt", b"o"), ("current.txt", b"c"))
    sandbox = FakeSandbox()
    sandbox.on_tick_policy = lambda s: s.confirm_oldest()
    clock = FakeClock(sandbox)

    await _delivery(repository, contents, clock).run(sandbox, workspace_id, current_paths=("current.txt",))

    first = next(p["path"] for k, p in sandbox.sent if k == fc.PUT)
    assert first == "current.txt"


# --- the message's content ----------------------------------------------------------------------------------------------


class FakeService:
    """The user session API's file surface over a FakeSandbox: a file message is answered as the messages API answers
    it, and the last chunk of a put is confirmed the way the runtime confirms it."""

    def __init__(self, sandbox: FakeSandbox) -> None:
        self.sandbox = sandbox

    def event_cursor(self, session_id: str) -> int:
        return self.sandbox.cursor()

    def events_after(self, session_id: str, after: int) -> list[tuple[int, str, dict]]:
        return [(e.ordinal, e.kind, e.payload) for e in self.sandbox.events_after(after)]

    async def file_op(self, user, session_id: str, kind: str, payload: dict) -> DeliveryResult:
        outcome = await self.sandbox.send(kind, payload)
        if outcome is SendOutcome.REFUSED:
            return DeliveryResult(refused=("m",))
        if outcome is SendOutcome.NOT_SENT:
            return DeliveryResult(held="m")
        if kind == fc.PUT and payload["part"] == payload["parts"] - 1:
            self.sandbox.confirm_put(payload["file_id"])
        return DeliveryResult(accepted=("m",))


@pytest.mark.asyncio
async def test_message_carries_the_confirmed_file_at_its_final_path_and_stores_only_the_text(repository):
    workspace_id = _workspace(repository)
    content = b"hello"
    _row(repository, workspace_id, "notes/a.txt", content)
    sandbox = FakeSandbox()

    message = await deliver_before_message(
        FakeService(sandbox),
        User(id=USER, username="u1", name="U1"),
        "sess-1",
        CONVERSATION,
        "read it",
        read=lambda row: _contents(("notes/a.txt", content))[row.path],
    )

    files = [part for part in message.payload()["content"] if part["type"] == "file"]
    assert files == [{"type": "file", "path": f"{ROOT}/notes/a.txt", "name": "a.txt"}]
    assert message.text.startswith("read it")
    assert message.stored()["text"] == "read it"


@pytest.mark.asyncio
async def test_a_conversation_without_a_workspace_sends_nothing(repository):
    sandbox = FakeSandbox()

    message = await deliver_before_message(
        FakeService(sandbox), User(id=USER, username="u1", name="U1"), "sess-1", "other-conv", "hi"
    )

    assert sandbox.sent == []
    assert message.payload()["content"] == [{"type": "text", "text": "hi"}]


@pytest.mark.asyncio
async def test_sync_event_arriving_during_a_put_reaches_the_sink_and_the_put_still_confirms(repository):
    """Gap 1: a workspace.file.changed that the delivery does not await is handed to the sync sink, never dropped."""
    workspace_id = _workspace(repository)
    content = b"hello"
    _row(repository, workspace_id, "notes/a.txt", content)
    other = b"edited in the sandbox"
    sandbox = FakeSandbox()
    sunk: list[tuple[str, dict]] = []

    def policy(s: FakeSandbox) -> None:
        if not any(kind == fc.EVENT_CHANGED for kind, _ in sunk) and not s.events:
            s.emit(fc.EVENT_CHANGED, _changed_event("other.txt", other))
        s.confirm_oldest()

    sandbox.on_tick_policy = policy
    clock = FakeClock(sandbox)
    delivery = _delivery(
        repository, _contents(("notes/a.txt", content)), clock, sink=lambda ev: sunk.append((ev.kind, ev.payload))
    )

    report = await delivery.run(sandbox, workspace_id)

    assert report.file_parts == [FilePart(path=f"{ROOT}/notes/a.txt", name="a.txt")]
    assert _state(repository, workspace_id, "notes/a.txt").sync_state == "synced"
    assert [kind for kind, _ in sunk] == [fc.EVENT_CHANGED]
    assert sunk[0][1]["path"] == f"{ROOT}/other.txt"


# --- the turn's sync-in (gap A): an unawaited sync event during delivery is applied, not dropped -------------------


class _SyncBlobs:
    def __init__(self) -> None:
        self.store: dict[tuple[str, str], bytes] = {}

    def write(self, *, owner: str, name: str, mime_type: str, data: bytes) -> None:
        self.store[(owner, name)] = data

    def read(self, *, owner: str, name: str, mime_type: str) -> bytes:
        return self.store[(owner, name)]


@pytest.mark.asyncio
async def test_a_sync_event_during_delivery_is_applied_by_the_turn_sync(repository):
    workspace_id = _workspace(repository)
    content = b"hello"
    _row(repository, workspace_id, "notes/a.txt", content)
    other = b"edited in the sandbox"
    blobs = _SyncBlobs()
    turn = TurnSync(CONVERSATION, USER, repository=repository, blobs=blobs)

    class EmittingService(FakeService):
        async def file_op(self, user, session_id: str, kind: str, payload: dict) -> DeliveryResult:
            if kind == fc.PUT and not self.sandbox.events:
                self.sandbox.emit(fc.EVENT_CHANGED, _changed_event("other.txt", other))
            return await super().file_op(user, session_id, kind, payload)

    sandbox = FakeSandbox()
    await deliver_before_message(
        EmittingService(sandbox),
        User(id=USER, username="u1", name="U1"),
        "sess-1",
        CONVERSATION,
        "read it",
        read=lambda row: content,
        turn=turn,
    )

    stored = repository.get_file(workspace_id, "other.txt")
    assert stored is not None
    assert (stored.sync_state, stored.source, stored.confirmed_sha256) == ("synced", "sandbox", _sha(other))
    assert blobs.store[(f"workspace-{workspace_id}", "other.txt")] == other
    assert _state(repository, workspace_id, "notes/a.txt").sync_state == "synced"


class _StubFileService:
    def __init__(self, result: DeliveryResult) -> None:
        self._result = result

    async def file_op(self, user, session_id, kind, payload):
        return self._result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result", "outcome", "request_id"),
    [
        (DeliveryResult(accepted=("msg-1",)), SendOutcome.SENT, "msg-1"),
        (DeliveryResult(refused=("msg-1",)), SendOutcome.REFUSED, None),
        (DeliveryResult(held="msg-1"), SendOutcome.NOT_SENT, None),
        # a row another delivery pass sends later (the wake: the host is not up yet): the id of the row written
        (DeliveryResult(message_id="msg-1"), SendOutcome.SENT, "msg-1"),
    ],
    ids=["accepted", "refused", "held", "written-and-delivered-by-another-pass"],
)
async def test_session_file_ops_records_the_accepted_snapshot_message_id_as_the_request_id(result, outcome, request_id):
    ops = SessionFileOps(_StubFileService(result), User(id=USER, username="u1", name="U1"), "sess-1")

    assert await ops.send(fc.SNAPSHOT, {}) == outcome

    assert ops.snapshot_request_id == request_id
