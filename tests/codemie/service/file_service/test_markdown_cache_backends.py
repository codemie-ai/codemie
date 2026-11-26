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

"""MarkdownCacheService reads the cache as bytes and decodes it once, on real repositories."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from codemie_tools.base.file_object import FileObject

from codemie.configs import config
from codemie.repository.file_system_repository import FileSystemRepository
from codemie.repository.gcp_file_repository import GCPFileRepository
from codemie.service.file_service.markdown_cache_service import MarkdownCacheService

_SVC_PATH = "codemie.service.file_service.markdown_cache_service"
_CACHE_NAME = "report.pdf-md-cache.md"
_TEXT = "café\r\n"
_DAMAGED = b"caf\xe9 \xff\xfe broken"


@pytest.fixture
def file_obj() -> FileObject:
    return FileObject(name="report.pdf", content=b"%PDF-fake", mime_type="application/pdf", owner="user1")


@pytest.fixture
def convert():
    with patch(f"{_SVC_PATH}.convert_file_to_markdown", return_value="# Fresh") as mock_convert:
        yield mock_convert


class TestFileSystemBackend:
    @pytest.fixture
    def repo(self, tmp_path: Path):
        with patch.object(config, "FILES_STORAGE_DIR", str(tmp_path)):
            yield FileSystemRepository()

    def test_valid_cache_returns_exact_text_with_cr_kept(self, repo, file_obj, convert):
        repo.write_file(name=_CACHE_NAME, mime_type="text/markdown", owner="user1", content=_TEXT.encode("utf-8"))

        result = MarkdownCacheService().get_or_convert(file_obj, repo=repo)

        assert result == _TEXT
        convert.assert_not_called()

    def test_damaged_cache_is_a_miss_and_is_rewritten(self, repo, file_obj, convert):
        repo.write_file(name=_CACHE_NAME, mime_type="text/markdown", owner="user1", content=_DAMAGED)

        result = MarkdownCacheService().get_or_convert(file_obj, repo=repo)

        assert result == "# Fresh"
        convert.assert_called_once()
        assert repo.read_file(_CACHE_NAME, owner="user1", mime_type="application/octet-stream").content == b"# Fresh"


class TestGcpBackend:
    @pytest.fixture
    def repo_and_blob(self):
        with patch("codemie.repository.gcp_file_repository.storage") as mock_storage:
            mock_bucket = MagicMock()
            mock_blob = MagicMock()
            mock_storage.Client.return_value.lookup_bucket.return_value = mock_bucket
            mock_bucket.blob.return_value = mock_blob
            mock_blob.content_type = "text/markdown"
            yield GCPFileRepository(), mock_blob

    def test_valid_object_returns_exact_text(self, repo_and_blob, file_obj, convert):
        repo, blob = repo_and_blob
        blob.download_as_bytes.return_value = _TEXT.encode("utf-8")

        result = MarkdownCacheService().get_or_convert(file_obj, repo=repo)

        assert result == _TEXT
        convert.assert_not_called()

    def test_damaged_object_is_a_miss_and_is_rewritten(self, repo_and_blob, file_obj, convert):
        repo, blob = repo_and_blob
        blob.download_as_bytes.return_value = _DAMAGED

        result = MarkdownCacheService().get_or_convert(file_obj, repo=repo)

        assert result == "# Fresh"
        convert.assert_called_once()
        blob.upload_from_string.assert_called_once_with(b"# Fresh", content_type="text/markdown")
