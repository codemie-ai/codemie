---
schema_version: 1
id: backend-adapter-launch
parent: workflow-recovery-local-claim-and-launch
repository: codemie
depends_on: [launcher-claim]
---
# Backend adapter for the claim and the start — Task

**Date**: 2026-11-03
**Status**: Approved
**Ticket**: EPMCDME-16824

**Parent**: "Claim a RECOVERING execution and continue it on another pod" (Task of the story EPMCDME-16767 "A workflow survives the loss of its pod", part of FR-20261015-001 Recoverable Workflow Execution (Jira story JBBMAFR-9, client BJB). FR page: https://kb.epam.com/spaces/JBBMAFR/pages/2972487338. Design: spec of 2026-10-26, sections 8.5, 8.6, 10 and 14.1. Requirements R1, R3. The decisions D1-D15 are in the parent.)

---

## Context

- One repository: `codemie`. The write is new and column-scoped; the guard by generation, the registry, the local resume service and `mark_execution_recovering` come from earlier tasks and are not in the repository yet.
- The backend raises the version pin of `codemie-enterprise` after the package child is released.

---

## Complexity

**Size**: M (20/36) · **Recommended flow**: sdlc-standard

One new column-scoped status write, slot calls through the port and the pin bump, in the backend; the failure window between claim and status write is the main risk.

---

## Story

**As a** workflow user, **I want** the backend to start my claimed execution (with `IN_PROGRESS` written by the shared resume service) and continue it from its last checkpoint, **so that** it ends with its normal final status.

---

## Background

The package decides when to claim. The backend must then change the status safely, hold the slot and start the resume. A status write that is not applied must not start a second executor.

---

## Acceptance Criteria

Meaning of the terms: a *launcher pass* is one run of the launcher loop of one pod (D3). The *record* is the Redis record of the task EPMCDME-16757. The *claim* is the claim operation of that task, naming the generation read from the record. The *slot* is a reservation in the registry of active runs (EPMCDME-16735). The *check of the attempts* is the function of the task EPMCDME-16789. The *launch limit* is the function of the task EPMCDME-16792. "Flag on" means `features:workflowRecovery` is true.

**The backend (`codemie`)**

- [ ] Given `resume_locally` for a `RECOVERING` execution that the caller claimed, with the generation that Postgres holds, when it is called, then the shared service writes `IN_PROGRESS` with the generation unchanged in one conditional write (`... WHERE status = 'RECOVERING' AND recovery_generation = :g`, not a read and then a write), starts the executor, and answers `started` (task EPMCDME-16781).
- [ ] Given `resume_locally` for an execution in a final status, in `NEEDS_TRIAGE`, or already in `IN_PROGRESS`, or with a generation that is not the one in Postgres, when it is called, then the conditional write changes no row, the status is not changed, no executor is created, `start_progress` and `resume_states` are not called, and the call answers `not_applied` without an error (D12).
- [ ] Given an abort that commits between the claim and the conditional write, when `resume_locally` runs, then the write changes no row, the status stays `ABORTED`, and the call answers `not_applied`.
- [ ] Given `resume_locally` answered "started", when the executor of the resume writes next, then the write guard accepts it with the claimed generation (task EPMCDME-16777).
- [ ] Given the port, when the package asks for a slot, then the backend reserves it in the registry (`reserve_slot(execution_id) -> bool`), refuses it at the limit, and releases it on request (`release_slot(execution_id) -> None`), twice-safe, as the registry task defines.
- [ ] Given the claimed execution, when the resume continues, then it continues after its last completed step, a step that was running is run again (at-least-once, R1), and the execution ends with its normal final status.

**Flag off, editions**

- [ ] Given the flag false, when a pod runs, then `resume_locally` is never called by recovery, the slot calls are never called, and no execution changes its status because of this task.
- [ ] Given the customer configuration has no component `features:workflowRecovery`, or the open-source edition, when the backend runs, then it behaves as with the flag off.
- [ ] Given the code of this task, when it is reviewed, then it adds no backoff, no jitter, no retry time, no drain logic, no new detector rule and no change of the generation.

---

## Out of Scope

- The wait before a retry (backoff, jitter, `effective_retry_at`, `max_retry_delay`), the detector and takeover, the check of the attempts and the launch limit (defined elsewhere, called here), planned drain, operator resume, metrics, and the `claim_stale` rule for a pod that stops between the claim and the status write (EPMCDME-16786, D8).
- The launcher loop, the claim in Redis and the order of the checks: the child "Launcher loop and claim in the recovery service".

---

## Decisions

The decisions D1-D15 of the parent apply.

---

## Open Questions

- None

---

## Constraints

- Repository `codemie`. This child follows the package child and bumps the pin. Tests of the status write run against the real table patterns of the write guard task.
