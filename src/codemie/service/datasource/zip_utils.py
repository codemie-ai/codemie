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

"""ZIP archive extraction utilities for file datasource uploads."""

from __future__ import annotations

import io
import os
import struct
import zipfile
import zlib
from collections.abc import Iterable, Sequence
from typing import BinaryIO, NamedTuple

from codemie.configs import logger
from codemie.rest_api.models.index import (
    IndexKnowledgeBaseFileTypes,
    excluded_extensions_message,
    excluded_filenames,
)
from codemie.service.datasource.zip_entry_text import escape_for_display

_ZIP_MAX_UNCOMPRESSED_BYTES = 500 * 1024 * 1024
_ZIP_MAX_FILE_COUNT = 1000
_ZIP_MAX_ENTRY_COUNT = 10 * _ZIP_MAX_FILE_COUNT


class ZipExtractionError(ValueError):
    """Raised when a ZIP archive cannot be extracted due to a content or size problem."""

    def __init__(self, message: str, detail: str = "", help_text: str = "") -> None:
        super().__init__(message)
        self.detail = detail
        self.help_text = help_text


def _read_zip_entry(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    current_total: int,
) -> tuple[bytes, int]:
    chunks: list[bytes] = []
    try:
        with zf.open(info) as entry:
            while True:
                chunk = entry.read(65536)
                if not chunk:
                    break
                current_total += len(chunk)
                if current_total > _ZIP_MAX_UNCOMPRESSED_BYTES:
                    raise ZipExtractionError(
                        message="ZIP archive too large",
                        detail=(
                            f"Uncompressed content exceeds the {_ZIP_MAX_UNCOMPRESSED_BYTES // (1024 * 1024)} MB limit."
                        ),
                        help_text="Upload a smaller archive or split the content into multiple files.",
                    )
                chunks.append(chunk)
    except ZipExtractionError:
        raise
    except (RuntimeError, zlib.error, struct.error) as exc:
        raise ZipExtractionError(
            message=f"Cannot read entry '{info.filename}' from ZIP",
            detail=str(exc),
            help_text="The entry may be encrypted, corrupted, or use an unsupported compression method.",
        ) from exc
    return b"".join(chunks), current_total


def is_zip_filename(name: str | None) -> bool:
    """True when the upload file name ends in ``.zip`` (the whole name when it has no dot)."""
    return name is not None and name.split(".")[-1].lower() == IndexKnowledgeBaseFileTypes.ZIP.value


def _entry_flat_name(info: zipfile.ZipInfo, *, warn_nested: bool = False) -> str | None:
    """Flat name the worker would store for an entry, or None when a structural skip applies.

    Structural skips: directories, empty/``.``/``..`` names, Apple Double ``._*`` files and nested ZIPs.
    Duplicate-name skipping and the file-count guard are not structural and stay with the caller.
    """
    if info.is_dir():
        return None
    normalised = info.filename.replace("\\", "/")  # normalise Windows backslash separators
    flat_name = os.path.basename(normalised)
    if not flat_name or flat_name in (".", ".."):
        return None
    if flat_name.startswith("._"):  # Apple Double resource forks — metadata, not content
        return None
    if os.path.splitext(flat_name)[1].lstrip(".").lower() == IndexKnowledgeBaseFileTypes.ZIP.value:
        if warn_nested:
            logger.warning(f"Skipping nested ZIP in archive: {escape_for_display(info.filename)}")
        return None
    return flat_name


class UnsupportedEntry(NamedTuple):
    """An in-archive path with an excluded extension; ``archive`` is the upload file name, if known."""

    archive: str | None
    path: str
    ext: str


def unsupported_entries(infos: Iterable[zipfile.ZipInfo]) -> list[tuple[str, str]]:
    """``(raw path, extension)`` of every entry whose stored name has an excluded extension.

    The extension test runs on the flat name the worker would store; the path stays raw. Structural skips
    apply, the duplicate-basename skip does not, and a raw path repeated in one archive counts once.
    Archive order is kept. Reads names only, never entry content.
    """
    found: list[tuple[str, str]] = []
    seen_paths: set[str] = set()
    for info in infos:
        flat_name = _entry_flat_name(info)
        if flat_name is None or info.filename in seen_paths:
            continue
        hits = excluded_filenames([flat_name])
        if hits:
            seen_paths.add(info.filename)
            found.append((info.filename, hits[0][1]))
    return found


def unsupported_entries_error(entries: Sequence[UnsupportedEntry]) -> ZipExtractionError:
    """The one error for archives holding unsupported entries; ``detail`` is a single escaped string."""

    def label(entry: UnsupportedEntry) -> str:
        path = escape_for_display(entry.path)
        return path if entry.archive is None else f"{escape_for_display(entry.archive)}: {path}"

    detail = excluded_extensions_message([(label(entry), entry.ext) for entry in entries])
    return ZipExtractionError(
        message="ZIP archive contains unsupported files",
        detail=detail,
        help_text="Remove the unsupported files from the archive and upload it again.",
    )


def _check_entry_count(infos: Sequence[zipfile.ZipInfo]) -> None:
    if len(infos) > _ZIP_MAX_ENTRY_COUNT:
        raise ZipExtractionError(
            message="ZIP archive contains too many entries",
            detail=f"Archives are limited to {_ZIP_MAX_ENTRY_COUNT} total entries.",
            help_text="Reduce the number of files and directories in the archive.",
        )


def unsupported_entries_in_stream(stream: BinaryIO) -> list[tuple[str, str]]:
    """Offenders of an uploaded ZIP read from its central directory only, no entry content.

    Returns ``[]`` for invalid or unreadable content so the worker raises its usual error. An archive
    over the entry cap raises ``ZipExtractionError`` here, so the request is rejected before any write.
    The stream is rewound to the start afterwards. A rewind failure is not caught: the worker would
    read from the wrong offset, so it propagates as the server-side fault it is.
    """
    try:
        try:
            with zipfile.ZipFile(stream) as zf:
                infos = zf.infolist()
        except (zipfile.BadZipFile, OSError, ValueError, EOFError, struct.error):
            return []
        _check_entry_count(infos)
        return unsupported_entries(infos)
    finally:
        stream.seek(0)


def expand_zip_file(zip_bytes: bytes, archive_name: str | None = None) -> list[tuple[str, bytes]]:
    """Extract all files from a ZIP archive, returning (filename, content) pairs.

    Raises ZipExtractionError for invalid, oversized, too-many-files archives and archives holding
    entries with an unsupported extension (listed under ``archive_name`` when given).
    Skips directories, nested ZIPs, Apple Double resource forks, and duplicate filenames.
    """
    result: list[tuple[str, bytes]] = []
    seen_names: set[str] = set()
    total_size = 0

    try:
        zf_ctx = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile as exc:
        raise ZipExtractionError(
            message="Invalid ZIP archive",
            detail="The uploaded file could not be opened as a ZIP archive.",
            help_text="Ensure the file is a valid ZIP archive and try again.",
        ) from exc

    with zf_ctx as zf:
        all_entries = zf.infolist()
        _check_entry_count(all_entries)
        offenders = unsupported_entries(all_entries)
        if offenders:
            raise unsupported_entries_error([UnsupportedEntry(archive_name, path, ext) for path, ext in offenders])
        for info in all_entries:
            flat_name = _entry_flat_name(info, warn_nested=True)
            if flat_name is None:
                continue
            if flat_name in seen_names:
                logger.warning(f"Skipping duplicate filename in ZIP: {escape_for_display(info.filename)}")
                continue
            if len(result) >= _ZIP_MAX_FILE_COUNT:
                raise ZipExtractionError(
                    message="ZIP archive contains too many files",
                    detail=f"Archives are limited to {_ZIP_MAX_FILE_COUNT} files.",
                    help_text="Split the archive into smaller batches and upload separately.",
                )
            # Read in chunks to track actual decompressed bytes; info.file_size is metadata and
            # can be set to 0 by a crafted archive to bypass the size guard (zip bomb).
            file_content, total_size = _read_zip_entry(zf, info, total_size)
            seen_names.add(flat_name)
            result.append((flat_name, file_content))

    return result
