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

"""Document types that may be stored in a conversation workspace, and the rule for a stored file's name."""

from __future__ import annotations

import io
import unicodedata
import zipfile
import zlib
from typing import NamedTuple

from codemie_tools.data_management.code_executor.reserved_paths import is_reserved_path

MAX_STORED_FILENAME_LENGTH = 255
# Storage backends decode (GCP) or newline-normalize (filesystem) a text MIME on read; this MIME makes them return bytes.
RAW_READ_MIME = "application/octet-stream"
DEFAULT_MAX_UNCOMPRESSED_BYTES = 100 * 1024 * 1024
_LINE_SEPARATORS = {chr(0x2028), chr(0x2029)}
_ZIP_READ_CHUNK = 64 * 1024
# Office containers only use these; BZIP2/LZMA decoders can emit unbounded output for one read call.
_ALLOWED_ZIP_METHODS = {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}


class StoredFileType(NamedTuple):
    mime: str
    zip_based: bool


STORED_FILE_TYPES: dict[str, StoredFileType] = {
    "pptx": StoredFileType("application/vnd.openxmlformats-officedocument.presentationml.presentation", True),
    "docx": StoredFileType("application/vnd.openxmlformats-officedocument.wordprocessingml.document", True),
    "xlsx": StoredFileType("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", True),
    "xlsb": StoredFileType("application/vnd.ms-excel.sheet.binary.macroEnabled.12", True),
    "pdf": StoredFileType("application/pdf", False),
    "csv": StoredFileType("text/csv", False),
}


def lookup(filename: str) -> StoredFileType | None:
    """Type for the lowercased filename extension; the MIME sent with a file is neither required nor trusted."""
    if "." not in filename:
        return None
    return STORED_FILE_TYPES.get(filename.rsplit(".", 1)[1].lower())


def is_forbidden_name_char(ch: str) -> bool:
    """Control characters and line separators; format characters (ZWJ in emoji, RTL marks) are legitimate in names.

    The one rule for both a stored file's name and a workspace path (``workspace_path_rules`` uses it too).
    """
    return ch in _LINE_SEPARATORS or unicodedata.category(ch) == "Cc"


class ZipTooLarge(ValueError):
    """The decompressed content of a zip-based document exceeds the allowed ceiling."""


def check_zip_uncompressed(content: bytes, max_bytes: int) -> None:
    """Raise ``ZipTooLarge`` when the archive really decompresses to more than ``max_bytes``.

    Sizes in the zip directory are written by the archive's author, so they are not trusted: every entry is
    decompressed in chunks and the bytes actually produced are counted, stopping at the first byte over the ceiling.
    Members must be stored or deflated: any other compression method is refused before it is opened, because its
    decoder can allocate past the ceiling inside a single read. Raises ``zipfile.BadZipFile`` for an archive that
    cannot be read or uses another method. ``max_bytes <= 0`` means no ceiling.
    """
    total = 0
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            infos = archive.infolist()
            for info in infos:
                if not info.is_dir() and info.compress_type not in _ALLOWED_ZIP_METHODS:
                    raise zipfile.BadZipFile("unsupported zip compression method")
            for info in infos:
                if info.is_dir() or max_bytes <= 0:
                    continue
                with archive.open(info) as member:
                    while chunk := member.read(_ZIP_READ_CHUNK):
                        total += len(chunk)
                        if total > max_bytes:
                            raise ZipTooLarge("uncompressed content exceeds the allowed limit")
    except (zlib.error, EOFError, NotImplementedError) as e:
        raise zipfile.BadZipFile(str(e)) from e


def validate_stored_filename(name: str) -> None:
    """Raise ValueError unless ``name`` is a single safe path segment."""
    if not name or name in {".", ".."}:
        raise ValueError("filename must not be empty, '.' or '..'")
    if any(is_forbidden_name_char(ch) for ch in name):
        raise ValueError("filename must not contain control characters")
    if "/" in name or "\\" in name:
        raise ValueError("filename must not contain path separators")
    if name != name.strip():
        raise ValueError("filename must not start or end with whitespace")
    if len(name) > MAX_STORED_FILENAME_LENGTH:
        raise ValueError(f"filename is too long (max {MAX_STORED_FILENAME_LENGTH} characters)")
    if is_reserved_path(name):
        raise ValueError("filename is reserved by the script runtime")


def read_raw_bytes(file_repository, blob_name: str, blob_owner: str) -> bytes:
    """Bytes of a stored blob exactly as written: CRLF and legacy encodings (CSV) survive on every backend."""
    content = file_repository.read_file(file_name=blob_name, owner=blob_owner, mime_type=RAW_READ_MIME).content
    return content if isinstance(content, bytes) else str(content).encode("utf-8")
