# EPMCDME-16938 Implementation Plan

**Goal:** Bound encoding detection to a 1 MiB window with a correct ladder, and share one converted copy of a file across subagent children.
**Spec:** `spec.md` (same folder). Research: `technical-analysis.md`.
**Conventions:** Commit per task using the repository's existing convention. Tests go beside the code area under `tests/codemie_tools/` and `tests/codemie/` (testing-patterns guide). Run the narrowest test scope per task. No timing assertions in pytest. Do not edit `pyproject.toml`.

Order matters: T1 runs before any change to `file_object.py` (AC7).

## T1 — Characterization tests of `to_string_content` per encoding

- Create `tests/codemie_tools/base/test_file_object_to_string_content.py`. Put sample builders in `tests/codemie_tools/base/encoding_samples.py`. Use several KB of varied Russian and French prose, so the detector has data.
- Parametrize over: UTF-8, UTF-8 BOM, UTF-16 BOM (LE and BE), Windows-1251, Latin-1. Assert equality with the original text.
- Add cases that today's code may get wrong, and run them on the unchanged code: BOM-less UTF-16 LE/BE (ASCII-range, Latin-1-range, Cyrillic with spaces), valid UTF-8 with one NUL over 1 MiB, ASCII for over 1 MiB then Windows-1251, and sparse early accents then over 1 MiB of ASCII then dense Windows-1251. Mark each case that fails today `xfail(strict=True)` with a reason.
- Record the observed chardet 5.2.0 name and pass/fail per fixture in a comment table at the top of the test file. This is the AC7 record.
- `str` input returns unchanged.

Test-first: yes — five fixtures pass on chardet 5.2.0 today and the recorded table pins them; the cases listed above that fail today are strict xfails, flipped in T2.

## T2 — Bounded decode helper in `file_object.py`

- Add module-level `decode_text_bytes(data: bytes | bytearray) -> str` in `src/codemie_tools/base/file_object.py`. Make `to_string_content` (`:125-145`) call it for bytes. Keep `import chardet` in this module (the patch at `test_markdown_cache_service.py:449` needs it) and keep the signature.
- Constants: `_DETECT_WINDOW = 1 << 20`, `_NUL_SAMPLE = 8192`.
- Ladder, in order:
  1. BOM: `utf-32-le`/`utf-32-be` BOMs first, then `utf-8-sig`, then UTF-16 BOMs. Decode with the matching codec. A BOM-marked file never reaches the detector.
  2. NUL signal on `data[:_NUL_SAMPLE]` (even length): count NULs per byte parity. It fires when the dominant parity has at least `max(2, sample_len // 40)` NULs and the other parity has at most one tenth of that. Odd-parity NULs decode as `utf-16-le`, even-parity as `utf-16-be`, strict. On `UnicodeDecodeError`, continue. One stray NUL never fires.
  3. Strict `utf-8` of the whole buffer.
  4. First non-ASCII offset: `data.decode("ascii")` and read `UnicodeDecodeError.start`. No regex.
  5. `chardet.detect(data[start:start + _DETECT_WINDOW])`, then decode the whole buffer with the result.
  6. No encoding, or decode fails: `decode("utf-8", errors="replace")`.
- Reconcile T1: flip each xfail the new ladder fixes; keep the ones it cannot fix as strict xfail and name them as known limits in the test reason. If sparse-accent-then-1251 gives wrong text, record it as a known limit (do not change the window rule).

Test-first: yes — tests that patch `chardet.detect` and assert: input length is at most 1 MiB; no call for valid UTF-8, for valid UTF-8 with one NUL over 1 MiB, or for BOM-marked input; BOM-less UTF-16 LE/BE equals the original; a Windows-1251 file of about 24 MB and an ASCII-then-1251 file convert correctly.

## T3 — Converter uses the helper

- In `src/codemie_tools/file_analysis/workers/utf8_safe_plain_text_converter.py:53-65`, keep the `stream_info.charset` step. Replace the strict UTF-8, `charset_normalizer` and replacement steps with `decode_text_bytes(data)`. Remove the `charset_normalizer` import and update the module docstring.
- Check the BOM through the real path (`convert_file_to_markdown` with a UTF-8 BOM file), not only `convert` with no charset. If the `stream_info.charset` step lets a leading U+FEFF through, strip one leading U+FEFF there.
- Reconcile `tests/codemie_tools/file_analysis/workers/test_markdown_workers.py:75-175` with the T1/T2 tests. Change only expectations that move (UTF-8 BOM result, replacement behaviour). List each change in the commit message.

Test-first: yes — converter tests: UTF-8 BOM gives text without BOM; the module has no `from_bytes` attribute; `chardet.detect` input is at most 1 MiB; a Windows-1251 file of about 24 MB, ASCII-then-1251 and BOM-less UTF-16 equal the original; the existing Cyrillic past 4096 test stays green.

## T4 — Holder class and failure-aware `get_or_convert`

- Create `src/codemie/service/file_service/shared_file_text.py`. It must not import `codemie.service.assistant`.

```python
class SharedFileText:
    """Request-scoped converted text, one str per (owner, file name)."""
    def get_or_compute(self, key: tuple[str, str], compute: Callable[[], tuple[str, bool]]) -> str: ...
```

  A guarded dict of per-key `threading.Lock`s. Take the key lock, return a stored value, else call `compute`. Store the text only when its flag is true. Release on error. A lock of one key never blocks another key.
- `src/codemie/service/file_service/markdown_cache_service.py:57-103`: add optional `shared: SharedFileText | None = None` to `get_or_convert` and `get_preconverted` (`:40-48`). Move the body to a private method that returns `(text, ok)`. On conversion failure: `ok` is false, the placeholder is returned, nothing is written to the cache. Without a holder, behaviour is as today except the failure write is gone.
- Add `get_decoded_csv(file_objects, shared=None) -> dict[str, str]` for files where `FileObject.is_csv()`, using `FileObject.to_string_content(fo.content)` inside `get_or_compute`. `_skip_preconvert` is unchanged.
- Reconcile `tests/codemie/service/file_service/test_markdown_cache_service.py:250,277,309,325,332,354`: the `:277` assertion that the placeholder is written becomes "no write"; check the others.
- Cache-hit path still never calls the detector (AC6). Keep `:449` test.

Test-first: yes — tests with a counting repository double and `threading.Barrier`, 4 threads, one file: warm cache gives one `read_file` and one decode; cold cache gives one `convert_file_to_markdown` and one `write_file`; two owners with one name keep two entries; a failing conversion writes nothing, stores nothing, and the next call retries (AC9); `compute` raising releases the lock; two different files do not block each other; no holder keeps today's calls.

## T5 — Holder on `SubagentBuildContext` and wiring

- `src/codemie/service/assistant/subagent_build.py:56-75`: add field `shared_file_text: SharedFileText | None = field(default=None, compare=False, repr=False)`. `root()` creates one `SharedFileText` on both of its return paths. `child()` passes the same object. No other site creates one, and there is no default factory.
- `src/codemie/service/tools/toolkit_service.py`: add optional keyword `shared_file_text: SharedFileText | None = None` to `collect_agent_tools` (`:594-609`) and `add_file_tools` (`:1600`). Pass it on at `:731`, and into `get_preconverted(..., shared=...)` and `get_decoded_csv` at `:1631`. `get_tools` (`:577`) stays as it is.
- `src/codemie/service/assistant_service.py:721`: pass `shared_file_text=build_context.shared_file_text if build_context else None`. The workflow call at `:1050` stays unchanged and gets no sharing.
- Event-loop check: find who calls `build_agent_handle` (`assistant_service.py:598`, `assistant_factory.py:152` in the thread pool). If the root build can run on an event-loop thread, state that in a code comment on the holder. Do not add a lock elsewhere.
- Regression run (all call sites of the old signatures): `tests/codemie/service/tools/test_toolkit_service.py`, `test_toolkit_service_skill_tool_wiring.py`, `test_toolkit_service_file_tools.py`, `test_toolkit_service_context_override.py`, `test_toolkit_service_generated_files.py`, `test_assistant_factory.py`, `tests/codemie/service/test_assistant_service_conversation_file_tools.py`, `test_preprocessor_integration.py`, and the `test_assistant_service_*.py` files plus `assistant/test_model_resolution_chain.py` and `mcp/test_server_instructions.py` that call `collect_agent_tools`.

Test-first: yes — seam tests: `build_agent_handle` passes the context's holder to `collect_agent_tools`; `add_file_tools` passes it to `get_preconverted`; `root()` and `child()` give the same holder, two roots give different holders, a bare `SubagentBuildContext()` has none; with N=4 concurrent children and one file, the cache read and decode run once.

## T6 — CSV decoded text shared through a plain mapping

- `src/codemie_tools/file_analysis/models.py:43`: add `decoded_content: dict[str, str]` to `FileAnalysisConfig`, keyed by file name (like `preconverted_content`). `codemie_tools` does not import the holder.
- `file_analysis/toolkit.py`: add `decoded_content` to `FileAnalysisToolkit` and `get_toolkit`. In `_pre_process_csv_files` (`:169`) use `self.decoded_content.get(file_obj.name)`, falling back to `to_string_content`. Pass it into the `FileAnalysisConfig` at `:101`.
- `file_analysis/csv/tools.py:153-165`: `_process_single_csv` takes optional `data: str | None = None`. The caller at `:203` passes `self.config.decoded_content.get(file_object.name)`.
- `add_file_tools` passes the result of `get_decoded_csv` as `decoded_content`. `pd.read_csv` stays per child.

Test-first: yes — with `decoded_content` set, `to_string_content` is not called by `_pre_process_csv_files` or `CSVTool`; without it, behaviour is as today; two children with one holder decode a bytes CSV once.

## T7 — Benchmark script outside pytest

- Create `scripts/benchmark_encoding_detection.py`, run as `poetry run python scripts/benchmark_encoding_detection.py`. It prints a Markdown table to paste into the MR and gates nothing.
- Report: dense Windows-1251 fixture (about 67 MB and one 1 MiB window); old whole-buffer `chardet.detect` against `decode_text_bytes`; `chardet.detect` on one window alone and with 4 threads; `charset_normalizer.from_bytes` on the same file; `decode("ascii")` offset scan against a regex scan on Python 3.12; 4-child setup time with and without the holder on a warm and a cold cache, naming the storage backend used (filesystem returns `str` for `text/*`); peak memory of shared text against per-child copies, raw bytes counted, for Latin-only text and text with a 4-byte character; converted-to-markdown files (plain text, PDF) and CSV in separate sections.

Test-first: no — a non-gating measurement script.

## Negative-constraint pass

- No change to cache format, encoding or repository read paths: T4 writes the same UTF-8 file and drops only the failure write.
- No sharing of raw file loading: `assistant_service.py:655` is untouched.
- No memory cap, setting, module-level or cross-request cache, and no cross-request lock: the holder lives on the context (T5).
- No change to the process-pool path, the `to_string_content` signature or the `chardet` dependency: T2 keeps the import and `pyproject.toml` stays unedited.
- No timing assertion in pytest: T1-T6 assert detector input size and call counts only.
- No placeholder in cache or holder: T4. The holder is created only in `root()`: T5.
