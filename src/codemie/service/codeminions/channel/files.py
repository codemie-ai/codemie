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

"""Sandbox file transfer helpers (EPMCDME-18557, Task 4): the gzip chunker, the bounded assembler of
``workspace.file.changed``, the snapshot collector and the shared validation of sync paths and sizes.

Version is the sha256 of the file's content (not of the gzip stream). Every chunk of a put carries the whole-file
sha256 and its position; the chunk bound is the gzip bytes per chunk, before base64. Limits come from
``files_contract.LIMITS``; the three named defaults below are this module's own (not settings).
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import math
import re
import tempfile
import time
import zlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import BinaryIO, Literal

from codemie.core.exceptions import ValidationException
from codemie.service.agent_workspace_service import AgentWorkspaceService
from codemie.service.codeminions.channel import files_contract as fc

CHUNK_BYTES = 256 * 1024  # gzip bytes per chunk, before base64 (the event bound is the runtime's, not a setting)
READ_BLOCK = 64 * 1024  # bytes read from the source per call
ASSEMBLY_MAX_CONCURRENT = 4  # changed assemblies open at once; separate from LIMITS.max_incomplete_puts
ASSEMBLY_IDLE_SECONDS = 60.0  # an assembly with no chunk for this long is dropped
_SPOOL_MEMORY = 1024 * 1024  # the gzip stream stays in memory up to this size, then spills to disk
_GZIP_WBITS = zlib.MAX_WBITS | 16  # the gzip wrapper only
_SHA256 = re.compile(r"[0-9a-f]{64}")
_SYNC_SKIP_REASON: Literal["size"] = "size"


class FileBoundError(ValueError):
    """A changed or snapshot payload breaks a bound or fails its integrity check. The message names the bound or
    the check, never the content."""


@dataclass(frozen=True)
class Chunk:
    part: int
    parts: int
    data: str  # base64 of one slice of the gzip stream


class ChunkedFile:
    """A file gzipped once into a spool; ``chunks()`` reads the spool one chunk at a time. Use as a context manager."""

    def __init__(self, *, sha256: str, size: int, spool: BinaryIO, chunk_bytes: int) -> None:
        self.sha256 = sha256
        self.size = size
        self._spool = spool
        self._chunk_bytes = chunk_bytes
        self.parts = max(1, math.ceil(spool.tell() / chunk_bytes))

    def chunks(self) -> Iterator[Chunk]:
        self._spool.seek(0)
        for part in range(self.parts):
            block = self._spool.read(self._chunk_bytes)
            yield Chunk(part=part, parts=self.parts, data=base64.b64encode(block).decode("ascii"))

    def close(self) -> None:
        self._spool.close()

    def __enter__(self) -> ChunkedFile:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


def chunk_file(source: BinaryIO, *, chunk_bytes: int = CHUNK_BYTES) -> ChunkedFile:
    """Read ``source`` once in blocks, hashing the raw bytes and gzipping them into a spool. The whole-file sha256
    and the part count are known before the first chunk is emitted."""
    if chunk_bytes <= 0:
        raise ValueError("chunk_bytes must be positive")
    digest = hashlib.sha256()
    size = 0
    spool = tempfile.SpooledTemporaryFile(max_size=_SPOOL_MEMORY)
    try:
        with gzip.GzipFile(fileobj=spool, mode="wb", mtime=0) as gz:
            while block := source.read(READ_BLOCK):
                digest.update(block)
                size += len(block)
                gz.write(block)
    except BaseException:
        spool.close()
        raise
    return ChunkedFile(sha256=digest.hexdigest(), size=size, spool=spool, chunk_bytes=chunk_bytes)


# --- changed assembler -----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class AssembledFile:
    """A file whose chunks all arrived and passed the sha256 and size checks. The caller acknowledges the event only
    after it has written the blob and the row."""

    path: str
    data: bytes
    sha256: str
    size: int


@dataclass
class _Assembly:
    parts: int
    base: int
    next_part: int
    raw: bytearray = field(default_factory=bytearray)
    last_seen: float = 0.0


class ChangedAssembler:
    """Assembles ``workspace.file.changed`` chunks keyed by absolute path. Chunk numbers start at 0 or at 1, decided by
    the first chunk, and must then arrive in order without repeats. Bounded by received bytes, by the number of open
    assemblies and by idle time; a refusal drops that path's assembly."""

    def __init__(
        self,
        *,
        max_concurrent: int = ASSEMBLY_MAX_CONCURRENT,
        max_bytes: int = fc.LIMITS.sync_max_bytes,
        idle_seconds: float = ASSEMBLY_IDLE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_concurrent = max_concurrent
        self.max_bytes = max_bytes
        self._idle_seconds = idle_seconds
        self._clock = clock
        self._open: dict[str, _Assembly] = {}

    @property
    def open_assemblies(self) -> int:
        return len(self._open)

    def feed(self, event: fc.FileChanged) -> AssembledFile | None:
        if event.size > self.max_bytes:
            self._open.pop(event.path, None)
            raise FileBoundError(f"declared size is over the {self.max_bytes}-byte sync limit")
        chunk = self._decode(event)
        if event.part > event.parts:
            self._open.pop(event.path, None)
            raise FileBoundError("part is beyond parts")
        assembly = self._open.get(event.path)
        if assembly is not None and event.part == assembly.base:
            # A restart at the first chunk: the earlier partial stream is abandoned (CR-006), not mis-based on.
            self._open.pop(event.path, None)
            assembly = None
        if assembly is None:
            assembly = self._start(event)
        elif event.parts != assembly.parts or event.part != assembly.next_part:
            self._open.pop(event.path, None)
            raise FileBoundError("chunk arrived out of order or twice")
        if len(assembly.raw) + len(chunk) > self.max_bytes:
            self._open.pop(event.path, None)
            raise FileBoundError(f"received bytes are over the {self.max_bytes}-byte sync limit")
        assembly.raw.extend(chunk)
        assembly.next_part += 1
        assembly.last_seen = self._clock()
        if assembly.next_part < assembly.base + assembly.parts:
            return None
        self._open.pop(event.path, None)
        return self._finish(event, bytes(assembly.raw))

    def drop_all(self) -> None:
        """Turn end: every partial assembly is forgotten."""
        self._open.clear()

    def drop_idle(self) -> int:
        """Drop the assemblies with no chunk for ``idle_seconds``; returns how many were dropped."""
        now = self._clock()
        stale = [path for path, a in self._open.items() if now - a.last_seen > self._idle_seconds]
        for path in stale:
            del self._open[path]
        return len(stale)

    def _start(self, event: fc.FileChanged) -> _Assembly:
        if event.part not in (0, 1):
            raise FileBoundError("chunk arrived out of order or twice")
        if len(self._open) >= self.max_concurrent:
            raise FileBoundError(f"at most {self.max_concurrent} file assemblies at once")
        assembly = _Assembly(parts=event.parts, base=event.part, next_part=event.part, last_seen=self._clock())
        self._open[event.path] = assembly
        return assembly

    @staticmethod
    def _decode(event: fc.FileChanged) -> bytes:
        try:
            return base64.b64decode(event.data, validate=True)
        except ValueError as exc:  # binascii.Error is a ValueError
            raise FileBoundError("chunk data is not valid base64") from exc

    def _finish(self, event: fc.FileChanged, raw: bytes) -> AssembledFile:
        content = self._gunzip(raw)
        if len(content) != event.size:
            raise FileBoundError("declared size does not match the content")
        digest = hashlib.sha256(content).hexdigest()
        if digest != event.sha256:
            raise FileBoundError("sha256 does not match the content")
        return AssembledFile(path=event.path, data=content, sha256=digest, size=len(content))

    def _gunzip(self, raw: bytes) -> bytes:
        inflater = zlib.decompressobj(_GZIP_WBITS)
        try:
            out = inflater.decompress(raw, self.max_bytes + 1)
        except zlib.error as exc:
            raise FileBoundError("gzip stream is not valid") from exc
        if len(out) > self.max_bytes:
            raise FileBoundError(f"file inflates past the {self.max_bytes}-byte sync limit")
        if not inflater.eof:
            raise FileBoundError("gzip stream is incomplete")
        return out


# --- snapshot collector ----------------------------------------------------------------------------------------------


class SnapshotAssembler:
    """Collects ``workspace.snapshot`` parts. Parts may arrive in any order; once all have arrived their entries are
    concatenated in part order. Bounded by the part count and by the total entries (``LIMITS.max_files``)."""

    def __init__(self, *, max_entries: int = fc.LIMITS.max_files) -> None:
        self.max_entries = max_entries
        self._parts: dict[int, tuple[fc.SnapshotEntry, ...]] = {}
        self._total: int | None = None

    def feed(self, snapshot: fc.WorkspaceSnapshot) -> tuple[fc.SnapshotEntry, ...] | None:
        if snapshot.parts > self.max_entries:
            raise FileBoundError(f"snapshot declares more parts than the bound of {self.max_entries} entries")
        if self._total is None:
            self._total = snapshot.parts
        elif snapshot.parts != self._total:
            raise FileBoundError("snapshot parts changed mid-snapshot")
        if snapshot.part in self._parts:
            raise FileBoundError("snapshot part arrived out of order or twice")
        self._parts[snapshot.part] = snapshot.files
        if sum(len(files) for files in self._parts.values()) > self.max_entries:
            raise FileBoundError(f"snapshot lists more entries than at most {self.max_entries}")
        if len(self._parts) < self._total:
            return None
        base = 0 if 0 in self._parts else 1
        if sorted(self._parts) != list(range(base, base + self._total)):
            raise FileBoundError("snapshot parts are missing or out of range")
        return tuple(entry for part in sorted(self._parts) for entry in self._parts[part])


# --- shared sync validation ------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SyncFile:
    """An accepted sync path: ``path`` relative to the workspace root, ``absolute`` the sandbox path."""

    path: str
    absolute: str
    size: int
    sha256: str


@dataclass(frozen=True)
class SyncSkip:
    """A file the host does not take, with the reason the runtime reports and the limit it names."""

    reason: str
    limit: int
    message: str


def check_workspace_path(relative: str) -> str:
    """The shared path rule of both directions (delivery and sync-in): the normalized path, or a ``ValidationException``
    for a path the workspace never takes (reserved, ``.git``, a published artifact). CR-015."""
    normalized = AgentWorkspaceService._normalize_write_path(relative)  # noqa: SLF001 - the shared path rule
    if _is_git_metadata(normalized):
        raise ValidationException(".git metadata is not synced")
    AgentWorkspaceService._refuse_artifact(normalized)  # noqa: SLF001 - published artifacts are immutable
    return normalized


def validate_sync_path_and_size(
    absolute_path: str,
    size: int,
    sha256: str,
    *,
    file_count: int = 0,
    path_exists: bool = False,
) -> SyncFile | SyncSkip:
    """Validate one sync event's path, size and sha256. Raises ``ValidationException`` for a path the workspace never
    takes (outside the root, reserved, ``.git``, a published artifact, malformed sha256, or a new file past the count).
    Returns ``SyncSkip`` for a file over the sync size limit. Symlinks are not checked here (the runtime reports them).
    """
    normalized = check_workspace_path(_workspace_relative(absolute_path))
    if not isinstance(sha256, str) or not _SHA256.fullmatch(sha256):
        raise ValidationException("sha256 is not a lowercase hex digest")
    if size < 0:
        raise ValidationException("size is negative")
    if not path_exists and file_count >= fc.LIMITS.max_files:
        raise ValidationException(f"workspace holds at most {fc.LIMITS.max_files} files")
    if size > fc.LIMITS.sync_max_bytes:
        return SyncSkip(
            reason=_SYNC_SKIP_REASON,
            limit=fc.LIMITS.sync_max_bytes,
            message=f"{normalized} is over the {fc.LIMITS.sync_max_bytes}-byte sync limit",
        )
    return SyncFile(path=normalized, absolute=f"{fc.WORKSPACE_ROOT}/{normalized}", size=size, sha256=sha256)


def _workspace_relative(absolute_path: str) -> str:
    prefix = f"{fc.WORKSPACE_ROOT}/"
    if not isinstance(absolute_path, str) or not absolute_path.startswith(prefix):
        raise ValidationException("sync path is not inside the workspace root")
    return absolute_path[len(prefix) :]


def _is_git_metadata(normalized: str) -> bool:
    return any(segment.casefold() == ".git" for segment in normalized.split("/"))
