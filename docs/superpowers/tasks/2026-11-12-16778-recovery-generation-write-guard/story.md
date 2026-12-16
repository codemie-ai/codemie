---
schema_version: 1
id: guard-core
parent: workflow-recovery-generation-write-guard
repository: codemie
depends_on: []
---
# Guard core and stop path for stale writers — Task

**Date**: 2026-11-03
**Status**: Approved
**Ticket**: EPMCDME-16778

**Parent**: "Write guard by generation" (task of the story EPMCDME-16769 "A hung execution is taken over, and the old copy cannot overwrite it", FR-20261015-001 Recoverable Workflow Execution, Jira story JBBMAFR-9, client BJB). FR page: https://kb.epam.com/spaces/JBBMAFR/pages/2972487338. Requirement: R3. Design: spec of 2026-10-26, sections 7.1, 7.3 and 18.4. The decisions D1-D13 are in the parent.

---

## Context

- One repository: `codemie`. This child gives the guard; the second child (adopt the guard in all writers) uses it.
- Today no write has a condition on ownership, and the base write is a full-row merge. A lost race on a deleted row raises an error that already means "row deleted", so a rejected generation needs its own error.
- An error in a step is caught and answered with more writes (step failure, execution failure, cleanup). Nothing stops an executor on purpose today; the stop is cooperative.
- The flag and the Redis record come from the tasks "Checkpoint after every step for every workflow" (EPMCDME-16756) and "Recovery record and atomic Redis operations for workflow executions" (EPMCDME-16757); they are not in the repository yet. This child adds the column `recovery_generation` (the managed marker and the Postgres generation) and its migration (parent D12).

---

## Complexity

**Size**: L (22/36) · **Recommended flow**: sdlc-standard

One repository. A new column with its migration, a guarded write for rows and steps, its own rejected-generation error, an executor stop path that does not exist today, and a race test that needs a real PostgreSQL.

---

## Story

**As a** platform team member, **I want** one guarded database write that refuses a writer with an old generation, and an executor that stops itself when its write is refused, **so that** every writer can use the same guard and a stale executor leaves no more traces.

---

## Background

A stale thread must be refused by the database itself, not by a check before the write (D1). Before the writers can use the guard, the platform needs the guarded write, its own error for a refused write, the stop of the executor, and the proof that the race window is closed.

---

## Acceptance Criteria

Meaning of the terms: a *managed* execution is a root execution whose row in `workflow_executions` has a non-null `recovery_generation` (D9, D12). The *current generation* is the value of that column. A *stale writer* is an executor that holds an older generation in memory. The *guard* is the check done inside the database write itself. "Today" means the behaviour before this task. "Flag on" means `features:workflowRecovery` is true.

**Column**

- [ ] Given the migration of this task, when it is applied, then `workflow_executions` has a nullable integer column `recovery_generation`, existing rows have null in it, and the downgrade removes the column (D12).
- [ ] Given the column `recovery_generation`, when the API response models and the OpenAPI baseline are read, then the column is in none of them (D12).

**Guard primitive**

- [ ] Given a managed execution and a writer that holds the current generation, when the guarded write runs, then it is accepted and the row has the new values, as a normal write gives today.
- [ ] Given a managed execution and a stale writer, when the guarded write runs, then the row is unchanged and the caller gets an "ownership lost" error that is different from the error for a deleted row.
- [ ] Given a row that is deleted, when the guarded write runs, then the caller gets the same error for a deleted row as today, not "ownership lost".
- [ ] Given the operation that sets the current generation of an execution (D8), when it is called with generation N+1, then a writer with N+1 is accepted and a writer with N is rejected on the next write (D10).
- [ ] Given a managed execution, when the operation that sets its `recovery_generation` to null is called (in the same write as a status change of the caller), then the execution is unmanaged from that write on: a later guarded write is accepted as for an unmanaged execution, and the execution is not a recovery candidate (needed by the resume with the flag off of the task "Show and resolve NEEDS_TRIAGE executions in the API, UI and SDK, and turn recovery off safely").

**Race window**

- [ ] Given a writer that passed every earlier check, when the generation is raised after the writer began its write and before the write is committed, then the write is rejected. The test runs on a real PostgreSQL with two sessions (D1).

**Rejection stops the stale executor**

- [ ] Given a rejected write of a stale executor, when the executor handles it, then the executor makes no more writes of status, step or checkpoint, including the writes its error path makes after an error (step failure, execution failure, cleanup of steps), and the row keeps the data of the new owner (D5).
- [ ] Given a rejected write of a stale executor, when other executions run in the same pod, then they continue and finish as today.
- [ ] Given a rejected write, when the executor stops, then the stop is by the executor itself. The code of this task contains no kill of a thread from outside and no cancel of a pool task (D5).

**Flag off, unmanaged executions**

- [ ] Given the flag false, when a guarded write runs, then it is the same statement as today, with no condition on a generation.
- [ ] Given the flag true and an execution whose row has a null `recovery_generation` (an unmanaged execution), when a guarded write runs, then it is accepted as today.
- [ ] Given a row that has no generation (written before this task), when a guarded write runs, then it behaves as for an unmanaged execution.
- [ ] Given the customer configuration has no component `features:workflowRecovery`, when a guarded write runs, then it behaves as with the flag off.

**Limits of the code**

- [ ] Given the code of this task, when it is reviewed, then it contains no increase of the generation, no write to the recovery record in Redis, no new table `workflow_execution_recovery`, and no change to the choice of who takes over.

---

## Out of Scope

- Moving the writers of status, steps, progress and checkpoint onto the guard: the child "Adopt the guard in status, step, progress and checkpoint writers".
- Increasing the generation, the recovery record in Redis, takeover and claim (task EPMCDME-16757 and later tasks).
- A thread kill from outside (D5).

---

## Open Questions

- None

---

## Sources

- `codemie` · repository
- FR page https://kb.epam.com/spaces/JBBMAFR/pages/2972487338 and its spec attachment (sections 7.1, 7.3, 18.4) · external
