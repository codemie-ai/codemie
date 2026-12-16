---
schema_version: 1
id: workflow-recovery-statuses-backend
parent: workflow-recovery-statuses
repository: codemie
depends_on: []
---
# Execution statuses RECOVERING and NEEDS_TRIAGE — backend — Story

**Date**: 2026-11-02
**Status**: Approved
**Ticket**: EPMCDME-16720
**Parent**: ../../story.md

---

## Context

- Design source: the spec of 2026-10-26 (`FR-20261015-001-recoverable-workflow-execution-spec.md`, cited as a whole). The spec fixes the design; this story does not change it. Parent: `../../story.md` (decisions D1–D16 apply).
- The backend execution status enum has 7 members. The last one, AUTHENTICATION_REQUIRED, is the nearest precedent: backend enum, one migration of the PostgreSQL enum type, OpenAPI baseline.
- The status is a response contract for the execution (`overall_status`) and for the execution state (`status`).
- Backend code that branches on status (abort, startup recovery, history) does not list the new values. The later recovery tasks own that behaviour.

---

## Complexity

**Size**: M (15/36) · **Recommended flow**: sdlc-standard

Enum, migration, OpenAPI baseline and API read test in one repository; precedent exists, the irreversible database value needs care.

---

## Story

**As a** platform operator, **I want** the backend to store and return the execution statuses RECOVERING and NEEDS_TRIAGE, **so that** later recovery stories can set them and every client can read them.

---

## Background

The backend is the producer of the status contract. The database type, the API response and the OpenAPI baseline must accept the two new values before the SDK, the UI and the harness can use them. With the flag off nothing sets them, so the platform behaves as before.

---

## Acceptance Criteria

- [ ] Given the backend, when the list of execution statuses is read, then it contains RECOVERING with the value "RECOVERING" and NEEDS_TRIAGE with the value "NEEDS_TRIAGE", and the 7 existing members are unchanged, including INTERRUPTED with its current value.
- [ ] Given a database without the new values, when the migrations run, then the PostgreSQL execution status type accepts RECOVERING and NEEDS_TRIAGE, and an execution and an execution state can be saved with each of them.
- [ ] Given the migration was applied once, when it is applied again, then it ends without an error and without a second copy of a value.
- [ ] Given the feature flag `features:workflowRecovery` is off, and given it is on, when the migrations run, then the same schema results in both cases (the migration does not read the flag).
- [ ] Given an execution saved with the status RECOVERING (or NEEDS_TRIAGE), when a client reads it through the execution API, then the response has this status as `overall_status`, and the execution state has it as `status`, with no server error.
- [ ] Given the OpenAPI baseline, when the OpenAPI snapshot test runs, then it passes, and the baseline lists RECOVERING and NEEDS_TRIAGE in the execution status enum and no other change.
- [ ] Given the flag is off (the default), when workflows run through every existing outcome (success, failure, abort, interruption, authentication required), then no execution receives RECOVERING or NEEDS_TRIAGE. (Regression guard: no code sets the statuses.)
- [ ] Given the flag is on, when this story is done, then still no code path of this story sets RECOVERING or NEEDS_TRIAGE.
- [ ] Given the migration was applied, when it is downgraded, then the downgrade ends without an error and both values stay in the type (an enum value cannot be removed).
- [ ] Given a status string that is not a member of the enum, when an execution is saved or read through the API, then it is still rejected as before.

---

## Out of Scope

- Who sets the statuses and when (the later recovery tasks, EPMCDME-16783 takeover to EPMCDME-16811 NEEDS_TRIAGE operator actions); operator actions (EPMCDME-16811 NEEDS_TRIAGE operator actions).
- The feature flag `features:workflowRecovery` (a later story adds it, D10).
- Abort, polling, final-status and startup-recovery logic for the new statuses (the later recovery tasks, EPMCDME-16783 takeover to EPMCDME-16811 NEEDS_TRIAGE operator actions).

---

## Decisions

- D1: Design → the spec of 2026-10-26 — user (parent D1)
- D4: The database enum is extended by a migration modelled on the AUTHENTICATION_REQUIRED migration; irreversible, unconditional, inert with the flag off — user (parent D4)
- D9: String values equal the names — user (parent D9)
- D8: The flag-off and flag-on criteria are a regression guard, not proof; the proof is the API read criterion — proposed by PO: architecture review (parent D8)

---

## Open Questions

- None
