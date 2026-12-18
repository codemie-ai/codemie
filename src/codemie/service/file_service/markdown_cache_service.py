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

from codemie_tools.base.file_object import FileObject
from codemie_tools.file_analysis.csv.tools import is_csv_file
from codemie_tools.file_analysis.workers.markdown_workers import convert_file_to_markdown

from codemie.configs.logger import logger
from codemie.repository.repository_factory import FileRepositoryFactory
from codemie.service.file_service.shared_file_text import SharedFileText

_CACHE_SUFFIX = "-md-cache.md"
_CACHE_MIME_TYPE = "text/markdown"
_CACHE_ENCODING = "utf-8"
# The read uses a non-text mime type so that every backend returns bytes (the filesystem opens 'rb', GCP decodes
# only for text/*). The service then decodes once, strictly. The write keeps _CACHE_MIME_TYPE.
_CACHE_READ_MIME_TYPE = "application/octet-stream"

# These tools never read preconverted_content — CSVTool uses pandas (see is_csv_file), EmailAnalysisTool its own parser.
_SKIP_PRECONVERT_MIME_TYPES: frozenset[str] = frozenset(
    {
        "message/rfc822",
        "application/vnd.ms-outlook",
    }
)
_SKIP_PRECONVERT_EXTENSIONS: tuple[str, ...] = (".eml", ".msg")


class MarkdownCacheService:
    def get_preconverted(self, file_objects: list[FileObject], shared: SharedFileText | None = None) -> dict[str, str]:
        """Return {filename: markdown_text} for all files, reading from cache where available.

        Callers are expected to provide files that share a single owner (i.e. all fo.owner values
        are equal). The dict is keyed by filename only, so two entries with the same name but
        different owners would silently collide — the second would overwrite the first.

        With a shared holder, each file is read or converted once for all callers of that holder.
        """
        repo = FileRepositoryFactory().get_current_repository()
        return {
            fo.name: self.get_or_convert(fo, repo=repo, shared=shared)
            for fo in file_objects
            if not self._skip_preconvert(fo)
        }

    @staticmethod
    def _skip_preconvert(fo: FileObject) -> bool:
        if is_csv_file(fo):
            return True
        if fo.mime_type in _SKIP_PRECONVERT_MIME_TYPES:
            return True
        name_lower = fo.name.lower()
        return any(name_lower.endswith(ext) for ext in _SKIP_PRECONVERT_EXTENSIONS)

    def get_or_convert(self, file_obj: FileObject, repo=None, shared: SharedFileText | None = None) -> str:
        """Check storage for cached markdown; compute and store on miss.

        With a shared holder, concurrent callers of the same (owner, name) wait for one result.
        A failed conversion returns a placeholder, which is not written to the cache but is kept in the holder.
        """
        if repo is None:
            repo = FileRepositoryFactory().get_current_repository()
        if shared is None:
            return self._get_or_convert_uncached(file_obj, repo)
        return shared.get_or_compute(
            (file_obj.owner, file_obj.name), lambda: self._get_or_convert_uncached(file_obj, repo)
        )

    def _get_or_convert_uncached(self, file_obj: FileObject, repo) -> str:
        """Return the cached text or convert. A failed conversion returns a placeholder and writes nothing."""
        cache_name = f"{file_obj.name}{_CACHE_SUFFIX}"

        logger.debug("MarkdownCache: reading cache %s/%s", file_obj.owner, cache_name)
        try:
            cached = repo.read_file(file_name=cache_name, owner=file_obj.owner, mime_type=_CACHE_READ_MIME_TYPE)
            if cached and cached.content:
                logger.debug("MarkdownCache: hit for %s/%s", file_obj.owner, file_obj.name)
                # The cache is always written as UTF-8, so decode it strictly instead of guessing with chardet.
                # A UnicodeDecodeError is caught below and treated as a miss.
                content = cached.content
                return content if isinstance(content, str) else content.decode(_CACHE_ENCODING)
        except Exception:
            logger.debug(
                "MarkdownCache: read error for %s/%s, treating as miss", file_obj.owner, cache_name, exc_info=True
            )

        logger.debug("MarkdownCache: miss for %s/%s, converting", file_obj.owner, file_obj.name)
        raw_bytes = file_obj.bytes_content()
        try:
            markdown = convert_file_to_markdown(raw_bytes, file_obj.name)
        except Exception as e:
            logger.warning(
                "MarkdownCache: conversion failed for %s/%s (%s, %d bytes): %s",
                file_obj.owner,
                file_obj.name,
                file_obj.mime_type,
                len(raw_bytes or b""),
                e,
            )
            return f"[Conversion failed for {file_obj.name}: {type(e).__name__}]"

        try:
            repo.write_file(
                name=cache_name,
                mime_type=_CACHE_MIME_TYPE,
                owner=file_obj.owner,
                content=markdown.encode(_CACHE_ENCODING),
            )
            logger.debug("MarkdownCache: wrote cache %s/%s", file_obj.owner, cache_name)
        except Exception as e:
            logger.warning("Failed to write markdown cache for %s/%s: %s", file_obj.owner, file_obj.name, e)

        return markdown

    def invalidate(self, owner: str, filename: str, repo=None) -> None:
        """Write empty bytes to cache file to signal a miss on next read."""
        cache_name = f"{filename}{_CACHE_SUFFIX}"
        if repo is None:
            repo = FileRepositoryFactory().get_current_repository()
        logger.debug("MarkdownCache: invalidating %s/%s", owner, cache_name)
        try:
            repo.write_file(name=cache_name, mime_type=_CACHE_MIME_TYPE, owner=owner, content=b"")
            logger.debug("MarkdownCache: invalidated %s/%s", owner, cache_name)
        except Exception as e:
            logger.warning("Failed to invalidate markdown cache for %s/%s: %s", owner, filename, e)
