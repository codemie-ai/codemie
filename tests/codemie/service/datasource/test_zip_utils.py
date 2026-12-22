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


"""Tests for the ZIP entry-name check and the stream pre-pass in zip_utils."""

import io
import zipfile
from unittest.mock import patch

import pytest

from codemie.service.datasource.zip_utils import (
    UnsupportedEntry,
    ZipExtractionError,
    expand_zip_file,
    is_zip_filename,
    unsupported_entries,
    unsupported_entries_error,
    unsupported_entries_in_stream,
)


def _make_zip(*entries: tuple[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in entries:
            zf.writestr(name, content)
    return buf.getvalue()


class TestIsZipFilename:
    @pytest.mark.parametrize("name", ["a.zip", "A.ZIP", "zip", "dir.v2/a.Zip"])
    def test_true(self, name):
        assert is_zip_filename(name) is True

    @pytest.mark.parametrize("name", ["a.zip.txt", "a.pdf", "", None])
    def test_false(self, name):
        assert is_zip_filename(name) is False


class TestNestedZipWarning:
    def test_warning_logs_escaped_name_and_entry_is_still_skipped(self):
        zip_bytes = _make_zip(("a\nb\\inner.zip", b"x"), ("doc.txt", b"text"))

        with patch("codemie.service.datasource.zip_utils.logger") as mock_logger:
            result = expand_zip_file(zip_bytes)

        assert result == [("doc.txt", b"text")]
        mock_logger.warning.assert_called_once_with("Skipping nested ZIP in archive: a\\x0ab\\\\inner.zip")


class TestDuplicateFilenameWarning:
    def test_warning_logs_escaped_name_and_first_entry_wins(self):
        zip_bytes = _make_zip(("a/dup.txt", b"first"), ("b\nx\\dup.txt", b"second"))

        with patch("codemie.service.datasource.zip_utils.logger") as mock_logger:
            result = expand_zip_file(zip_bytes)

        assert result == [("dup.txt", b"first")]
        mock_logger.warning.assert_called_once_with("Skipping duplicate filename in ZIP: b\\x0ax\\\\dup.txt")


def _infos(*names: str) -> list[zipfile.ZipInfo]:
    return [zipfile.ZipInfo(name) for name in names]


class TestUnsupportedEntries:
    def test_nested_path_is_reported_raw(self):
        assert unsupported_entries(_infos("a/clip.mp4")) == [("a/clip.mp4", "mp4")]

    def test_capital_letters_are_reported_with_lowercase_extension(self):
        assert unsupported_entries(_infos("CLIP.MP4")) == [("CLIP.MP4", "mp4")]

    def test_backslash_path_is_reported_raw(self):
        assert unsupported_entries(_infos("subdir\\clip.mp4", "a/b\\c.mp4")) == [
            ("subdir\\clip.mp4", "mp4"),
            ("a/b\\c.mp4", "mp4"),
        ]

    def test_extension_test_runs_on_the_flat_name(self):
        # Stored today as ".mp4" and "file": neither has an excluded extension.
        assert unsupported_entries(_infos("a\\.mp4", "dir.mp4\\file")) == []

    def test_same_basename_in_different_directories_is_listed_twice(self):
        assert unsupported_entries(_infos("a/", "a/clip.mp4", "b/", "b/clip.mp4")) == [
            ("a/clip.mp4", "mp4"),
            ("b/clip.mp4", "mp4"),
        ]

    def test_same_raw_path_twice_is_listed_once(self):
        assert unsupported_entries(_infos("a/clip.mp4", "a/clip.mp4")) == [("a/clip.mp4", "mp4")]

    def test_structural_skips_are_never_reported(self):
        names = ("dir.mp4/", "._x.mp4", "__MACOSX/._x.mp4", "nested.mp4.zip", "a/nested.zip", "", ".", "..")
        assert unsupported_entries(_infos(*names)) == []

    def test_ds_store_passes_and_macosx_entry_is_rejected(self):
        assert unsupported_entries(_infos(".DS_Store", "__MACOSX/clip.mp4")) == [("__MACOSX/clip.mp4", "mp4")]

    def test_archive_order_is_kept(self):
        assert unsupported_entries(_infos("z.mp4", "a.mp4")) == [("z.mp4", "mp4"), ("a.mp4", "mp4")]


def _entries(count: int, archive: str | None = "videos.zip", ext: str = "mp4") -> list[UnsupportedEntry]:
    return [UnsupportedEntry(archive, f"d{i}/clip.{ext}", ext) for i in range(count)]


class TestUnsupportedEntriesError:
    def test_error_shape(self):
        err = unsupported_entries_error([UnsupportedEntry("videos.zip", "a/clip.mp4", "mp4")])

        assert isinstance(err, ZipExtractionError)
        assert isinstance(err.detail, str)
        assert err.detail == (
            "Files with extension .mp4 are not supported and cannot be indexed: videos.zip: a/clip.mp4."
        )
        assert "unsupported" in str(err).lower()
        assert "a/clip.mp4" not in err.help_text
        assert "a/clip.mp4" not in str(err)

    def test_bare_path_without_archive(self):
        err = unsupported_entries_error([UnsupportedEntry(None, "a/clip.mp4", "mp4")])

        assert err.detail.endswith("indexed: a/clip.mp4.")

    def test_same_path_in_two_archives_and_same_archive_name_twice_are_listed_separately(self):
        err = unsupported_entries_error(
            [
                UnsupportedEntry("videos.zip", "a/clip.mp4", "mp4"),
                UnsupportedEntry("other.zip", "a/clip.mp4", "mp4"),
                UnsupportedEntry("videos.zip", "a/clip.mp4", "mp4"),
            ]
        )

        assert err.detail.endswith("indexed: videos.zip: a/clip.mp4, other.zip: a/clip.mp4, videos.zip: a/clip.mp4.")

    def test_every_offender_is_listed_by_name(self):
        entries = [UnsupportedEntry("videos.zip", f"d{i}/clip.mp4", "mp4") for i in range(25)]

        err = unsupported_entries_error(entries)

        assert all(f"videos.zip: d{i}/clip.mp4" in err.detail for i in range(25))
        assert "more" not in err.detail

    def test_archive_and_path_are_escaped(self):
        err = unsupported_entries_error([UnsupportedEntry("v\nid.zip", "a\r/b\\c\x00.mp4", "mp4")])

        assert "v\\x0aid.zip: a\\x0d/b\\\\c\\x00.mp4" in err.detail
        assert all(ch not in err.detail for ch in "\n\r\x00")

    def test_very_long_name_is_listed_in_full(self):
        path = "d/" + "x" * 70000 + ".mp4"

        err = unsupported_entries_error([UnsupportedEntry("v.zip", path, "mp4")])

        assert f"v.zip: {path}." in err.detail


MP4_ONLY = [("a/clip.mp4", "mp4")]


class TestExpandZipFileNameCheck:
    def test_bare_path_without_archive_name(self):
        with pytest.raises(ZipExtractionError) as exc_info:
            expand_zip_file(_make_zip(("doc.txt", b"t"), ("a/clip.mp4", b"v")))

        assert exc_info.value.detail.endswith("indexed: a/clip.mp4.")

    def test_archive_name_prefixes_the_path(self):
        with pytest.raises(ZipExtractionError) as exc_info:
            expand_zip_file(_make_zip(("a/clip.mp4", b"v")), archive_name="videos.zip")

        assert exc_info.value.detail.endswith("indexed: videos.zip: a/clip.mp4.")

    def test_entry_count_error_wins_over_offender(self):
        names = [f"d{i}/" for i in range(10000)] + ["a/clip.mp4"]

        with pytest.raises(ZipExtractionError) as exc_info:
            expand_zip_file(_make_zip(*[(n, b"") for n in names]))

        assert str(exc_info.value) == "ZIP archive contains too many entries"

    def test_offender_error_wins_over_file_count_error(self):
        entries = [(f"f{i}.txt", b"") for i in range(1000)] + [("a/clip.mp4", b"")]

        with pytest.raises(ZipExtractionError) as exc_info:
            expand_zip_file(_make_zip(*entries))

        assert str(exc_info.value) == "ZIP archive contains unsupported files"

    def test_size_error_is_kept_for_archive_without_offender(self):
        with patch("codemie.service.datasource.zip_utils._ZIP_MAX_UNCOMPRESSED_BYTES", 10):
            with pytest.raises(ZipExtractionError) as exc_info:
                expand_zip_file(_make_zip(("big.txt", b"x" * 100)))

        assert str(exc_info.value) == "ZIP archive too large"


class _CountingBytesIO(io.BytesIO):
    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.bytes_read = 0

    def read(self, size=-1):
        chunk = super().read(size)
        self.bytes_read += len(chunk)
        return chunk


class _FaultyStream(io.BytesIO):
    """BytesIO whose ``read`` and/or ``seek(0)`` can be made to fail."""

    def __init__(self, data: bytes, read_error: Exception | None = None, seek_error: Exception | None = None) -> None:
        super().__init__(data)
        self._read_error = read_error
        self._seek_error = seek_error

    def read(self, size=-1):
        if self._read_error is not None:
            raise self._read_error
        return super().read(size)

    def seek(self, offset, whence=0):
        if self._seek_error is not None and offset == 0 and whence == 0:
            raise self._seek_error
        return super().seek(offset, whence)


class TestUnsupportedEntriesInStream:
    def test_returns_offenders_and_rewinds(self):
        stream = io.BytesIO(_make_zip(("doc.txt", b"t"), ("a/clip.mp4", b"v")))

        assert unsupported_entries_in_stream(stream) == MP4_ONLY
        assert stream.tell() == 0

    def test_garbage_bytes_give_empty_and_rewind(self):
        stream = io.BytesIO(b"not a zip at all" * 10)

        assert unsupported_entries_in_stream(stream) == []
        assert stream.tell() == 0

    def test_over_cap_archive_raises_and_rewinds(self):
        names = [f"d{i}/" for i in range(10000)] + ["a/clip.mp4"]
        stream = io.BytesIO(_make_zip(*[(n, b"") for n in names]))

        with pytest.raises(ZipExtractionError, match="too many entries"):
            unsupported_entries_in_stream(stream)
        assert stream.tell() == 0

    def test_read_oserror_gives_empty(self):
        stream = _FaultyStream(_make_zip(("a/clip.mp4", b"v")), read_error=OSError("disk"))

        assert unsupported_entries_in_stream(stream) == []
        assert stream.tell() == 0

    def test_closed_stream_propagates_seek_error(self):
        stream = io.BytesIO(_make_zip(("a/clip.mp4", b"v")))
        stream.close()

        with pytest.raises(ValueError, match="closed file"):
            unsupported_entries_in_stream(stream)

    def test_failing_seek_propagates_raw_oserror(self):
        stream = _FaultyStream(_make_zip(("a/clip.mp4", b"v")), seek_error=OSError("cannot rewind"))

        with pytest.raises(OSError, match="cannot rewind") as exc_info:
            unsupported_entries_in_stream(stream)

        assert not isinstance(exc_info.value, ZipExtractionError)

    def test_failing_seek_replaces_unlisted_primary_error_and_keeps_it_as_context(self):
        stream = _FaultyStream(
            _make_zip(("a/clip.mp4", b"v")),
            read_error=RuntimeError("boom"),
            seek_error=OSError("cannot rewind"),
        )

        with pytest.raises(OSError, match="cannot rewind") as exc_info:
            unsupported_entries_in_stream(stream)

        assert isinstance(exc_info.value.__context__, RuntimeError)

    @pytest.mark.parametrize("error", [ValueError("bug"), OSError("bug")])
    def test_error_raised_by_the_name_check_propagates_and_stream_is_rewound(self, error):
        stream = io.BytesIO(_make_zip(("a/clip.mp4", b"v")))

        with patch("codemie.service.datasource.zip_utils.unsupported_entries", side_effect=error):
            with pytest.raises(type(error), match="bug"):
                unsupported_entries_in_stream(stream)

        assert stream.tell() == 0

    def test_entry_payload_is_not_read(self):
        stream = _CountingBytesIO(_make_zip(("a/clip.mp4", b"x" * 5 * 1024 * 1024)))

        assert unsupported_entries_in_stream(stream) == MP4_ONLY
        assert stream.bytes_read < 1024 * 1024
