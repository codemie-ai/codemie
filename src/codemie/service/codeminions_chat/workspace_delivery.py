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

"""Pending workspace files delivered to the sandbox before a message (EPMCDME-18557, AC4-AC8, AC15).

``WorkspaceFileDelivery.run`` sends the conversation's ``pending_put`` rows (oldest first, the current message's files
first) as ``session.workspace.put`` chunks. At most ``LIMITS.max_incomplete_puts`` puts are in flight: the next one
starts when one is confirmed or refused. A put is confirmed by ``workspace.file.put`` with its ``file_id`` (the final
absolute path, a free name). The user cannot delete files of a sandbox chat, so nothing is deleted from here.
A ``put_failed`` refusal is a ``message.refused`` that names the put by its message id (no file id in the
error); the file of that put is refused and its row stays pending under its ``file_id``, and the next
delivery restages it under that id. Past ``PUT_DEADLINE_S`` the rest stays pending and
is named late. Nothing is raised to the caller for a file: each file's outcome is a note the message carries.

The sandbox side is the ``SandboxFileOps`` protocol: ``SessionFileOps`` binds it to one session through the owner's user
session API; tests bind it to a fake sandbox. Clock and sleep are injected, so the deadline runs in fake time.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, Protocol

from codemie.configs.logger import logger
from codemie.core.exceptions import ValidationException
from codemie.repository.agent_workspace_repository import AgentWorkspaceRepository, WorkspaceSyncConflict
from codemie.repository.repository_factory import FileRepositoryFactory
from codemie.rest_api.models.agent_workspace import AgentWorkspaceFile
from codemie.service.codeminions.channel import files as channel_files
from codemie.service.codeminions.channel import files_contract as fc
from codemie.service.codeminions.channel.content import FilePart, MessageContent, TextPart
from codemie.service.codeminions.event_kinds import MESSAGE_REFUSED
from codemie.service.codeminions.sessions.errors import CodeMinionsSessionError
from codemie.service.workspace_source import source_for

if TYPE_CHECKING:
    from codemie.rest_api.security.user import User

PUT_DEADLINE_S = 120.0  # the wait for the confirmations of one delivery (the plan's deadline)
POLL_S = 0.5  # the pause between two reads of the sandbox events
_SYNCED = "synced"
_PENDING_PUT = "pending_put"
_EPOCH = datetime.min


class SendOutcome(Enum):
    SENT = "sent"  # queued or accepted by the host: its answer comes as an event
    REFUSED = "refused"  # the host refused the message for good (a put_failed among them)
    NOT_SENT = "not_sent"  # no row reached the host: nothing to wait for


@dataclass(frozen=True)
class SandboxEvent:
    ordinal: int
    kind: str
    payload: Any


class SandboxFileOps(Protocol):
    """The sandbox side of one session's file messages and events."""

    def cursor(self) -> int: ...

    def events_after(self, after: int) -> list[SandboxEvent]: ...

    def file_of(self, message_id: str) -> str | None:
        """The file id of the put a message id carried, or None when the message carried no put of this session."""
        ...

    async def send(self, kind: str, payload: dict[str, Any]) -> SendOutcome: ...


@dataclass
class DeliveryReport:
    """What one delivery did: the file parts of the confirmed puts (final paths), the notes the message carries, and
    the event ordinal the delivery read up to (None when it read no events)."""

    file_parts: list[FilePart] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    cursor: int | None = None


class DeliverySync(Protocol):
    """The turn's sync-in as the delivery sees it: the events it did not await go to ``sink``, and the cursor it read
    up to is handed back so the turn's pump starts after it (no event read twice, none skipped)."""

    def cursor(self) -> int | None: ...

    def advance(self, cursor: int | None) -> None: ...

    def sink(self, workspace_id: str) -> Callable[[SandboxEvent], Awaitable[list[str]]]: ...


def _read_blob(row: AgentWorkspaceFile) -> bytes:
    content = source_for(row).read(row).bytes_content()
    if content is None:
        raise FileNotFoundError(row.blob_name)
    return content


def _adopt_workspace_copy(row: AgentWorkspaceFile) -> tuple[str, str] | None:
    """D21, D23: at put confirmation a delivered row gets a workspace-owned copy of its bytes, so its answer links and
    cards resolve through the workspace record and not the upload. The upload stays on the user's message. A row that
    already has a workspace blob needs no copy; returns the copy's ``(owner, name)`` or None."""
    from codemie.service.agent_workspace_service import AgentWorkspaceService  # noqa: PLC0415  # service imports this

    owner = AgentWorkspaceService._get_blob_owner(row.workspace_id)  # noqa: SLF001 - the workspace's blob owner
    if row.blob_owner == owner:
        return None
    name = f"delivered/{row.id}/{row.path}"
    FileRepositoryFactory.get_current_repository().write_file(
        name=name, mime_type=row.mime_type, owner=owner, content=_read_blob(row)
    )
    return owner, name


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sandbox_relative_path(row: AgentWorkspaceFile) -> str:
    """The path of the row's file inside the sandbox folder, relative to the workspace root: where its put landed (the
    sandbox may keep a free name, AC7), else the row's own path. Deletes and their confirmations use it."""
    prefix = f"{fc.WORKSPACE_ROOT}/"
    if row.delivered_path and row.delivered_path.startswith(prefix):
        return row.delivered_path.removeprefix(prefix)
    return row.path


def _delivery_queues(
    rows: Sequence[AgentWorkspaceFile], current: set[str]
) -> tuple[deque[AgentWorkspaceFile], set[str]] | None:
    """The pending puts and deletes in delivery order (the turn's current paths first), and the paths the sandbox
    holds, each put of a new path adding one (CR-016). None when nothing is pending."""
    pending = [row for row in rows if row.sync_state == _PENDING_PUT]
    if not pending:
        return None
    ordered = sorted(pending, key=lambda row: (row.path not in current, row.date or _EPOCH, row.path))
    held = {row.path for row in rows if row.deleted_at is None and row.sync_state == _SYNCED}
    puts = deque(row for row in ordered if row.sync_state == _PENDING_PUT)
    return puts, held


def _late_notes(rows: Iterable[AgentWorkspaceFile]) -> list[str]:
    """One note per file the sandbox did not confirm in time; each stays pending."""
    return [f"{row.path} is late: the sandbox did not confirm it in time; it stays pending" for row in rows]


@dataclass
class _Window:
    """The state of one delivery run: the queued puts, the paths the sandbox holds, the puts sent and not confirmed
    (file id -> row), the event position read up to, and when the run gives up."""

    puts: deque[AgentWorkspaceFile]
    held: set[str]
    cursor: int
    deadline: float
    inflight: dict[str, AgentWorkspaceFile] = field(default_factory=dict)


class WorkspaceFileDelivery:
    """Delivers one conversation's pending rows and waits, within the deadline, for their confirmations."""

    def __init__(  # noqa: PLR0913  # collaborators injected explicitly (the tests run the deadline in fake time)
        self,
        repository: AgentWorkspaceRepository,
        *,
        read: Callable[[AgentWorkspaceFile], bytes] = _read_blob,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Any] = asyncio.sleep,
        deadline_s: float = PUT_DEADLINE_S,
        poll_s: float = POLL_S,
        limits: fc.WorkspaceLimits = fc.LIMITS,
        chunk_bytes: int = channel_files.CHUNK_BYTES,
        sink: Callable[[SandboxEvent], Any] | None = None,
        adopt: Callable[[AgentWorkspaceFile], tuple[str, str] | None] = _adopt_workspace_copy,
    ) -> None:
        self._repository = repository
        self._sink = sink
        self._read = read
        self._adopt = adopt
        self._clock = clock
        self._sleep = sleep
        self._deadline_s = deadline_s
        self._poll_s = poll_s
        self._limits = limits
        self._chunk_bytes = chunk_bytes

    async def run(
        self,
        ops: SandboxFileOps,
        workspace_id: str,
        *,
        current_paths: Iterable[str] = (),
        cursor: int | None = None,
    ) -> DeliveryReport:
        """Deliver the pending rows. ``cursor`` is the event ordinal to read from (the turn's position); None reads the
        sandbox's newest ordinal, so only the events after the delivery starts are awaited."""
        report = DeliveryReport()
        rows = await asyncio.to_thread(self._repository.list_files, workspace_id)
        queues = _delivery_queues(rows, set(current_paths))
        if queues is None:
            return report
        puts, held = queues
        cursor = cursor if cursor is not None else await asyncio.to_thread(ops.cursor)
        report.cursor = cursor
        window = _Window(puts=puts, held=held, cursor=cursor, deadline=self._clock() + self._deadline_s)
        finished = False
        while not finished:
            finished = await self._advance(ops, window, report)
        return report

    async def _advance(self, ops: SandboxFileOps, window: _Window, report: DeliveryReport) -> bool:
        """One round of the delivery: start the puts the window takes, read and apply the sandbox's events, and wait a
        poll when none came. True when the delivery is over: nothing is outstanding, or the deadline passed (what is
        still outstanding is named as late and stays pending)."""
        await self._start_window(ops, window.puts, window.inflight, window.held, report)
        if not window.inflight:
            return True
        events = await asyncio.to_thread(ops.events_after, window.cursor)
        window.cursor = await self._consume_page(events, window.cursor, ops, window.inflight, report)
        # Queued puts count as outstanding: a page that confirms a whole window leaves the rest to start (not lost).
        if not window.inflight and not window.puts:
            return True
        if self._clock() >= window.deadline:
            report.notes.extend(_late_notes([*window.inflight.values(), *window.puts]))
            return True
        if not events:
            await self._sleep(self._poll_s)
        return False

    async def _consume_page(  # noqa: PLR0913  # the delivery's loop state, passed as it is
        self,
        events: Sequence[SandboxEvent],
        cursor: int,
        ops: SandboxFileOps,
        inflight: dict[str, AgentWorkspaceFile],
        report: DeliveryReport,
    ) -> int:
        """Apply one page of events; returns the cursor past the last one."""
        for event in events:
            cursor = max(cursor, event.ordinal)
            report.cursor = cursor
            await self._consume(event, ops, inflight, report)
        return cursor

    async def _start_window(
        self,
        ops: SandboxFileOps,
        puts: deque[AgentWorkspaceFile],
        inflight: dict[str, AgentWorkspaceFile],
        held: set[str],
        report: DeliveryReport,
    ) -> None:
        """Start queued puts until the incomplete-put window is full."""
        while puts and len(inflight) < self._limits.max_incomplete_puts:
            row = puts.popleft()
            file_id = await self._start_put(ops, row, held, report)
            if file_id is not None:
                inflight[file_id] = row

    async def _start_put(
        self, ops: SandboxFileOps, row: AgentWorkspaceFile, held: set[str], report: DeliveryReport
    ) -> str | None:
        """Send the chunks of one pending put under its file id (assigned and stored before the first send). The id
        of a put that went out is returned; a file skipped or not sent returns None and is named in a note."""
        path = row.path
        refusal = self._refusal_before_send(row, held)
        if refusal is not None:
            report.notes.append(refusal)
            return None
        try:
            data = await asyncio.to_thread(self._read, row)
        except Exception as exc:  # an unreadable blob keeps the row pending; the rest of the delivery goes on
            logger.warning(f"Workspace file not readable for delivery: {type(exc).__name__}")
            report.notes.append(f"{path} could not be read and was not sent")
            return None
        if _sha(data) != row.checksum:
            report.notes.append(f"{path} changed since it was uploaded and was not sent")
            return None
        if row.file_id is None:
            file_id = str(uuid.uuid4())
            try:
                await asyncio.to_thread(self._repository.assign_file_id, row.id, row.version, file_id)
            except WorkspaceSyncConflict:
                report.notes.append(f"{path} changed while it was being sent; it stays pending")
                return None
            row.file_id = file_id
        if not await self._send_chunks(ops, row, data, report):
            return None
        held.add(path)
        return row.file_id

    def _refusal_before_send(self, row: AgentWorkspaceFile, held: set[str]) -> str | None:
        """The note that keeps a pending put from being sent (an invalid path, over the size or the file-count cap), or
        None when it may be sent."""
        path = row.path
        try:
            channel_files.check_workspace_path(path)
        except ValidationException as exc:
            return f"{path} was not sent: {exc}"
        if row.size > self._limits.put_max_bytes:
            return f"{path} is over the {self._limits.put_max_bytes}-byte put limit and was not sent"
        if path not in held and len(held) >= self._limits.max_files:
            return f"{path} was not sent: the workspace takes at most {self._limits.max_files} files"
        return None

    async def _send_chunks(
        self, ops: SandboxFileOps, row: AgentWorkspaceFile, data: bytes, report: DeliveryReport
    ) -> bool:
        """Send every chunk of one put. False when the sandbox did not take one; the outcome is named in a note."""
        path = row.path
        with channel_files.chunk_file(io.BytesIO(data), chunk_bytes=self._chunk_bytes) as chunked:
            for chunk in chunked.chunks():
                payload = fc.put_payload(
                    file_id=row.file_id,
                    path=path,
                    part=chunk.part,
                    parts=chunk.parts,
                    sha256=chunked.sha256,
                    data=chunk.data,
                    confirmed_sha256=row.confirmed_sha256,
                )
                outcome = await ops.send(fc.PUT, payload)
                if outcome is SendOutcome.SENT:
                    continue
                if outcome is SendOutcome.REFUSED:
                    report.notes.append(f"{path} was refused by the sandbox; it stays pending and is sent again")
                else:
                    report.notes.append(f"{path} is late: it could not be sent yet; it stays pending")
                return False
        return True

    async def _consume(
        self,
        event: SandboxEvent,
        ops: SandboxFileOps,
        inflight: dict[str, AgentWorkspaceFile],
        report: DeliveryReport,
    ) -> None:
        if event.kind == MESSAGE_REFUSED:
            await self._message_refused(event, ops, inflight, report)
            return
        try:
            parsed = fc.parse_event(event.kind, event.payload)
        except fc.FileContractError as exc:
            logger.warning(f"Workspace file event {event.kind} ignored: {exc}")
            return
        if isinstance(parsed, fc.FilePut):
            row = inflight.pop(parsed.file_id, None)
            if row is not None:
                await self._confirm_put(row, parsed, report)
        else:  # a change, a deletion, a skipped file and any other sync event go to the sync-in consumer
            await self._pass_on(event, report)

    async def _message_refused(
        self,
        event: SandboxEvent,
        ops: SandboxFileOps,
        inflight: dict[str, AgentWorkspaceFile],
        report: DeliveryReport,
    ) -> None:
        """A put_failed refusal names its put by the message id; the file of that put is refused for this attempt (its
        row stays pending and the next delivery restages it). A refusal that names no outstanding put is logged and
        refuses nothing. Any other refusal goes to the sink, as before."""
        payload = event.payload if isinstance(event.payload, dict) else {}
        error = payload.get("error")
        if not isinstance(error, dict) or error.get("code") != fc.REFUSAL_PUT_FAILED:
            await self._pass_on(event, report)
            return
        try:
            refused = fc.parse_refusal(error, message_id=payload.get("message_id"), file_for_message=ops.file_of)
        except fc.FileContractError as exc:
            logger.warning(f"Workspace put refusal ignored: {exc}")
            return
        row = inflight.pop(refused.file_id, None)
        if row is not None:
            report.notes.append(f"{row.path} was refused by the sandbox; it stays pending and is sent again")

    async def _pass_on(self, event: SandboxEvent, report: DeliveryReport) -> None:
        """A sync event this delivery does not await goes to the sink (the sync-in consumer), never dropped (gap 1).
        The sink's notes, when it returns a list, join the message's notes."""
        if self._sink is None:
            return
        result = self._sink(event)
        if asyncio.iscoroutine(result):
            result = await result
        if isinstance(result, list):
            report.notes.extend(result)

    async def _confirm_put(self, row: AgentWorkspaceFile, put: fc.FilePut, report: DeliveryReport) -> None:
        try:
            adopt = await asyncio.to_thread(self._adopt, row)
            await asyncio.to_thread(
                lambda: self._repository.mark_put_applied(row.id, put.sha256, put.path, adopt=adopt)
            )
        except WorkspaceSyncConflict:
            logger.warning(f"Workspace file {row.id} confirmed with another sha256; it stays pending")
            report.notes.append(f"{row.path} is late: the sandbox confirmed other content; it stays pending")
            return
        name = PurePosixPath(row.path).name
        report.file_parts.append(FilePart(path=put.path, name=name))
        where = "" if put.path == f"{fc.WORKSPACE_ROOT}/{row.path}" else f" (stored as {put.path})"
        report.notes.append(f"{name} is in the workspace at {put.path}{where}")


class SessionFileOps:
    """``SandboxFileOps`` of one session, through the owner's user session API."""

    def __init__(self, service: Any, user: User, session_id: str) -> None:
        self._service = service
        self._user = user
        self._session_id = session_id
        self._put_messages: dict[str, str] = {}  # message id of each put chunk sent -> its file id
        self.snapshot_request_id: str | None = None  # message id of the last accepted session.workspace.snapshot

    def cursor(self) -> int:
        return self._service.event_cursor(self._session_id)

    def host_restarted(self) -> bool:
        return bool(self._service.host_restarted(self._session_id))

    def mark_mirrored(self) -> None:
        self._service.mark_mirrored(self._session_id)

    def events_after(self, after: int) -> list[SandboxEvent]:
        return [
            SandboxEvent(ordinal, kind, payload)
            for ordinal, kind, payload in self._service.events_after(self._session_id, after)
        ]

    def file_of(self, message_id: str) -> str | None:
        return self._put_messages.get(message_id)

    async def send(self, kind: str, payload: dict[str, Any]) -> SendOutcome:
        try:
            result = await self._service.file_op(self._user, self._session_id, kind, payload)
        except CodeMinionsSessionError as exc:
            logger.info(f"CodeMinion file message {kind} not sent: {type(exc).__name__}")
            return SendOutcome.NOT_SENT
        if kind == fc.PUT:  # the answer names the message it answers: a refusal of that chunk is found by its id
            for message_id in (*result.accepted, *result.refused):
                self._put_messages[message_id] = payload["file_id"]
        if result.refused:
            return SendOutcome.REFUSED
        if result.held is not None or result.error is not None:
            return SendOutcome.NOT_SENT
        if kind == fc.SNAPSHOT:  # the parts that answer it carry the id of the row written, delivered now or later
            self.snapshot_request_id = result.message_id or (result.accepted[0] if result.accepted else None)
        return SendOutcome.SENT


def content_with(text: str, report: DeliveryReport) -> MessageContent:
    """The message's content: its text, the file parts of the confirmed puts and one note block for the rest. The
    stored message shows the text only."""
    if not report.file_parts and not report.notes:
        return MessageContent.of_text(text)
    parts: list[TextPart | FilePart] = [TextPart(text), *report.file_parts]
    if report.notes:
        parts.append(TextPart(_NOTES_HEAD + "\n".join(f"- {note}" for note in report.notes)))
    return MessageContent(parts=tuple(parts)).shown_as(text)


_NOTES_HEAD = "Workspace files:\n"


def notes_of(content: MessageContent) -> list[str]:
    """The delivery's notes a content carries (the lines of its notes block), so a caller that cannot send the block in
    its message shows them another way."""
    for part in content.parts[1:]:
        if isinstance(part, TextPart) and part.text.startswith(_NOTES_HEAD):
            return [line[2:] for line in part.text.removeprefix(_NOTES_HEAD).splitlines() if line.startswith("- ")]
    return []


async def deliver_before_message(  # noqa: PLR0913  # the session and the chat are the caller's; read is the blob reader
    service: Any,
    user: User,
    session_id: str,
    conversation_id: str,
    text: str,
    *,
    read: Callable[[AgentWorkspaceFile], bytes] = _read_blob,
    turn: DeliverySync | None = None,
) -> MessageContent:
    """Deliver the conversation's pending workspace files to the session, then return the message's content. A
    conversation with no workspace, or nothing pending, sends nothing and returns the text as the content.

    The events the delivery does not await go to the turn's sync-in (``turn``, or a sync-in of this call when the
    caller has none), so a change that arrives meanwhile is applied. ``turn`` takes the cursor read up to."""
    repository = AgentWorkspaceRepository()
    workspace = await asyncio.to_thread(repository.get_by_conversation_for_user, conversation_id, user.id)
    if workspace is None:
        return MessageContent.of_text(text)
    if turn is None:
        from codemie.service.codeminions_chat.workspace_sync import TurnSync  # noqa: PLC0415  # sync imports this module

        turn = TurnSync(conversation_id, user.id, repository=repository)
    delivery = WorkspaceFileDelivery(repository, read=read, sink=turn.sink(workspace.id))
    report = await delivery.run(SessionFileOps(service, user, session_id), workspace.id, cursor=turn.cursor())
    turn.advance(report.cursor)
    # The sandbox's files the minion has not been told about (skipped or over the limit, comment 2618642) go out with
    # this message, in the same notes block; taking them clears them.
    report.notes.extend(await asyncio.to_thread(repository.take_minion_notes, workspace.id))
    return content_with(text, report)
