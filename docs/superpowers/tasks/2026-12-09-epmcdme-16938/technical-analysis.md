# Technical Research

**Task**: file encoding detection chardet subagent file_object markdown_cache (EPMCDME-16938)
**Generated**: 2026-12-09
**Research path**: filesystem

---

## 1. Original Context

Jira bug EPMCDME-16938 "Full-file encoding detection causes excessive large-file subagent setup delays" (repository: codemie backend, branch EPMCDME-16938_full-file-encoding-detection-delay, up to date with origin/main as of 2026-12-09).

The full ticket text is in /Users/Maksym_Govorischev/workspace/codemie/codemie/docs/superpowers/tasks/2026-12-09-epmcdme-16938/ticket.local.txt. Read it first. It holds the summary, description, acceptance criteria, and a long comment with a root-cause note, product-owner decisions, and points to consider. Treat the comment's claims as statements to check against the code, not as facts.

Core of the ticket:
- FileObject.to_string_content runs chardet.detect on the whole buffer (reported at file_object.py:139). Large, mostly-ASCII files with occasional non-ASCII content are slow (reported benchmark: about 67 MB, 99.392 s vs 0.057 s for direct UTF-8 decode; unverified).
- The same preparation repeats for each subagent child (toolkit_service.py file-tool preparation, assistant_factory.py child construction), even with a warm Markdown cache (markdown_cache_service.py).
- Acceptance criteria: representative large-file tests show reduced detection and setup overhead; supported text encodings stay correct (fixtures named in the comment: UTF-8, UTF-8 with BOM, UTF-16 with BOM, Windows-1251, Latin-1).
- Comment says reuse across subagents is in scope, and names related work: sibling ticket EPMCDME-16937 (touches the same function) and branch EPMCDME-15952 (concurrent subagent executor preparation). Check whether either has already landed on main (git log, git branch -r) and whether this changes the picture.

Check specifically: every caller of to_string_content and of chardet in src/; whether tests exist for to_string_content; the UTF-8-first decode of Utf8SafePlainTextConverter and markdown_workers.py (4 KiB sampling that failed for UTF-8 Cyrillic); how subagent children load and prepare files today; and the memory implications of sharing a converted copy.

feature_area: file encoding detection chardet subagent file_object markdown_cache
run_dir: /Users/Maksym_Govorischev/workspace/codemie/codemie/docs/superpowers/tasks/2026-12-09-epmcdme-16938/

(Ticket text, same file: "Where detection is genuinely needed, an efficient approach is used"; PO decisions: reuse across subagents in scope, one conversion per request, memory of the shared copy (~67 MB) measured; a tens-of-MB Windows-1251 or UTF-16 file must convert correctly without giving the whole buffer to the detector, bound 1 MiB proposed; "equals the original" beats "same as before"; cache hit path may skip detection; characterization tests of to_string_content per encoding come first.)

---

## 2. Codebase Findings

### Existing Implementations

Purpose A: turn file bytes into text without scanning the whole buffer.
- `src/codemie_tools/base/file_object.py:125-144` `FileObject.to_string_content` (static). `str` returns unchanged. Bytes: `chardet.detect(whole buffer)`; encoding falls back to `UTF_8` when none; `UnicodeDecodeError` falls back to `decode(UTF_8, errors='replace')`. The only `chardet` call in `src/` (`file_object.py:18` import, `:139` call). chardet `^5.2.0` (`pyproject.toml:108`). Also listed as a package for the code-executor sandbox (`src/codemie_tools/data_management/code_executor/tools_vars.py:49`).
- `file_object.py:233-246` `FileObject.string_content()` wraps it; `None` content returns `None`.
- `src/codemie_tools/file_analysis/workers/utf8_safe_plain_text_converter.py:35-65` `Utf8SafePlainTextConverter.convert`: order is (1) `stream_info.charset` if set, (2) strict `utf-8`, (3) `charset_normalizer.from_bytes(data).best()` on full data, (4) `utf-8` with `errors="replace"`. Registered at priority 9 (before MarkItDown PlainTextConverter, 10) in `src/codemie_tools/file_analysis/workers/markdown_workers.py:50-55`. The comment there records the reason: MarkItDown reads 4 KiB for charset, returns `ascii`, then `decode('ascii')` fails on Cyrillic past byte 4096. It is the cache-miss path only. Step (3) is also a full-buffer detector call, reached only when UTF-8 fails.
- `src/codemie/service/file_service/markdown_cache_service.py:63-70` cache hit: `str` returned as is, bytes decoded strictly as `utf-8`; `UnicodeDecodeError` is caught by the broad `except` and treated as a miss. No chardet. Landed with EPMCDME-16937 (see Statements).
- Repository read paths decide whether `to_string_content` sees `str` or `bytes`: `file_system_repository.py:97-99` opens `text/*` in `'r'` mode (str, locale default encoding) and others `'rb'`; `gcp_file_repository.py:58-66` decodes `text/*` using the `charset` mime parameter (default utf-8, `backslashreplace`); `aws_file_repository.py:54,67` and `azure_file_repository.py:65-69` return raw bytes. Which backend each deployment uses: not checked. So chardet is reached only for bytes: AWS/Azure for any mime, other backends for non-`text/*` mimes.

Callers of `to_string_content` / `string_content()` in `src/` (all of them):
- `src/codemie_tools/file_analysis/toolkit.py:169` `FileObject.to_string_content(file_obj.content)` in `_pre_process_csv_files`, called from `_process_csv_files_to_tools` (`:82-95`) at each `get_tools()` (`:137`). Runs once per toolkit build, so once per child.
- `src/codemie_tools/file_analysis/csv/tools.py:165` `file_object.string_content()` in `_process_single_csv`, per CSV tool call.
- `src/codemie_tools/file_analysis/file_analysis_tool.py:146` in `_fallback_decode_text_file`, only when `is_text_based()` and MarkItDown failed (`:157-170` shows `preconverted_content` is checked first).
- `src/codemie_tools/data_management/workspace/workspace_script_runner.py:131` `_get_script_content`, script files.
- No other caller of `chardet`. `charset_normalizer` is used only in `utf8_safe_plain_text_converter.py:31,60`.

Purpose B: prepare file tools for each subagent child (what repeats).
- `src/codemie/service/tools/assistant_factory.py:63-98` `run_builds`: bounded `ThreadPoolExecutor`, `workers = min(config.SUBAGENT_BUILD_MAX_WORKERS, len(jobs))`; default 4 (`src/codemie/configs/config.py:192`). Landed with EPMCDME-15952. `AssistantFactory.build` (`:119-168`) calls `AssistantService.build_agent_handle(..., is_subagent=True, build_context=self.build_context)` per child.
- `src/codemie/service/assistant_service.py:655-658` in `build_agent_handle`: `build_unique_file_objects(request.file_names, conversation_id, history_index)` runs for every build, children included. It reaches `core/utils.py:514-537` `_process_file_names_to_objects`, then `FileService.get_file_object` (`file_service.py:22-34`), which does `read_file` and loads the full bytes (or str) per child. Conversation history is also loaded (`core/utils.py:_collect_files_from_conversation`, `Conversation.find_by_id`).
- `assistant_service.py:722-729` passes `file_objects=list(file_objects.values())` to `ToolkitService.collect_agent_tools`; `toolkit_service.py:729-731` calls `add_file_tools` when `file_objects` is non-empty or FILE_ANALYSIS is configured.
- `toolkit_service.py:1600-1645` `add_file_tools`: `MarkdownCacheService().get_preconverted(non_image_files)` (`markdown_cache_service.py:40-48`) then `FileAnalysisToolkit.get_toolkit(files, chat_model, preconverted_content=preconverted)`. Each child gets its own `dict[str, str]` of the full markdown text, and its own `FileObject` list.
- `markdown_cache_service.py:57-98` `get_or_convert`: hit reads the cache file; miss converts with `convert_file_to_markdown(raw_bytes)` and writes the cache. Concurrent children on a miss each convert and each write (no lock found). CSV/EML/MSG are skipped (`:28-36,50-55`).
- `src/codemie/service/assistant/subagent_build.py:56-75` `SubagentBuildContext` (frozen dataclass) holds only `can_resume_pause`; `.child()` copies only that field. Nothing in it carries files or converted text. It is the object passed down from parent to children (`assistant_factory.py:103-117`).
- No shared state between children for files or converted text was found. Searched: `SubagentBuildContext`, `build_unique_file_objects`, `get_preconverted`, `add_file_tools`.

Other touched code: `src/codemie/core/utils.py:615-668` (`build_unique_file_objects*`), `src/codemie/rest_api/routers/files.py:290,336` (call `MarkdownCacheService.invalidate` on upload; relevant to any cache of converted text).

### Decisions Already in the Code
- Cache encoding is UTF-8, always: `markdown_cache_service.py:24,70,89` (`_CACHE_ENCODING`; write via `markdown.encode`). Read uses `application/octet-stream` so every backend returns bytes (`:25-27`). Recorded in code comments.
- UTF-8 first, then detection, then replacement: the cache-miss converter order above. Alternative: detector first (`to_string_content`). Reason recorded for the converter only (4 KiB sampling failure, `markdown_workers.py:52-54`, test `tests/codemie_tools/file_analysis/workers/test_markdown_workers.py:75-170`).
- Failure never raises: both decode paths end in `errors='replace'`.
- Preconverted text is passed by file name key: `FileAnalysisConfig.preconverted_content: dict[str, str]` (`file_analysis/models.py:43`); read in `file_analysis_tool.py:157-158`, `xlsx/tools.py:298-299`, `pdf/tools.py:148`, `pptx/tools.py:120`, `docx/tools.py:205`. Keys are file names only; `markdown_cache_service.py:40-48` docstring warns of owner collisions.
- Text is stored as `str` per toolkit instance, not a shared object. A shared copy would be a `str` referenced by several dicts (Python `str` is immutable, so references share one object). That is how `dict[str,str]` behaves; no code does it today.
- BOM handling today: chardet path (`to_string_content`) decodes with the detector's name; strict `decode("utf-8")` in the converter and cache does not strip a BOM (Python semantics; not exercised by any repo test).

### Task Statements Checked Against the Code
- "chardet.detect on the whole buffer at file_object.py:139, the only chardet call in src/": holds (`file_object.py:139`; grep over `src/`).
- "reached by 5 callers (the Markdown cache hit path, CSV x2, file_analysis_tool fallback, workspace_script_runner)": contradicted for the cache hit path. `markdown_cache_service.py:63-70` no longer calls `string_content()`; EPMCDME-16937 commit `cb8fdd76c6` (2026-11-26) is in HEAD history and test `test_markdown_cache_service.py:445-470` patches `chardet.detect` to raise. Four callers remain (list above).
- "The warm-cache claim holds, but the code that does it is markdown_cache_service.py:64": contradicted on current main for the same reason. Warm-cache preparation now costs one storage read plus one UTF-8 decode per child, with no detector.
- "sibling EPMCDME-16937 touches the same function (conflict likely at file_object.py:125-145)": contradicted. `git log origin/main..origin/EPMCDME-16937_utf8-cache-decoding -- src/codemie_tools/base/file_object.py` is empty, and the last commits on that file are EPMCDME-11738 and EPMCDME-12710. 16937 changed `markdown_cache_service.py` and the repositories. The branch has further commits not on main (`9be3a1c0a3` and others).
- "related branch EPMCDME-15952 (merge status unverified)": the branch commit `f97c9a6dc5` (2026-11-20) is in HEAD history; the code is on main (`run_builds`, `assistant_factory.py:63`). `origin/EPMCDME-15952-...` tip `715d68197d` is not an ancestor of HEAD (extra test commit `715d68197d`, "Cover concurrent subagent build safety and timing"). `git log HEAD --grep` finds both tickets' main commits. Whether the extra commits are in main under other hashes: unverified.
- "every child reloads the file and prepares file tools again, no shared state": holds (assistant_service.py:655; toolkit_service.py:1627-1637; `SubagentBuildContext` has one field).
- "to_string_content has no tests": holds. No test in `tests/` calls `to_string_content` or `FileObject.string_content()` for real; `tests/codemie_tools/base/test_file_object.py` has none (list of tests: url, base64, bytes, mime). `test_markdown_cache_service.py:42,88` set a mock `string_content` that the service no longer calls.
- "markdown_workers.py records that 4 KiB sampling already failed for UTF-8 Cyrillic": holds (`markdown_workers.py:52-54`, test file lines 128-175).
- "99.392 s vs 0.057 s, ~67 MB, CodeMie 2.63.0": unverified. Repo has no benchmark; chardet 5.2.0 is pinned (`poetry.lock:1417-1425`) which matches the ticket. A local timing run needs `poetry install` (no `.venv` in the repo).
- "Utf8SafePlainTextConverter reuse is a question": the converter's `convert` takes a `BinaryIO` and `StreamInfo`, not bare bytes; its decode steps are inline in `convert` (`:35-65`), not a reusable function.

### Consumers of Changed Contracts
Contract: `FileObject.to_string_content(bytes) -> str` (detector result, replacement fallback) and `string_content()`.
- `toolkit.py:169` (CSV dataframe load, then `get_csv_delimiter(data, 128)`, `pd.read_csv(io.StringIO(data))`).
- `csv/tools.py:165` (same pattern per call).
- `file_analysis_tool.py:146` (returns text to the LLM; failure message string).
- `workspace_script_runner.py:131` (script source passed on; `None` raises `ToolException`).
- Tests referencing this contract: none that run it. `test_markdown_cache_service.py:449` patches `codemie_tools.base.file_object.chardet.detect`, so it depends on `chardet` staying an attribute of the `file_object` module (the patch path would raise `AttributeError` if the import were removed).
Contract: `MarkdownCacheService.get_preconverted/get_or_convert -> dict[str, str] / str`.
- `toolkit_service.py:1631` (only production caller of `get_preconverted`); `markdown_cache_service.py:46` (`get_or_convert`); `routers/files.py:290,336` use `invalidate` only.
- Consumers of the result: `FileAnalysisToolkit.preconverted_content` (`file_analysis/toolkit.py:65,124`) and the five tool readers listed above.
Contract: `SubagentBuildContext` fields: consumers `assistant_factory.py:103-117`, `assistant_service.py:359,562-591,622,1133`, `assistant_engine_builder.py:175,227,361`, `agent_build_policy.py:31-45`; `child()` copies only `can_resume_pause`.

### Architecture and Layers Affected
- Tool library layer: `src/codemie_tools/base/file_object.py`, `file_analysis/{toolkit,file_analysis_tool,csv/tools}.py`, `file_analysis/workers/*`, `data_management/workspace/workspace_script_runner.py`. Note `codemie_tools` is imported by `codemie` (service layer imports `FileObject`); the reverse direction must not appear.
- Service layer: `codemie/service/file_service/markdown_cache_service.py`, `codemie/service/tools/toolkit_service.py`, `codemie/service/tools/assistant_factory.py`, `codemie/service/assistant_service.py`, `codemie/service/assistant/subagent_build.py`.
- Repository layer (read side only): `codemie/repository/*_file_repository.py`.

### Integration Points
- Storage backends (filesystem, GCP, AWS, Azure) through `FileRepositoryFactory().get_current_repository()`.
- MarkItDown (`markitdown ^0.1.2`, `pyproject.toml:134`) and `charset_normalizer` (transitive; imported directly in `utf8_safe_plain_text_converter.py`; not a direct entry in `pyproject.toml` per grep of that file).
- Process pool: `maybe_pool_submit(convert_file_to_markdown, ...)` in `file_analysis_tool.py:~164` (bytes cross a process boundary there).
- Thread pool in `run_builds`; copied contextvars; DB session reset per job (`assistant_factory.py:57-60`).

### Patterns and Conventions
- Static helpers on `FileObject`; errors end in `errors='replace'` rather than raising.
- Request-scoped state is passed explicitly (parameters, `SubagentBuildContext`), not through module globals. Guides for services: `.ai-run/guides/architecture/service-layer-patterns.md`.
- Logging with `logger.debug` of durations in `_timed_call` (`assistant_factory.py:47-54`).

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/development/performance-patterns.md` (async I/O, batching; no text-encoding or large-file guidance found in the part read).
- No guide covers encoding detection, markdown cache or subagent file reuse (file names under `.ai-run/guides/` per AGENTS.md; `agents/` and `integration/` not opened).

### Architectural Decisions
- Inline comments only: `markdown_cache_service.py:20-27,68-69` (cache read mime type, strict UTF-8), `markdown_workers.py:52-54`, `utf8_safe_plain_text_converter.py` module docstring. Prior run artifacts for 15952 and 16937 exist in the git history (planning documents added in commits `f97c9a6dc5`, `8361a647b9`); not read.

### Derived Conventions
- UTF-8 is the only encoding written by the product (cache); detection is applied only to user bytes.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie_tools/base/test_file_object.py`: no test of `to_string_content` / `string_content`.
- `tests/codemie/service/file_service/test_markdown_cache_service.py` (+ `test_markdown_cache_backends.py`): hit, miss, strict UTF-8 class `TestMarkdownCacheUtf8Decoding` (`:441-470`), invalid UTF-8 treated as miss.
- `tests/codemie_tools/file_analysis/workers/test_markdown_workers.py:75-175`: Utf8SafePlainTextConverter UTF-8 Cyrillic past 4096, undecodable bytes.
- `tests/codemie/service/tools/test_toolkit_service_file_tools.py`: `add_file_tools` uses `MarkdownCacheService` (`:21`).
- Subagent concurrency: `tests/codemie/service/assistant/test_create_subagent_executors.py`, `test_langgraph_assistant.py` (from 15952).
- Fixtures UTF-8 BOM, UTF-16 BOM, Windows-1251, Latin-1: none found in `tests/`.

### Testing Framework and Patterns
- pytest 8.4.2 (from `.pyc` names), `pytest.ini`; heavy use of `MagicMock` and `patch`. Guide: `.ai-run/guides/testing/testing-patterns.md`.
- Precedent for call-count style assertion: `patch("codemie_tools.base.file_object.chardet.detect", side_effect=AssertionError(...))` (`test_markdown_cache_service.py:449`).

### Coverage Gaps
- `to_string_content` per encoding; large-input behaviour; CSV `_pre_process_csv_files` encoding; `workspace_script_runner._get_script_content` with bytes; per-child repeat of `get_preconverted`; memory.

---

## 5. Configuration and Environment

### Environment Variables
- `SUBAGENT_BUILD_MAX_WORKERS` (default 4, `config.py:192`): bounds concurrent children, so the number of concurrent per-child copies of the file.
- File storage type/dir settings select the repository (`config.FILES_STORAGE_DIR` used at `file_system_repository.py:87`); other keys not opened.

### Configuration Files
- `pyproject.toml:108` (chardet), `:134` (markitdown). No encoding-related setting found.

### Feature Flags and Deployment Concerns
- None for encoding. Process-pool use is behind `maybe_pool_submit` (flag not opened).

---

## 6. Risk Indicators

- Merge state: EPMCDME-15952 (`f97c9a6dc5`) and EPMCDME-16937 (`cb8fdd76c6`) are already in HEAD. The ticket's "conflict likely" and "5 callers" no longer hold. The remote branches carry commits not on main (`715d68197d`, `9be3a1c0a3` and others); their status is unverified.
- Statement kept in place: ticket asks for reuse "read from the cache and converted once per request". Today's cache-hit path (`markdown_cache_service.py:63-70`) plus per-child `build_unique_file_objects` (`assistant_service.py:655`) are the mechanisms it sits on; consumers listed under Consumers.
- Speculative: the remaining chardet cost sits on bytes-returning backends (AWS, Azure, non-text mimes) and on four callers, not on the warm-cache path. A reproduction that goes through the cache hit path may show no detector time on current main.
- Speculative: the per-child repeat on current main is storage read of file bytes (`FileService.get_file_object`) plus cache read and UTF-8 decode, times up to `SUBAGENT_BUILD_MAX_WORKERS` concurrent builds. Peak memory per file is then roughly bytes plus text, per concurrent child; any measurement should state which backend it used.
- Speculative: strict UTF-8 does not strip a BOM and `chardet` names (UTF-8-SIG, UTF-16) do; fixtures with BOM would differ between "same as before" and "equals the original" (PO rule favours the original).
- Speculative: UTF-16 without BOM and Windows-1251 vs Latin-1 are not distinguishable by UTF-8 first decode; any bound on detector input applies to those. 1 MiB bound proposed by PO.
- Speculative: if the cache-miss converter's decode is reused, `Utf8SafePlainTextConverter.convert` needs a stream and `StreamInfo`; its fallback step 3 is also a whole-buffer detector (`charset_normalizer`), so the same cost class exists there.
- Concurrent cache miss: parallel children each convert and write the cache (`markdown_cache_service.py:78-96`); no lock found.
- Test debt: `to_string_content` has no tests; `test_markdown_cache_service.py:449` patch target ties to the `chardet` import in `file_object.py`.
- Process pool path (`maybe_pool_submit`) copies bytes across processes; sharing text across children does not cover it.
- Key by file name only for `preconverted_content` (owner collisions noted in `get_preconverted` docstring).
- No `.venv` in the repo; the ticket benchmark could not be reproduced in this research.

---

## 7. Summary for Complexity Assessment

The decode work lives in one tool-library function (`FileObject.to_string_content`, `file_object.py:125-144`) with four live callers: the CSV toolkit (`toolkit.py:169`), the CSV tool (`csv/tools.py:165`), the file-analysis fallback (`file_analysis_tool.py:146`) and the workspace script runner (`workspace_script_runner.py:131`). The cache-hit path named in the ticket no longer uses chardet: EPMCDME-16937 landed on main and decodes strict UTF-8. EPMCDME-15952 also landed: children are built concurrently, up to 4 at once, and each still loads the file bytes (`assistant_service.py:655`), reads the cache and builds its own `preconverted_content` dict (`toolkit_service.py:1627-1637`). `SubagentBuildContext` carries one boolean and no files. The reuse work touches the tool-library layer, the service layer (`toolkit_service`, `assistant_service`, `assistant_factory`, `subagent_build`) and, possibly, the repository read side.

Technical novelty: a UTF-8-first decode with a bounded detector fallback already exists as a pattern in `Utf8SafePlainTextConverter`, but as a stream converter, not a reusable helper. Request-scoped sharing of a converted copy across threads has no precedent in the code; its release point and memory ceiling are open. The ticket benchmark is unverified here.

Test posture is weak for the touched function: no test runs `to_string_content`, and no fixture for UTF-8 BOM, UTF-16 BOM, Windows-1251 or Latin-1 exists. The cache path and converter have good tests. Main risks: the ticket's premises are partly out of date (cache hit, merge order), behaviour differences between detector names and strict decode (BOM), memory of concurrent copies, and the cache-miss race.

---

## 8. External References

None named by the task as a source of truth outside the repository, apart from the ticket file itself (resolved: `/Users/Maksym_Govorischev/workspace/codemie/codemie/docs/superpowers/tasks/2026-12-09-epmcdme-16938/ticket.local.txt`, read in full). The ticket also mentions attached artifacts (`sdlc-story-story.md`, `sdlc-analysis-technical-analysis.md`, `sdlc-complexity-complexity-assessment.json`); those are in Jira, not in the repository, and were not read. The Jira URL (https://jiraeu.epam.com/browse/EPMCDME-16938) was not fetched.

## Facts Added by Review

Researched for the names the spec relies on, after the analysis above was written. Read like the facts layer; where a line here contradicts one above, this one was read later.

- `UnicodeDecodeError.start` is a stdlib attribute. It is defined in CPython, not in this repository. Nothing in this repository reads `.start` on a `UnicodeDecodeError` today. The only `except UnicodeDecodeError` sites in the decode path are `src/codemie_tools/base/file_object.py:143` (no `as e`) and `src/codemie_tools/file_analysis/workers/utf8_safe_plain_text_converter.py:50,56`.
- Today's path: `FileObject.to_string_content` (`src/codemie_tools/base/file_object.py:125-144`) calls `chardet.detect` on the whole buffer. It then decodes with the result. On `UnicodeDecodeError` it falls back to UTF-8 with `errors='replace'`. It never reads the offset.
- `ToolkitService.add_file_tools` is defined at `src/codemie/service/tools/toolkit_service.py:1600-1645`. Signature: `(cls, assistant, file_objects, request_uuid, llm_model=None)`. It is a `@classmethod`. It has no `build_context` parameter.
- `MarkdownCacheService.get_preconverted` is at `src/codemie/service/file_service/markdown_cache_service.py:40-48`. It reads `FileRepositoryFactory().get_current_repository()` and returns `{fo.name: get_or_convert(fo, repo)}`, skipping CSV, EML and MSG files. `get_or_convert` (`:57-103`) reads the cache, then on a miss calls `file_obj.bytes_content()`, `convert_file_to_markdown` and `repo.write_file`. A conversion failure becomes a placeholder string `[Conversion failed for ...]`, and that string is also written to the cache (`:81-98`). The cache hit path is strict UTF-8 (`:68-71`).
- Callers of `add_file_tools` in `src/`: exactly one, `toolkit_service.py:731`, inside `ToolkitService.collect_agent_tools`. The call is `cls.add_file_tools(assistant, file_objects, request_uuid, llm_model=llm_model)`, under `if file_objects or file_analysis_configured:` (`:729-731`). The comment at `:181` also refers to it.
- `add_file_tools` is only reachable through `collect_agent_tools`. That method has no `build_context` parameter (`toolkit_service.py:594-609`). `get_tools` (`:560-591`) wraps it and also has none. `toolkit_service.py`, `src/codemie/service/tools/__init__.py` and `markdown_cache_service.py` contain no reference to `SubagentBuildContext` or `subagent_build`.
- `SubagentBuildContext` (`src/codemie/service/assistant/subagent_build.py:56-75`) is a frozen dataclass with one field, `can_resume_pause`. `.child()` builds a new instance from that one field (`:73-75`). The module imports only `codemie.core.models` (`:27`) plus stdlib, so an import from `toolkit_service.py` would add no cycle from this module itself. Not tried.
- The context is created per build. `resolve_build_policy` (`agent_build_policy.py:39-45`) makes a root context when none is passed. `assistant_factory.py:263-284` and `custom_build_jobs` (`:212-225`) make one `build_context.child()` per sub-assistant.
- Spec: "`MarkdownCacheService.get_preconverted` and `toolkit_service.add_file_tools` use the holder when one exists" (`spec.md:29`). Holds as a design target only. Today neither takes a `build_context`, and `add_file_tools` has no path to it (see Integration Points).
- Spec: "Each subagent child also loads the file and builds its own converted-text dict (`assistant_service.py:655`, `toolkit_service.py:1627-1637`)" (`spec.md:5`). Holds. `assistant_service.py:655` calls `build_unique_file_objects` inside each `build_agent_handle`, and `toolkit_service.py:1627-1637` builds the dict inside each call.
- Spec: "read `UnicodeDecodeError.start`" for the first non-ASCII byte (`spec.md:21`). Holds on Python 3.12.13 for `bytes` and `bytearray`.
- Spec: "about 100 times slower regex scan", "2.6 to 26 ms offset-scan numbers come from Python 3.14" (`spec.md:21,69`). Not tested here. On 3.12.13 the `ascii` decode of 67 MB took 3.0 to 12.8 ms in single runs, in the same range as the 3.14 numbers.
- `src/codemie/service/tools/toolkit_service.py:731`: the only production caller. It passes three positional arguments and `llm_model=`.
- `tests/codemie/service/tools/test_toolkit_service.py:1411`: a direct call with three positional arguments.
- `tests/codemie/service/test_assistant_service_conversation_file_tools.py:141,194,243,302,374,419`: six direct calls.
- `tests/codemie/service/tools/test_toolkit_service_skill_tool_wiring.py:69,83`: patches `add_file_tools`. Line 91 asserts `call_args.kwargs["llm_model"] == "resolved-model"`.
- `tests/codemie/service/test_preprocessor_integration.py:130,180,204`: patches `codemie.service.tools.ToolkitService.add_file_tools` and returns `[]`.
- `assistant_service.py:721`: `build_agent_handle` calls `collect_agent_tools` with `file_objects=list(file_objects.values())`. It passes no `build_context`. A local `build_context` is in scope at that point: it is a parameter at `:622` and is reassigned by `resolve_build_policy` at `:653`. It is used later at `:781` for `_configure_langgraph_agent`, which runs after tool collection.
- `assistant_service.py:1050`: `build_agent_for_workflow` calls `collect_agent_tools` with `file_objects`. It has no `build_context` in scope at that call. The only use in this method is `SubagentBuildContext.root(BuildChannel.WORKFLOW)` at `:1133`, after the call.
- `src/codemie/service/tools/tool_service.py:182`: calls `ToolkitService.get_tools(...)` with no `file_objects` and no `build_context`. It filters the result by name.
