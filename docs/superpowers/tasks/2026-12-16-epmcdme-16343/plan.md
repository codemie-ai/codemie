# EPMCDME-16343 Reject ZIP uploads with unsupported entries - Implementation Plan

**Goal:** POST and PUT `/v1/index/knowledge_base/file` reject a ZIP whose entry names carry an excluded extension (422, one `details` string, nothing written). `spec.md` is binding; AC10/AC11 name the test cases. Commit per task using the repository's existing convention. New `zip_utils` tests go in a new `tests/codemie/service/datasource/test_zip_utils.py`; `TestExpandZipFile` stays unedited.

## Pre-pass mechanism: central directory only, on the existing stream

Chosen: `zipfile.ZipFile(file.file)` on the upload's own seekable stream, `infolist()`, `seek(0)` in a `finally`.
- Today `_process_upload_file` reads one whole upload (`file_datasource_service.py:289`), at most `FILE_DATASOURCE_UPLOAD_MAX_WORKERS` (3) at once: peak about 3 x 100 MB (`FILES_STORAGE_MAX_UPLOAD_SIZE`). A request holds up to 10 x 100 MB (`FILE_DATASOURCE_MAX_UPLOAD_TOTAL_SIZE`).
- Bytes read once and passed on: every ZIP stays resident until a worker takes it, up to 1000 MB against 300 MB. Rejected.
- Spooled temp file: Starlette already spools each upload to a `SpooledTemporaryFile`, so a copy only adds disk IO. Rejected.
- Central directory: reads the end record and about 46 bytes plus name per entry, no payload, no decompression. Memory is the `ZipInfo` list the worker builds anyway. It runs serially before the pool, so no stream is shared across threads. Python >=3.12.
- Not measured (no shell in this run). Task 5 pins "payload not read" with a byte-counting test. Residual: a hostile central directory is parsed twice.
- Rewind failure: the `seek(0)` can itself fail (a closed stream raises `ValueError`). That error propagates raw, see Task 5.

## Tasks

### Task 1: Display escaping helper
**Files:**
- Create: `src/codemie/service/datasource/zip_entry_text.py`
- Test: `tests/codemie/service/datasource/test_zip_entry_text.py`

Test-first: yes - parametrized `escape_for_display` cases fail on import: AC11 controls (newline, CR, tab, ESC, NUL, DEL, C1, U+2028, bidi U+202E) give `\xNN`/`\uNNNN`; `\` gives `\\`; `é`, CJK, U+200D, U+FEFF stay; a 100000-char name keeps its length.

New pure module: `def escape_for_display(text: str) -> str`. Set and form per spec "Rendering"; no truncation.

### Task 2: Optional suffix in `excluded_extensions_message`
**Files:**
- Modify: `src/codemie/rest_api/models/index.py:1913-1917`
- Test: `tests/codemie/rest_api/models/test_index_models.py`

Test-first: yes - `excluded_extensions_message(listed, omitted=[("b.mov", "mov")])` ends `, ... and 1 more.` and lists `.mov`; `TypeError` today. A call without `omitted` returns the old text.

Add keyword-only `omitted: list[tuple[str | None, str]] | None = None`: names from `offending`, extensions from both, N = `len(omitted)`. Of `omitted` only `len(omitted)` and the extensions are used, the names are ignored; the extension sentence must cover every offender, so the extensions of the omitted ones are required. No signature change beyond the new keyword. Other callers untouched (NG1).

### Task 3: Shared structural predicate and `is_zip_filename`
**Files:**
- Modify: `src/codemie/service/datasource/zip_utils.py:75-125`
- Test: `tests/codemie/service/datasource/test_zip_utils.py`

Test-first: yes - `is_zip_filename` fails on import: true for `a.zip`, `A.ZIP`, `zip`; false for `a.zip.txt`, `a.pdf`, `""`, `None`. `zip` pins the worker's exact expression (`split(".")[-1].lower()`).

Add `is_zip_filename(name: str | None) -> bool`. Merge `_flat_name_for_entry` and the nested-`.zip` test (`:119-122`) into one predicate over an entry that returns the flat name (`str`) of an entry that survives the structural skips and `None` otherwise; the main loop and Task 4 both use it. Dedup and the file-count guard stay in the loop; the nested-ZIP warning stays in the loop, once per entry. Behaviour-preserving: existing `TestExpandZipFile` tests pin it.

### Task 4: Name check and error constructor
**Files:**
- Modify: `src/codemie/service/datasource/zip_utils.py`
- Test: `tests/codemie/service/datasource/test_zip_utils.py`

Test-first: yes - fails on import. AC8/AC9/AC11 cases: `a/clip.mp4`, `CLIP.MP4`, `subdir\clip.mp4` shown `subdir\\clip.mp4`, `a/b\c.mp4` shown `a/b\\c.mp4`; `a\.mp4` and `dir.mp4\file` not reported (flat names `.mp4` and `file` have no excluded extension, so an archive accepted today stays accepted); `a/` + `b/clip.mp4` both listed; same path twice once; dir, `._x.mp4`, `__MACOSX/._x.mp4`, nested `a.zip` never reported; `.DS_Store` passes, `__MACOSX/clip.mp4` rejected; `details` is one `str` `videos.zip: a/clip.mp4`; same path in two archives, same archive name twice, listed separately; 10 no suffix, 11 `, ... and 1 more`, `.mp4` plus `.mov` in the extension sentence for 12; escaped names still cap by count, no raw control character, one 70000-char name in full.

New in `zip_utils.py`:
```python
MAX_LISTED_UNSUPPORTED_ENTRIES = 10
class UnsupportedEntry(NamedTuple): archive: str | None; path: str; ext: str
def unsupported_entries(infos: Iterable[zipfile.ZipInfo]) -> list[tuple[str, str]]  # (raw path, ext), never raises
def unsupported_entries_error(entries: Sequence[UnsupportedEntry]) -> ZipExtractionError
```
`unsupported_entries` takes the flat name from the Task 3 predicate and runs `excluded_filenames([flat_name])` on it, so the extension test sees the name the worker would store (the worker stores `os.path.basename(filename.replace("\\", "/"))`; raw `a\.mp4` would give ext `mp4` where the stored `.mp4` has none). On a hit it keeps the raw `info.filename` as the path of the pair. Only the extension test uses the flat name; the pair, the de-duplication of repeated identical raw paths (no basename dedup) and the display stay raw, as in spec "Rendering" and AC9. Archive order is kept. The constructor lists the first 10 as `<archive>: <path>` (bare path when `archive is None`), passes the rest as `omitted` (Task 2), escapes archive and path (Task 1), puts the one sentence in `detail`; `message` says the archive holds unsupported files, `help_text` is advisory.

### Task 5: Stream pre-pass and `expand_zip_file` check
**Files:**
- Modify: `src/codemie/service/datasource/zip_utils.py:88-138`
- Test: `tests/codemie/service/datasource/test_zip_utils.py`

Test-first: yes - `expand_zip_file(zip_with_mp4)` returns files today. Cases: bare path without `archive_name`, `videos.zip: a/clip.mp4` with it; entry-count error (10001 entries incl. an mp4) wins; 1001 files incl. an mp4 gives the offender error; a bomb without mp4 keeps its error; `unsupported_entries_in_stream` returns offenders with `tell() == 0` after success, garbage bytes, an over-cap archive (both `[]`, `tell() == 0`) and a stream whose `read` raises `OSError` (`[]`); a stream whose `seek` raises (closed `BytesIO` and a wrapper whose `seek` raises `OSError`) propagates that error and does not return `[]`; a non-listed primary error (stream `read` raising `RuntimeError`) with a failing `seek` surfaces the seek error with the `RuntimeError` as `__context__`; a 5 MB stored entry behind a counting `BytesIO` shows under 1 MB read.

Add `unsupported_entries_in_stream(stream: BinaryIO) -> list[tuple[str, str]]`: opens `ZipFile` and runs `unsupported_entries` over `infolist()`. It returns `[]` for invalid, over-`_ZIP_MAX_ENTRY_COUNT` or unreadable-ZIP content (catch `BadZipFile`, `OSError`, `ValueError`, `EOFError`, `struct.error`, around the `ZipFile` work only, not around the rewind). The rewind is `stream.seek(0)` in a `finally` and is not guarded: if the stream cannot be rewound the worker's `file.file.read()` (`file_datasource_service.py:289`) would read from the wrong offset, so it fails loudly. The seek error propagates raw, not wrapped as `ZipExtractionError`: it is a server-side stream fault, not a bad archive, so the 422 "fix your ZIP" mapping would mislead, and wrapping adds a type nothing handles. A raw error reaches the generic handler as a 500. A failing seek replaces a primary exception only as Python's normal chaining: the primary stays as `__context__`, nothing is swallowed. A successful return always leaves `tell() == 0`. No "never raises" claim for this function; `unsupported_entries` (Task 4) keeps it.

`expand_zip_file(zip_bytes, archive_name: str | None = None)`: after the entry-count guard (`:109`), before the loop, run the name check and raise `unsupported_entries_error`.

### Task 6: Batch pre-pass in `process_files_batch`
**Files:**
- Modify: `src/codemie/service/datasource/file_datasource_service.py:289-344`
- Test: `tests/codemie/service/datasource/test_file_datasource_service.py`

Test-first: yes - mixed batch fails today. Real `UploadFile(file=BytesIO(...), filename=...)`, mocked repo: `valid.pdf` + mp4 ZIP raises `ZipExtractionError` with `write_file` never called; offenders across ZIPs in request order with archive names; same path in two archives; two uploads named `videos.zip`; 10 and 11 offenders across ZIPs; offenders past the 10th counted before any write; corrupt ZIP before an offender ZIP fails with the offender error, a corrupt ZIP alone with "Invalid ZIP archive"; a valid ZIP succeeds and the worker sees `file.file.tell() == 0`; after rejection `tell() == 0` for every upload; non-ZIP and filename-less uploads are not opened; an upload whose `file.seek` raises propagates that error raw out of `process_files_batch` (not `ZipExtractionError`) with `write_file` never called.

In `process_files_batch`, after the empty check and before the pool: for each upload with `is_zip_filename(file.filename)`, call `unsupported_entries_in_stream(file.file)`, tag results `UnsupportedEntry(file.filename, ...)` by position, aggregate, raise `unsupported_entries_error` when any. A rewind failure from the pre-pass is not caught: it aborts the request before any write. The "readable by the worker also when the pre-pass fails" outcome holds for every pre-pass result except an unrewindable stream, which fails loudly (Task 5). In `_process_upload_file` use `is_zip_filename` (`:293`) and pass `archive_name=file.filename`. Fixtures: `TestUploadAndPrepareFilesZip._make_upload_file` sets `f.file = io.BytesIO(content)`; `TestProcessFilesBatch._make_upload_file` sets `f.file = io.BytesIO(b"")` (spec'd mock has no `file`).

### Task 7: Route and use-case regression tests
**Files:**
- Test: `tests/codemie/rest_api/routers/test_index.py`
- Test: `tests/codemie/use_cases/datasource/test_update_file_datasource_use_case.py`

Test-first: yes - POST and PUT reach the writers or return 200 before Tasks 4-6. Real service, real ZIP bytes in multipart, patches as in `test_post_file_datasource_success` plus `get_current_repository` in `file_datasource_service`. POST: `videos.zip` holding `a/clip.mp4` gives 422, `details` a `str` with `videos.zip: a/clip.mp4`, no `FileDatasourceProcessor`, no `write_file`; also `CLIP.MP4`, `subdir\clip.mp4` shown `subdir\\clip.mp4`, a newline entry (no `\n` in `details`, the `logger.warning` text in `codemie.rest_api.main` has none), `valid.pdf` + rejecting ZIP writes nothing, a valid ZIP gives 200 and writes `doc.pdf`. PUT through the router (patch `FileDatasourceService.find_or_raise`, `Ability` in the use-case module, `FileDatasourceUpdateProcessor`): same 422 body, processor not built, `index.update` and `write_file` not called; a valid ZIP gives 200. Use-case test: a rejected ZIP leaves record and files unchanged.

## Negative-constraint pass
- No second list, no change to direct or retained checks (NG1): Task 2 keeps the default text; Tasks 4-5 call `excluded_filenames`.
- Names before content: Task 5 byte count. Not a list, not in `help`: Task 4.
- No new skips, nested ZIPs not opened (NG5): Tasks 3-4. The flat name feeds only the extension test, never what is stored or shown: Tasks 3-4. No truncation (NG7): Tasks 1, 4.
- No batch cleanup (NG6), no frontend change (NG4): no task touches them.
- No quality-gate, browser or review task: Stage 7 owns them.
