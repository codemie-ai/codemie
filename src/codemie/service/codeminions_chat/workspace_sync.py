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

"""Sandbox files come back into the chat workspace (EPMCDME-18557, AC2, AC2e, AC13, AC15, D19, D21).

``SyncIngest`` takes the sandbox's ``workspace.file.changed``, ``workspace.file.deleted`` and
``workspace.file.skipped`` events during a turn. A changed file is copied into chat blob storage (owner
``workspace-<id>``) and its row gets ``confirmed_sha256``; ``version`` is a chat-side counter and is not bumped. Each
conflict keeps both versions when the chat side has a pending put, and the sandbox wins over a pending delete.

``WorkspaceReconciler`` runs after a restore: it asks for the sandbox snapshot, compares the entries by sha256 with the
rows, and moves each row by its state (a missing synced file is put again, a pending put the sandbox already holds is
applied, a pending delete the sandbox no longer holds is applied). Every decision reads the row's state, so a run
that is interrupted and started again ends in the same place.

``create_turn_references`` gives the workspace-folder rows the sandbox created or changed in a turn a card under
``artifacts/<turn_id>/`` (D19). A card is a reference row that reads through the live record it names (AC3e), so the
card stops serving when that record is deleted and works again when its path comes back. No bytes are copied.

A skipped sandbox file is also kept for the minion: its note waits on the workspace and goes out with the next message
(comment 2618642), bounded by the repository.

Blob access goes through the ``BlobStore`` protocol; the default is the file repository. The sync-in consumer and the
reconciler are synchronous over the repository; the reconciler's sandbox calls are async, like the delivery's.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any, Protocol

from codemie.configs.logger import logger
from codemie.core.exceptions import ValidationException
from codemie.repository.agent_workspace_repository import AgentWorkspaceRepository, WorkspaceSyncConflict
from codemie.repository.repository_factory import FileRepositoryFactory
from codemie.rest_api.models.agent_workspace import AgentWorkspaceFile
from codemie.service.agent_workspace_service import AgentWorkspaceService
from codemie.service.codeminions.channel import files as channel_files
from codemie.service.codeminions.channel import files_contract as fc
from codemie.service.codeminions_chat.workspace_delivery import (
    POLL_S,
    SandboxEvent,
    SandboxFileOps,
    SendOutcome,
    _adopt_workspace_copy,
    sandbox_relative_path,
)
from codemie.service.workspace_source import SOURCE_SANDBOX, SYNC_LIMIT_REASON, SYNC_REFUSED

SYNCED = "synced"
PENDING_PUT = "pending_put"
ARTIFACTS_PREFIX = "artifacts/"
RECONCILE_DEADLINE_S = 120.0  # the wait for the snapshot's parts, the same bound as the delivery's wait
SNAPSHOT_ATTEMPTS = (
    3  # the snapshot requests one turn makes while the sandbox does not answer (a failed request has no answer)
)
_NO_SHA256 = "0" * 64  # a deleted event carries no content; the path check takes a placeholder digest


class BlobStore(Protocol):
    def write(self, *, owner: str, name: str, mime_type: str, data: bytes) -> None: ...

    def read(self, *, owner: str, name: str, mime_type: str) -> bytes: ...

    def delete(self, *, owner: str, name: str) -> None: ...


class RepositoryBlobStore:
    """The default blob store: the file repository the chat uses for its uploads."""

    def write(self, *, owner: str, name: str, mime_type: str, data: bytes) -> None:
        FileRepositoryFactory.get_current_repository().write_file(
            name=name, mime_type=mime_type, owner=owner, content=data
        )

    def delete(self, *, owner: str, name: str) -> None:
        """Best effort: a blob that is already gone, or cannot be removed now, is only logged."""
        try:
            FileRepositoryFactory.get_current_repository().delete_file(name=name, owner=owner)
        except Exception as exc:  # noqa: BLE001 - a leftover blob must not fail a sync
            logger.warning(f"Workspace blob not removed: {type(exc).__name__}")

    def read(self, *, owner: str, name: str, mime_type: str) -> bytes:
        stored = FileRepositoryFactory.get_current_repository().read_file(
            file_name=name, owner=owner, mime_type=mime_type
        )
        content = stored.bytes_content()
        if content is None:
            raise FileNotFoundError(name)
        return content


def _relative(absolute: str) -> str:
    return absolute.removeprefix(f"{fc.WORKSPACE_ROOT}/")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def skip_note(skip: fc.FileSkipped) -> str:
    """The user-facing line for one skipped file, by reason; names the limit when the runtime gives one (AC15)."""
    path = _relative(skip.path)
    if skip.reason == "size":
        # The runtime's limit when it sends one, else the contract's sync limit: the user always sees a number (AC15)
        limit = fc.LIMITS.sync_max_bytes if skip.limit is None else skip.limit
        return f"{path} was not synced: it is over the {limit}-byte sync limit"
    if skip.reason == "symlink":
        return f"{path} was not synced: it is a symbolic link"
    if skip.reason == "secret":
        return f"{path} was not synced: its name looks like a secret"
    limit = "" if skip.limit is None else f" (limit {skip.limit} bytes)"
    return f"{path} was not synced: this turn's sync budget is used up{limit}"


class SyncIngest:
    """One turn's consumer of the sandbox sync events. Holds the bounded assembler and the bytes accepted so far."""

    def __init__(
        self,
        repository: AgentWorkspaceRepository,
        blobs: BlobStore | None = None,
        *,
        limits: fc.WorkspaceLimits = fc.LIMITS,
        assembler: channel_files.ChangedAssembler | None = None,
    ) -> None:
        self._repository = repository
        self._blobs = blobs or RepositoryBlobStore()
        self._limits = limits
        self._assembler = assembler or channel_files.ChangedAssembler(max_bytes=limits.sync_max_bytes)
        self._accepted_bytes = 0
        self.minion_notes: list[str] = []  # the skip notes the minion must be told in its next message (2618642)

    def _skipped(self, skip: fc.FileSkipped) -> list[str]:
        """A skipped file: its user-facing note, also kept for the minion's next message."""
        note = skip_note(skip)
        self.minion_notes.append(note)
        return [note]

    def drop_turn_end(self) -> None:
        """Turn end: partial assemblies are forgotten; a file still incomplete is not stored."""
        self._assembler.drop_all()

    def drop_idle(self) -> int:
        """Forget the assemblies with no chunk for the idle timeout (CR-006); returns how many were dropped."""
        return self._assembler.drop_idle()

    def apply(self, workspace_id: str, kind: str, payload: Any) -> list[str]:
        """Apply one sandbox event. Returns the user-facing notes it produced; a kind this consumer does not own
        (a put answer, a snapshot) returns nothing. A row that moved on meanwhile is a note, never an escaped error
        (CR-018)."""
        try:
            parsed = fc.parse_event(kind, payload)
        except fc.FileContractError as exc:
            logger.warning(f"Workspace sync event {kind} ignored: {exc}")
            return []
        try:
            if isinstance(parsed, fc.FileChanged):
                return self._chunk(workspace_id, parsed)
            if isinstance(parsed, fc.FileDeleted):
                return self._deleted(workspace_id, parsed.path)
        except WorkspaceSyncConflict:
            logger.info(f"Workspace sync event {kind} not applied: the file changed meanwhile")
            return [f"{_relative(parsed.path)} changed meanwhile; the sandbox change was not applied"]
        if isinstance(parsed, fc.FileSkipped):
            rel = _relative(parsed.path)
            if parsed.reason == "size" and self._repository.get_file(workspace_id, rel) is not None:
                # The runtime refused the new version before any bytes came: a synced row of the path says so, as for an
                # assembled one. No row of the path means nothing was stored, so none is created.
                self._mark_refused(workspace_id, rel, None)
            return self._skipped(parsed)
        return []

    # --- changed -----------------------------------------------------------------------------------------------------

    def _chunk(self, workspace_id: str, event: fc.FileChanged) -> list[str]:
        try:
            assembled = self._assembler.feed(event)
        except channel_files.FileBoundError as exc:
            logger.warning(f"Workspace sync file refused: {type(exc).__name__}")
            return [f"{_relative(event.path)} was refused: {exc}"]
        if assembled is None:
            return []
        return self._store(workspace_id, assembled)

    def _store(self, workspace_id: str, assembled: channel_files.AssembledFile) -> list[str]:
        rel = _relative(assembled.path)
        live = self._repository.list_files(workspace_id)
        try:
            checked = channel_files.validate_sync_path_and_size(
                assembled.path,
                assembled.size,
                assembled.sha256,
                file_count=len(live),
                path_exists=any(row.path == rel for row in live),
            )
        except ValidationException as exc:
            return [f"{rel} was refused: {exc}"]
        if isinstance(checked, channel_files.SyncSkip):
            return self._refuse_over_limit(workspace_id, rel, assembled, checked.limit)
        if self._accepted_bytes + assembled.size > self._limits.sync_budget_bytes:
            budget = fc.FileSkipped(path=assembled.path, reason="budget", limit=self._limits.sync_budget_bytes)
            return self._skipped(budget)
        return self._apply_by_state(workspace_id, rel, assembled)

    def _refuse_over_limit(
        self, workspace_id: str, rel: str, assembled: channel_files.AssembledFile, limit: int
    ) -> list[str]:
        """A sandbox file over the sync size limit: its row is recorded as ``refused`` with the reason, and no content
        is stored for it (EPMCDME-18557, decision 3). A pending put or delete of the path, and a tombstone, keep their
        own state: only the note is kept for those."""
        note = self._skipped(fc.FileSkipped(path=assembled.path, reason="size", limit=limit))
        self._mark_refused(workspace_id, rel, assembled.size)
        return note

    def _mark_refused(self, workspace_id: str, rel: str, size: int | None) -> None:
        """Record a sandbox file over the size limit on its row (``size`` None when the runtime refused it before any
        bytes arrived). The row keeps its last stored blob; a pending put or delete and a tombstone keep their state."""
        row = self._repository.get_file(workspace_id, rel, include_deleted=True)
        if row is None:
            row = AgentWorkspaceFile(
                workspace_id=workspace_id,
                path=rel,
                blob_owner=AgentWorkspaceService._get_blob_owner(workspace_id),  # noqa: SLF001 - the workspace's owner
                blob_name=rel,
                mime_type=AgentWorkspaceService._guess_mime_type(rel),  # noqa: SLF001 - the shared mime rule
                checksum="",
            )
        elif row.deleted_at is not None or row.sync_state not in (SYNCED, SYNC_REFUSED):
            return
        row.sync_state = SYNC_REFUSED
        row.sync_reason = SYNC_LIMIT_REASON
        row.source = SOURCE_SANDBOX
        if size is not None:
            row.size = size
        self._repository.save_file(row)

    def _apply_by_state(self, workspace_id: str, rel: str, assembled: channel_files.AssembledFile) -> list[str]:
        """Apply an admitted sandbox file by the state of its chat row: a pending put has its own rule, any other
        row (or none) takes the sandbox content."""
        row = self._repository.get_file(workspace_id, rel, include_deleted=True)
        if row is None:
            # A file the sandbox stored under a free name and the minion then edited: the row follows its sandbox name.
            renamed = self._row_at_sandbox_path(workspace_id, rel)
            if renamed is not None:
                renamed.path = rel
                row = renamed
        if row is not None and row.sync_state == PENDING_PUT:
            if row.checksum == assembled.sha256:
                self._confirm_put(row, f"{fc.WORKSPACE_ROOT}/{rel}", assembled.sha256)
                return []
            return self._keep_both(workspace_id, row, rel, assembled)
        self._take(workspace_id, row, rel, assembled)
        return []

    def _confirm_put(self, row: AgentWorkspaceFile, delivered_path: str, sha256: str) -> None:
        """A pending put the sandbox already holds with the same content is a confirmed one: it takes the
        workspace-owned copy of its bytes (D21, D23), as a put confirmed in a delivery does."""
        self._repository.mark_put_applied(row.id, sha256, delivered_path, adopt=_adopt_workspace_copy(row))

    def _take(self, workspace_id: str, row: AgentWorkspaceFile | None, rel: str, assembled) -> None:
        """Store the sandbox content as a synced row. The chat version counter is not bumped."""
        owner = AgentWorkspaceService._get_blob_owner(workspace_id)  # noqa: SLF001 - the workspace's blob owner
        mime_type = AgentWorkspaceService._guess_mime_type(rel)  # noqa: SLF001 - the shared mime rule
        self._blobs.write(owner=owner, name=rel, mime_type=mime_type, data=assembled.data)
        if row is None:
            row = AgentWorkspaceFile(
                workspace_id=workspace_id,
                path=rel,
                blob_owner=owner,
                blob_name=rel,
                mime_type=mime_type,
                checksum=assembled.sha256,
                size=assembled.size,
            )
        superseded = (row.blob_owner, row.blob_name) if row.blob_name.startswith("delivered/") else None
        row.blob_owner = owner
        row.blob_name = rel
        row.mime_type = mime_type
        row.checksum = assembled.sha256
        row.size = assembled.size
        row.confirmed_sha256 = assembled.sha256
        row.sync_state = SYNCED
        row.sync_reason = None  # a sandbox version that fits takes a refused row back to synced
        row.source = SOURCE_SANDBOX  # a sync-in row is the sandbox's: the chat cannot edit it (ruling, AC8b)
        # The sandbox wrote this content, so a file the chat delivered earlier is the minion's now: it gets its turn
        # card when it changed in the turn (CR-023).
        row.delivered_path = None
        row.deleted_at = None
        self._repository.save_file(row)
        if superseded is not None:  # the delivered copy is replaced: an old link to it must not serve the old bytes
            self._blobs.delete(owner=superseded[0], name=superseded[1])
        self._accepted_bytes += assembled.size

    def _keep_both(self, workspace_id: str, row: AgentWorkspaceFile, rel: str, assembled) -> list[str]:
        """A pending put and a sandbox change of the same path: the sandbox version takes the path, the pending put
        moves to a free name with its own bytes (AC7, nothing is lost)."""
        pending_bytes = self._blobs.read(owner=row.blob_owner, name=row.blob_name, mime_type=row.mime_type)
        free = self._free_path(workspace_id, rel)
        self._blobs.write(owner=row.blob_owner, name=free, mime_type=row.mime_type, data=pending_bytes)
        row.path = free
        row.blob_name = free
        self._repository.save_file(row)
        self._take(workspace_id, None, rel, assembled)
        return [
            f"{rel} changed in the sandbox while your upload was pending; the sandbox version is at {rel}, "
            f"your upload is at {free}"
        ]

    def _free_path(self, workspace_id: str, rel: str) -> str:
        path = PurePosixPath(rel)
        parent = "" if str(path.parent) == "." else f"{path.parent}/"
        candidate, counter = rel, 2
        while self._repository.get_file(workspace_id, candidate, include_deleted=True) is not None:
            candidate = f"{parent}{path.stem} ({counter}){path.suffix}"
            counter += 1
        return candidate

    # --- deleted -----------------------------------------------------------------------------------------------------

    def _deleted(self, workspace_id: str, absolute: str) -> list[str]:
        try:
            rel = channel_files.validate_sync_path_and_size(absolute, 0, _NO_SHA256).path
        except ValidationException as exc:
            return [f"{_relative(absolute)} was refused: {exc}"]
        row = self._row_at_sandbox_path(workspace_id, rel)
        if row is None:
            return []
        if row.sync_state in (SYNCED, SYNC_REFUSED):  # a refused file (over the sync limit) leaves with its deletion
            self._repository.soft_delete_file(workspace_id, row.path)
            return [f"{row.path} was deleted in the sandbox"]
        return [f"{row.path} was deleted in the sandbox; your pending copy is sent again"]

    def _row_at_sandbox_path(self, workspace_id: str, rel: str) -> AgentWorkspaceFile | None:
        """The live row whose file sits at ``rel`` in the sandbox folder: its own path, or the free name the sandbox
        stored its put under (a renamed upload, AC7). An exact chat path wins over a renamed one."""
        live = [row for row in self._repository.list_files(workspace_id) if sandbox_relative_path(row) == rel]
        return next((row for row in live if row.path == rel), live[0] if live else None)


# --- reconcile after restore ------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ReconcileReport:
    """complete is False when the snapshot did not arrive in time or was refused; the next run asks again."""

    complete: bool
    notes: list[str] = field(default_factory=list)


def _is_chat_workspace_file(row: AgentWorkspaceFile) -> bool:
    """A workspace file the sandbox confirmed once, whichever side made it (chat upload or minion output, AC14): its
    sha256 was confirmed and it is not an artifact copy. The chat copy (D21) is what a restore puts back."""
    return row.confirmed_sha256 is not None and not row.path.startswith(ARTIFACTS_PREFIX)


@dataclass(frozen=True)
class _Action:
    kind: str  # reput | applied_put
    row: AgentWorkspaceFile
    sha256: str | None = None


RowStamp = tuple[int, str, str | None]  # (version, checksum, confirmed_sha256): what a row was when captured


def capture_row_stamps(rows: Iterable[AgentWorkspaceFile]) -> dict[str, RowStamp]:
    """The rows as they stand now, by id; taken before the snapshot is asked for, so a row that differs from its stamp
    when the snapshot is settled changed after the request (by the chat or by the sandbox)."""
    return {row.id: (row.version, row.checksum, row.confirmed_sha256) for row in rows}


def plan_reconcile(
    rows: Iterable[AgentWorkspaceFile],
    entries: Mapping[str, fc.SnapshotEntry],
    captured: Mapping[str, RowStamp] | None = None,
) -> list[_Action]:
    """The decisions for the rows, by state, from the sandbox snapshot keyed by absolute path. Pure: it reads only.

    ``rows`` are all the workspace's rows; the soft-deleted ones need no action (the user cannot delete files of a
    sandbox chat, so a deleted row is the minion's own deletion).

    ``captured`` is ``capture_row_stamps`` taken before the snapshot was asked for: a row that changed since (its
    version, checksum or confirmed sha256 differs) or is absent from it is newer than the snapshot, which cannot tell
    its state, so only a row equal to its stamp is put again over a different sandbox copy."""
    rows = list(rows)
    actions: list[_Action] = []
    held = {row.path for row in rows if row.deleted_at is None and row.sync_state != PENDING_PUT}
    for row in rows:
        # A pending put is looked up at its own path, since its file has not been confirmed at a free name yet; every
        # other row where its confirmed put landed (a renamed upload, AC7).
        at = row.path if row.sync_state == PENDING_PUT else sandbox_relative_path(row)
        entry = entries.get(f"{fc.WORKSPACE_ROOT}/{at}")
        if row.sync_state == PENDING_PUT and row.path in held:
            continue  # the file at this path is the live row's; the staged upload keeps its identity until delivery
        action = _live_action(row, entry, captured) if row.deleted_at is None else None
        if action is not None:
            actions.append(action)
    return actions


def _older_copy_in_sandbox(
    row: AgentWorkspaceFile, entry: fc.SnapshotEntry, captured: Mapping[str, RowStamp] | None
) -> bool:
    """The sandbox holds another copy than the one the chat confirmed, and the row is as it was when the snapshot was
    asked for: a restore brought back an older file, which the chat's copy replaces (AC14)."""
    if row.confirmed_sha256 is None or entry.sha256 == row.confirmed_sha256 or not _is_chat_workspace_file(row):
        return False
    return captured is not None and captured.get(row.id) == (row.version, row.checksum, row.confirmed_sha256)


def _live_action(
    row: AgentWorkspaceFile, entry: fc.SnapshotEntry | None, captured: Mapping[str, RowStamp] | None = None
) -> _Action | None:
    """The decision for a live row, by its state and the snapshot entry at its path."""
    if row.sync_state == SYNCED and entry is not None and _older_copy_in_sandbox(row, entry, captured):
        return _Action("reput", row)
    if row.sync_state == SYNCED and entry is None:
        # A file the sandbox once confirmed goes back, chat-made or minion-made (AC14). An artifact copy is never
        # sent to the sandbox, so it is not pushed again (CR-021).
        return _Action("reput", row) if _is_chat_workspace_file(row) else None
    if row.sync_state == PENDING_PUT and entry is not None and entry.sha256 == row.checksum:
        return _Action("applied_put", row, entry.sha256)
    return None


@dataclass(frozen=True)
class SettleOutcome:
    """What a settle asks of the turn beyond the rows: the notes for the user."""

    notes: list[str] = field(default_factory=list)


class WorkspaceReconciler:
    """Asks the sandbox for its snapshot and moves the rows by state. Event kinds other than the snapshot go to the
    sync-in consumer, so nothing the sandbox sent meanwhile is lost."""

    def __init__(  # noqa: PLR0913  # collaborators injected; the tests run the deadline in fake time
        self,
        repository: AgentWorkspaceRepository,
        *,
        ingest: SyncIngest,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Any] = asyncio.sleep,
        deadline_s: float = RECONCILE_DEADLINE_S,
        poll_s: float = POLL_S,
    ) -> None:
        self._repository = repository
        self._ingest = ingest
        self._clock = clock
        self._sleep = sleep
        self._deadline_s = deadline_s
        self._poll_s = poll_s

    async def run(self, ops: SandboxFileOps, workspace_id: str) -> ReconcileReport:
        notes: list[str] = []
        cursor = await asyncio.to_thread(ops.cursor)
        captured = await asyncio.to_thread(self.capture, workspace_id)
        if await ops.send(fc.SNAPSHOT, fc.snapshot_payload()) is not SendOutcome.SENT:
            return ReconcileReport(complete=False, notes=notes)
        deadline = self._clock() + self._deadline_s
        assembler = channel_files.SnapshotAssembler()
        entries: tuple[fc.SnapshotEntry, ...] | None = None
        while entries is None:
            events = await asyncio.to_thread(ops.events_after, cursor)
            try:
                entries, cursor = await self._read_events(events, cursor, workspace_id, assembler, notes)
            except (fc.FileContractError, channel_files.FileBoundError) as exc:
                logger.warning(f"Workspace snapshot refused: {type(exc).__name__}")
                return ReconcileReport(complete=False, notes=notes)
            if entries is not None:
                break
            if self._clock() >= deadline:
                return ReconcileReport(complete=False, notes=notes)
            if not events:
                await self._sleep(self._poll_s)
        by_path = {entry.path: entry for entry in entries}
        await asyncio.to_thread(self.settle, workspace_id, by_path, captured)
        return ReconcileReport(complete=True, notes=notes)

    def capture(self, workspace_id: str) -> dict[str, RowStamp]:
        return capture_row_stamps(self._repository.list_files(workspace_id, include_deleted=True))

    async def _read_events(
        self,
        events: Sequence[Any],
        cursor: int,
        workspace_id: str,
        assembler: channel_files.SnapshotAssembler,
        notes: list[str],
    ) -> tuple[tuple[fc.SnapshotEntry, ...] | None, int]:
        """Feed one page of events: snapshot chunks to the assembler, everything else to the sync-in consumer. Returns
        the finished snapshot (or None) and the advanced cursor; a refused snapshot raises."""
        entries: tuple[fc.SnapshotEntry, ...] | None = None
        for event in events:
            cursor = max(cursor, event.ordinal)
            if event.kind != fc.EVENT_SNAPSHOT:
                notes.extend(await asyncio.to_thread(self._ingest.apply, workspace_id, event.kind, event.payload))
                continue
            complete = assembler.feed(fc.parse_event(event.kind, event.payload))
            if complete is not None:
                entries = complete
        return entries, cursor

    def settle(
        self, workspace_id: str, by_path: Mapping[str, fc.SnapshotEntry], captured: Mapping[str, RowStamp] | None = None
    ) -> SettleOutcome:
        """Move the rows by state, from the snapshot keyed by absolute path (``plan_reconcile``). Idempotent. A missing
        file is put again only within the delivery caps (the put size limit, the file count); each one that is not
        is named in the outcome, as is each one that is put again. Returns the outcome for the turn."""
        outcome = SettleOutcome()
        held = len(by_path)  # the files the sandbox holds; each file put again adds one (the delivery's count, CR-016)
        rows = self._repository.list_files(workspace_id, include_deleted=True)
        for action in plan_reconcile(rows, by_path, captured):
            row = action.row
            try:
                if action.kind == "reput":
                    if row.size > fc.LIMITS.put_max_bytes:
                        outcome.notes.append(
                            f"{row.path} is over the {fc.LIMITS.put_max_bytes}-byte put limit and was not sent again"
                        )
                        continue
                    if held >= fc.LIMITS.max_files:
                        outcome.notes.append(
                            f"{row.path} was not sent again: the workspace takes at most {fc.LIMITS.max_files} files"
                        )
                        continue
                    self._repository.mark_pending_put(row.id, row.version)
                    held += 1
                    outcome.notes.append(f"{row.path} is missing in the sandbox and is sent again")
                elif action.kind == "applied_put":
                    self._repository.mark_put_applied(
                        row.id,
                        action.sha256,
                        f"{fc.WORKSPACE_ROOT}/{row.path}",
                        adopt=_adopt_workspace_copy(row),
                    )
            except WorkspaceSyncConflict:
                logger.info(f"Workspace reconcile skipped {action.kind}: the row changed meanwhile")
        return outcome


# --- turn end (D19) --------------------------------------------------------------------------------------------------


def _host_restarted(ops: Any) -> bool:
    """AC14: the host process restarted since the workspace was last mirrored (its start id changed), though the session
    did not sleep: the turn asks for the snapshot as it does after a resume. Unknown is not a restart."""
    check = getattr(ops, "host_restarted", None)
    if check is None:
        return False
    try:
        return bool(check())
    except Exception as exc:  # noqa: BLE001 - a failed look is not a restart; the turn goes on
        logger.warning(f"Host restart check failed: {type(exc).__name__}")
        return False


def _naive_utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment
    return moment.astimezone(UTC).replace(tzinfo=None)


def _created_in_turn(row: AgentWorkspaceFile, started: datetime) -> bool:
    """A sandbox-confirmed row of the workspace folder, changed since the turn began and not delivered by the chat."""
    return (
        not row.path.startswith(ARTIFACTS_PREFIX)
        and row.sync_state == SYNCED
        and row.confirmed_sha256 is not None
        and row.delivered_path is None
        and row.update_date is not None
        and _naive_utc(row.update_date) >= started
    )


def _artifact_names(rows: list[AgentWorkspaceFile]) -> dict[str, str]:
    """A deterministic name per source path: its basename, or the path with '/' as '__' when the basename is taken."""
    names: dict[str, str] = {}
    used: set[str] = set()
    for row in sorted(rows, key=lambda r: r.path):
        name = PurePosixPath(row.path).name
        if name in used:
            name = row.path.replace("/", "__")
        used.add(name)
        names[row.path] = name
    return names


_MIRROR_PAGE = 500  # the stored events one read of a turn's file events takes
_MIRROR_MAX_PAGES = 20  # a turn that wrote more than this many events leaves the rest to the stream's own sync-in


def mirror_turn_events(  # noqa: PLR0913  # the events' reader, the session and workspace, and the turn's ordinal range
    events: Any,
    session_id: str,
    workspace_id: str,
    after: int,
    upto: int,
    *,
    repository: AgentWorkspaceRepository | None = None,
    blobs: BlobStore | None = None,
) -> int:
    """Apply the sandbox file events of one finished turn (the stored events after ``after`` up to ``upto``) to the
    workspace, in order, so the turn's files are mirrored when its end is reported even if no stream read them (the
    user left the chat, AC2) and before the turn's file cards are made (AC3d). Applying an event the stream already
    applied is harmless: a row that moved on meanwhile is skipped and its note dropped here. Returns the events
    applied; a failure is logged and leaves the rest to the stream's sync-in."""
    ingest = SyncIngest(repository or AgentWorkspaceRepository(), blobs)
    applied, cursor = 0, after
    try:
        for _ in range(_MIRROR_MAX_PAGES):
            page = events.page_after(session_id, cursor, _MIRROR_PAGE)
            done, count = _apply_page_upto(ingest, workspace_id, page, upto)
            applied += count
            if done or len(page) < _MIRROR_PAGE:
                break
            cursor = page[-1].ordinal
    except Exception as exc:  # noqa: BLE001 - the turn end is reported whatever the mirror does
        logger.warning(f"Workspace mirror at the turn end failed: {type(exc).__name__}")
    finally:
        ingest.drop_turn_end()
    return applied


def _apply_page_upto(ingest: SyncIngest, workspace_id: str, page: Sequence[Any], upto: int) -> tuple[bool, int]:
    """Apply the file events of one page up to ordinal ``upto``; True when the turn's end was reached."""
    applied = 0
    for row in page:
        if row.ordinal > upto:
            return True, applied
        if row.kind.startswith("workspace.file."):
            ingest.apply(workspace_id, row.kind, row.payload)
            applied += 1
    return False, applied


def create_turn_references(
    repository: AgentWorkspaceRepository, workspace_id: str, turn_id: str, started_at: datetime
) -> list[str]:
    """Record the workspace-folder rows the sandbox created or changed in the turn as cards under
    ``artifacts/<turn_id>/`` (D19). Each card is a reference row (``reference_path``): it reads through the live record
    it names, so no bytes are copied and a deleted file's card is refused with it (AC3e, comment 2618638). A path that
    already has its card is skipped, so recording the same turn twice adds nothing. Returns the new card paths."""
    started = _naive_utc(started_at)
    candidates = [row for row in repository.list_files(workspace_id) if _created_in_turn(row, started)]
    names = _artifact_names(candidates)
    created: list[str] = []
    for row in sorted(candidates, key=lambda r: r.path):
        target = f"{ARTIFACTS_PREFIX}{turn_id}/{names[row.path]}"
        if repository.get_file(workspace_id, target, include_deleted=True) is not None:
            continue
        repository.save_file(
            AgentWorkspaceFile(
                workspace_id=workspace_id,
                path=target,
                blob_owner=row.blob_owner,
                blob_name=row.blob_name,
                mime_type=row.mime_type,
                checksum=row.checksum,
                size=row.size,
                reference_path=row.path,
            )
        )
        created.append(target)
    return created


# --- the turn's pump and the resume snapshot ----------------------------------------------------------------


class TurnSync:
    """One turn's sync-in, the pump of the turn's stream. ``bind`` attaches it to a session's file messages (a turn with
    no workspace stays inactive and reads nothing). ``drain`` reads the sandbox events the turn has not read yet from
    the event log, applies the sync-in events and collects the snapshot parts; it is called before each line of the
    turn's stream. A resumed session gets one ``session.workspace.snapshot`` request per turn, and the reconcile runs
    when the snapshot is complete; a partial snapshot is dropped at the turn's end and the next resume asks again.

    The delivery takes the same sink (``sink``) for the events it does not await, and hands back the cursor it read up
    to (``advance``), so no event is applied twice or skipped between the delivery and the pump."""

    def __init__(
        self,
        conversation_id: str,
        user_id: str,
        *,
        repository: AgentWorkspaceRepository | None = None,
        blobs: BlobStore | None = None,
    ) -> None:
        self._conversation_id = conversation_id
        self._user_id = user_id
        self._repository = repository or AgentWorkspaceRepository()
        self._ingest = SyncIngest(self._repository, blobs)
        self._reconciler = WorkspaceReconciler(self._repository, ingest=self._ingest)
        self._workspace_id: str | None = None
        self._ops: SandboxFileOps | None = None
        self._cursor: int | None = None
        self._reconcile_due = False
        self._snapshot_awaited = False
        self._snapshot_sent_at = 0.0
        self._snapshot_captured: dict[str, RowStamp] | None = None
        self._snapshot_attempts = 0
        self._snapshot_request_id: str | None = None
        self._snapshot = channel_files.SnapshotAssembler()
        self._notices: list[str] = []

    @property
    def active(self) -> bool:
        return self._ops is not None

    def cursor(self) -> int | None:
        """The event ordinal the turn has read up to; None while the turn is not bound to a workspace."""
        return self._cursor

    def advance(self, cursor: int | None) -> None:
        if cursor is not None:
            self._cursor = cursor

    def sink(self, workspace_id: str) -> Callable[[SandboxEvent], Awaitable[list[str]]]:
        """The delivery's sink: one sync-in event, applied; its notes come back to the delivery."""

        async def apply(event: SandboxEvent) -> list[str]:
            return await asyncio.to_thread(self._apply_event, workspace_id, event)

        return apply

    def _apply_event(self, workspace_id: str, event: SandboxEvent) -> list[str]:
        notes = self._ingest.apply(workspace_id, event.kind, event.payload)
        self._flush_minion_notes(workspace_id)
        return notes

    def _flush_minion_notes(self, workspace_id: str) -> None:
        """Hand the skip notes the ingest kept to the workspace, where the next message picks them up (2618642)."""
        notes, self._ingest.minion_notes = self._ingest.minion_notes, []
        if notes:
            self._repository.add_minion_notes(workspace_id, notes)

    async def bind(self, ops: SandboxFileOps, *, resumed: bool, cursor: int | None = None, user: Any = None) -> None:
        """Attach the turn to the session's file messages. ``resumed`` is True when the session was asleep before this
        turn, so the turn asks the sandbox for its snapshot. ``cursor`` is where the turn starts reading; None starts
        at the newest event (so only the events of this turn are applied). A conversation with no workspace yet gets one
        when ``user`` is given (AC2): the files the sandbox writes from now on are synced into it, not dropped."""
        workspace = await asyncio.to_thread(
            self._repository.get_by_conversation_for_user, self._conversation_id, self._user_id
        )
        if workspace is None and user is not None:
            workspace = await asyncio.to_thread(
                AgentWorkspaceService().get_or_create_workspace_for_conversation, self._conversation_id, user
            )
        if workspace is None:
            return
        self._workspace_id = workspace.id
        self._ops = ops
        self._cursor = cursor if cursor is not None else await asyncio.to_thread(ops.cursor)
        self._reconcile_due = resumed or await asyncio.to_thread(_host_restarted, ops)

    async def drain(self) -> None:
        """Read the events after the turn's cursor and apply them. Asks the snapshot when due; asks again when a request
        was not sent, or when its answer does not come within ``RECONCILE_DEADLINE_S`` (a failed request gives no
        answer), up to ``SNAPSHOT_ATTEMPTS`` requests."""
        if self._ops is None or self._workspace_id is None:
            return
        if self._snapshot_awaited and time.monotonic() - self._snapshot_sent_at >= RECONCILE_DEADLINE_S:
            logger.warning("Workspace snapshot got no answer in time; asking again")
            self._snapshot_awaited = False
            self._reconcile_due = True
        if self._reconcile_due and self._snapshot_attempts < SNAPSHOT_ATTEMPTS:
            await self._request_snapshot(self._ops)
        await asyncio.to_thread(self._read_and_apply)

    async def _request_snapshot(self, ops: SandboxFileOps) -> None:
        """One snapshot request; a request that was not sent is asked again by the next drain."""
        self._reconcile_due = False
        self._snapshot_attempts += 1
        try:
            self._snapshot_captured = await asyncio.to_thread(self._reconciler.capture, self._workspace_id or "")
        except Exception as error:  # noqa: BLE001 - a failed row read must not break the drain; the next drain asks again
            logger.warning(
                f"Workspace snapshot capture failed: error={type(error).__name__}; the next drain asks again"
            )
            self._reconcile_due = True
            return
        if await ops.send(fc.SNAPSHOT, fc.snapshot_payload()) is SendOutcome.SENT:
            self._snapshot_awaited = True
            self._snapshot_request_id = getattr(ops, "snapshot_request_id", None)  # a re-ask replaces the id
            self._snapshot_sent_at = time.monotonic()
        else:
            logger.warning("Workspace snapshot request was not sent; the next drain asks again")
            self._reconcile_due = True

    async def settle_resume(self) -> None:
        """A resumed turn reconciles before its first message (AC14): the snapshot is asked and applied within the
        reconcile bound, so the delivery that runs before the message sees the rows it marked (put again, deleted).
        Without this the snapshot only came with the stream's first line, after the message was already sent."""
        if self._ops is None or not self._reconcile_due:
            return
        deadline = time.monotonic() + RECONCILE_DEADLINE_S
        await self.drain()
        while self._snapshot_awaited and time.monotonic() < deadline:
            await asyncio.sleep(POLL_S)
            await self.drain()

    def _read_and_apply(self) -> None:
        """Apply every sandbox event after the cursor, page after page. The cursor moves past an event only after the
        event is applied, so a failing apply is retried from it and never skipped (CR-019)."""
        self._ingest.drop_idle()
        while self._ops is not None and self._workspace_id is not None:
            before = self._cursor or 0
            events = self._ops.events_after(before)
            if not events:
                break
            self._apply_page(self._workspace_id, events)
            if (self._cursor or 0) == before:  # no progress: the next read would return the same events
                break
        if self._workspace_id is not None:
            self._flush_minion_notes(self._workspace_id)

    def _apply_page(self, workspace_id: str, events: Sequence[SandboxEvent]) -> None:
        """Apply one page of events in order; the cursor moves past each only after it is applied."""
        for event in events:
            if event.kind == fc.EVENT_SNAPSHOT:
                self._on_snapshot(event.kind, event.payload)
            else:
                self._notices.extend(self._ingest.apply(workspace_id, event.kind, event.payload))
            self._cursor = max(self._cursor or 0, event.ordinal)

    def add_notices(self, notices: list[str]) -> None:
        """Notes of the turn's own file delivery that the message could not carry; the stream shows them too."""
        self._notices.extend(notices)

    def take_notices(self) -> list[str]:
        """The user-facing notes the sync-in produced since the last call (a skipped file names its reason and limit,
        a refused or conflicting change names the file), each once. The stream shows them to the user (AC15)."""
        notices, self._notices = self._notices, []
        return notices

    def _on_snapshot(self, kind: str, payload: Any) -> None:
        if not self._snapshot_awaited or self._workspace_id is None:
            return
        try:
            part = fc.parse_event(kind, payload)
            if part.request_id is None or part.request_id != self._snapshot_request_id:
                logger.debug("Workspace snapshot part of another or no request ignored")
                return
            complete = self._snapshot.feed(part)
        except (fc.FileContractError, channel_files.FileBoundError) as exc:
            logger.warning(f"Workspace snapshot part refused: {type(exc).__name__}")
            self._snapshot_awaited = False
            self._snapshot = channel_files.SnapshotAssembler()
            return
        if complete is None:
            return
        self._snapshot_awaited = False
        self._snapshot_attempts = 0
        self._snapshot = channel_files.SnapshotAssembler()
        outcome = self._reconciler.settle(
            self._workspace_id, {entry.path: entry for entry in complete}, self._snapshot_captured
        )
        self._notices.extend(outcome.notes)
        mark = getattr(self._ops, "mark_mirrored", None)
        if mark is not None:  # the mirror now stands under the host's current start id
            mark()

    def close(self) -> None:
        """The turn's end: a final read of the events the stream did not reach (CR-019), then partial assemblies are
        forgotten; an unfinished snapshot waits for the next resume."""
        if self._ops is not None and self._workspace_id is not None:
            try:
                self._read_and_apply()
            except Exception as exc:  # noqa: BLE001 - the turn ends whatever the final read does
                logger.warning(f"Workspace sync-in final read failed: {type(exc).__name__}")
        self._ingest.drop_turn_end()
        self._snapshot = channel_files.SnapshotAssembler()
        self._snapshot_awaited = False
