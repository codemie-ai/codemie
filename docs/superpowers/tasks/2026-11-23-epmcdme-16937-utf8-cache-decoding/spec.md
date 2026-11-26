# EPMCDME-16937: Read the UTF-8 Markdown cache with its known encoding

## Context

CodeMie writes each Markdown cache as explicit UTF-8 bytes (`src/codemie/service/file_service/markdown_cache_service.py:86-91`). On a cache hit, `get_or_convert` calls `cached.string_content()` (line 64). When the storage repository returns `bytes` (AWS and Azure, `aws_file_repository.py:48-59`, `azure_file_repository.py:64-72`), `FileObject.to_string_content` runs chardet (`src/codemie_tools/base/file_object.py:125-145`). chardet can pick a wrong encoding and change non-ASCII text without an error. The ticket reports `café` becoming `caf√©` (MacRoman). This claim is not verified in the analysis; the fix does not depend on it.

On the default filesystem backend, `FileSystemRepository.read_file` opens text files with the process locale encoding (`file_system_repository.py:98-100`). It can misread the UTF-8 cache on a non-UTF-8 host. GCP decodes text as UTF-8 by default (`gcp_file_repository.py:58-66`).

Every parent agent and subagent reads the cache through `ToolkitService.add_file_tools` (`toolkit_service.py:1396`), so one defect reaches all of them.

## Goal

A cache that CodeMie wrote keeps its exact text when it is read back, on every storage backend, with no statistical encoding guess.

## Behavior

1. The cache read decodes the cached content as strict UTF-8 inside `MarkdownCacheService.get_or_convert`. It does not call `string_content()` or `to_string_content()`.
2. If `read_file` returns `str`, the service uses it unchanged. If it returns `bytes`, the service decodes them with strict UTF-8.
3. If the bytes are not valid UTF-8, the read counts as a cache miss. The existing flow then converts the file again and re-writes the cache (`markdown_cache_service.py:65-96`). No replacement characters enter the result.
4. The cache-hit rule stays: `cached and cached.content`. Empty content, written by `invalidate()`, is still a miss.
5. The cache read passes a non-text mime type (`application/octet-stream`, constant `_CACHE_READ_MIME_TYPE`) to `read_file`, so every backend returns `bytes`: the filesystem opens the file in `'rb'` mode, GCP decodes only for `text/*`, and AWS and Azure always return `bytes`. The write keeps `text/markdown`. No `read_file` signature changes, and no repository file changes. The cache encoding is one constant, `_CACHE_ENCODING = "utf-8"`.
6. `FileObject.to_string_content` and `string_content` do not change.

## Acceptance criteria

- AC1: A valid UTF-8 cache with non-ASCII text (for example the ticket fixture `"ASCII log line\n" * 10_000 + "café\n"`) returns the same text as direct UTF-8 decoding, when `read_file` returns `bytes`.
- AC2: The same holds when `read_file` returns `str`.
- AC3: The cache read path does not call chardet. A test fails if `chardet.detect` runs during a cache hit.
- AC4: On the filesystem backend, a real cache file with `café` and CRLF lines is read back as exactly the stored text, with the same result under a non-UTF-8 locale, because the read is binary.
- AC8: A damaged cache (invalid UTF-8) is a miss on the filesystem backend (real file) and on the GCP backend (patched client). The cache is converted again and re-written. GCP no longer serves backslash-escaped text as a hit.
- AC9: The cache read calls `read_file` with the non-text mime type `application/octet-stream`. A test asserts it.
- AC5: A cache with invalid UTF-8 bytes is a miss: the file is converted again and the cache is re-written.
- AC6: Parent agents and subagents get identical prepared content for the same cache. They share one read path in `get_preconverted`.
- AC7: Decoding of original uploads (csv tool, workspace script runner, markitdown fallback, `file_analysis/toolkit.py:169`) is unchanged.

## Non-goals

- NG1: No change to chardet use on original uploads (`csv/tools.py:165`, `workspace_script_runner.py:138`, `file_analysis_tool.py:146`, `file_analysis/toolkit.py:169`).
- NG2: No change to `FileObject.to_string_content` or `string_content`, and no new `encoding` parameter there.
- NG3: No memoisation of cache reads across agent and subagent builds. Each build still reads the cache.
- NG4: No change to the cache format, file name, mime type or `invalidate()`.
- NG5: No change to how AWS, Azure or GCP decode content.
- NG6: No removal of the `chardet` dependency.

## Decisions

- Strict UTF-8 decode inside the cache service over a new `encoding` parameter on `FileObject.string_content`: it leaves the shared decode path used by original uploads untouched.
- Invalid UTF-8 in the cache is a miss and a re-convert over decoding with `errors="replace"`: it follows the existing "any read error is a miss" rule and avoids silent corruption.
- Read the cache as bytes (non-text mime type on the read) and decode once in the service, over an optional `encoding` argument on `read_file` and its four implementations — user, after the architecture review of the built code (AR-1, Plan B). It makes the Goal true on all four backends, removes five signature edits, and avoids a second decode mechanism. This replaces the earlier decision to add `encoding` to `read_file`.
- The filesystem backend is covered by the same bytes read. No `FileSystemRepository` change. Other filesystem text reads keep the locale default.
- A `str` returned by `read_file` is still used as is. Under the bytes read, no real backend returns `str`; the branch only protects test doubles and future backends.

## Open risks

- The ticket's chardet-to-MacRoman result is not reproduced. The tests pin the behavior with real bytes instead.
- The read mime type (`application/octet-stream`) differs from the write mime type (`text/markdown`). The rule is implicit. A code comment names the reason, and a test asserts the mime type (AC9).
- GCP still decodes other text with `backslashreplace` (NG5). The cache read no longer goes through that path.
- The earlier known risk (CRLF turned into LF on the filesystem) no longer exists, because the read is binary.
- Cache objects written before this fix are plain UTF-8 bytes, so they need no repair. Not confirmed against production.

## Testing notes

Existing cache hit tests mock `string_content` (`tests/codemie/service/file_service/test_markdown_cache_service.py`), so they do not exercise decoding. New tests pass real `bytes` and `str` through `get_or_convert`, patch `chardet.detect` to fail, and cover the invalid UTF-8 miss. Two backend checks use the real read path: a filesystem test with a real file on `tmp_path` (valid text with CRLF, and a damaged file) and a GCP test with a patched client (valid and damaged object). Both go through `MarkdownCacheService.get_or_convert`.
