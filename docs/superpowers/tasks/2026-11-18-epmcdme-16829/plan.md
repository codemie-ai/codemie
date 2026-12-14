# Code Executor filesystem-policy test guard: count threads, not processes — Implementation Plan

**Goal:** Make the skip guard in `test_filesystem_policy.py` measure the current user's threads, compare them with the host soft `RLIMIT_NPROC`, and apply it to the three numpy-importing sandbox tests. Cover the decision with unit tests.

**Architecture:** Test-only change, one test file. A pure decision function, a thread counter with an injectable `/proc` path, and a thin pytest fixture.

**Spec:** `docs/superpowers/tasks/2026-11-18-epmcdme-16829/spec.md`

## Global Constraints

- Change only `tests/codemie_tools/data_management/code_executor/test_filesystem_policy.py`. No change to `src/` or to the default `max_threads`.
- No change to the `max_threads=resource.getrlimit(resource.RLIMIT_NPROC)[0]` / `OPENBLAS_NUM_THREADS=1` arguments the three tests pass.
- `None` (platform cannot report thread count) and an unlimited soft limit both mean "do not skip".
- No work on EPMCDME-13429.

## Review Focus

- **`/proc` absent:** `_user_thread_count` returns `None`, so the tests run. Covered by `test_user_thread_count_is_none_without_proc`.
- **A process exits between listing `/proc` and reading it:** must not raise. The `except (OSError, ValueError)` covers both the `status` read and the `task` listing. Covered by `test_user_thread_count_skips_process_that_exited`.
- **Count exactly at the limit:** must skip (`>=`). Covered by the `at-limit` case of `test_thread_headroom_skip_reason`.
- **Unlimited soft limit:** `-1` and `resource.RLIM_INFINITY` never skip.
- **Real UID versus effective UID:** the counter reads `Uid:` from `status`. Covered by `test_user_thread_count_counts_only_own_threads`.
- **Hidden load:** threads outside this `/proc` are not seen (spec, Known limitation). No code change.

---

### Task 1: Thread-counting skip guard on the three named tests (done)

- `_user_thread_count(proc=Path("/proc"))` sums `/proc/<pid>/task` entries per process whose real UID matches.
- `thread_headroom` fixture skips when the count reaches the finite soft limit, evaluated when each test starts.
- Fixture applied to the PDF, PNG and workbook tests.

### Task 2: Unit tests for the skip decision and the counter

- Extract `_thread_headroom_skip_reason(threads, soft) -> str | None`; the fixture calls it.
- Parametrised test: below, just below, at, above, unlimited (`-1`, `RLIM_INFINITY`), unreadable (`None`).
- Counter tests against a fake `/proc` in `tmp_path`: own UID only, an exited process, `/proc` absent.

### Task 3: Fix `reproduce.sh`

- Count the user's threads with `ps -L -u "$(id -un)" -o tid=`, not the system-wide `ps -eLf -u`.
- Replace the "skip cap is 64" message with the guard's real inputs: visible threads, soft and hard limit, and whether it would skip.
- Apply the cap to the pytest process only (`prlimit`), falling back to `ulimit` in a subshell.
- Build the venv with `uv` or `python3-venv`, and stop with a clear message if neither exists.
- Report a skip as "guard worked" and a failure as load the guard cannot see.

### Task 4: Documents and ticket

- Update `spec.md`, `plan.md` and the MR description (cap is the host soft limit, count at test start, known limitation).
- Record AC7 on the ticket: soft and hard `ulimit -u`, real thread count, exact error text. Confirm with the reporter which `ps` command gave "114 tasks".

### Task 5: Verification (run by the developer)

```bash
poetry run pytest tests/codemie_tools/data_management/code_executor/test_filesystem_policy.py -k "thread_headroom_skip_reason or user_thread_count" -v
poetry run pytest tests/codemie_tools/data_management/code_executor/test_filesystem_policy.py -k "pdf or png or openpyxl" -v
poetry run pytest tests/codemie_tools/data_management/code_executor/test_filesystem_policy.py -n 3
```

Expected: the first command passes 10 tests, the second passes 3 tests (not skipped), the third passes the whole module.
