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

"""Sync-in of sandbox file events, reconcile after restore and turn-end references (EPMCDME-18557, AC2, AC2e, AC3d,
AC13, AC15, D21).

The blob store is an in-memory fake; rows live in a sqlite repository. The sandbox is a fake that answers a snapshot
request with the parts the test chooses. Clock and sleep are injected.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, update
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session

from codemie.core.constants import ChatRole
from codemie.repository.agent_workspace_repository import AgentWorkspaceRepository
from codemie.rest_api.models.agent_workspace import AgentWorkspace, AgentWorkspaceFile
from codemie.service.codeminions.channel import files as channel_files
from codemie.service.codeminions.channel import files_contract as fc
from codemie.service.codeminions_chat.workspace_delivery import SandboxEvent, SendOutcome
from codemie.service.codeminions_chat.workspace_sync import (
    ReconcileReport,
    SyncIngest,
    TurnSync,
    WorkspaceReconciler,
    create_turn_references,
)
from codemie.service.codeminions_chat.codeminion_turn_materializer import CODEMINION_REF_KIND
from codemie.service.codeminions_chat.turn_end import _turn_started_at
from codemie.service.workspace_source import SOURCE_SANDBOX, SYNC_LIMIT_REASON, SYNC_REFUSED
from tests.codemie.repository.test_agent_workspace_repository import _create_schema, _patch_engine

ROOT = fc.WORKSPACE_ROOT
CONVERSATION = "conv-sync"
USER = "u-sync"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FakeBlobs:
    """The chat blob store: (owner, name) -> bytes."""

    def __init__(self) -> None:
        self.store: dict[tuple[str, str], bytes] = {}

    def write(self, *, owner: str, name: str, mime_type: str, data: bytes) -> None:
        self.store[(owner, name)] = data

    def read(self, *, owner: str, name: str, mime_type: str) -> bytes:
        return self.store[(owner, name)]

    def delete(self, *, owner: str, name: str) -> None:
        self.store.pop((owner, name), None)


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
def blobs() -> FakeBlobs:
    return FakeBlobs()


@pytest.fixture()
def workspace_id(repository: AgentWorkspaceRepository) -> str:
    return repository.save_workspace(AgentWorkspace(conversation_id=CONVERSATION, user_id=USER)).id


def _row(
    repository: AgentWorkspaceRepository,
    workspace_id: str,
    path: str,
    content: bytes,
    *,
    sync_state: str = "synced",
    confirmed: str | None = None,
    deleted: bool = False,
) -> AgentWorkspaceFile:
    row = repository.save_file(
        AgentWorkspaceFile(
            workspace_id=workspace_id,
            path=path,
            blob_owner=f"workspace-{workspace_id}",
            blob_name=path,
            mime_type="text/plain",
            checksum=_sha(content),
            size=len(content),
            version=1,
            sync_state=sync_state,
            confirmed_sha256=confirmed,
        )
    )
    if deleted:
        with Session(AgentWorkspaceFile.get_engine()) as session:
            session.exec(update(AgentWorkspaceFile).where(AgentWorkspaceFile.id == row.id).values(deleted_at=_now()))
            session.commit()
    return row


def _now() -> datetime:
    return datetime(2026, 12, 14, 10, 0, 0)


def _set_update_date(row_id: str, when: datetime) -> None:
    with Session(AgentWorkspaceFile.get_engine()) as session:
        session.exec(update(AgentWorkspaceFile).where(AgentWorkspaceFile.id == row_id).values(update_date=when))
        session.commit()


def _changed(absolute: str, data: bytes) -> list[tuple[str, dict]]:
    """The workspace.file.changed events of one file, as the runtime sends them (gzip chunks, base64)."""
    with channel_files.chunk_file(io.BytesIO(data)) as chunked:
        return [
            (
                fc.EVENT_CHANGED,
                {
                    "path": absolute,
                    "size": len(data),
                    "sha256": chunked.sha256,
                    "part": chunk.part,
                    "parts": chunk.parts,
                    "data": chunk.data,
                },
            )
            for chunk in chunked.chunks()
        ]


def _apply_all(ingest: SyncIngest, workspace_id: str, events: list[tuple[str, dict]]) -> list[str]:
    notes: list[str] = []
    for kind, payload in events:
        notes.extend(ingest.apply(workspace_id, kind, payload))
    return notes


def _live(repository: AgentWorkspaceRepository, workspace_id: str, path: str) -> AgentWorkspaceFile | None:
    return repository.get_file(workspace_id, path)


# --- sync-in: changed -------------------------------------------------------------------------------------------------


def test_changed_for_a_new_path_creates_a_synced_row_with_the_confirmed_sha256(repository, workspace_id, blobs):
    ingest = SyncIngest(repository, blobs)
    data = b"sandbox report"

    notes = _apply_all(ingest, workspace_id, _changed(f"{ROOT}/out/report.txt", data))

    row = _live(repository, workspace_id, "out/report.txt")
    assert row is not None
    assert (row.sync_state, row.confirmed_sha256, row.checksum, row.version) == ("synced", _sha(data), _sha(data), 1)
    assert row.source == "sandbox"
    assert blobs.store[(f"workspace-{workspace_id}", "out/report.txt")] == data
    assert notes == []


def test_changed_for_a_synced_row_overwrites_the_blob_without_a_chat_version_bump(repository, workspace_id, blobs):
    ingest = SyncIngest(repository, blobs)
    _row(repository, workspace_id, "notes.txt", b"old", confirmed=_sha(b"old"))
    blobs.store[(f"workspace-{workspace_id}", "notes.txt")] = b"old"

    _apply_all(ingest, workspace_id, _changed(f"{ROOT}/notes.txt", b"new text"))

    row = _live(repository, workspace_id, "notes.txt")
    assert (row.sync_state, row.confirmed_sha256, row.checksum, row.version) == (
        "synced",
        _sha(b"new text"),
        _sha(b"new text"),
        1,
    )
    assert blobs.store[(f"workspace-{workspace_id}", "notes.txt")] == b"new text"


def test_changed_on_a_pending_put_keeps_both_versions_and_moves_the_pending_put(repository, workspace_id, blobs):
    ingest = SyncIngest(repository, blobs)
    chat_bytes = b"chat draft"
    pending = _row(repository, workspace_id, "a.txt", chat_bytes, sync_state="pending_put")
    blobs.store[(f"workspace-{workspace_id}", "a.txt")] = chat_bytes
    sandbox_bytes = b"sandbox edit"

    notes = _apply_all(ingest, workspace_id, _changed(f"{ROOT}/a.txt", sandbox_bytes))

    sandbox_row = _live(repository, workspace_id, "a.txt")
    assert (sandbox_row.sync_state, sandbox_row.confirmed_sha256) == ("synced", _sha(sandbox_bytes))
    assert blobs.store[(f"workspace-{workspace_id}", "a.txt")] == sandbox_bytes
    moved = repository.get_file(workspace_id, "a (2).txt")
    assert moved is not None and moved.id == pending.id
    assert (moved.sync_state, moved.checksum) == ("pending_put", _sha(chat_bytes))
    assert blobs.store[(f"workspace-{workspace_id}", "a (2).txt")] == chat_bytes
    assert any("a (2).txt" in note for note in notes)


def test_changed_on_a_pending_put_with_the_same_content_only_confirms_the_put(repository, workspace_id, blobs):
    ingest = SyncIngest(repository, blobs)
    content = b"same bytes"
    _row(repository, workspace_id, "b.txt", content, sync_state="pending_put")
    blobs.store[(f"workspace-{workspace_id}", "b.txt")] = content

    _apply_all(ingest, workspace_id, _changed(f"{ROOT}/b.txt", content))

    row = _live(repository, workspace_id, "b.txt")
    assert (row.sync_state, row.confirmed_sha256) == ("synced", _sha(content))
    assert repository.get_file(workspace_id, "b (2).txt") is None


def test_changed_on_a_pending_delete_is_the_sandbox_version_and_revives_the_row(repository, workspace_id, blobs):
    ingest = SyncIngest(repository, blobs)
    _row(repository, workspace_id, "c.txt", b"gone soon", sync_state="pending_delete", confirmed=_sha(b"gone soon"))
    blobs.store[(f"workspace-{workspace_id}", "c.txt")] = b"gone soon"
    sandbox_bytes = b"sandbox kept it"

    _apply_all(ingest, workspace_id, _changed(f"{ROOT}/c.txt", sandbox_bytes))

    row = _live(repository, workspace_id, "c.txt")
    assert (row.sync_state, row.deleted_at, row.confirmed_sha256, row.checksum) == (
        "synced",
        None,
        _sha(sandbox_bytes),
        _sha(sandbox_bytes),
    )
    assert blobs.store[(f"workspace-{workspace_id}", "c.txt")] == sandbox_bytes


def test_changed_for_a_chat_deleted_synced_row_revives_it_at_the_sandbox_version(repository, workspace_id, blobs):
    ingest = SyncIngest(repository, blobs)
    _row(repository, workspace_id, "d.txt", b"old", confirmed=_sha(b"old"), deleted=True)
    blobs.store[(f"workspace-{workspace_id}", "d.txt")] = b"old"

    _apply_all(ingest, workspace_id, _changed(f"{ROOT}/d.txt", b"back"))

    row = _live(repository, workspace_id, "d.txt")
    assert (row.sync_state, row.deleted_at, row.confirmed_sha256) == ("synced", None, _sha(b"back"))


def test_changed_outside_the_workspace_or_under_git_is_refused_and_writes_nothing(repository, workspace_id, blobs):
    ingest = SyncIngest(repository, blobs)

    notes = _apply_all(ingest, workspace_id, _changed(f"{ROOT}/.git/config", b"x"))
    notes += _apply_all(ingest, workspace_id, _changed("/etc/passwd", b"x"))

    assert repository.list_files(workspace_id) == []
    assert blobs.store == {}
    assert len(notes) == 2 and all("refused" in note for note in notes)


def test_changed_past_the_turn_byte_budget_is_skipped_and_names_the_limit(repository, workspace_id, blobs):
    limits = replace(fc.LIMITS, sync_budget_bytes=10)
    ingest = SyncIngest(repository, blobs, limits=limits)

    notes = _apply_all(ingest, workspace_id, _changed(f"{ROOT}/big.txt", b"x" * 20))

    assert repository.get_file(workspace_id, "big.txt") is None
    assert notes == ["big.txt was not synced: this turn's sync budget is used up (limit 10 bytes)"]


# --- sync-in: deleted -------------------------------------------------------------------------------------------------


def test_deleted_on_a_synced_row_soft_deletes_it(repository, workspace_id, blobs):
    ingest = SyncIngest(repository, blobs)
    _row(repository, workspace_id, "e.txt", b"e", confirmed=_sha(b"e"))

    notes = ingest.apply(workspace_id, fc.EVENT_DELETED, {"path": f"{ROOT}/e.txt"})

    assert repository.get_file(workspace_id, "e.txt") is None
    assert repository.get_file(workspace_id, "e.txt", include_deleted=True).deleted_at is not None
    assert notes == ["e.txt was deleted in the sandbox"]


def test_deleted_on_a_pending_put_keeps_the_pending_put(repository, workspace_id, blobs):
    ingest = SyncIngest(repository, blobs)
    _row(repository, workspace_id, "g.txt", b"g", sync_state="pending_put")

    notes = ingest.apply(workspace_id, fc.EVENT_DELETED, {"path": f"{ROOT}/g.txt"})

    row = _live(repository, workspace_id, "g.txt")
    assert row.sync_state == "pending_put"
    assert notes == ["g.txt was deleted in the sandbox; your pending copy is sent again"]


# --- sync-in: skipped -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reason", "limit", "expected"),
    [
        ("size", 33554432, "over the 33554432-byte sync limit"),
        ("symlink", None, "is a symbolic link"),
        ("secret", None, "looks like a secret"),
        ("budget", 50331648, "this turn's sync budget is used up (limit 50331648 bytes)"),
    ],
)
def test_skipped_names_its_reason_and_writes_nothing(repository, workspace_id, blobs, reason, limit, expected):
    ingest = SyncIngest(repository, blobs)
    payload = {"path": f"{ROOT}/skip/me.bin", "reason": reason}
    if limit is not None:
        payload["limit"] = limit

    notes = ingest.apply(workspace_id, fc.EVENT_SKIPPED, payload)

    assert len(notes) == 1 and expected in notes[0] and "skip/me.bin" in notes[0]
    assert repository.list_files(workspace_id, include_deleted=True) == []
    assert blobs.store == {}


# --- reconcile after restore ------------------------------------------------------------------------------------------


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeSandboxOps:
    """Answers each session.workspace.snapshot with the parts in ``parts_on_send``; other sends are accepted."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.events: list[SandboxEvent] = []
        self.parts_on_send: list[dict] = []
        self.sent: list[str] = []

    def cursor(self) -> int:
        return len(self.events)

    def events_after(self, after: int) -> list[SandboxEvent]:
        return [event for event in self.events if event.ordinal > after]

    async def send(self, kind: str, payload: dict) -> SendOutcome:
        self.sent.append(kind)
        if kind == fc.SNAPSHOT:
            for part in self.parts_on_send:
                self.events.append(SandboxEvent(len(self.events) + 1, fc.EVENT_SNAPSHOT, part))
        return SendOutcome.SENT


def _entry(path: str, data: bytes) -> dict:
    return {"path": f"{ROOT}/{path}", "size": len(data), "sha256": _sha(data)}


def _snapshot_part(entries: list[dict], part: int, parts: int) -> dict:
    return {"files": entries, "part": part, "parts": parts}


def _reconciler(repository, blobs, clock: FakeClock) -> WorkspaceReconciler:
    ingest = SyncIngest(repository, blobs)
    return WorkspaceReconciler(repository, ingest=ingest, clock=clock, sleep=clock.sleep, deadline_s=10.0, poll_s=0.5)


def _seed_reconcile_rows(repository, workspace_id):
    keep = _row(repository, workspace_id, "keep.txt", b"k", confirmed=_sha(b"k"))
    gone = _row(repository, workspace_id, "gone.txt", b"g", confirmed=_sha(b"g"))
    arrived = _row(repository, workspace_id, "arrived.txt", b"a", sync_state="pending_put")
    waiting = _row(repository, workspace_id, "waiting.txt", b"w", sync_state="pending_put")
    return {
        "keep": keep.id,
        "gone": gone.id,
        "arrived": arrived.id,
        "waiting": waiting.id,
    }


def _sandbox_entries() -> list[dict]:
    return [
        _entry("keep.txt", b"k"),
        _entry("arrived.txt", b"a"),
        _entry("waiting.txt", b"other content"),
    ]


def test_reconcile_plans_each_row_state_by_sha256(repository, workspace_id, blobs):
    clock = FakeClock()
    ids = _seed_reconcile_rows(repository, workspace_id)
    versions_before = {row.path: row.version for row in repository.list_files(workspace_id)}
    ops = FakeSandboxOps(clock)
    ops.parts_on_send = [_snapshot_part(_sandbox_entries(), 0, 1)]

    report = asyncio.run(_reconciler(repository, blobs, clock).run(ops, workspace_id))

    assert report == ReconcileReport(complete=True, notes=[])
    assert ops.sent == [fc.SNAPSHOT]
    assert repository.get_file(workspace_id, "keep.txt").version == versions_before["keep.txt"]
    gone = repository.get_file(workspace_id, "gone.txt")
    assert gone.sync_state == "pending_put" and gone.version == versions_before["gone.txt"] + 1
    arrived = repository.get_file(workspace_id, "arrived.txt")
    assert (arrived.id, arrived.sync_state, arrived.confirmed_sha256) == (ids["arrived"], "synced", _sha(b"a"))
    waiting = repository.get_file(workspace_id, "waiting.txt")
    assert (waiting.id, waiting.sync_state) == (ids["waiting"], "pending_put")


def test_reconcile_resumes_after_an_interrupted_snapshot_and_is_idempotent(repository, workspace_id, blobs):
    clock = FakeClock()
    _seed_reconcile_rows(repository, workspace_id)
    ops = FakeSandboxOps(clock)
    first_part = _snapshot_part(_sandbox_entries()[:2], 0, 2)
    second_part = _snapshot_part(_sandbox_entries()[2:], 1, 2)

    ops.parts_on_send = [first_part]  # the sandbox answers only part 0 before the connection drops
    interrupted = asyncio.run(_reconciler(repository, blobs, clock).run(ops, workspace_id))
    assert interrupted.complete is False
    assert repository.get_file(workspace_id, "arrived.txt").sync_state == "pending_put"
    assert repository.get_file(workspace_id, "gone.txt").sync_state == "synced"

    ops.parts_on_send = [first_part, second_part]  # the resumed run gets the whole snapshot again
    resumed = asyncio.run(_reconciler(repository, blobs, clock).run(ops, workspace_id))
    assert resumed.complete is True
    versions = {row.path: row.version for row in repository.list_files(workspace_id, include_deleted=True)}

    again = asyncio.run(_reconciler(repository, blobs, clock).run(ops, workspace_id))

    assert again.complete is True
    assert {row.path: row.version for row in repository.list_files(workspace_id, include_deleted=True)} == versions


# --- turn-end references (D19) ----------------------------------------------------------------------------------------


def test_turn_references_are_cards_that_reference_the_rows_the_sandbox_created_or_changed_in_this_turn(
    repository, workspace_id, blobs
):
    started = _now()
    report_bytes = b"# report"
    _row(repository, workspace_id, "reports/summary.md", report_bytes, confirmed=_sha(report_bytes))
    blobs.store[(f"workspace-{workspace_id}", "reports/summary.md")] = report_bytes
    _set_update_date(repository.get_file(workspace_id, "reports/summary.md").id, started + timedelta(minutes=1))
    old = _row(repository, workspace_id, "old.txt", b"old", confirmed=_sha(b"old"))
    _set_update_date(old.id, started - timedelta(minutes=1))
    _row(repository, workspace_id, "draft.txt", b"draft", sync_state="pending_put")
    delivered = _row(repository, workspace_id, "uploaded.txt", b"u", confirmed=_sha(b"u"))
    with Session(AgentWorkspaceFile.get_engine()) as session:
        session.exec(
            update(AgentWorkspaceFile)
            .where(AgentWorkspaceFile.id == delivered.id)
            .values(delivered_path=f"{ROOT}/uploaded.txt", update_date=started + timedelta(minutes=2))
        )
        session.commit()

    created = create_turn_references(repository, workspace_id, "turn-1", started)

    assert created == ["artifacts/turn-1/summary.md"]
    artifact = repository.get_file(workspace_id, "artifacts/turn-1/summary.md")
    assert (artifact.checksum, artifact.size) == (_sha(report_bytes), len(report_bytes))
    # a card reads through the live record it names; no copy of the bytes is written (comment 2618638)
    assert artifact.reference_path == "reports/summary.md"
    assert (artifact.blob_owner, artifact.blob_name) == (f"workspace-{workspace_id}", "reports/summary.md")
    assert (f"workspace-{workspace_id}", "artifacts/turn-1/summary.md") not in blobs.store


def test_turn_references_are_idempotent_when_the_turn_is_recorded_again(repository, workspace_id, blobs):
    started = _now()
    content = b"made in turn"
    row = _row(repository, workspace_id, "made.txt", content, confirmed=_sha(content))
    blobs.store[(f"workspace-{workspace_id}", "made.txt")] = content
    _set_update_date(row.id, started + timedelta(seconds=5))

    first = create_turn_references(repository, workspace_id, "turn-2", started)
    second = create_turn_references(repository, workspace_id, "turn-2", started)

    assert first == ["artifacts/turn-2/made.txt"]
    assert second == []
    artifact_rows = [r for r in repository.list_files(workspace_id) if r.path.startswith("artifacts/turn-2/")]
    assert len(artifact_rows) == 1


def test_turn_start_is_the_user_message_before_the_turn_entry():
    ref = SimpleNamespace(kind=CODEMINION_REF_KIND, ref="input-1")
    user = SimpleNamespace(role=ChatRole.USER, date=_now(), history_ref=None)
    entry = SimpleNamespace(role=ChatRole.ASSISTANT, date=_now() + timedelta(minutes=1), history_ref=ref)
    earlier = SimpleNamespace(role=ChatRole.USER, date=_now() - timedelta(hours=1), history_ref=None)
    history = [earlier, user, entry]

    assert _turn_started_at(history, "input-1") == _now()
    assert _turn_started_at(history, "unknown") is None


# --- reconcile coverage and the turn card of a sandbox change (EPMCDME-18557, CR-021, CR-023) ----------------------


def test_the_reconcile_does_not_send_back_a_sandbox_deleted_file_or_an_artifact_copy():
    from codemie.service.codeminions_chat.workspace_sync import plan_reconcile  # noqa: PLC0415

    def row(path: str, **fields) -> AgentWorkspaceFile:
        return AgentWorkspaceFile(
            workspace_id="w-1",
            path=path,
            blob_owner="workspace-w-1",
            blob_name=path,
            mime_type="text/plain",
            checksum="c",
            size=1,
            sync_state="synced",
            confirmed_sha256="c",
            **fields,
        )

    rows = [row("chat.txt"), row("sandbox.txt", source="sandbox"), row("artifacts/t1/out.txt")]

    actions = plan_reconcile(rows, {})

    # AC14: a minion-made file the sandbox confirmed is in the chat records, so a restore puts it back; an artifact copy
    # never went to the sandbox and is not pushed.
    assert [(action.kind, action.row.path) for action in actions] == [
        ("reput", "chat.txt"),
        ("reput", "sandbox.txt"),
    ]


def _restore_row(path: str, **fields) -> AgentWorkspaceFile:
    base = {"sync_state": "synced", "confirmed_sha256": "c", "checksum": "c", "size": 1, "version": 1}
    return AgentWorkspaceFile(
        workspace_id="w-1",
        path=path,
        blob_owner="workspace-w-1",
        blob_name=path,
        mime_type="text/plain",
        **{**base, **fields},
    )


def test_a_live_minion_made_file_missing_from_the_restored_snapshot_is_put_again():
    from codemie.service.codeminions_chat.workspace_sync import plan_reconcile  # noqa: PLC0415
    from codemie.service.workspace_source import SOURCE_SANDBOX  # noqa: PLC0415

    minion_made = _restore_row("export.csv", source=SOURCE_SANDBOX, confirmed_sha256="m")

    assert [action.kind for action in plan_reconcile([minion_made], {})] == ["reput"]


def test_a_tombstoned_minion_made_file_missing_from_the_snapshot_is_not_put_again():
    from codemie.service.codeminions_chat.workspace_sync import plan_reconcile  # noqa: PLC0415
    from codemie.service.workspace_source import SOURCE_SANDBOX  # noqa: PLC0415

    deleted = _restore_row("export.csv", source=SOURCE_SANDBOX, confirmed_sha256="m", deleted_at=datetime(2026, 12, 14))

    assert plan_reconcile([deleted], {}) == []


def test_a_tombstone_whose_path_a_live_row_now_holds_sends_no_delete():
    from codemie.service.codeminions_chat.workspace_sync import plan_reconcile  # noqa: PLC0415

    tombstone = _restore_row("report.md", deleted_at=datetime(2026, 12, 14))
    live = _restore_row("report.md", sync_state="synced")
    entries = {
        f"{fc.WORKSPACE_ROOT}/report.md": fc.SnapshotEntry(path=f"{fc.WORKSPACE_ROOT}/report.md", size=1, sha256="s")
    }

    assert [action.kind for action in plan_reconcile([tombstone, live], entries)] == []


def test_a_sandbox_change_of_a_delivered_file_clears_its_delivered_path_and_gets_a_turn_card(
    repository, workspace_id, blobs
):
    row = _row(repository, workspace_id, "notes.txt", b"v1", confirmed=_sha(b"v1"))
    row.delivered_path = f"{ROOT}/notes.txt"
    repository.save_file(row)

    _apply_all(SyncIngest(repository, blobs), workspace_id, _changed(f"{ROOT}/notes.txt", b"v2"))

    assert _live(repository, workspace_id, "notes.txt").delivered_path is None
    assert "artifacts/t1/notes.txt" in create_turn_references(repository, workspace_id, "t1", datetime.min)


def test_a_size_notice_without_a_runtime_limit_names_the_configured_sync_limit():
    """AC15: the user's notice names the numeric limit even when the runtime leaves it out."""
    from codemie.service.codeminions_chat.workspace_sync import skip_note  # noqa: PLC0415

    note = skip_note(fc.FileSkipped(path=f"{fc.WORKSPACE_ROOT}/export.zip", reason="size", limit=None))

    assert note == f"export.zip was not synced: it is over the {fc.LIMITS.sync_max_bytes}-byte sync limit"


def test_a_size_notice_with_the_runtime_limit_names_that_limit():
    from codemie.service.codeminions_chat.workspace_sync import skip_note  # noqa: PLC0415

    note = skip_note(fc.FileSkipped(path=f"{fc.WORKSPACE_ROOT}/export.zip", reason="size", limit=1234))

    assert note == "export.zip was not synced: it is over the 1234-byte sync limit"


# --- sync-in: a file over the sync size limit ------------------------------------------------------------------------

SMALL_LIMIT = 10


@pytest.fixture()
def small_sync_limit(monkeypatch):
    """A sync size limit small enough for a test payload; the assembler accepts the payload so the size skip fires."""
    monkeypatch.setattr(fc, "LIMITS", replace(fc.LIMITS, sync_max_bytes=SMALL_LIMIT))
    return SMALL_LIMIT


def _ingest(repository, blobs: FakeBlobs) -> SyncIngest:
    return SyncIngest(repository, blobs, assembler=channel_files.ChangedAssembler(max_bytes=10_000))


def test_a_new_file_over_the_sync_limit_gets_a_refused_row_with_its_reason(
    repository, workspace_id, blobs, small_sync_limit
):
    notes = _apply_all(_ingest(repository, blobs), workspace_id, _changed(f"{ROOT}/big.txt", b"x" * 20))

    row = _live(repository, workspace_id, "big.txt")
    assert row is not None
    assert (row.sync_state, row.sync_reason, row.source, row.size) == (
        SYNC_REFUSED,
        SYNC_LIMIT_REASON,
        SOURCE_SANDBOX,
        20,
    )
    assert notes == [f"big.txt was not synced: it is over the {SMALL_LIMIT}-byte sync limit"]


def test_a_refused_file_writes_no_blob(repository, workspace_id, blobs, small_sync_limit):
    _apply_all(_ingest(repository, blobs), workspace_id, _changed(f"{ROOT}/big.txt", b"x" * 20))

    assert (f"workspace-{workspace_id}", "big.txt") not in blobs.store


def test_a_synced_file_grown_over_the_limit_is_refused_and_keeps_its_last_blob(
    repository, workspace_id, blobs, small_sync_limit
):
    _row(repository, workspace_id, "notes.txt", b"old", confirmed=_sha(b"old"))
    blobs.store[(f"workspace-{workspace_id}", "notes.txt")] = b"old"

    _apply_all(_ingest(repository, blobs), workspace_id, _changed(f"{ROOT}/notes.txt", b"x" * 20))

    row = _live(repository, workspace_id, "notes.txt")
    assert (row.sync_state, row.sync_reason) == (SYNC_REFUSED, SYNC_LIMIT_REASON)
    assert blobs.store[(f"workspace-{workspace_id}", "notes.txt")] == b"old"


def test_a_host_size_skip_refuses_the_synced_row_and_keeps_its_last_blob(repository, workspace_id, blobs):
    # The runtime reports the new version over the limit before any bytes arrive: the row must not stay synced.
    _row(repository, workspace_id, "export.zip", b"old export", confirmed=_sha(b"old export"))
    blobs.store[(f"workspace-{workspace_id}", "export.zip")] = b"old export"
    skipped = (fc.EVENT_SKIPPED, {"path": f"{ROOT}/export.zip", "reason": "size", "limit": 1024})

    notes = _apply_all(_ingest(repository, blobs), workspace_id, [skipped])

    row = _live(repository, workspace_id, "export.zip")
    assert (row.sync_state, row.sync_reason) == (SYNC_REFUSED, SYNC_LIMIT_REASON)
    assert blobs.store[(f"workspace-{workspace_id}", "export.zip")] == b"old export"
    assert any("1024-byte" in note for note in notes)


def test_a_refused_row_is_synced_again_when_the_sandbox_version_fits(repository, workspace_id, blobs, small_sync_limit):
    ingest = _ingest(repository, blobs)
    _apply_all(ingest, workspace_id, _changed(f"{ROOT}/grow.txt", b"x" * 20))

    _apply_all(ingest, workspace_id, _changed(f"{ROOT}/grow.txt", b"small"))

    row = _live(repository, workspace_id, "grow.txt")
    assert (row.sync_state, row.sync_reason, row.checksum) == ("synced", None, _sha(b"small"))


def test_a_pending_put_on_the_path_is_not_overwritten_by_the_refusal(repository, workspace_id, blobs, small_sync_limit):
    _row(repository, workspace_id, "upload.txt", b"mine", sync_state="pending_put")

    notes = _apply_all(_ingest(repository, blobs), workspace_id, _changed(f"{ROOT}/upload.txt", b"x" * 20))

    row = _live(repository, workspace_id, "upload.txt")
    assert row.sync_state == "pending_put"
    assert row.sync_reason is None
    assert notes == [f"upload.txt was not synced: it is over the {SMALL_LIMIT}-byte sync limit"]


def test_a_refused_file_the_minion_deletes_leaves_the_panel(repository, workspace_id, blobs):
    row = _row(repository, workspace_id, "big.txt", b"old", confirmed=_sha(b"old"))
    row.sync_state, row.sync_reason = SYNC_REFUSED, SYNC_LIMIT_REASON
    repository.save_file(row)

    notes = _ingest(repository, blobs).apply(workspace_id, fc.EVENT_DELETED, {"path": f"{ROOT}/big.txt"})

    assert repository.get_file(workspace_id, "big.txt") is None
    assert notes == ["big.txt was deleted in the sandbox"]


def test_a_minion_edit_of_a_renamed_upload_updates_that_row_and_drops_the_superseded_copy(
    repository, workspace_id, blobs
):
    owner = f"workspace-{workspace_id}"
    row = _row(repository, workspace_id, "report.md", b"v1", confirmed=_sha(b"v1"))
    row.blob_name = f"delivered/{row.id}/report.md"
    row.delivered_path = f"{ROOT}/report (2).md"
    repository.save_file(row)
    blobs.store[(owner, row.blob_name)] = b"v1"

    _apply_all(_ingest(repository, blobs), workspace_id, _changed(f"{ROOT}/report (2).md", b"v2"))

    assert repository.get_file(workspace_id, "report.md") is None  # the row follows its sandbox name
    edited = _live(repository, workspace_id, "report (2).md")
    assert (edited.id, edited.checksum) == (row.id, _sha(b"v2"))
    assert (owner, f"delivered/{row.id}/report.md") not in blobs.store

    notes = _ingest(repository, blobs).apply(workspace_id, fc.EVENT_DELETED, {"path": f"{ROOT}/report (2).md"})
    assert _live(repository, workspace_id, "report (2).md") is None
    assert notes == ["report (2).md was deleted in the sandbox"]


def _stale_case(captured_for):
    """``captured_for(row)`` is the request-time capture of the row, or None for a row absent from it."""
    from codemie.service.codeminions_chat.workspace_sync import plan_reconcile  # noqa: PLC0415

    row = AgentWorkspaceFile(
        id="r1",
        workspace_id="w",
        path="report.md",
        blob_owner="o",
        blob_name="report.md",
        mime_type="text/plain",
        checksum="new",
        size=3,
        version=2,
        sync_state="synced",
        confirmed_sha256="new",
    )
    entry = fc.SnapshotEntry(path=f"{fc.WORKSPACE_ROOT}/report.md", size=3, sha256="old")
    captured = {} if captured_for(row) is None else {row.id: captured_for(row)}
    return [a.kind for a in plan_reconcile([row], {entry.path: entry}, captured)]


def test_a_restored_older_copy_of_a_file_is_put_again_when_the_row_is_unchanged_since_the_request():
    assert _stale_case(lambda r: (r.version, r.checksum, r.confirmed_sha256)) == ["reput"]


def test_a_row_overwritten_by_the_chat_after_the_request_is_not_put_over_the_sandbox_copy():
    assert _stale_case(lambda r: (r.version - 1, "older", r.confirmed_sha256)) == []


def test_a_row_confirmed_by_the_sandbox_after_the_request_is_not_put_over_the_sandbox_copy():
    assert _stale_case(lambda r: (r.version, r.checksum, "older-confirmed")) == []


def test_a_row_absent_from_the_request_time_capture_is_left_alone():
    assert _stale_case(lambda r: None) == []


# --- mirror at the turn end (AC2, AC3d) --------------------------------------------------------------------------------


class _StoredEvents:
    """The stored events of one session, as the events repository pages them."""

    def __init__(self, events: list[tuple[str, dict]], first_ordinal: int = 1) -> None:
        from types import SimpleNamespace  # noqa: PLC0415

        self.rows = [
            SimpleNamespace(ordinal=first_ordinal + index, kind=kind, payload=payload)
            for index, (kind, payload) in enumerate(events)
        ]

    def page_after(self, session_id, after, limit):
        return [row for row in self.rows if row.ordinal > after][:limit]


def test_the_turn_end_mirrors_the_files_of_the_turn_without_a_stream(repository, workspace_id, blobs):
    from codemie.service.codeminions_chat.workspace_sync import mirror_turn_events  # noqa: PLC0415

    events = _StoredEvents(_changed(f"{fc.WORKSPACE_ROOT}/report.html", b"<p>done</p>"))

    applied = mirror_turn_events(events, "s-1", workspace_id, 0, 99, repository=repository, blobs=blobs)

    assert applied == len(events.rows)
    row = _live(repository, workspace_id, "report.html")
    assert row is not None and row.confirmed_sha256 == _sha(b"<p>done</p>")


def test_the_mirror_stops_at_the_end_of_the_turn_and_skips_the_events_before_it(repository, workspace_id, blobs):
    from codemie.service.codeminions_chat.workspace_sync import mirror_turn_events  # noqa: PLC0415

    old = _changed(f"{fc.WORKSPACE_ROOT}/old.txt", b"old")
    new = _changed(f"{fc.WORKSPACE_ROOT}/new.txt", b"new")
    later = _changed(f"{fc.WORKSPACE_ROOT}/later.txt", b"later")
    events = _StoredEvents([*old, *new, *later])
    first_new, last_new = len(old) + 1, len(old) + len(new)

    mirror_turn_events(events, "s-1", workspace_id, len(old), last_new, repository=repository, blobs=blobs)

    assert _live(repository, workspace_id, "old.txt") is None  # before the turn: its own turn mirrored it
    assert _live(repository, workspace_id, "new.txt") is not None
    assert _live(repository, workspace_id, "later.txt") is None  # after the turn's end
    assert first_new <= last_new


def test_mirroring_a_turn_the_stream_already_applied_changes_nothing(repository, workspace_id, blobs):
    from codemie.service.codeminions_chat.workspace_sync import mirror_turn_events  # noqa: PLC0415

    stored = _changed(f"{fc.WORKSPACE_ROOT}/report.html", b"<p>done</p>")
    _apply_all(SyncIngest(repository, blobs), workspace_id, stored)
    before = _live(repository, workspace_id, "report.html")

    mirror_turn_events(_StoredEvents(stored), "s-1", workspace_id, 0, 99, repository=repository, blobs=blobs)

    after = _live(repository, workspace_id, "report.html")
    assert (after.version, after.confirmed_sha256, after.sync_state) == (
        before.version,
        before.confirmed_sha256,
        before.sync_state,
    )


def test_a_failing_read_is_logged_and_never_raised():
    from codemie.service.codeminions_chat.workspace_sync import mirror_turn_events  # noqa: PLC0415

    class Broken:
        def page_after(self, *_):
            raise RuntimeError("db down")

    assert mirror_turn_events(Broken(), "s-1", "w", 0, 9, repository=object(), blobs=FakeBlobs()) == 0


def test_reconcile_leaves_a_staged_upload_beside_a_live_row_of_the_same_path_pending(repository, workspace_id, blobs):
    """B9: a re-upload of a synced name stays staged (no 500 on the unique index) until delivery gives it a free name."""
    clock = FakeClock()
    content = b"same bytes"
    live = _row(repository, workspace_id, "input.txt", content, confirmed=_sha(content))
    staged = _row(repository, workspace_id, "input.txt", content, sync_state="pending_put")
    ops = FakeSandboxOps(clock)
    ops.parts_on_send = [_snapshot_part([_entry("input.txt", content)], 0, 1)]

    report = asyncio.run(_reconciler(repository, blobs, clock).run(ops, workspace_id))

    assert report.complete
    states = {row.id: (row.sync_state, row.path) for row in repository.list_files(workspace_id)}
    assert states == {live.id: ("synced", "input.txt"), staged.id: ("pending_put", "input.txt")}


def test_changed_at_a_path_a_staged_upload_shares_with_a_live_row_updates_the_live_row(repository, workspace_id, blobs):
    ingest = SyncIngest(repository, blobs)
    content = b"same bytes"
    live = _row(repository, workspace_id, "input.txt", content, confirmed=_sha(content))
    staged = _row(repository, workspace_id, "input.txt", content, sync_state="pending_put")

    _apply_all(ingest, workspace_id, _changed(f"{ROOT}/input.txt", content))

    states = {row.id: row.sync_state for row in repository.list_files(workspace_id)}
    assert states == {live.id: "synced", staged.id: "pending_put"}


# --- the turn's snapshot is fed only the parts of its own request (EPMCDME-19144, AC10, D7, T13) ----------------------


class _TurnOps:
    """The sandbox side of a TurnSync: each snapshot request gets the next message id; the test emits the parts."""

    def __init__(self) -> None:
        self.events: list[SandboxEvent] = []
        self.requests = 0
        self.snapshot_request_id: str | None = None

    def emit(self, payload: dict) -> None:
        self.events.append(SandboxEvent(len(self.events) + 1, fc.EVENT_SNAPSHOT, payload))

    def cursor(self) -> int:
        return len(self.events)

    def events_after(self, after: int) -> list[SandboxEvent]:
        return [event for event in self.events if event.ordinal > after]

    async def send(self, kind: str, payload: dict) -> SendOutcome:
        self.requests += 1
        self.snapshot_request_id = f"req-{self.requests}"
        return SendOutcome.SENT


def _requested(entries: list[dict], request_id: str | None) -> dict:
    part = _snapshot_part(entries, 0, 1)
    if request_id is not None:
        part["request_id"] = request_id
    return part


async def _asked_turn(repository, workspace_id) -> tuple[TurnSync, _TurnOps]:
    _row(repository, workspace_id, "gone.txt", b"g", confirmed=_sha(b"g"))
    ops = _TurnOps()
    turn = TurnSync(CONVERSATION, USER, repository=repository, blobs=FakeBlobs())
    await turn.bind(ops, resumed=True)
    await turn.drain()  # asks req-1
    return turn, ops


def _gone_state(repository, workspace_id) -> str:
    return repository.get_file(workspace_id, "gone.txt").sync_state


@pytest.mark.asyncio
async def test_a_failed_capture_does_not_break_the_drain_and_the_next_drain_asks_again(repository, workspace_id):
    ops = _TurnOps()
    turn = TurnSync(CONVERSATION, USER, repository=repository, blobs=FakeBlobs())
    await turn.bind(ops, resumed=True)
    calls = {"n": 0}
    real = turn._reconciler.capture

    def flaky(workspace):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db down")
        return real(workspace)

    turn._reconciler.capture = flaky

    await turn.drain()  # the capture raises: no request is sent, no error escapes
    assert calls["n"] == 1 and turn._snapshot_awaited is False
    await turn.drain()  # asked again

    assert calls["n"] == 2 and turn._snapshot_awaited is True


def test_parse_snapshot_exposes_the_request_id_and_none_when_absent():
    named = fc.parse_event(fc.EVENT_SNAPSHOT, _requested([], "req-1"))
    unnamed = fc.parse_event(fc.EVENT_SNAPSHOT, _requested([], None))

    assert (named.request_id, unnamed.request_id) == ("req-1", None)


@pytest.mark.asyncio
async def test_a_part_of_the_outstanding_request_settles_the_snapshot(repository, workspace_id):
    turn, ops = await _asked_turn(repository, workspace_id)
    ops.emit(_requested([], "req-1"))

    await turn.drain()

    assert _gone_state(repository, workspace_id) == "pending_put"


@pytest.mark.asyncio
async def test_parts_of_another_request_or_without_a_request_id_are_ignored_with_a_debug_log(
    repository, workspace_id, monkeypatch
):
    log = MagicMock()
    monkeypatch.setattr("codemie.service.codeminions_chat.workspace_sync.logger", log)
    turn, ops = await _asked_turn(repository, workspace_id)
    ops.emit(_requested([], "req-0"))  # a late part of an earlier request
    ops.emit(_requested([], None))  # an unrequested listing (the resume one)

    await turn.drain()

    assert _gone_state(repository, workspace_id) == "synced"
    assert log.debug.call_count == 2
    ops.emit(_requested([], "req-1"))  # the awaited answer still settles it
    await turn.drain()
    assert _gone_state(repository, workspace_id) == "pending_put"


@pytest.mark.asyncio
async def test_a_re_ask_replaces_the_outstanding_request_id(repository, workspace_id, monkeypatch):
    turn, ops = await _asked_turn(repository, workspace_id)
    with monkeypatch.context() as late:
        late.setattr("codemie.service.codeminions_chat.workspace_sync.RECONCILE_DEADLINE_S", 0.0)
        await turn.drain()  # no answer in time: asks req-2
    assert ops.requests == 2
    ops.emit(_requested([], "req-1"))  # the first request's late answer

    await turn.drain()
    assert _gone_state(repository, workspace_id) == "synced"
    ops.emit(_requested([], "req-2"))
    await turn.drain()

    assert _gone_state(repository, workspace_id) == "pending_put"


# --- the request-time capture is wired into the reconcile and the turn's snapshot request (CR-001) --------------------


def _stale_row(repository, workspace_id) -> None:
    _row(repository, workspace_id, "stale.txt", b"chat copy", confirmed=_sha(b"chat copy"))


def _stale_entries() -> list[dict]:
    return [_entry("stale.txt", b"older restored copy")]


def _confirm_elsewhere(repository, workspace_id) -> None:
    """The sandbox confirms another sha256 on the row: it changes between the request and the settle."""
    row = repository.get_file(workspace_id, "stale.txt")
    with Session(AgentWorkspaceFile.get_engine()) as session:
        session.exec(
            update(AgentWorkspaceFile).where(AgentWorkspaceFile.id == row.id).values(confirmed_sha256="confirmed-later")
        )
        session.commit()


class _MutatingOps(FakeSandboxOps):
    def __init__(self, clock: FakeClock, on_send) -> None:
        super().__init__(clock)
        self._on_send = on_send

    async def send(self, kind: str, payload: dict) -> SendOutcome:
        self._on_send()
        return await super().send(kind, payload)


def test_run_puts_again_a_restored_older_copy_of_a_row_unchanged_since_the_request(repository, workspace_id, blobs):
    clock = FakeClock()
    _stale_row(repository, workspace_id)
    ops = FakeSandboxOps(clock)
    ops.parts_on_send = [_snapshot_part(_stale_entries(), 0, 1)]

    report = asyncio.run(_reconciler(repository, blobs, clock).run(ops, workspace_id))

    assert report.complete is True
    assert repository.get_file(workspace_id, "stale.txt").sync_state == "pending_put"


def test_run_leaves_a_row_that_changed_between_the_request_and_the_settle(repository, workspace_id, blobs):
    clock = FakeClock()
    _stale_row(repository, workspace_id)
    ops = _MutatingOps(clock, lambda: _confirm_elsewhere(repository, workspace_id))
    ops.parts_on_send = [_snapshot_part(_stale_entries(), 0, 1)]

    report = asyncio.run(_reconciler(repository, blobs, clock).run(ops, workspace_id))

    assert report.complete is True
    assert repository.get_file(workspace_id, "stale.txt").sync_state == "synced"


class _StaleTurnOps(_TurnOps):
    def __init__(self, on_send=None) -> None:
        super().__init__()
        self._on_send = on_send

    async def send(self, kind: str, payload: dict) -> SendOutcome:
        if self._on_send is not None:
            self._on_send()
        return await super().send(kind, payload)


async def _stale_turn_answered(repository, workspace_id, on_send=None) -> None:
    _stale_row(repository, workspace_id)
    ops = _StaleTurnOps(on_send)
    turn = TurnSync(CONVERSATION, USER, repository=repository, blobs=FakeBlobs())
    await turn.bind(ops, resumed=True)
    await turn.drain()  # asks req-1, capturing the rows first
    ops.emit(_requested(_stale_entries(), "req-1"))
    await turn.drain()


@pytest.mark.asyncio
async def test_the_turn_puts_again_a_restored_older_copy_of_a_row_unchanged_since_its_request(repository, workspace_id):
    await _stale_turn_answered(repository, workspace_id)

    assert repository.get_file(workspace_id, "stale.txt").sync_state == "pending_put"


@pytest.mark.asyncio
async def test_the_turn_leaves_a_row_that_changed_between_its_request_and_the_settle(repository, workspace_id):
    await _stale_turn_answered(repository, workspace_id, lambda: _confirm_elsewhere(repository, workspace_id))

    assert repository.get_file(workspace_id, "stale.txt").sync_state == "synced"
