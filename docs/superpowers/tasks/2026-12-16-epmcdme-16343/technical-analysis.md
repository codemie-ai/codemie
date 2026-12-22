# Technical Research

**Task**: file datasource zip upload validation
**Generated**: 2026-12-16
**Research path**: codegraph

---

## 1. Original Context

run_dir: /home/user/projects/CODEMIE_NEW/codemie/docs/superpowers/tasks/2026-12-16-epmcdme-16343
feature_area: file datasource zip upload validation
task_context (verbatim ticket EPMCDME-16343, Bug, "File datasource accepts unsupported files extracted from ZIP uploads"):

Summary: A File datasource accepts a ZIP archive containing an unsupported file, such as `a/clip.mp4`, and saves the extracted file instead of rejecting the upload.

Description: Upload validation checks the names of top-level multipart files, but ZIP uploads are expanded into individual datasource files. Entries extracted by `expand_zip_file` are not checked against `file_loader.excluded_extensions` before they are written. This bypasses the unsupported-format validation sought in EPMCDME-14362. Users see a successful save and may discover the problem only after reindexing, including a "No chunks were imported..." error when the archive contains only unsupported content.

Preconditions: user can create or update a File datasource; MP4 is configured as an unsupported file extension; `videos.zip` contains `a/clip.mp4`.

Steps to Reproduce: 1. Upload `videos.zip` when creating a File datasource through `POST /v1/index/knowledge_base/file`. 2. Observe the response and the files saved to the datasource. 3. Repeat when updating a File datasource through the corresponding PUT route. 4. If the archive contains only the MP4, observe the subsequent reindexing result.

Expected: The upload fails before the datasource is saved or updated. The response identifies the unsupported archive entry so the user can correct the ZIP without waiting for reindexing.

Actual: POST returns 200. `clip.mp4` is written as a datasource file and passed to the processor in `uploaded_files`. The PUT route uses the same file-batch processing path. An archive containing only video can produce a "No chunks were imported..." error only after reindexing.

Affected areas: File datasource creation and update; ZIP extraction and file-extension validation; Upload API error handling.

Acceptance criteria:
1. Every extracted ZIP file is checked against the configured excluded extensions before it is written as a datasource file.
2. A ZIP containing an unsupported entry is rejected with a clear error identifying the offending entry; the datasource is not saved or updated with files from that rejected upload.
3. Both POST and PUT File datasource routes return an appropriate validation response for this case, and the error details are available to the UI.
4. ZIPs containing supported files continue to upload successfully.
5. Regression tests cover a ZIP containing an MP4 on both creation and update routes.

Implementation note (not a required design): Validate entries in `expand_zip_file` before storage and raise `ZipExtractionError` with the offending names; the routes can then return the existing 422 error response.

Related: EPMCDME-14362 (Datasource creation allows unsupported MP4 files to be uploaded and saved without validation, Ready for Prod). Epic EPMCDME-13289.

Further inputs (supplied separately): ticket comments in `ticket-comments.local.md` (2026-12-04 plan by Sergiy Streglo; 2026-12-07 PO analysis by Viktor Voloshyn), the adopted story `story.md` (approved 2026-12-07, AC1-AC9, D1-D6), and a user decision on duplicate basenames (report all offending paths). All checked against the code in Section 2 ("Ticket Comments", "Story (adopted)").

---

## 2. Codebase Findings

### Existing Implementations

Purpose A: reject files whose extension the datasource cannot index, before anything is saved.
- Policy: `_excluded_file_extensions()` `src/codemie/rest_api/models/index.py:1889` = baseline `{"mp4"}` (`:1886`, always rejected) plus `FILE_CONFIG.excluded_extensions` (normalised lowercase, no dot; non-list value falls back to baseline). YAML: `config/datasources/datasources-config.yaml:145` `excluded_extensions: [.mp4]`. Model: `FileConfig` `src/codemie/datasource/datasources_config.py:92`; `FILE_CONFIG` `:197`.
- Matcher: `excluded_filenames(names)` `index.py:1899` returns `(name, ext)` for every offending name in input order (all, not first; no de-duplication of repeated names); strips whitespace, case-insensitive via `get_file_extension` (`src/codemie/core/utils.py:770-772`, lowercases `os.path.splitext`, so `a/clip.mp4` and `CLIP.MP4` match on `mp4`). Message builder: `excluded_extensions_message` `index.py:1913` (one string, names joined with ", ", "Files with extension .mp4 are not supported and cannot be indexed: <names>."). Consumers: `validate_files_not_disallowed` `index.py:1920`, `FileDatasourceService.validate_retained_files` `file_datasource_service.py:117`. No other consumer.
- Top-level multipart check: `validate_files_not_disallowed` runs first in `field_validator("files")` of `IndexKnowledgeBaseFileRequest` (`index.py:2169`, POST) and `UpdateKnowledgeBaseFileRequest` (`index.py:1955`, PUT). Checks `UploadFile.filename` only; a `.zip` name passes. Raises `RequestValidationError` (`loc: ["files"]`).
- Retained-file check (PUT only): `validate_retained_files` `file_datasource_service.py:117`, called `update_file_datasource_use_case.py:71`; raises `ExtendedHTTPException` 422, message "Unsupported file type", details = excluded message, help "Remove them from uploaded_files and try again."

Purpose B: expand a ZIP into datasource files and store them.
- `expand_zip_file` `src/codemie/service/datasource/zip_utils.py:88`. Order today: bad-zip check, entry-count guard (`:109`), then per entry: `_flat_name_for_entry` `:75` (one function that both skips and flattens: skips directories, empty/`.`/`..` flat names and `._`-prefixed basenames by returning `None`, otherwise returns the basename with `\` normalised), nested `.zip` skip (`:120`, extension of the flat name, lower-cased, warning log), duplicate-basename skip (`:123`, first wins, case-sensitive `seen_names`), file-count guard (`:126`), then `_read_zip_entry` `:134` (decompress, zip-bomb byte guard). Raises `ZipExtractionError` on bad zip / >10000 entries / >1000 files / >500 MB. No config or policy access; no extension check; returns flat `(basename, bytes)`. The full in-archive path is only on `info.filename` inside the loop (`:115-136`). Only caller: `file_datasource_service.py:294`.
- `_flat_name_for_entry`: private, one caller (`zip_utils.py:116`), no tests reference it.
- `ZipExtractionError(ValueError)` `zip_utils.py:33`: `message`, `.detail: str`, `.help_text`. Raised also at `file_datasource_service.py:284,296`. Both routers convert it to `ExtendedHTTPException` 422 (`kb_files.py:55` PUT, `:82` POST): `message=str(exc)`, `details=exc.detail`, `help=exc.help_text`. Handler `src/codemie/rest_api/main.py:1980-1982` serialises `{"error": {"message", "details", "help"}}`; `details` accepts `str | dict` (`core/exceptions.py:69`).
- `_process_upload_file` `file_datasource_service.py:274`: reads `file.file.read()` (`:289`, inside the worker; no bytes are kept or read earlier), ZIP branch `expand_zip_file` -> empty check -> `_write_extracted_files_with_rollback` `:248` (via `_write_extracted_file` `:230`, JSON validation per entry; on failure deletes only this archive's own writes). Non-ZIP branch writes immediately (`:303-312`). Both reached from `process_files_batch` `:317`: `ThreadPoolExecutor` (`FILE_DATASOURCE_UPLOAD_MAX_WORKERS`), `executor.map` submits all files up front; leaving the `with` waits for the rest, so other files keep being written after one fails. No batch-level cleanup and no pre-pass over ZIP names exist.
- Entry points: POST `kb_files.py:65` runs `_index_unique_check` (`:70`) and `_kb_demo_user_check` (`:72`), then `process_files_batch` (`:79`), and builds `FileDatasourceProcessor` (`:90`) only after it returns. PUT `kb_files.py:43` -> `UpdateFileDatasourceUseCase.execute` (`src/codemie/use_cases/datasource/update_file_datasource_use_case.py:50`) -> `upload_and_prepare_files` `file_datasource_service.py:347` (count check, then `process_files_batch` `:379`) -> `FileDatasourceUpdateProcessor` (`use_case:101`) -> `init_index` (`:120`). Metadata-only PUT (`use_case:81`) never reaches ZIP code. Both routes share `process_files_batch`.
- PUT state changes: record and file-list writes happen only in `FileDatasourceUpdateProcessor.init_index` (`src/codemie/datasource/file/file_datasource_update_processor.py:63-118`: `processed_files`, `uploaded_files`, counters, `index.update()` `:117`), after `upload_and_prepare_files`. Removal of removed files from the index runs later in the background (`:302-320`, `reprocess`). `execute` deletes no stored file before the upload (`use_case:57-98`).

Purpose C: show the 422 text to the user (frontend, verified by the coordinator in `/home/user/projects/CODEMIE_NEW/codemie-ui`, local main 12 behind origin/main; not re-read by this agent).
- `src/utils/handleMultipartError.ts`: when the error is an `HttpError` and the body has no `detail`, shows `err.parsedError.details[0].msg` (array) ?? `details` (string) ?? `parsedError.message` ?? fallback. `help` is never shown; array `details` truncate to the first item. `parsedError = errorData.error` (`src/utils/api.ts:250`, `:290`, `:536`). Callers: `src/store/dataSources.ts:669` (create), `:723` (update). Introduced by EPMCDME-14362 as `f5086eef5` "Reject mp4 files at selection in FilesDropzone" (commit `8c2e0841c` named in the comments no longer exists there; history rewritten).

Other touched code: none beyond the above.

### Decisions Already in the Code
- One shared policy and message for top-level and retained files: `excluded_filenames` docstring "so both apply one policy" (`index.py:1899-1903`). Convention: reuse `excluded_filenames` + `excluded_extensions_message`, no second list.
- Top-level rejection uses `RequestValidationError` (request model); retained-file rejection uses `ExtendedHTTPException` 422 `message/details/help` (`file_datasource_service.py:126`); ZIP content errors use `ZipExtractionError` -> `ExtendedHTTPException` 422 at the router. Reason: none found.
- Prior ticket scope: `docs/superpowers/tasks/2026-10-16-file-datasource-common-extension-exclusion/plan.md:23`: "ZIP contents (`expand_zip_file`) untouched; no index-time skipping". Recorded non-goal of the earlier work; no code comment.
- `zip_utils.py` already imports from `codemie.rest_api.models.index` (`:26`); `excluded_filenames` lives in the same module.
- ZIP entry skips (nested ZIP, duplicates, `._` forks) are logged and silently dropped, never raised. `.DS_Store` and `__MACOSX/` entries without a `._` basename are not skipped (no reference in `zip_utils.py`; `__MACOSX/._doc.pdf` is pinned by the test at `test_file_datasource_service.py:598-607`).
- Structural skips and dedup are interleaved today: structural filter (`_flat_name_for_entry`, nested-ZIP test) and first-wins dedup (`seen_names`) run in one loop, and the dedup is pinned by `test_expand_zip_file_skips_duplicate_basenames` (`test_file_datasource_service.py:571`).
- Rollback granularity: one archive's own writes (`:264-270`); parallel workers are independent.
- Test configuration: no test fixture overrides the datasource config; tests read the real YAML (`test_index_models.py:74` asserts `.mp4` in `FILE_CONFIG.excluded_extensions`) and patch `FILE_CONFIG.excluded_extensions` only inside individual tests (`test_file_datasource_service.py:128,135`; `test_index_models.py:169,179,186`).

### Task Statements Checked Against the Code
- "Entries extracted by `expand_zip_file` are not checked against `file_loader.excluded_extensions` before they are written": holds (`zip_utils.py:115-136`, `file_datasource_service.py:294-301`).
- "Upload validation checks the names of top-level multipart files": holds (`index.py:1920`, `:1955`, `:2169`).
- "PUT route uses the same file-batch processing path": holds (`file_datasource_service.py:379`).
- "POST returns 200, `clip.mp4` passed to processor in `uploaded_files`": holds (`kb_files.py:79-94`).
- "Routes can then return the existing 422 error response": holds for `ZipExtractionError` at both routes (`kb_files.py:55`, `:82`).
- "The error details are available to the UI" (AC3): the backend sends `details` as a string; the UI shows `details` (string) or `details[0].msg` or `message`, never `help` (Purpose C). Holds if all names are in one `details` or `message` string; names only in `help_text` or in a list would not be fully shown.
- "The datasource is not saved or updated with files from that rejected upload": a `ZipExtractionError` raised inside `expand_zip_file` fires before `FileDatasourceProcessor` (POST) and before `FileDatasourceUpdateProcessor`/`init_index` (PUT), so no datasource record is created or changed by those paths. Files of the same request already written by other workers stay in file storage.
- Implementation note keeps `expand_zip_file` as the only ZIP expansion mechanism: holds; one caller. Implementation note "validate entries in `expand_zip_file`" with the user rule below (check before the duplicate skip) is not satisfiable by adding a check inside the existing loop after `:123`; see User decision.
- "MP4 is configured as unsupported": holds (`datasources-config.yaml:145`; baseline `index.py:1886`).
- "EPMCDME-14362 dependency": resolved. `file_loader.excluded_extensions`, `_excluded_file_extensions`, `excluded_filenames`, `excluded_extensions_message`, `validate_files_not_disallowed` and `validate_retained_files` all exist in this branch's tree (locations above). The coordinator reports commit `307d7f0f0` on main; the hash is not verifiable here (no git access), the tree content is.

### User decision: report all offending paths (overrides the earlier first-wins resolution)
Rule: the name pre-pass runs over the entries that survive only the structural skips (directories, empty/`.`/`..` names, `._*` Apple Double, nested `.zip`) and runs before the duplicate-name skip. Every such entry whose extension is excluded (case-insensitive, same normalisation as direct uploads) is an offender, reported by its full `info.filename` (backslashes as in the archive), in archive order, each distinct path once. A repeated flat name is checked and reported even though the duplicate skip would not store it. The reject/accept verdict does not change (the extension is a function of the name, so a duplicate shares the first occurrence's verdict); only the reported list grows. Story D3's "entries that would be stored" is amended for duplicates only; the other skips stay.
- Code implication, fact: the current check point cannot be reused as is. `_flat_name_for_entry` merges the structural skip with the flattening (`zip_utils.py:75-85`), and the nested-ZIP skip and the dedup sit inline in the loop (`:120-125`), so no existing function yields "entries that survive only the structural skips".
- Minimal shape (no code): the structural-skip decision (directory, empty/`.`/`..` flat name, `._*` basename, nested `.zip`) becomes a single predicate over an entry, used by both a name pre-pass and the main loop; the first-wins dedup and the file-count guard stay only in the main loop. The pre-pass passes each entry's raw `info.filename` to `excluded_filenames` (which already lower-cases and strips) and drops repeated identical paths itself, since `excluded_filenames` does not de-duplicate. Failure order to preserve: entry-count guard (`:109`) first, then the name pre-pass before any content read (so before the file-count guard `:126` and the zip-bomb guard `:134`); archives without an excluded entry keep their existing errors.
- Consistency checks against the code: raw `info.filename` with `\` works with `get_file_extension` (`os.path.splitext` takes the last `.` segment; the extension of `subdir\clip.mp4` is `mp4`); `excluded_extensions_message` takes the names as given, so full paths appear unchanged in the single string. A path whose extension check is exact but whose flat name is skipped by dedup was previously never listed; `a/clip.mp4` and `b/clip.mp4` are now both listed.

### Ticket Comments
Claims checked against the current tree (CONFIRMED / REFUTED / PARTIAL / UNVERIFIED).

Comment 1, 2026-12-04, Sergiy Streglo (plan):
- C1.1 Depends on 14362, "not yet merged": REFUTED now; helpers present (above).
- C1.2 Frontend `handleMultipartError.ts` (commit `8c2e0841c`) is needed to show 422 text: PARTIAL. The handler exists on codemie-ui main (coordinator-verified) as `f5086eef5`; the cited hash does not exist there. Frontend dependency resolved; no frontend change needed in scope.
- C1.3 Both routes delegate to `process_files_batch`: CONFIRMED (`kb_files.py:79`, `file_datasource_service.py:379`).
- C1.4 ZIP passes top-level check because `.zip` is allowed; unpacked at `zip_utils.py:88-138` without checking entries: CONFIRMED. Policy list does not contain `zip` (`datasources-config.yaml:145`); nested ZIPs are skipped at `zip_utils.py:120-122`.
- C1.5 Non-ZIP files written immediately at `file_datasource_service.py:280`: PARTIAL; behaviour confirmed, line is now `:303-312`.
- C1.6 Rollback is per ZIP only, so `valid.pdf` + `invalid.zip` leaves `valid.pdf`: CONFIRMED (`:264-270`, `:331-337`). No upfront validation exists.
- C1.7 Reuse the same list and helpers: CONFIRMED available (`index.py:1889-1917`).
- C1.8 Keep skips of directories, `./..`, `._*` (`zip_utils.py:75-85`): CONFIRMED present. Whether `__MACOSX/` or `.DS_Store` need skipping: see AC8 below.
- C1.9 Collect all offending entries, not the first: no existing mechanism in `expand_zip_file`; `excluded_filenames` already returns all matches.
- C1.10 `help` is never displayed by the UI, so names must be in `detail`/`message` as one string, not a list: CONFIRMED (coordinator-verified handler behaviour, Purpose C; backend: `ZipExtractionError.detail` is `str` `zip_utils.py:36`, `help_text` goes to `help` `kb_files.py:60,87`).
- C1.11 Both routes (and `UpdateFileDatasourceUseCase`) propagate `ZipExtractionError` as 422 without changing datasource state: CONFIRMED by code order (see C2.9); no test covers it.
- C1.12 Tests to add in `test_file_datasource_service.py` and `test_index.py` (POST and PUT with MP4 ZIP): no such tests exist; `test_index.py:1537` covers POST with a mocked `process_files_batch` and an empty-archive error only.

Comment 2, 2026-12-07, Viktor Voloshyn (PO analysis):
- C2.1 Entries never checked; `expand_zip_file` decompresses every entry; 14362 left `zip_utils.py` untouched; both routes map `ZipExtractionError` to 422 at `kb_files.py:55`, `:82`: CONFIRMED.
- C2.2 14362 "not on main", ~10 commits behind, conflicts and lines shifted ~23 in `file_datasource_service.py`: REFUTED for this branch (helpers present; line numbers differ from comment 1's, e.g. `:280` -> `:303`).
- C2.3 Correction: `expand_zip_file` has no config access today and decompresses before any filtering: CONFIRMED (`zip_utils.py:116-134`; only skips precede `_read_zip_entry`).
- C2.4 Correction: reported names are flattened, `a/clip.mp4` appears as `clip.mp4`; use the full in-archive path: CONFIRMED (`_flat_name_for_entry` returns the basename, `zip_utils.py:80-85`; `expand_zip_file` returns it). The full path is `info.filename` (`:115`).
- C2.4a Duplicate basenames: SUPERSEDED by the user decision above. An earlier coordinator resolution (first wins, report only entries that would be stored, with the known limitation that `b/clip.mp4` is hidden) no longer applies. Current rule: check after the structural skips and before the duplicate skip; report every offending full path once, in archive order. Verdict unchanged; only the list grows. Duplicate-skip behaviour for storing is unchanged and pinned by `test_expand_zip_file_skips_duplicate_basenames` (`test_file_datasource_service.py:571`).
- C2.5 Correction: update use case lives in `use_cases/datasource/`, not `service/datasource`: CONFIRMED path (`update_file_datasource_use_case.py`). Comment 1 named the class without a path.
- C2.6 Batch atomicity, mixed request leaves `valid.pdf` in storage: CONFIRMED (C1.6). Decision D6, check names of every ZIP before any write: no pre-pass exists; ZIP bytes are read inside the worker (`:289`) and `process_files_batch` is the shared entry for both routes.
- C2.7 Check applies to entries that would be stored (after skips of folders, hidden system entries, nested ZIPs); nested ZIP content neither checked nor stored: PARTIAL. Nested ZIPs are skipped, never opened (`:120-122`): CONFIRMED. "Hidden system entries": only `._` basenames are skipped (see AC8). "Entries that would be stored": amended for duplicates by the user decision (duplicates are now checked).
- C2.8 422 shape `{"error":{"message","details","help"}}`; UI reads one details string, `details[0].msg`, or message, never help; put all names in one string and pin with a backend test: CONFIRMED (backend `main.py:1980-1982`; handler per Purpose C, coordinator-verified). The top-level request-model path raises `RequestValidationError` (`index.py:1926`), a different shape, not inspected.
- C2.9 "Not verified: rejected PUT leaves datasource record untouched": CONFIRMED by reading (see AC2/D4 below). No test asserts it for a ZIP failure.
- C2.10 Existing tests at `test_file_datasource_service.py:478` and `:498` assert every extension passes a ZIP and must be updated: REFUTED as stated (see S.7).
- C2.11 No test exists for a PUT with a ZIP: CONFIRMED (no `.zip`/`ZipExtractionError` use in PUT tests of `test_index.py`; `test_update_file_datasource_use_case.py` has no zip case).
- C2.12 Out of scope: zip-bomb limits, existing datasources holding unsupported files: not code facts. Zip-bomb limits live in `zip_utils.py:28-30,55`; `validate_retained_files` (`:117`) already blocks a PUT that keeps a stored excluded file.
- C2.13 PO decisions: same list and normalisation, no second list: matches the convention (`index.py:1899`). Names checked before content read; full path in message: see C2.3/C2.4/user decision. Names of every ZIP checked before any write: see C2.6. All names in one text, shape pinned by test: see C2.8. Work starts after 14362 merge: condition met per the coordinator. These are design decisions, not code facts.
- C2.14 Sizing in comment (M 17/36, due 2026-12-21, Fix Version 2.78.0): not checkable from code.

### Story (adopted)
Source: `docs/superpowers/tasks/2026-12-16-epmcdme-16343/story.md`, approved 2026-12-07, written before 14362 merged. Its sibling attachments (old analysis, 17/36) are not adopted. Marks: CONFIRMED / REFUTED / OUTDATED / OPEN / AMENDED, against the current tree and the user decision.

Story context:
- S.1 "Helpers, extension list and front-end display exist only on the unmerged 14362 branch; not on main; branch ~10 commits behind": OUTDATED. Backend present in this tree (`index.py:1886-1929`, `datasources-config.yaml:145`, `file_datasource_service.py:117`; main commit `307d7f0f0` per coordinator); frontend `f5086eef5` on codemie-ui main (coordinator-verified).
- S.2 "Branch does not check ZIP entries": CONFIRMED (`zip_utils.py:115-136`; no policy import).
- S.3 "On main the upload screen shows no such error": OUTDATED (Purpose C).
- S.4 "Files are unpacked and written before any filter; mixed batch leaves the valid file": CONFIRMED (`zip_utils.py:134`, `file_datasource_service.py:264-270,303-312,331-337`).
- S.5 "Names shortened to file name": CONFIRMED (`zip_utils.py:80-85`).
- S.6 "No branch exists for this ticket": OUTDATED; the current checkout is `EPMCDME-16343-validate-zip-entries` (clean at start).
- S.7 "Two existing tests assume every extension passes a ZIP and must change": REFUTED. The candidates are `test_expand_zip_file_includes_unknown_extensions` (`test_file_datasource_service.py:515`, `script.sh`) and `test_expand_zip_file_includes_all_non_zip_files` (`:535`, `doc.pdf`, `notes.md`); also `..._includes_plain_text_files` (`:589`, `readme.md`, `notes.rst`) and `..._yields_supported_files` (`:483`, pdf, txt). Test configuration yields the real YAML list `[.mp4]` plus baseline `mp4` (no fixture override; `test_index_models.py:74`), so none of `sh`, `pdf`, `md`, `rst`, `txt` is excluded and each assertion stays true. Only their comments ("Unknown extensions pass through", "All non-ZIP files are extracted") would describe an unconditional rule. No ZIP test in this file uses `mp4` (mp4 occurs only at `:106-138`). The "lines `:478`/`:498`" cited by the comments are `_make_zip_bytes` and `test_expand_zip_file_returns_correct_bytes` (`report.txt`).
- S.8 Complexity "M (17/36)": stale per coordinator; not a code fact.

Acceptance criteria:
- AC1 Create rejected, no datasource and no files, message names `a/clip.mp4` with its path: PARTIAL. No datasource is created (`FileDatasourceProcessor` built after `process_files_batch`, `kb_files.py:79-90`); a ZIP rejected before any write stores no files of its own. Full path is not available from today's `expand_zip_file` return (flat names, C2.4); it is available as `info.filename`. Other files of the same request can remain (AC4).
- AC2 Update rejected, datasource keeps exactly its files, same message: CONFIRMED for record and stored files by code order. Before `upload_and_prepare_files` (`use_case:93`) `execute` only reads or validates (`find_or_raise`, `validate_retained_files`, `compute_file_changes`, `validate_project_change` which writes only a log line `:201`); record and file-list writes are in `init_index` (`file_datasource_update_processor.py:84-117`) after it; removed-file deletion from the index is background (`:302-320`); no stored file is deleted before the upload. Router maps `ZipExtractionError` at `kb_files.py:55`. Caveat: new files of the same request written by other workers stay in storage but are not referenced by the record.
- AC3 Several offending files, all names in one error text, not list/help: OPEN (not implemented). Mechanism exists: `excluded_filenames` returns all matches and `excluded_extensions_message` yields one string (`index.py:1899-1917`); `ZipExtractionError.detail` is `str`; UI shows a `details` string (Purpose C). `expand_zip_file` today raises on the first problem only. With the user decision, repeated basenames in different folders are all listed.
- AC4 Valid file + rejected ZIP: nothing stored: OPEN (today the valid file stays: `:303-312`, `:331-337`; no batch cleanup, no pre-pass).
- AC5 Message shown on screen: CONFIRMED given backend puts names in `details` (UI reads `parsedError.details` string; `dataSources.ts:669,723`; coordinator-verified). D5 condition met.
- AC6 Capital-letter extension rejected the same way: CONFIRMED for the mechanism: `get_file_extension` lowercases (`core/utils.py:772`) and `excluded_filenames` lowercases again (`index.py:1909`); config entries normalised (`:1895`). Pinned only for top-level names (`test_file_datasource_service.py:106`, `CLIP.MP4`), not for ZIP entries.
- AC7 Supported-only ZIP accepted, create and update: CONFIRMED today (`test_file_datasource_service.py:672-719`, `:483`); no route-level test of a real ZIP on either route.
- AC8 Folders, hidden system entries, nested ZIP ignored, no rejection: PARTIAL. Ignored today: directories (`:77`), `._*` basenames incl. `__MACOSX/._x` (`:83`), nested `.zip` (`:120`). Not ignored: `.DS_Store` (stored today), non-`._` `__MACOSX/*` files. The check is extension-based, so `.DS_Store` (`splitext(".DS_Store")` has empty extension) and `Thumbs.db`-type entries are not rejected unless their extension is excluded; a `__MACOSX/clip.mp4` entry (not `._`) would be rejected. A bare `.mp4` basename has no extension and passes (pinned for retained names `test_file_datasource_service.py:120`). Under the user decision the structural skips (dirs, `._*`, nested `.zip`) still precede the check, so AC8 outcome is unchanged.
- AC9 Test list vs existing tests: OPEN. Exists: valid ZIP flows (`:483`, `:672-719`), retained-file policy (`:106-138`), retained-file "nothing written" on update (`test_update_file_datasource_use_case.py:75-113`), POST `ZipExtractionError` -> 422 with a mocked batch, `error.message` only (`test_index.py:1537-1555`). Missing: ZIP with excluded entry on create and update; several offending files (including a repeated basename in two folders); mixed batch; capital letters inside a ZIP; error body with all names in `details`; rejected update leaving record and files unchanged for a ZIP.

Out of scope NG1-NG3: NG1 satisfied (14362 merged). NG2 zip-bomb limits unchanged (`zip_utils.py:28-30,55`). NG3 existing datasources with unsupported files: retained-file check exists (`:117`), no reindex change found.

Decisions:
- D1 work starts after 14362 merge: condition MET (S.1).
- D2 same list and normalisation, no second list: CONFIRMED available (`index.py:1889-1913`, convention `:1899-1903`).
- D3 names checked before content read, full path, only entries that would be stored (after skips of folders, hidden system entries, nested ZIPs): AMENDED by the user for duplicates only (repeated names are checked and reported). Other skips stay. Skips exist (`zip_utils.py:77-84,120`); nested content is never opened. Name-check-before-read has no counterpart: `_read_zip_entry` runs inline per entry (`:134`). "Hidden system entries": `._*` only (AC8). The existing structure does not allow the amended check without separating the structural skip from the dedup (see User decision).
- D6 pre-check every ZIP's names before any file of the request is written; other batch failures unchanged: OPEN. No pre-pass exists; ZIP bytes are first read inside each worker (`:289`); the shared entry for both routes is `process_files_batch` (`:317`).
- D4 create and update reject and leave state unchanged; update failure behaviour verified in the work: CONFIRMED for state (AC2); the verification the story asks for is done by reading, no test.
- D5 front-end reads one error text; all names in that text; back-end test pins shape; if front end not merged AC5 not met: front end merged (S.1, Purpose C); condition MET; shape test OPEN (AC9).

Open Questions in story: "None". Newly surfaced from the checks: see Section 6.

### Consumers of Changed Contracts
- `expand_zip_file` signature/behaviour: one prod caller `file_datasource_service.py:294`; tests `test_file_datasource_service.py` `TestExpandZipFile` (`:482+`). Return value is flat `(basename, bytes)`; the full path is not exposed to callers.
- `_flat_name_for_entry` (`zip_utils.py:75`): one caller (`:116`), no tests.
- `ZipExtractionError`: raised in `zip_utils.py` and `file_datasource_service.py:284,296`; caught only at `kb_files.py:55,82`. Test: `test_index.py:1537` (POST, mocked `process_files_batch`). UI consumers of the resulting error body: `handleMultipartError.ts` via `dataSources.ts:669,723` (Purpose C).
- `excluded_filenames` / `excluded_extensions_message`: callers `index.py:1924`, `file_datasource_service.py:123,125`; tests `test_file_datasource_service.py:106-138`, `tests/codemie/rest_api/models/test_index_models.py`. Neither de-duplicates repeated names.
- `process_files_batch`: callers `kb_files.py:79`, `file_datasource_service.py:379`; patch point `kb_files.FileDatasourceService.process_files_batch` (`test_index.py:1536`).

### Architecture and Layers Affected
- Router (`routers/index/kb_files.py`) -> use case (`use_cases/datasource/update_file_datasource_use_case.py`, PUT only) -> service (`service/datasource/file_datasource_service.py`) -> util (`service/datasource/zip_utils.py`) -> request model / policy (`rest_api/models/index.py`) -> config (`datasource/datasources_config.py`, YAML) -> file repository (`FileRepositoryFactory`); PUT also `datasource/file/file_datasource_update_processor.py`.

### Integration Points
- File repository `write_file`/`delete_file`; `FileDatasourceProcessor` / `FileDatasourceUpdateProcessor` (background reindex, source of the "No chunks were imported..." message after save). Frontend error rendering in the separate `codemie-ui` repository (Purpose C).

### Patterns and Conventions
- Static service methods; `ExtendedHTTPException(code, message, details, help)` for 422s; `ZipExtractionError(message, detail, help_text)` for archive content issues.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/` present (error-handling, api, testing, service-layer guides); not read in detail. Prior task artefacts: `docs/superpowers/tasks/2026-10-16-file-datasource-common-extension-exclusion/` (analysis, plan), `docs/superpowers/tasks/2026-08-03-epmcdme-13212-file-datasource-upload-limit/plan.md`; adopted story `docs/superpowers/tasks/2026-12-16-epmcdme-16343/story.md`.

### Architectural Decisions
- See "Decisions Already in the Code", "User decision", "Ticket Comments", "Story (adopted)". No ADR found.

### Derived Conventions
- Policy lives in `rest_api/models/index.py` and is reused by service code; `zip_utils.py` has no policy of its own.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/service/datasource/test_file_datasource_service.py`: retained-file policy (`:106-138`, incl. `test_empty_policy_still_blocks_mp4` `:134`), `TestExpandZipFile` (`:482+`, incl. duplicate-basename skip `:571`), `TestUploadAndPrepareFilesZip` (`:658+`; expand, multiple files, empty archive, JSON entries). Helper `_make_zip_bytes` `:473`.
- `tests/codemie/rest_api/routers/test_index.py`: POST zip error mapped to 422 via mocked `process_files_batch` (`:1537`); fixtures `_FILE_POST_URL`, `_FILE_PUT_URL`, `_FILE_DS_NAME`, `auth_headers`, `app_client`. ZIP tests on PUT: none.
- `tests/codemie/use_cases/datasource/test_update_file_datasource_use_case.py`: `TestExecuteRetainedExcludedFiles` (`:75`) asserts 422 and nothing written for a retained mp4 (`_assert_nothing_written`); no ZIP case.
- `tests/codemie/rest_api/models/test_index_models.py`: request-model extension validation.
- No test uploads a ZIP containing an excluded entry anywhere. No test pins the error body shape for a ZIP error beyond `error.message` (`test_index.py:1555`).

### Testing Framework and Patterns
- pytest, FastAPI `TestClient` (`app_client`), `unittest.mock` patches on `codemie.rest_api.routers.index.kb_files.*`; `monkeypatch` of `FILE_CONFIG.excluded_extensions` used for policy variants; in-memory zips via `zipfile` + `io.BytesIO`.

### Coverage Gaps
- ZIP + excluded extension on POST and PUT; several offending entries incl. a repeated basename in two folders; mixed batch (valid file + rejected ZIP); capital-letter entry; nested-path entry naming; backslash path naming; error body shape (all names in `details`); PUT rejection leaving the record and files untouched.

---

## 5. Configuration and Environment

### Environment Variables
- `FILE_DATASOURCE_UPLOAD_MAX_WORKERS`, `FILE_DATASOURCE_MAX_UPLOAD_COUNT`, `FILE_DATASOURCE_MAX_UPLOAD_TOTAL_SIZE`, `FILES_STORAGE_MAX_UPLOAD_SIZE` (via `config`).

### Configuration Files
- `config/datasources/datasources-config.yaml:141-145` `loaders.file_loader.excluded_extensions: [.mp4]`; loaded once at import (restart on change). ZIP limits are constants in `zip_utils.py:28-30`.

### Feature Flags and Deployment Concerns
- None found.

---

## 6. Risk Indicators

- Same policy, two sites: the top-level check (`validate_files_not_disallowed`) stays in place if the entry check is added; the entry check would be a second site for the one policy (Existing Implementations, Purpose A).
- Flattened names vs full path: `expand_zip_file` returns basenames (`zip_utils.py:80-85`); the ticket, comment C2.4 and story AC1/D3 want `a/clip.mp4`. The full path exists only as `info.filename` inside the loop.
- User decision, all offending paths (supersedes the first-wins resolution): the check must see entries after only the structural skips and before the duplicate skip, so `a/clip.mp4` and `b/clip.mp4` are both reported. The current code interleaves structural skip, flattening, nested-ZIP skip and dedup in one loop (`zip_utils.py:116-125`; `_flat_name_for_entry` merges skip and flatten), so a check added inside the loop after `:123` would miss repeats. Minimal shape: one structural-skip predicate shared by a name pre-pass and the main loop; dedup and file-count guard stay in the main loop; de-duplicate identical paths in the pre-pass (`excluded_filenames` does not). Failure order: entry-count guard (`:109`), then the pre-pass before any content read (before `:126`, `:134`). Verdict unchanged; story D3 amended for duplicates only.
- Report-format edge cases from the decision: reported names are raw `info.filename` (backslashes kept), so a Windows-style archive shows `subdir\clip.mp4`; the dedup of storing stays case-sensitive (`seen_names`, `zip_utils.py:95,123`), while the extension verdict is case-insensitive, so `CLIP.MP4` and `clip.mp4` in different folders are separate paths in the list. A very large list of offenders in one `details` string has no cap in the existing helpers (`excluded_extensions_message`, `index.py:1913`).
- Batch atomicity (story AC4, D6): `process_files_batch` (`:331-337`) writes in parallel with per-ZIP rollback only; a mixed request leaves valid files in storage and keeps writing after one worker fails. No pre-pass exists; ZIP bytes are first read inside the worker (`:289`). Speculative: a pre-pass over every ZIP needs the upload bytes or entry names obtained before the writes, and the worker's later read of the same `UploadFile` must still see the content.
- Error shape vs UI contract (resolved constraint): the UI shows only `details` (string), `details[0].msg`, or `message`, never `help`; array `details` truncate to the first item. All offending full paths must go in one `details` (or `message`) string. Two 422 shapes already coexist (`RequestValidationError` for top-level files). Frontend verified by the coordinator, not re-read here.
- Story vs code on tests: the story's "two existing tests must change" is refuted (S.7); no existing ZIP assertion conflicts with the new rule; the pass-through test comments become inaccurate. The story's AC9 list (create+update, several files, mixed batch, capital letters, valid ZIP, error shape, unchanged update) is mostly absent today (Section 4 gaps).
- Hidden-system-entry scope (story AC8): code skips only dirs, `._*` basenames, nested ZIPs and duplicates; `.DS_Store` and non-`._` `__MACOSX/*` files are stored today, so "ignored as today" is exact only for `._*`. Extension check does not reject `.DS_Store`; it would reject `__MACOSX/clip.mp4`.
- Stored files of a rejected request: on PUT, files written by other workers of the same request stay in storage unreferenced by the record (no cleanup), which story AC2 ("keeps exactly the files it had") does not distinguish from the record's file list. Datasource record and removed-file handling are unaffected (`init_index` and background deletion run after the upload).
- Earlier recorded non-goal: `2026-10-16-.../plan.md:23` ("ZIP contents untouched") conflicts with the story and PO decisions here; no code comment reflects either.
- Stale references: comment line numbers (`:280`, `:478`, `:498`), hash `8c2e0841c`, the story's "14362 not on main" and "no branch exists" do not match this tree.
- No PUT-with-ZIP test, no mixed-batch test, no error-shape test exists; AC5/AC9 need both routes.

---

## 7. Summary for Complexity Assessment

The defect sits in one pipeline: `kb_files.py` (POST/PUT) -> `FileDatasourceService.process_files_batch` -> `_process_upload_file` -> `zip_utils.expand_zip_file`. The extension policy (`excluded_filenames`, `excluded_extensions_message`, YAML list) already exists in this tree (EPMCDME-14362 backend dependency resolved; frontend handler on `codemie-ui` main as `f5086eef5`, no frontend change in scope) and is applied to top-level filenames and retained files only. `ZipExtractionError` and its 422 mapping exist at both routes, with `str` details. The code surface is `zip_utils.py`, `file_datasource_service.py` (batch handling) and the two policy helpers in `index.py`; routers, use case and processors hold no ZIP logic.

The comments, the adopted story (AC1-AC9, D1-D6) and the user decision add scope the ticket description does not state: full in-archive paths (returned names are flat today), a pre-check of every ZIP's names before any write in the request (today files are written in parallel with per-ZIP rollback only), all offending names in one `details` string pinned by a backend test, rejection of capital-letter extensions, and reporting of every offending path including repeated basenames. The last one means the check must run after the structural skips and before the duplicate skip, which the current single loop with `_flat_name_for_entry` (skip and flatten merged) does not allow without separating the structural-skip predicate from the dedup. Checked against the code: root cause, flattening, batch leftovers, the PUT record staying unchanged (record and file-list writes are only in `init_index`, after the upload), and the UI contract hold. The story's "14362 not merged", "no branch" and "two existing tests must change" are outdated or refuted. AC8 holds in outcome (`.DS_Store` has no extension) but "ignored as today" is exact only for dirs, `._*` and nested ZIPs. AC3, AC4, D3 (name check before content read) and D6 are not implemented.

Technical novelty is low (layers, error type and helpers exist). Test posture: service-level ZIP flow and retained-file policy are well covered; POST has one mocked ZIP-error route test; PUT, mixed batch, several offenders (incl. repeated basenames), capital letters, error body shape and excluded-entry cases have none. Key risk factors: batch atomicity and the missing pre-pass (bytes first read inside workers), the loop restructuring needed for the all-paths rule, the hidden-entry scope, and the earlier non-goal at `plan.md:23`.

---

## 8. External References

- `/home/user/projects/CODEMIE_NEW/codemie/docs/superpowers/tasks/2026-12-16-epmcdme-16343/ticket-comments.local.md`: resolved and read in full (2 comments); facts folded into Section 2, "Ticket Comments".
- `/home/user/projects/CODEMIE_NEW/codemie/docs/superpowers/tasks/2026-12-16-epmcdme-16343/story.md`: resolved and read in full (AC1-AC9, NG1-NG3, D1-D6, no open questions); facts folded into Section 2, "Story (adopted)".
- `/home/user/projects/CODEMIE_NEW/codemie-ui` (frontend, local main 12 behind origin/main): verified by the coordinator, not read by this agent. Facts: `src/utils/handleMultipartError.ts` (commit `f5086eef5`; `8c2e0841c` does not exist there) shows `parsedError.details[0].msg` (array) ?? `details` (string) ?? `parsedError.message` ?? fallback, never `help`; `parsedError = errorData.error` at `src/utils/api.ts:250,290,536`; callers `src/store/dataSources.ts:669` (create), `:723` (update). Frontend dependency resolved.
- EPMCDME-14362 commit `307d7f0f0` on main: reported by the coordinator; hash not verifiable here, helpers present in tree. EPMCDME-14362 and EPMCDME-13289 are tracker keys.
- User decision on duplicate basenames (report all offending paths; D3 amended for duplicates): supplied by the coordinator in-session, not in a file.
- In-repo related artefacts: `docs/superpowers/tasks/2026-10-16-file-datasource-common-extension-exclusion/` (plan and analysis of the earlier policy work).
