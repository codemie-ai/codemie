# EPMCDME-16829: Code Executor filesystem-policy test guard counts threads

## Problem

`tests/codemie_tools/data_management/code_executor/test_filesystem_policy.py` used to skip the numpy-importing sandbox tests when the user's *process* count reached 64. Linux charges threads against RLIMIT_NPROC per real UID, and `/proc/<pid>` lists processes only. The reporter's `ps -eLf` showed 114 tasks, but the guard read 8. The guard did not skip, and OpenBLAS `pthread_create` failed (PDF test), or the interpreter died with return code -2 (PNG and workbook tests). The PDF test had no guard at all. The relation to EPMCDME-13429 is unconfirmed and does not change the fix.

QA (EPMCDME-17995) found that the "114 tasks" figure was probably the whole system, not the user: `ps -eLf -u <user>` selects every process because `-e` ignores `-u`. This is an inference; the reporter's host was not examined.

## Approach

Test layer only, in `test_filesystem_policy.py`.

1. `_user_thread_count(proc=Path("/proc"))` sums the `/proc/<pid>/task` entries of each numeric `/proc/<pid>` whose real UID (from `status`) equals `os.getuid()`. It returns None when `/proc` is absent and ignores processes that exit mid-count. The `proc` argument exists so the helper can be tested against a fake tree.
2. `_thread_headroom_skip_reason(threads, soft)` is the pure skip decision. It returns a reason naming the measured thread count and the host soft limit, or None. It returns None when the soft limit is unlimited (negative), when the count is unreadable (None), or when `threads < soft`. The comparison is `>=`.
3. The `thread_headroom` fixture calls the two helpers when each test starts, and calls `pytest.skip` with the reason.
4. The fixture is applied to all three named tests (PDF, PNG, workbook).

## Acceptance criteria

- AC1: The guard counts threads (`/proc/<pid>/task` entries) for the current real UID, not processes.
- AC2: When the thread count is at or above the host soft RLIMIT_NPROC, the three named tests skip. The reason names the measured thread count and the soft limit.
- AC3: Below the limit the three tests run unchanged and pass.
- AC4: In CI the three tests pass (not skip) and the full suite shows no new failures.
- AC5: Where the host info is unreadable (`/proc` absent, or an unlimited soft limit) the tests run and do not skip.
- AC6: Unit tests cover the skip decision: below, just below, at, above, unlimited, and unreadable. They also cover the counter: own UID only, process exited mid-count, `/proc` absent.
- AC7: The soft and hard `ulimit -u`, the user's real thread count and the exact error text from the reporter's host are recorded on the ticket.

## Non-goals

- No change to the sandbox source (`filesystem_policy.py`, `sandbox_guard.py`, `models.py`) or to the default `max_threads`.
- No change to the `max_threads=resource.getrlimit(RLIMIT_NPROC)[0]` and `OPENBLAS_NUM_THREADS=1` arguments the three tests pass.
- No investigation of or change for EPMCDME-13429.
- No support for non-Linux thread counting (None keeps meaning "do not skip").

## Known limitation

The guard counts only threads visible in its own `/proc`. Threads of the same UID outside it (another PID namespace, or a second WSL distro) still count against RLIMIT_NPROC but are not seen. On such a host the guard does not skip and the tests can still fail with `BlockingIOError` or an OpenBLAS error. QA reproduced this with about 285 hidden tasks. The team accepts it: seeing that load would need a different approach (for example a probe that creates threads), which is out of scope.

## Decisions

- Skip the tests on high thread counts over making them run reliably under thread pressure: the sandbox thread limit is the behaviour under test, so a host above it cannot give a meaningful result.
- Compare against the host's soft RLIMIT_NPROC (not a fixed 64): the three tests pass that same soft limit to the sandbox as `max_threads`, so it is the limit the sandbox actually hits. The 64 literal was dropped.
- Count when each test starts (a fixture), not at import: threads started by other xdist workers are then included.
- Split the skip decision into a pure function over `(threads, soft)`: a fixture that calls `pytest.skip` is hard to unit test, a function that returns a reason is not.
- Unit-test the decision and the counter (AC6). The earlier "no unit tests, no mocking `/proc`" non-goal was removed: the approved story requires them, and a fake `/proc` tree in `tmp_path` needs no mocking.
- Read the real UID from `/proc/<pid>/status`, because RLIMIT_NPROC counts by real UID and the ownership of `/proc/<pid>` is the effective UID.
- Count `/proc/<pid>/task` entries over parsing `Threads:` in `status`: it is a direct listing.
- Require in AC4 that the three tests pass in CI over accepting a skip: the ticket wants them running there.

## Assumptions

- Linux counts threads toward RLIMIT_NPROC per real UID. This is general kernel behaviour and was not checked in the repo.
- CI hosts are below the limit, as the ticket reports. AC4 is the check.
