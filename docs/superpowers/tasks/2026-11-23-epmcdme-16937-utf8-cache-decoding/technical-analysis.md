# Technical Research

**Task**: markdown cache encoding chardet file_object subagent
**Generated**: 2026-11-23
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-16937, Bug, "UTF-8 Markdown caches undergo redundant encoding detection during subagent preparation".

h2. Summary
CodeMie detects the encoding of its own UTF-8 Markdown caches again when preparing files for subagents, potentially corrupting text.

h2. Description
Uploaded files are converted to Unicode and cached using explicit UTF-8 serialization. On cache hits, `cached.string_content()` invokes the generic encoding detector rather than respecting the known cache encoding. Each subagent repeats this preparation.
An incorrect guess can silently change non-ASCII characters without raising a decoding error. Encoding detection on the original upload is separate and may be appropriate.
Verified environment: CodeMie 2.63.0, chardet 5.2.0. Other versions not checked.

h2. Preconditions
A CodeMie-generated UTF-8 Markdown cache contains non-ASCII text and is read during subagent preparation.

h2. Steps to Reproduce
1. Create synthetic text `"ASCII log line\n" * 10_000 + "café\n"` and encode it as UTF-8.
2. Read these bytes through the cached-file decoding path.
3. Compare the resulting text with direct UTF-8 decoding; repeat during multiple subagent builds.

h2. Expected Result
Prepared content retains its known UTF-8 interpretation and original characters, without unnecessary encoding inference.

h2. Actual Result
The detector runs again. With the verified synthetic fixture, chardet chooses MacRoman and changes café to caf√© without an exception.

h2. Affected Areas
Backend Markdown caching and file decoding: markdown_cache_service.py, file_object.py; subagent file preparation.

h2. Acceptance Criteria
* Valid UTF-8 caches preserve non-ASCII text when read by parent agents and subagents.
* Cache reads use the known encoding rather than statistical guessing.

---

## 2. Codebase Findings

### Existing Implementations

Purpose A: read a CodeMie-written UTF-8 Markdown cache back as text without guessing the encoding.
- Cache write: `src/codemie/service/file_service/markdown_cache_service.py:86-91` writes `markdown.encode("utf-8")` as `<name>-md-cache.md`, mime `text/markdown` (`_CACHE_SUFFIX` line 21, `_CACHE_MIME_TYPE` line 22).
- Cache read: `markdown_cache_service.py:61-64` calls `repo.read_file(..., mime_type="text/markdown")` and returns `cached.string_content()`. This is the call named in the ticket.
- `FileObject.string_content()` `src/codemie_tools/base/file_object.py:233-246` returns None for None content, else `to_string_content(self.content)`.
- `FileObject.to_string_content()` `file_object.py:125-145` (static): `str` input is returned unchanged. `bytes` input goes through `chardet.detect` (line 139). Fallback is UTF-8 when chardet returns no encoding. On `UnicodeDecodeError` it decodes UTF-8 with `errors='replace'`. There is no sample limit, no confidence check and no encoding parameter.
- Whether the detector runs depends on what `read_file` returns (the repository decides `bytes` or `str`):
  - `AWSFileRepository.read_file` `src/codemie/repository/aws_file_repository.py:48-59` returns raw `bytes` for every mime type, so the detector runs.
  - `AzureFileRepository.read_file` `src/codemie/repository/azure_file_repository.py:64-72` returns raw `bytes`, so the detector runs.
  - `GCPFileRepository.read_file` `src/codemie/repository/gcp_file_repository.py:51-72` decodes text mime types to `str` using the `charset` param (default utf-8, `backslashreplace`). `string_content()` then returns it unchanged, so no detector.
  - `FileSystemRepository.read_file` `src/codemie/repository/file_system_repository.py:75-108` opens text mime types in `'r'` mode with no `encoding=` argument, so it returns `str` decoded with the process locale. No detector.
  - Default `FILES_STORAGE_TYPE = 'filesystem'` (`src/codemie/configs/config.py:168`); options are filesystem, aws, azure, gcp.
- Cache-hit condition: `cached and cached.content` (line 62). Empty bytes, written by `invalidate()` (lines 98-108), mean a miss.
- Rules: any exception on read is swallowed and treated as a miss (lines 65-68), then the file is re-converted and the cache re-written.

Purpose B: prepare file content for parent agents and subagents.
- Sole caller of the cache: `ToolkitService.add_file_tools` `src/codemie/service/tools/toolkit_service.py:1365-1410`. It calls `MarkdownCacheService().get_preconverted(non_image_files)` (line 1396) and passes the result as `preconverted_content` to `FileAnalysisToolkit.get_toolkit` (lines 1398-1402).
- `add_file_tools` is called from `ToolkitService.get_tools` line 639. `AssistantService` builds each (sub)agent through that path (`assistant_service.py` lines 590-727, `is_subagent` param). So every agent and subagent re-reads the cache. Commit `f97c9a6dc` (EPMCDME-15952) builds subagent executors concurrently.
- `get_preconverted` (`markdown_cache_service.py:36-44`) skips csv, `message/rfc822`, `application/vnd.ms-outlook` and `.csv/.eml/.msg` files. It keys the dict by filename only.
- Consumers of the returned strings: `file_analysis_tool.py:157-158`, `xlsx/tools.py:298-299`, `pdf/tools.py:148`, `pptx/tools.py:120`, `docx/tools.py:205`, all through `config.preconverted_content` (`models.py:43`, `toolkit.py:65,124,152`).

Purpose C: decode original uploaded bytes (ticket says detection here is separate and may stay).
- `FileObject.to_string_content` is also used on original uploads by `file_analysis/csv/tools.py:165` (`string_content()`), `file_analysis/toolkit.py:169` (static call), `data_management/workspace/workspace_script_runner.py:138` and `file_analysis_tool.py:146` (`_fallback_decode_text_file`, only when markitdown conversion fails).

Other touched code:
- `src/codemie/rest_api/routers/files.py:324,370` call `MarkdownCacheService().invalidate` before upload writes. `files.py:317-326` writes the original file with `server_mime` from `mimetypes.guess_type`.
- `src/codemie/core/utils.py:606-664` (`build_unique_file_objects*`) loads the original files; it does not read the cache.
- `src/codemie/service/tools/tool_execution_service.py:531-536` builds `FileAnalysisToolkit` without `preconverted_content`. It does not read the cache.

### Decisions Already in the Code

- Cache is written as explicit UTF-8 bytes, `markdown_cache_service.py:90`. Cache read passes only a mime type, so the encoding is not passed on. No recorded reason found.
- `FileObject.to_string_content` has one decode policy (chardet, then UTF-8 fallback) for all bytes. It has no encoding parameter. No recorded reason found. `UTF_8 = "utf-8"` constant at `file_object.py:23`; `bytes_content()` (lines 214-231) encodes `str` as UTF-8 with `errors='replace'`.
- `FileObject` lives in package `codemie_tools` (`src/codemie_tools/base/`), a lower-level package that `codemie` imports. `chardet` is imported only there (`file_object.py:18`).
- Repositories differ in how they type text content (`bytes` vs `str`). `GCPFileRepository` is the only one that honours a charset (lines 61-69). Base class contract `base_file_repository.py:57-72` does not state the content type.
- Convention for strict UTF-8 decode elsewhere: `src/codemie/triggers/bindings/gitlab_webhook_security.py:68` (cited in `.ai-run/guides/development/security-patterns.md:36`).
- `chardet = "^5.2.0"` in `pyproject.toml:108`; locked at 5.2.0 in `poetry.lock`. Matches the ticket's verified version.

### Task Statements Checked Against the Code

- "Uploaded files are converted to Unicode and cached using explicit UTF-8 serialization": holds (`markdown_cache_service.py:73,90`).
- "On cache hits, `cached.string_content()` invokes the generic encoding detector": holds for AWS and Azure repos (return `bytes`; `file_object.py:139`). Contradicted for the filesystem and GCP repos, where `read_file` returns `str` and `to_string_content` returns it at `file_object.py:136-137`. The ticket does not name the storage type.
- "Each subagent repeats this preparation": holds (`toolkit_service.py:639,1396` per agent build; no memoisation across builds found).
- "chardet chooses MacRoman and changes café to caf√©": unverified in this run. The repo has no recorded sample. No tests mention chardet. The ticket's fixture could settle it. I did not execute it.
- "Encoding detection on the original upload is separate and may be appropriate": holds. The Purpose C callers use the same method (`to_string_content`) as the cache read, so the two uses share one function.
- Affected files named by the ticket (`markdown_cache_service.py`, `file_object.py`): exist as described.
- Ticket mentions `Cached.string_content()` used "by parent agents and subagents": holds; one path serves both.
- Ticket also names "subagent file preparation" as affected: no separate subagent file-preparation code found. The subagent path reuses `add_file_tools`.

### Consumers of Changed Contracts

Shared things the ticket touches: `FileObject.string_content()`, `FileObject.to_string_content()`, `MarkdownCacheService.get_or_convert`.
- `string_content()` consumers: `markdown_cache_service.py:64`, `file_analysis_tool.py:146`, `csv/tools.py:165`, `workspace_script_runner.py:138`.
- `to_string_content()` consumers: `file_object.py:246`, `file_analysis/toolkit.py:169`.
- `get_or_convert` / `get_preconverted` consumers: `toolkit_service.py:1396` only (`get_or_convert` is also called inside `get_preconverted`, line 44). No call from `tool_execution_service.py`.
- `invalidate` consumers: `files.py:324,370`.
- Other consumers of text-typed `read_file` output (not searched beyond the cache): not enumerated.
- Searched: `string_content`, `to_string_content`, `chardet`, `get_preconverted`, `get_or_convert`, `MarkdownCacheService`, `md-cache`, `preconverted` across `src` and `tests`.

### Architecture and Layers Affected
- Service layer: `codemie.service.file_service.markdown_cache_service`, `codemie.service.tools.toolkit_service`.
- Repository layer: `codemie.repository.{aws,azure,gcp,file_system}_file_repository`, `FileRepositoryFactory` (`repository_factory.py`).
- Shared tool-model layer: `codemie_tools.base.file_object`.
- Tool layer (consumers): `codemie_tools.file_analysis.*`.

### Integration Points
- `codemie` → `codemie_tools.base.file_object` and `codemie_tools.file_analysis.workers.markdown_workers.convert_file_to_markdown`.
- Storage: S3 (boto3), Azure Blob, GCS, local disk, chosen by `FILES_STORAGE_TYPE`.
- Third-party: `chardet` 5.2.0.

### Patterns and Conventions
- `.ai-run/guides/architecture/layered-architecture.md`: services orchestrate, repositories return domain objects.
- Services log with `logger.debug` and `exc_info`; non-fatal cache errors are swallowed (`markdown_cache_service.py:65-68,93-94`).
- Every source file carries the Apache licence header with copyright 2026.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/architecture/layered-architecture.md` (P0), `.ai-run/guides/data/repository-patterns.md`, `.ai-run/guides/development/security-patterns.md`. None describes cache encoding or `FileObject` decoding (grep for decode/encoding/chardet/utf found only the security-patterns line cited above).

### Architectural Decisions
- None found for the markdown cache format or encoding. Cache history: `dec5b13dd` EPMCDME-12627 (cache introduced), `723b3a002` EPMCDME-13779.

### Derived Conventions
- Text read from repositories is `str` or `bytes` depending on the backend; callers call `string_content()` and do not check the type.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/service/file_service/test_markdown_cache_service.py`: cache hit, miss, empty cache, write failure, invalidate, `get_preconverted`. The hit tests mock `read_file` to return a `MagicMock` whose `string_content` returns a canned `str`. No test passes real `bytes` through the read.
- `tests/codemie_tools/base/test_file_object.py`: MIME and URL tests, `bytes_content`. No test of `string_content` or `to_string_content`.
- `tests/codemie_tools/file_analysis/test_csv_tool.py`, `test_file_analysis.py` use `FileObject`.
- Tests that mention the cache or `string_content`: `tests/codemie/service/tools/test_toolkit_service*.py`, `test_assistant_service_conversation_file_tools.py`, `rest_api/routers/test_files.py`.
- No test mentions `chardet`.

### Testing Framework and Patterns
- pytest (`pytest.ini`); `unittest.mock.MagicMock` / `patch` on `FileRepositoryFactory` and `convert_file_to_markdown`; imports inside test bodies.

### Coverage Gaps
- No test covers `to_string_content` with `bytes`, or the AWS/Azure `bytes` path of the cache read.
- No test covers non-ASCII text through the cache.

---

## 5. Configuration and Environment

### Environment Variables
- `FILES_STORAGE_TYPE` (`config.py:168`, default `filesystem`) selects the repository; `FILES_STORAGE_DIR` (`config.py:167`); AWS and Azure variables are used in `repository_factory.py`.

### Configuration Files
- `pyproject.toml:108` pins `chardet = "^5.2.0"`. `src/codemie_tools/data_management/code_executor/tools_vars.py:49` lists `chardet` as an allowed module for code execution.

### Feature Flags and Deployment Concerns
- None found for the cache. Existing cache objects in storage are UTF-8 bytes written since EPMCDME-12627; no format marker.

---

## 6. Risk Indicators

- Behaviour differs by `FILES_STORAGE_TYPE`: the detector runs only for AWS and Azure (section 2, Purpose A). Filesystem and GCP return `str`.
- `FileSystemRepository.read_file` opens text with the locale encoding (`file_system_repository.py:~97`). This is a second, separate way to misread UTF-8 on the cache path. It is outside the ticket text.
- `to_string_content` is shared with original-upload decoding (Purpose C: csv, workspace script runner, markitdown fallback). The ticket says detection there may stay.
- Task statement "detector runs on cache hits" is only partly true by backend (section 2, statements).
- Existing cache hit tests use a mocked `string_content`, so they do not exercise decoding.
- Speculative: any change to `to_string_content` or `read_file` return types touches the shared consumers listed under "Consumers of Changed Contracts".
- Speculative: caches already written by chardet-decoded reads do not exist (the cache stores bytes written from the converter, not the decoded text), so no data repair is implied. Not confirmed against production.
- No recorded decision or doc covers the cache format or encoding.

---

## 7. Summary for Complexity Assessment

The defect sits in two files: `markdown_cache_service.py:64` calls `string_content()` on a cache the service itself wrote as UTF-8, and `file_object.py:125-145` has a single chardet-based decode with no encoding parameter. It reaches users through `ToolkitService.add_file_tools`, which runs for every parent agent and subagent. The layers touched are the service layer (cache service), the shared `codemie_tools` model, and, at the edge, the four storage repositories whose `read_file` return types differ (`bytes` on AWS and Azure, `str` on GCP and filesystem). The detector only runs when `bytes` come back.

Nothing novel is needed: no new dependencies, no migrations, no config. `chardet` is already pinned. The change surface found is small, with two primary files and a shared helper used by four other callers that decode original uploads.

Test posture is thin. The cache service has a test file but its hit tests mock `string_content`. `FileObject` has no decode tests, and nothing tests non-ASCII content or chardet. The main risks are the backend-dependent behaviour, the shared `to_string_content` helper, and the separate locale-dependent text read in `FileSystemRepository`.

---

## 8. External References

None named by the task. The `attachments-lookup.local.txt` file in the run directory was not read, by instruction. The ticket's chardet/MacRoman claim was not run here (see statements).
