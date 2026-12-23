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

import pytest

from codemie_tools.base.stored_file_types import STORED_FILE_TYPES, lookup, validate_stored_filename
from codemie_tools.data_management.code_executor.reserved_paths import RUNTIME_SDK_FILE_NAME

XLSB_MIME = "application/vnd.ms-excel.sheet.binary.macroEnabled.12"


@pytest.mark.parametrize(
    "filename, mime, zip_based",
    [
        ("a.pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation", True),
        ("a.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", True),
        ("A.XLSX", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", True),
        ("a.xlsb", XLSB_MIME, True),
        ("a.pdf", "application/pdf", False),
        ("a.csv", "text/csv", False),
    ],
)
def test_lookup_known_extensions(filename, mime, zip_based):
    result = lookup(filename)
    assert result is not None
    assert result.mime == mime
    assert result.zip_based is zip_based


@pytest.mark.parametrize("filename", ["a.xls", "a.exe", "a.md", "noext", ""])
def test_lookup_unsupported_returns_none(filename):
    assert lookup(filename) is None


def test_table_has_six_extensions():
    assert set(STORED_FILE_TYPES) == {"pptx", "docx", "xlsx", "xlsb", "pdf", "csv"}


@pytest.mark.parametrize("name", ["report.xlsx", "my file (1).pdf", "данные.csv"])
def test_validate_accepts_plain_names(name):
    validate_stored_filename(name)


@pytest.mark.parametrize(
    "name",
    ["a/b", r"a\b", "..", ".", "", "a\x00b.pdf", "a\nb.pdf", "x" * 256, RUNTIME_SDK_FILE_NAME, " a.pdf"],
)
def test_validate_rejects_unsafe_names(name):
    with pytest.raises(ValueError):
        validate_stored_filename(name)


def _zip(entries: dict[str, bytes], forged_size: int | None = None) -> bytes:
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
        if forged_size is not None:
            for info in archive.infolist():
                info.file_size = forged_size
    return buffer.getvalue()


def test_zip_within_ceiling_passes_and_over_ceiling_is_too_large():
    from codemie_tools.base.stored_file_types import ZipTooLarge, check_zip_uncompressed

    body = _zip({"a.xml": b"0" * 5000, "b.xml": b"1" * 5000})
    check_zip_uncompressed(body, 10_000)
    with pytest.raises(ZipTooLarge):
        check_zip_uncompressed(body, 9_999)
    check_zip_uncompressed(body, 0)  # <= 0 means no ceiling


def test_zip_with_forged_directory_sizes_is_not_accepted():
    import zipfile

    from codemie_tools.base.stored_file_types import check_zip_uncompressed

    body = _zip({"a.xml": b"0" * 200_000}, forged_size=10)
    with pytest.raises((zipfile.BadZipFile, ValueError)):
        check_zip_uncompressed(body, 1_000)


def test_filename_and_path_rules_share_one_forbidden_character_rule():
    from codemie.service.file_service import workspace_path_rules
    from codemie_tools.base import stored_file_types

    assert workspace_path_rules.is_forbidden_name_char is stored_file_types.is_forbidden_name_char
    assert stored_file_types.is_forbidden_name_char(chr(0x2028))
    assert stored_file_types.is_forbidden_name_char("\x00")
    assert not stored_file_types.is_forbidden_name_char("\u200d")


def _zip_with(method: int, data: bytes = b"0" * 5000) -> bytes:
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", method) as archive:
        archive.writestr("a.xml", data)
    return buffer.getvalue()


@pytest.mark.parametrize("method_name", ["ZIP_BZIP2", "ZIP_LZMA"])
@pytest.mark.parametrize("ceiling", [10_000, 0])
def test_zip_with_unbounded_decoder_method_is_refused_before_it_is_read(method_name, ceiling):
    import zipfile
    from unittest.mock import patch

    from codemie_tools.base.stored_file_types import check_zip_uncompressed

    body = _zip_with(getattr(zipfile, method_name))
    with patch.object(zipfile.ZipFile, "open") as opened:
        with pytest.raises(zipfile.BadZipFile):
            check_zip_uncompressed(body, ceiling)
    opened.assert_not_called()


def test_stored_and_deflated_members_are_accepted_and_counted():
    import zipfile

    from codemie_tools.base.stored_file_types import ZipTooLarge, check_zip_uncompressed

    for method in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        body = _zip_with(method, b"0" * 20_000)
        check_zip_uncompressed(body, 20_000)
        with pytest.raises(ZipTooLarge):
            check_zip_uncompressed(body, 19_999)


def test_oversized_deflate_bomb_stops_at_the_ceiling():
    from codemie_tools.base.stored_file_types import ZipTooLarge, check_zip_uncompressed

    body = _zip_with(8, b"\0" * 50_000_000)
    with pytest.raises(ZipTooLarge):
        check_zip_uncompressed(body, 1_000_000)
