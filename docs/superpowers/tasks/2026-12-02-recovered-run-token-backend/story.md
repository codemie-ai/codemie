---
schema_version: 1
id: recovered-run-token-backend
parent: recovered-run-needs-user-token
repository: codemie
depends_on: []
---
# Recovered workflow run stops and resumes when it needs the user's sign-in token — backend

**Date**: 2026-12-02
**Status**: Draft
**Ticket**: EPMCDME-18242
**Parent**: EPMCDME-18224 (decisions D1–D7 apply)
**Parent story file**: ../../story.md

---

## Context

- Repository: `codemie` (backend). The parent story has the full background.
- Workflow recovery (EPMCDME-16767) restarts a run on another pod. The run has no user token. Three kinds of step need it: provider tools with bearer authentication, broker token exchange, and MCP servers that forward the user's token. Today these runs end as Failed.
- The status "Authentication required" exists. Only an MCP server that asks for sign-in sets it. The stop writes a JSON payload for MCP.
- Lands in S1: a sub-MR into the branch EPMCDME-16767_workflow-recovery-pod-loss (MR !4816), not into main after S1. The SDK status comes from SDK PR #75 (dependency, no work here).
- The UI child reads the cause of the stop that this story records.

---

## Complexity

**Size**: L · **Recommended flow**: sdlc-standard

Backend only: a typed signal for the missing token that survives the agent layers, plus two checks nobody has run (resume claim, checkpoint position). Grown to L: the MCP stop is in scope (AC9) and the stop must hold the step.

---

## Story

**As a** user who started a workflow that calls services with my sign-in token, **I want** the backend to stop the run in "Authentication required" when a recovered run needs my token, and to continue from the same step when I resume it, **so that** the run does not fail for a reason that I can fix with one click.

---

## Acceptance Criteria

**Recovered run**: a run that the automatic recovery restarted, on every restart. A manual or operator resume is not a recovered run.

**Cause contract**: the backend spec defines the cause contract (field name and values) before the UI work starts. A stop without a cause means an MCP sign-in request, as today.

**Local stack**: it gives provider calls a mock token; check on a non-local setting or at unit level.

- [ ] AC1: Given a run that an automatic recovery restarted reaches a step that needs the user's sign-in token, and the run has no token, when the step runs, then the run stops in "Authentication required" and does not end as Failed. This holds for each kind of step: a provider tool with bearer authentication, a broker token exchange, and an MCP server that forwards the user's token. Each kind has its own test.
- [ ] AC2: Given a run stops because the token is missing, when the stop is written, then the stop records a cause that tells this case from an MCP sign-in request. The UI reads this cause. (Parent AC2: backend part.)
- [ ] AC3: Given such a run waits, when the user resumes it, then the run continues from the same step with the user's current token. The steps that are already done are not run again, and the run does not end as Succeeded without the step that stopped. A test fails if a done step runs again. (Parent AC3: backend part.)
- [ ] AC4: Given a run stopped in "Authentication required" with the recovery flag on, when the user resumes it, then the resume is accepted and the run does not need a manual change in the recovery record. A test with the real recovery record proves this.
- [ ] AC5: Given a recovered run has no step that needs the user's token, when it runs, then it finishes with its normal status, as before.
- [ ] AC6: Given a run waits in "Authentication required", when the token is handled, then the token is not stored in Redis, in the database, or in the checkpoint.
- [ ] AC7: Given a step needs the user's token and the token is missing, when the run was not restarted by an automatic recovery (a normal request without a token, an operator resume), then the behaviour does not change from today.
- [ ] AC8: Given the user does not resume a run that waits, when time passes, then the run stays in "Authentication required" and no automatic action in the backend changes it. (Parent AC8: backend part.)
- [ ] AC9: Given any workflow step stops the run for authentication (MCP sign-in request or missing user token), when the stop is written, then no later step runs, the checkpoint keeps the stopped step as the next step, and a resume runs that step again and continues. Today an MCP stop lets the following steps run and leaves nothing to resume.
- [ ] AC10: Given a run waits in "Authentication required", when a user who did not start it tries to resume it, then the resume is refused and the run keeps waiting.

---

## Out of Scope

- NG1: Cron and webhook triggers.
- NG2: Storing or refreshing the user's sign-in token on the server.
- NG3: Changes to OAuth integrations and to how MCP authentication through the token store obtains tokens. The MCP stop itself is in scope (AC9).
- A finished sibling of a parallel step runs again on resume (whole-step repeat, at-least-once, FR spec 3.2; the saver keeps no partial writes by design, see EPMCDME-16756).
- Resume of a step inside a sub-workflow: fixed in EPMCDME-16781.
- Changes to the screens (UI child) and to the SDK (dependency on S1).

---

## Decisions

- D1: Which steps stop the run? → Every step that needs the user's sign-in token and finds none on a recovered run: provider tools with bearer authentication, broker token exchange, and MCP with token forwarding — proposed by PO.
- D2: Which status does the run get? → The existing "Authentication required" status, no new status — user (brief).
- D3: How does the user continue? → Manual resume with the user's current token, from the same step — user (brief).
- D4: Where does the run wait? → Without a time limit — proposed by PO.
- D5: Cron and webhook triggers → Out of scope — user (brief).
- D6: What is a "recovered run"? → A run that the automatic recovery restarted, on every restart. A manual or operator resume is not a recovered run — proposed by PO.
- D7: Is a release of the enterprise package part of this story? → Yes, if the resume claim needs a change in the package — user.
- D8: Recovery record claimable after the stop? → Yes, proven on real Redis (test_auth_required_resume_real_redis.py); no enterprise change, D7 not triggered — run.
- D9: Checkpoint holds the stopped step? → No for today's stop (graph runs on, checkpoint finished); the stop now re-raises so the step stays next (AC9) — run.
- D10: Who may resume a run that stopped in "Authentication required"? → Only the user who started the run, for both causes (MCP sign-in and missing user token); the run continues with that user's token. Resume of other statuses does not change — user.

---

## Open Questions

- None
