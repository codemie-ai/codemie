# Technical Research

**Task**: code-executor filesystem-policy test-guard threads
**Generated**: 2026-11-18
**Research path**: filesystem

---

## 1. Original Context

Jira EPMCDME-16829: Code Executor filesystem-policy tests fail locally when thread count exceeds the skip-guard limit.

Summary: Three Code Executor filesystem-policy sandbox tests fail on developer hosts with high existing thread counts because the test skip guard counts processes rather than threads.
Description: The guard does not skip when the user already has more than 64 threads. NumPy/OpenBLAS can then fail to create threads, causing local sandbox test failures even though the tests pass in CI. The reported failures were described as related to EPMCDME-13429 changes, but that issue's Jira summary concerns LiteLLM call costs; the exact relationship should be confirmed during investigation.
Preconditions: full test suite on a host with >64 existing threads; NumPy/OpenBLAS available. Reported env: WSL2, Ubuntu, Python 3.12.15, 16 cores.
Steps: On a host with >64 existing threads run `poetry run pytest tests/ -n 3`. Observe test_guard_matplotlib_writes_single_and_multipage_pdf, test_guard_allows_matplotlib_png_generation, test_guard_allows_openpyxl_to_save_workbook in tests/codemie_tools/data_management/code_executor/test_filesystem_policy.py.
Expected: skip guard accounts for thread usage rather than only process count; affected tests skip when host exceeds supported thread threshold or complete without thread-creation errors.
Environment: `ps -u` shows 8 processes, `ps -eLf -u` shows 114 tasks. Branch main, `pytest tests/ -n 3`.
Actual: tests run despite high thread usage and fail. PDF test: "OpenBLAS blas_thread_init: pthread_create failed for thread 1 of 16: Resource temporarily unavailable". PNG and workbook tests: subprocess return code -2. CI: 25,377 passed, 650 skipped, 0 failed.
Affected areas: Code Executor sandbox filesystem-policy tests; test skip guard and host process/thread resource detection; matplotlib, NumPy/OpenBLAS, openpyxl test execution.
Acceptance Criteria:
- The test guard detects the relevant thread-resource condition rather than relying only on process count.
- On hosts exceeding the supported thread threshold, the affected tests skip with a clear reason or run reliably without resource-exhaustion failures.
- The three named tests pass on a developer host below the threshold and continue to pass in CI.
- Full test suite completes without regressions.

Hint: the relevant file already has _user_process_count, _USER_PROCESS_COUNT, _GUARD_THREAD_CAP, _needs_thread_headroom near the top of codemie/tests/codemie_tools/data_management/code_executor/test_filesystem_policy.py.

---

## 2. Codebase Findings

### Existing Implementations

Purpose A: skip numpy-importing sandbox tests when the host cannot start threads.
- `tests/codemie_tools/data_management/code_executor/test_filesystem_policy.py:43` `_GUARD_THREAD_CAP = 64` (hard-coded copy of the guard's default `max_threads`; not imported from source).
- `:46-64` `_user_process_count()`: returns None if `/proc` is absent; otherwise counts only numeric `/proc/<pid>` entries whose `st_uid == os.getuid()`. `/proc/<pid>` lists processes only, not threads (`/proc/<pid>/task/*` would hold them). Result: 8 on the reporter's host, versus 114 tasks.
- `:67` `_USER_PROCESS_COUNT`, computed once at import. Under xdist (`-n 3`) each worker computes it separately at collection.
- `:74-80` `_needs_thread_headroom` is `skipif(count is not None and count >= 64)`. The reason text says "processes".
- Applied only at `:929` (`test_guard_allows_matplotlib_png_generation`) and `:958` (`test_guard_allows_openpyxl_to_save_workbook`). No other file uses it (grep over `tests/`).
- `test_guard_matplotlib_writes_single_and_multipage_pdf` (`:824-851`) has no guard at all. It is one of the three tests named in the ticket.

Purpose B: how the sandbox applies a thread limit (what the tests exercise).
- `src/codemie_tools/data_management/code_executor/filesystem_policy.py:64-70` (prelude template): sets RLIMIT_NPROC soft = `min(max_threads, new_hard)`, hard = `min(2*max_threads, old_hard)`, inside `try/except: pass`. Inserted at `:975`.
- Callers: `sandbox_guard.py:31,71` (default 64), `code_executor_tool.py:489` and `workspace/workspace_script_runner.py:110` (both pass `config.max_threads`), `models.py:134,415` (`CODE_EXECUTOR_MAX_THREADS`, default 64).
- The three failing tests pass `max_threads=resource.getrlimit(resource.RLIMIT_NPROC)[0]` (`:845`, `:947`, `:974`) plus `OPENBLAS_NUM_THREADS=1`. The sandbox limit in these tests is therefore the host's own soft limit, not 64. A comment at `:945-946` says this is to avoid reducing threads below the environment's existing process count.

Other touched code: `_run_guarded_as_file_in_workspace` (`:110-134`) is the helper all three tests use. It runs `python script.py` with the env from `_clean_env()` plus `extra_env`.

### Decisions Already in the Code
- The guard threshold is the sandbox default of 64, copied as a literal (`:43`). Reason is in the comment at `:41-42`. No link to `CodeExecutorConfig`.
- The guard measures by `/proc` process entries owned by the UID. The docstring (`:49-51`) says RLIMIT_NPROC "caps the processes of the real UID". Alternative: count tasks (threads). No recorded reason for processes.
- The skip is evaluated once at import, via module-level `skipif`.
- Convention: skip reasons are f-strings that carry the measured value and the cap (`:76-79`).
- Convention: `_run_guarded_as_file_in_workspace` is the production-mirroring runner; `OPENBLAS_NUM_THREADS=1` is passed through `extra_env` for numpy tests.

### Task Statements Checked Against the Code
- "skip guard counts processes rather than threads": holds (`:52-64`, counts `/proc/<pid>` only).
- "does not skip when user already has more than 64 threads": holds in the code, since count is 8, below 64. Also, the PDF test has no guard (`:824`), so it never skips.
- Failing tests are 3, and the guard is on 2: contradicted in part. The guard is on 2 of the 3 named tests (`:929`, `:958`).
- "RLIMIT_NPROC applies at 64 inside the sandbox": the three tests override it with the host soft limit (`:845,947,974`), so 64 is not the limit these tests run under. The 64 literal in `:43` and the reason text at `:77-79` describe the default, not these tests' setting.
- "tests pass in CI": unverified (CI results are outside the repo; no pipeline config in-repo, per AGENTS.md).
- "related to EPMCDME-13429 (LiteLLM costs)": unverified. No git repository here (not a git checkout) and Jira is not reachable. Grep of `tests/` and `src/code_executor` found no reference to it. Settling it needs `git log`/blame on the guard lines or Jira.
- "`ps -eLf -u` shows 114 tasks": unverified, host-specific. Linux counts threads toward RLIMIT_NPROC per real UID. That is general kernel behaviour, not checked against anything in-repo.

### Consumers of Changed Contracts
- `_needs_thread_headroom`, `_USER_PROCESS_COUNT`, `_user_process_count`, `_GUARD_THREAD_CAP`: all references are in `test_filesystem_policy.py` (`:43-80`, `:929`, `:958`). No other file imports or mentions them.
- `_run_guarded_as_file_in_workspace`: used by the three tests and other tests in the same file (default `max_threads=64`, `:114`).
- Source prelude and `max_threads` parameter: the callers listed under Purpose B. `test_prelude_enforces_thread_limit` (`:1005`), `:1029-1056` assert the RLIMIT_NPROC values, so a source change there would be covered by these.

### Architecture and Layers Affected
Test-only layer (pytest module-level skip guard and helpers). The sandbox prelude in `filesystem_policy.py` is the code under test and is not itself implicated by the report.

### Integration Points
- OS: `/proc`, `os.getuid`, `resource.getrlimit(RLIMIT_NPROC)`. Linux-only; the module imports `resource` at the top, which is also POSIX-only.
- Subprocess: `sys.executable` running the guarded script, with numpy/OpenBLAS, matplotlib and openpyxl.

### Patterns and Conventions
- `pytest.mark.skipif` marker object reused as a decorator.
- Helper functions prefixed `_`, type hints with `X | None`, licence header, Ruff style.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/testing/testing-patterns.md` and `local-verification.md` exist (not read in depth; the task is one test module). No ADRs on the guard found.

### Architectural Decisions
None found for the guard. Only the comments at `:41-42` and `:69-73`.

### Derived Conventions
See Patterns and Conventions above.

---

## 4. Testing Landscape

### Existing Coverage
`test_filesystem_policy.py` (about 1,000+ lines) covers the guard. The skip helper itself has no tests. `test_models.py:651-672` covers `max_threads` config; `workspace/test_execute_workspace_script_tool.py:109-164` covers forwarding.

### Testing Framework and Patterns
pytest with `pytest-xdist ^3.6.1` (`pyproject.toml:208`). Tests use `tmp_path` and real subprocesses; no mocking of `/proc`.

### Coverage Gaps
`_user_process_count` has no unit test. No test covers a host above the cap.

---

## 5. Configuration and Environment

### Environment Variables
`CODE_EXECUTOR_MAX_THREADS` (default 64, `models.py:415`). `OPENBLAS_NUM_THREADS=1` set per test through `extra_env`. `_clean_env()` strips coverage vars only (`:29-38`).

### Configuration Files
`pyproject.toml` (xdist dependency). No pytest addopts for `-n` found.

### Feature Flags and Deployment Concerns
None. CI config is not in this repository.

---

## 6. Risk Indicators

- The three tests run under the host's soft RLIMIT_NPROC (`:845,947,974`), but the guard compares against 64 (`:43,75`). The compared threshold and the limit applied to the subprocess differ.
- The guard measures processes (`/proc/<pid>`) while the reported condition is thread (task) count: 8 vs 114.
- The PDF test (`:824`) carries no skip marker, so no change to the marker's computation reaches it unless it is also decorated.
- Module-level evaluation at import: the count can change between collection and execution, and under `-n 3` each worker evaluates separately.
- Speculative: if the host soft RLIMIT_NPROC is unlimited (`-1`), `max_threads=-1` flows into the prelude formula `min(-1*2, _hard)` (`filesystem_policy.py:66`); the effect there was not verified.
- Speculative: the relation to EPMCDME-13429 is not established from the code alone.
- Speculative: thread counting through `/proc/<pid>/task` is Linux-specific; non-Linux hosts return None today (skip logic treats None as "do not skip").

---

## 7. Summary for Complexity Assessment

The change surface is one test module, `tests/codemie_tools/data_management/code_executor/test_filesystem_policy.py`, in the test layer only. The guard (`:43-80`) counts `/proc/<pid>` entries for the UID, which are processes, and is applied to 2 of the 3 named tests; the PDF test (`:824`) is unguarded. The sandbox source (`filesystem_policy.py`, `sandbox_guard.py`, config) is the code under test and is not implicated by the report.

Novelty is low: a skipif marker with a different measurement, following the module's existing f-string reason convention. Coverage posture: the sandbox behaviour has good tests; the skip helper has none, and the failing condition needs a host with many threads, which CI does not reproduce.

Key risks: the compared cap (64) differs from the limit the three tests actually pass (`RLIMIT_NPROC` soft), the PDF test has no marker, and the Jira link to EPMCDME-13429 cannot be confirmed from the repository.

---

## 8. External References

None named by the task. The Jira issues (EPMCDME-16829, EPMCDME-13429) are not reachable from the filesystem; the EPMCDME-13429 relationship is unverified.
