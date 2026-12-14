# Leaderboard batched spend Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task.

**Goal:** A leaderboard run takes minutes, survives restarts cleanly, and stores the same figures as today.

**Architecture:** `consumed_for_holders` gains a traffic class, so one batched read replaces 16,000 CLI reads. The run commits its `running` row first, holds no session while collecting, and writes results in one short transaction.

**Spec:** `spec.md` in this folder. Read it together with this plan; AC numbers refer to it.

## Global Constraints

- **Order:** tasks run in sequence. Task 6 (removing the old read) starts only after Tasks 3 and 5 show zero differences.
- **Python:** `PY=/c/Users/KostiantynPshenychny/Documents/epm-cdme/repos/codemie/.venv/Scripts/python.exe`. Never install into or change that virtualenv. Its `codemie.pth` points at the main checkout's `src`, so run everything from this worktree's root as `PYTHONPATH="$(pwd -W)/src" "$PY" -m pytest <files>`. Check once that `codemie.__file__` is inside this worktree.
- **Tests:** only the files a task names. Conventions: `.ai-run/guides/testing/testing-patterns.md`.
- **Real PostgreSQL:** opt-in through the existing `TEST_LOCAL_PG_URL`, always in a scratch database (Task 3). Never read or write the `codemie` schema of the local database from a test. Run these files with `-n 0`.
- **Comments:** add none, except one short line for an edge case the code cannot show and one or two line docstrings where neighbours have them. Correct existing docstrings the change makes wrong.
- **Not allowed:** new settings, migrations or background jobs; changes to `src/codemie/utils/leader_lock.py`; a zero where a figure is unknown.
- Commit per task, locally, subject `EPMCDME-19061: Description`. No push, no Jira or GitLab writes.

## Review Focus

- Two identifiers (UUID and e-mail) of one person: both get the figures, the person is asked about once (Task 4).
- Nobody resolves to a user record: no ledger is asked and the run completes with absent figures (Task 4).
- A person whose Elasticsearch documents carry no cost: CLI figure absent, not zero (Task 1).
- A cancelled run has an empty exception text: the row still gets a readable error (Task 8).
- Fewer than 30 completed snapshots: cleanup deletes nothing, `failed` rows included (Task 7).

---

### Task 1: Traffic class on the batched holder read, all ledgers

**Files:** `src/codemie/service/spend/`: `ledger.py:752-798`, `cutover.py:304-324`, `legacy_ledger.py:248-315`, `default_ledger.py:481-535`, `ledger_registry.py:176-187`; `src/codemie/enterprise/litellm/spend_ledger.py:197-249`; `src/codemie/repository/spend_logs_repository.py:806-869, 1001-1093`. Tests in `tests/codemie/service/spend/`: `test_batched_holder_reads.py`, `test_legacy_ledger.py`, `test_cutover.py`, `test_access_boundary.py`, `test_spend_service.py`.

**Produces:** on the port and five ledgers, keyword-only `traffic_class: TrafficClass | None = None, traffic_class_ids: tuple[str, ...] = ()` after `report_filter`. On the repository, `sum_for_holders(..., report_filter=None, traffic_class=None)`.

**Test-first: yes** — `test_class_narrows_the_grouped_statement` fails: unexpected keyword `traffic_class`.

- [ ] Write failing tests:
  - SQL: the compiled statement contains `traffic_class_predicate(CLI)` for two people (grouped) and for one person (chunk path); without a class both statements are unchanged.
  - SQL ledger: `unclassified_residue` is read once per batch with `traffic_class_ids`, and is on every result as `TRAFFIC_CLASS`; with no class it is not read; a person with `aliases=None` also keeps `IDENTITY_BRIDGE`; a period below the floor gives no figure and no query; a crossing one keeps its unavailable flag.
  - Elasticsearch: with a fake store, the outer query of a CLI batch has exactly the two `_cli_class_filters` clauses (spelled out literally) and each bucket has the user-id-or-alias filter; 250 people cost 3 searches; a non-CLI class costs none and gives no figure; documents without a cost give no figure.
  - Cutover and legacy pass both arguments through untouched.
- [ ] Implement. SQL: AND the class predicate into `where` in both person paths; read the residue through `_class_split_label` in the money read's session. Elasticsearch: append the CLI filters to `filters`; return `no_figure` for everyone when the class cannot be expressed. Noop ignores both arguments.
- [ ] Update the test doubles that override `consumed_for_holders` / `sum_for_holders`. Run the five test files plus `tests/codemie/repository/test_spend_logs_holder_access_boundary.py`: PASS.

### Task 2: Facade

**Files:** `src/codemie/service/spend/spend_service.py:210-251, 760-821`; `tests/codemie/service/spend/test_spend_service.py`.

**Produces:** `SpendService.consumed_for_holders(holders, period, *, access=None, report_filter=None, traffic_class=None, raise_on_failure=False)`.

**Test-first: yes** — `test_a_class_read_resolves_ids_once` fails: unexpected keyword.

- [ ] Write failing tests:
  - `ValueError` before any ledger is asked for: a class with a holder other than `PersonTotalHolder`, `TrafficClass.ASSISTANT`, a class with `access`, a class with `report_filter`.
  - Ids are resolved once for two ledgers and reach both; without a class they are not resolved; a failed id lookup still gives figures.
  - A failing ledger: by default every figure is absent; with `raise_on_failure=True` the original error propagates and is still logged and counted once. A ledger that answers `no_figure` never raises.
- [ ] Implement with `_class_ids` (already there) and a `raise_on_failure` keyword on `_ask`. Run the file: PASS.

### Task 3: Real PostgreSQL equality test

**Files:** create `tests/codemie/scratch_postgres.py`, `tests/codemie/repository/test_person_class_spend_postgres.py`.

**Produces:**
- `scratch_database(prefix: str)`, a context manager: creates a uniquely named database from `TEST_LOCAL_PG_URL` with an empty `codemie` schema, yields a sync engine with that `search_path`, always drops the database. Pattern: `test_scheduler_run_repository_postgres.py:43-62`. It asserts `current_database()` starts with the prefix before any DDL.
- `run_migration(engine, module: str)`: runs one migration's `upgrade()` through `Operations.context`.
- `use_database(monkeypatch, engine)`, an async context manager: points `config.PG_URL` and `PostgresClient.get_engine` (mocked by `tests/conftest.py`) at the scratch database, gives the client empty async engine caches, and disposes async engines on exit.

A database, not a schema: `c7e9b4a1d2f3` skips its foreign key if a constraint of that name exists anywhere in the database.

**Test-first: yes** — the expected-figure table is written before the fixture exists; the file then guards Tasks 1-2. Prove it bites: with the class predicate taken out of the one-person path, the single-person case must fail. Restore it.

- [ ] Build the ledger table from `LiteLLMSpendLog`, then run `c7f15537b2c3` so triggers fill the hourly table. Insert rows with hand-computed CLI figures:

| Person | Rows | CLI |
|---|---|---|
| explicit | CLI 1.10, conversation 5.00 | 1.10 |
| alias only | parsed principal, CLI category, 2.25 | 2.25 |
| id and alias on one row | 3.50 | 3.50 |
| two people sharing an alias | one row 0.75 | 0.75 each |
| project-scoped | CLI 4.00 with a project | 4.00 |
| origin-less | CLI category 1.00, no category 9.00 | 1.00 |
| no spend | none | 0 |

Add a `proxy` row 0.40, an assistant row resolved only by id, and a CLI row just outside the period. Residue: 9.40.

- [ ] **Lasting tests**, projection on and off: the batch equals the table, partial amount and flags included; every result equals `aggregate_composed` for the same person and class; a batch of only the explicit person gives 1.10. Through the facade, two and 250 people each cost exactly one totals, one CLI and one residue statement (AC2).
- [ ] **Temporary test** `test_batch_equals_the_per_person_read`: same cases against `aggregate_composed_by_traffic_class`. Task 6 deletes it.
- [ ] Run with `TEST_LOCAL_PG_URL` set and `-n 0`: PASS, none skipped.

### Task 4: Collector

**Files:** `src/codemie/service/leaderboard/collector.py:155-223, 479, 495-502, 1088-1198`; `leaderboard_service.py:231-232`; `tests/unit/service/leaderboard/test_collector.py`.

**Produces:** `LeaderboardCollector(session_factory, es_repository)`, where `session_factory` is a callable returning an async context manager of `AsyncSession`, like `get_async_session`; `collect(period_start, period_end, *, spend_required: bool = False)`.

**Test-first: yes** — `test_cli_figures_come_from_one_batched_read` fails: one read per person today.

- [ ] Write failing tests:
  - One totals call and one CLI call (`PersonTotalHolder`, `TrafficClass.CLI`), neither with `access` or `report_filter`; a CLI figure still includes project-scoped spend. Plus the first two Review Focus cases.
  - Rolling: CLI read fails, totals survive; totals fail, CLI survives. `spend_required=True`: either error propagates, and absent figures without an error do not.
  - A failed Postgres activity read or identity lookup propagates in both modes; a failed Elasticsearch activity read is still swallowed.
  - A recording factory shows one session per Postgres statement and none open during Elasticsearch or spend calls.
- [ ] Implement. `_collect_spend_or_nothing` goes: the identity lookup must raise, and each money read handles its own failure. Pass `raise_on_failure=spend_required`. In the service pass `get_async_session` and `spend_required=spec.is_final`.
- [ ] Run `test_collector.py` and `test_leaderboard_service.py`: PASS.

### Task 5: Old against new on the seeded data (gate for Task 6)

**Files:** create `C:/Users/KostiantynPshenychny/Documents/epm-cdme/.tmp/leaderboard-local/compare_cli_reads.py` (not committed). Reuse `register_spend_ledgers` from `run_leaderboard.py` beside it.

**Test-first: no** — a one-time read-only comparison script.

- [ ] Write and run it:
  - Load `repos/codemie/.env` before importing `codemie`. Abort unless `codemie` comes from this worktree and `SHOW transaction_read_only` is `on` for its PostgreSQL connections. It never writes to the seeded schema or index.
  - Periods, one process each: wholly above the floor, and crossing it with `SPEND_LEDGER_COVERAGE_FLOOR` set to the middle of the seeded window.
  - Collect once with the new collector, read CLI again per person with the old read, score both sets, and compare figure, unavailable flag, partial flag, missing amount, score, rank and tier. The old loop takes about 1 s per person; caching the id lookup and `unclassified_residue` by their arguments inside it is allowed.
  - Elasticsearch cases the seed lacks (alias only, id and alias, shared alias, CLI flag false, project-scoped, no cost, one person alone): index them in a new scratch index whose name does not match `codemie_metrics_logs*`, compare both reads on `LegacySpendLedger`, delete the index in `finally`.
  - Print differences, collect-and-score time per period, and the time per 100-person Elasticsearch page.
- [ ] Expected: zero differences; exact above the floor, at most 0.000001 where Elasticsearch contributes; under 60 s above the floor. Put the printed summary in the task report. Any difference stops the plan here.

### Task 6: Remove the per-person read

**Files:** remove `aggregate_composed_by_traffic_class` from `ledger.py:1039`, `cutover.py:515`, `legacy_ledger.py:451`, `default_ledger.py:941`, `ledger_registry.py:291`, `spend_service.py:578`, `spend_ledger.py:641`; remove `sum_for_composed_scope_by_traffic_class` and `_require_class_groupable_scope` from `spend_logs_repository.py:634, 1684`. Tests: `test_legacy_ledger.py`, `test_composed_scope.py`, `test_spend_service.py`, `test_collector.py`, `test_spend_logs_repository.py:414-430`, `test_spend_logs_repository_projection.py:175-181`, the Task 3 file.

**Test-first: no** — removal; the moved tests must pass before the code goes.

- [ ] `test_legacy_ledger.py:548-758`: make `leaderboard_reads` build its split by calling `consumed_for_holders([PERSON_TOTAL], PERIOD, traffic_class=cls)` per class, and change the direct call at `:733` the same way. Keep every assertion; update the class docstrings. Run: PASS while the old read still exists.
- [ ] Delete the old read, its doubles, the temporary test from Task 3, and the tests in the other files that only exercise it. Behaviour that stays (floor, flags, single residue, id set, bridge label) is covered by Task 1; add any case found missing there first.
- [ ] Fix docstrings that name it or count it (`_traffic_class_aggregates` says three reads, `legacy_ledger.py:46`).
- [ ] Neither removed name appears in `src` or `tests`. Run `tests/codemie/service/spend`, `tests/codemie/repository/test_spend_*.py`, `test_collector.py`, and Task 3's file on PostgreSQL: PASS.

### Task 7: Snapshot repository rules

**Files:** `src/codemie/repository/leaderboard_repository.py:68-86, 390-421`; `src/codemie/service/leaderboard/config.py`; `tests/unit/repository/test_leaderboard_repository.py`; create `tests/unit/repository/test_leaderboard_repository_postgres.py` (tables from migrations `b3a4c5d6e7f8` and `c7e9b4a1d2f3`; the models lack the cascade).

**Produces:** `ABANDONED_RUN_AGE = timedelta(hours=2)` in config; `update_snapshot_status(...) -> bool`, true only if the row was still `running`; `fail_abandoned_snapshots(session) -> int`; `delete_old_snapshots` keeps its signature.

**Test-first: yes** — `test_cleanup_with_linked_snapshots` fails on the foreign key.

- [ ] Write failing PostgreSQL tests:
  - 32 linked completed rolling snapshots with entries, keep 30: the 30 newest stay, the oldest kept one has no comparison reference, entries of deleted ones are gone.
  - `failed` and `running` rows take no kept place; a `failed` row as old as a deleted snapshot goes, a newer one stays, `running` is never deleted; with fewer than 30 completed nothing is deleted.
  - `completed` and `failed` rows reject a second status. A `running` row of any type older than 2 hours becomes `failed` with a message; a younger one stays.
- [ ] Implement. Select the doomed completed ids first, plus `failed` rows with `period_end` no later than the newest doomed one; clear `comparison_snapshot_id` references to them; delete. Same transaction, caller commits. Age is measured on `date`.
- [ ] Run both files: PASS.

### Task 8: Run lifecycle

**Files:** `src/codemie/service/leaderboard/leaderboard_service.py:81-304`; `scheduler.py:84-94`; `src/codemie/service/analytics/handlers/leaderboard_handler.py:640-650`; `tests/unit/service/leaderboard/test_leaderboard_service.py`, `test_scheduler.py`; create `test_leaderboard_lifecycle_postgres.py` beside them.

**Consumes:** Tasks 3, 4 and 7. **Produces:** `LeaderboardService(session_factory, es_repository=None)`; both callers pass `get_async_session` and open no session themselves.

**Test-first: yes** — `test_running_row_is_visible_while_collecting` fails: the row is uncommitted today.

- [ ] Write failing PostgreSQL tests with a stubbed `collect` that waits on an event:
  - While it waits, another connection sees the `running` row and no backend of the run is in a transaction.
  - After finishing, entries and `completed` are both there. A collector error, a database error on insert (entry without a tier name) and a cancellation each leave `failed`, no entries and a non-empty message, and the error is re-raised.
  - If the row is marked `failed` during collection, the run raises, entries roll back and the status stays.
  - Zero people complete with no entries. An abandoned row is `failed` after the next start.
- [ ] Write failing unit tests: cleanup raising leaves the rolling result returned and archives computed; a failing monthly archive is logged and the quarterly one is still tried, also when the existence check itself fails; a final snapshot with a failed spend read ends `failed` and is tried again on the next call (AC7, AC11).
- [ ] Implement start, collect, finish and fail as separate methods, each database step in its own session. Start: fail abandoned rows, find the comparison, insert, commit. Finish: set `completed` first, raise if refused, insert entries, commit. Catch `BaseException`, run the fail step under `asyncio.shield`, re-raise; use the exception's class name when its text is empty. Archive lookups and cleanup use the factory too.
- [ ] Run the three files: PASS.

### Task 9: Nightly lock and manual trigger

**Files:** `scheduler.py:77-96`; `leaderboard_handler.py:605-622`; `test_scheduler.py`, `test_leaderboard_lifecycle_postgres.py`, `tests/unit/service/analytics/handlers/test_leaderboard_handler.py:461`.

**Test-first: yes** — `test_nightly_lock_connection_is_idle` fails: state is `idle in transaction`.

- [ ] Write failing tests. PostgreSQL: while the nightly job waits inside the service, the backend holding advisory lock `LEADERBOARD_LOCK_ID` is `idle`, and a second job skips; after the job the lock is free, also when the job raised. Trigger: an abandoned row of the same view becomes `failed` and the run starts; a younger one is refused with the existing message.
- [ ] Implement. Scheduler: an async context manager around `LeaderLockContext(LEADERBOARD_LOCK_ID, engine=PostgresClient.get_engine().execution_options(isolation_level="AUTOCOMMIT"))`, entered and left through `asyncio.to_thread`. Trigger: `fail_abandoned_snapshots`, commit, then the existing check. The nightly job gets no check for manual runs.
- [ ] Point the existing scheduler tests at the new lock. Run the three files: PASS.

## Negative constraints

| Constraint | Held by |
|---|---|
| Other callers of the holder read unchanged | 1, 2: both arguments default to off |
| Absent, never zero, on failure | 1, 2, 4 |
| Cutover never stores one half as the whole figure | 2: one failed half fails that ledger's answer |
| Elasticsearch CLI class tests not deleted | 6 |
| `completed` and `failed` never overwritten; `running` never deleted | 7 |
| No session held while collecting | 4, 8 |
| Shared lock helper unchanged; nightly never waits for manual | 9 |
| No settings, migrations, jobs, Helm or UI changes; activity cap and conversation analysis untouched | no task touches them |
| Seeded data never changed | 3, 5 |
