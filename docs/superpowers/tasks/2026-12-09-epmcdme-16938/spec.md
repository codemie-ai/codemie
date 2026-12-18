# EPMCDME-16938: Bounded encoding detection and shared converted text for subagents

## Context

A large text attachment is slow to prepare. `FileObject.to_string_content` (`src/codemie_tools/base/file_object.py:125-144`) gives the whole buffer to `chardet.detect`. The ticket reports 99 s for about 67 MB, against 0.057 s for a direct UTF-8 decode. This number is unverified. Each subagent child also loads the file and builds its own converted-text dict (`assistant_service.py:655`, `toolkit_service.py:1627-1637`). On a cache miss, `Utf8SafePlainTextConverter` (`utf8_safe_plain_text_converter.py:35-65`) has its own whole-buffer `charset_normalizer` call.

Two ticket premises are out of date. Both fixes are already on main.
- EPMCDME-16937: the warm-cache path (`markdown_cache_service.py:63-70`) uses strict UTF-8 and no chardet.
- EPMCDME-15952: up to `SUBAGENT_BUILD_MAX_WORKERS` (4) children build at once (`assistant_factory.py:63-98`).

Four callers still reach the detector: `file_analysis/toolkit.py:169`, `file_analysis/csv/tools.py:165`, `file_analysis/file_analysis_tool.py:146` and `data_management/workspace/workspace_script_runner.py:131`. Today `to_string_content` has no tests.

## Design

### Decode helper (`file_object.py`)

One bytes-to-text helper in `file_object.py` holds the whole ladder. `to_string_content(bytes) -> str` keeps its signature and its "never raises" rule, and calls the helper. A `str` input returns unchanged. Bytes go through these steps in order.
1. BOM check. A UTF-8 BOM decodes as `utf-8-sig`. UTF-32 and UTF-16 BOMs decode with the matching codec, and the UTF-32 BOMs are checked first. The BOM does not appear in the result.
2. Alternating-NUL check on a head sample. NUL bytes that fall on one byte parity only (odd offsets: UTF-16 LE, even offsets: UTF-16 BE) decode as BOM-less UTF-16 with that codec. If that decode fails, continue. A single stray NUL does not meet this signal. The check runs before strict UTF-8 because ASCII-range UTF-16 is valid UTF-8 and would never fail that step.
3. Strict UTF-8 decode of the whole buffer. On success, return the text.
4. On failure, find the offset of the first non-ASCII byte. Use `bytes.decode("ascii")` and read `UnicodeDecodeError.start`. Do not use a regex scan, which is about 100 times slower on 67 MB.
5. Call `chardet.detect` on a window of at most 1 MiB that starts at that offset. Decode the whole buffer with the detected encoding.
6. If the detector gives no encoding or the decode fails, use UTF-8 with `errors="replace"`, as today.

The `chardet` import stays in `file_object.py`. The test at `test_markdown_cache_service.py:449` patches `codemie_tools.base.file_object.chardet.detect`.

### Converter on the cache-miss path

After its `stream_info.charset` step, `Utf8SafePlainTextConverter.convert` calls the helper in place of its own strict UTF-8, `charset_normalizer` and replacement steps. The converter then has no whole-buffer detector call. One BOM rule and one 1 MiB window apply on the converter path and on the `to_string_content` path.

### Shared converted text (service layer)

`SubagentBuildContext` (`subagent_build.py:56-75`) gets a request-scoped holder of converted text. The holder is a plain class in the file-service layer. `SubagentBuildContext.root()` creates it. `.child()` passes the same holder down. No other site creates one, so a default factory is not used.

The route to the consumers is an optional keyword argument through three signatures: `collect_agent_tools`, `add_file_tools`, and the call site in `assistant_service.py` (around line 721). Without a holder, behaviour is as today.

The holder keeps one `str` per file. The key separates owners, because file name alone collides (see the `get_preconverted` docstring). The per-file lock sits inside `MarkdownCacheService.get_or_convert`. Concurrent children then read the cache, decode, and on a cold cache convert and write, once per request.

CSV text is shared too. CSV, EML and MSG skip markdown conversion (`markdown_cache_service.py:28-36`). For CSV the holder keeps the decoded text, which the CSV toolkit (`toolkit.py:169`) and the CSV tool (`csv/tools.py:165`) use instead of calling `to_string_content` again. `codemie_tools` must not import the holder, so the service layer hands the tool library the shared text as a plain mapping. The mapping's field is the plan's choice.

On a failed conversion, `get_or_convert` reports the failure. The placeholder text still reaches the caller. Neither the cache nor the holder stores it, and the next child retries. The holder goes away with the context at the end of the request. There is no module-level cache.

## Acceptance criteria

- AC1: Fixtures in UTF-8, UTF-8 with BOM, UTF-16 with BOM, Windows-1251 and Latin-1 convert to text that equals the original. BOMs are removed.
- AC2: A file of tens of MB in Windows-1251 or UTF-16 converts correctly on the `to_string_content` path and on the converter path. A file that is ASCII for more than 1 MiB and then Windows-1251 also converts correctly on both paths.
- AC3: On both paths the detector input is never larger than 1 MiB. The detector is not called for valid UTF-8 (including valid UTF-8 with one NUL byte, over 1 MiB) or for BOM-marked input. The converter does not call `charset_normalizer`.
- AC4: BOM-less UTF-16 LE and BE text of ASCII-range and Latin-1-range characters converts to text equal to the original, on both paths.
- AC5: With N concurrent children and the same file, the cache read and the decode run once per request, on a warm cache and on a cold cache. On a cold cache the conversion and the cache write also run once.
- AC6: The cache-hit path still never calls the detector.
- AC7: Characterization tests of `to_string_content` per encoding exist and are written before the helper changes. The five fixtures run on chardet 5.2.0 first, and the results are recorded.
- AC8: A benchmark script outside the pytest run reports detection time and setup time on a large fixture. It reports peak memory with shared text against per-child copies, and a re-measurement on Python 3.12. It reports converted-to-markdown files (for example plain text and PDF) and CSV apart. The MR reports these numbers.
- AC9: When a conversion fails, no placeholder is written to the cache or kept in the holder, and the next child retries. A test covers this.

## Non-goals

- No change to the cache format, the cache encoding or the repository read paths.
- No sharing of raw file loading across children (`assistant_service.py:655` stays).
- No memory cap, no new setting, no cross-request cache and no cross-request cache-miss lock.
- No change to the process-pool path, to the signature of `to_string_content`, or to the `chardet` dependency.
- No timing assertion in the pytest suite.

## Decisions

- Detector input bounded at 1 MiB over whole-buffer detection. Question: how much of a file the detector sees. — PO decision in ticket
- "Equals the original" over "same as before", so a BOM is stripped. Question: what a BOM-marked file converts to. — PO decision in ticket
- Cache-hit path skips detection over a detector call there. Question: whether the cache hit needs detection. — PO decision in ticket
- Reuse across subagents is in scope over a decode-only fix. Question: scope of the fix. — PO decision in ticket
- Characterization tests come before the helper change over tests after. Question: test order. — PO decision in ticket
- BOM check, strict UTF-8, detector on a 1 MiB window from the first non-ASCII byte, then replacement, over a first-1-MiB sample. Question: detection strategy. — user
- The converter calls the new bounded helper and drops its `charset_normalizer` call, over leaving the converter untouched. The user reversed the earlier choice to get one decode ladder. Question: one ladder or two. — user, answers AR-1
- The converter calls the helper in place of its own strict UTF-8 step, over calling it only after that step fails. A UTF-8 BOM and BOM-less UTF-16 in the ASCII range both pass strict UTF-8, so a later call would leave two BOM results. Question: where the converter enters the ladder. (spec author's call, to confirm)
- Alternating-NUL signal on a head sample, before strict UTF-8, over any NUL byte and over a check only after strict UTF-8 fails. It keeps valid UTF-8 with a stray NUL off the detector, and it catches ASCII-range UTF-16, which never fails strict UTF-8. Question: BOM-less UTF-16. — user, answers AR-4
- Share converted text only over also sharing raw file loading. Question: what children share. — user
- Request-scoped holder on `SubagentBuildContext` with a per-file lock over parent-passed text. Question: where the shared text lives. — user
- Optional keyword through three signatures, holder created only in `root()`, lock inside `get_or_convert`, over a default factory or a wider rework. Question: how the holder reaches its consumers. — user, answers AR-2
- A failed conversion is not stored and the next child retries, over writing the placeholder once. Question: failed conversion. — user, answers AR-3
- CSV decoded text is shared through the holder over leaving CSV per child. Question: CSV in the reuse. — user, answers AR-5
- No hard memory cap, with a measured peak reported in the MR, over a size setting or a failing cap. Question: memory ceiling. — user
- Deterministic tests gate the build over timing thresholds. Question: form of the large-file test. — user
- A non-gating benchmark script outside pytest over an in-suite timing test. Question: source of measured numbers. — user

## Risks

- The 99 s benchmark is unverified. The offset-scan timings come from Python 3.14 and the project uses 3.12, so AC8 re-measures them. Also measure one detector call on a dense 1 MiB Windows-1251 window, alone and with 4 threads, and `charset_normalizer` on the same file before it goes.
- Converter output and its tests change. The UTF-8 BOM result and the replacement behaviour move. Reconcile the converter tests (`test_markdown_workers.py:75-175`) with the new `to_string_content` tests.
- Failed conversions are no longer cached, so a file that always fails converts again in each request. Existing cache tests may expect the placeholder to be written.
- A 1 MiB window can make the detector confuse Windows-1251 and Latin-1. Add a fixture with sparse early accents followed by dense Windows-1251, because a wrong single-byte pick gives silent wrong text.
- BOM-less UTF-16 without NULs (for example Cyrillic only) is not caught by the NUL signal. Its result stays as chardet gives it. chardet 5.2.0 behaviour on BOM-less UTF-16 and on valid UTF-8 with a stray NUL is not verified.
- Holder memory: a buffer held for the whole request raises memory use of a long request. Check whether a built agent keeps the context after the build. Report memory for Latin-only and 4-byte-character text, raw bytes included, and name the storage backend.
- Parsing of CSV text (`pd.read_csv`) stays per child. Only the decode is shared.
- Test points for the plan: two owners with one file name for the holder key; `build_agent_handle` must not hold a lock across storage I/O on an event-loop thread (not verified); the new keyword stays optional so the nine existing test call sites and the `call_args.kwargs` assertion hold, and the plan lists the test sites of `collect_agent_tools`.
- Size: the converter and CSV widen the scope. The estimate L, 22/36 holds, at the upper end of the band.
