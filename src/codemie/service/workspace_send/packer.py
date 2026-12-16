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

"""Select and pack workspace files for a hosted-application send; separate from download-all on purpose."""

from __future__ import annotations

import io
import zipfile
import zlib
from collections.abc import Iterable
from pathlib import PurePosixPath

from codemie.core.exceptions import ValidationException
from codemie.rest_api.models.agent_workspace import AgentWorkspaceFile
from codemie.service.file_service.workspace_path_rules import (
    MAX_WORKSPACE_PATH_LENGTH,
    is_reserved_workspace_path,
    validate_relative_path,
)

_MACOSX_PREFIX = "__MACOSX/"
_FIXED_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
# Hosted validation rejects an archive whose expanded size exceeds its compressed size 100 times over. An entry that
# would pack tighter than this (judged on a fast level-1 pass, which compresses less than the real one) is stored.
_MAX_ENTRY_RATIO = 20


def normalize_folder(folder: str) -> str:
    """The folder as a normalized relative path; the empty string is the workspace root."""
    if folder in ("", "."):
        return ""
    try:
        return validate_relative_path(folder, MAX_WORKSPACE_PATH_LENGTH)
    except ValueError as exc:
        raise ValidationException(f"Folder is not valid: {exc}") from exc


def normalize_path(path: str) -> str:
    try:
        return validate_relative_path(path, MAX_WORKSPACE_PATH_LENGTH)
    except ValueError as exc:
        raise ValidationException(f"Path '{path}' is not valid: {exc}") from exc


def relative_to_folder(path: str, folder: str) -> str:
    """The path below ``folder``; a path outside it (``docs2/x`` for ``docs``) is refused."""
    if not folder:
        return path
    prefix = folder + "/"
    if not path.startswith(prefix):
        raise ValidationException(f"Path '{path}' is outside the folder '{folder}'")
    return path[len(prefix) :]


def is_excluded(relative: str) -> bool:
    """Files the hosted validator would reject: sidecars, dotfiles and source maps."""
    if relative.startswith(_MACOSX_PREFIX) or PurePosixPath(relative).name == ".DS_Store":
        return True
    if any(segment.startswith(".") for segment in relative.split("/")):
        return True
    return relative.casefold().endswith(".map")


def select_entries(
    rows: Iterable[AgentWorkspaceFile], folder: str, paths: list[str]
) -> tuple[list[tuple[str, AgentWorkspaceFile]], list[str]]:
    """Resolve the requested paths to ``(relative name, row)`` pairs and the workspace paths left out.

    Every path must name a live workspace file inside the folder; names that differ only by case are refused.
    """
    folder = normalize_folder(folder)
    live = {row.path: row for row in rows if row.deleted_at is None}
    kept: dict[str, tuple[str, AgentWorkspaceFile]] = {}
    excluded: list[str] = []
    for raw in paths:
        path = normalize_path(raw)
        if path in kept or path in excluded:
            continue
        relative = relative_to_folder(path, folder)
        row = live.get(path)
        if row is None:
            raise ValidationException(f"File '{path}' was not found in the workspace")
        if is_reserved_workspace_path(path) or is_excluded(relative):
            excluded.append(path)
            continue
        if relative.casefold().endswith(".zip"):
            raise ValidationException(f"File '{path}' is a ZIP and cannot be sent; send its contents as a folder")
        kept[path] = (relative, row)
    entries = sorted(kept.values(), key=lambda entry: entry[0])
    seen: dict[str, str] = {}
    for relative, _ in entries:
        folded = relative.casefold()
        if folded in seen:
            raise ValidationException(f"Files '{seen[folded]}' and '{relative}' differ only by letter case")
        seen[folded] = relative
    return entries, excluded


class ZipPacker:
    """Deterministic ZIP built one file at a time, so the raw bytes of earlier files need not be kept.

    Add the files in sorted name order for a reproducible archive.
    """

    def __init__(self) -> None:
        self._buffer = io.BytesIO()
        self._archive = zipfile.ZipFile(self._buffer, "w", zipfile.ZIP_DEFLATED)

    @property
    def size(self) -> int:
        """Bytes of the archive so far (the central directory is added by ``finish``)."""
        return self._buffer.tell()

    @staticmethod
    def _too_compressible(data: bytes) -> bool:
        return bool(data) and len(data) > len(zlib.compress(data, 1)) * _MAX_ENTRY_RATIO

    def add(self, name: str, data: bytes) -> None:
        info = zipfile.ZipInfo(name, date_time=_FIXED_TIMESTAMP)
        info.compress_type = zipfile.ZIP_STORED if self._too_compressible(data) else zipfile.ZIP_DEFLATED
        info.external_attr = 0o644 << 16
        self._archive.writestr(info, data)

    def finish(self) -> bytes:
        self._archive.close()
        return self._buffer.getvalue()


def pack_zip(entries: list[tuple[str, bytes]]) -> bytes:
    """A deterministic ZIP: sorted names, fixed timestamps, deflate, contents at the ZIP root."""
    packer = ZipPacker()
    for name, data in sorted(entries, key=lambda entry: entry[0]):
        packer.add(name, data)
    return packer.finish()
