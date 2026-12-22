---
schema_version: 1
id: 2026-12-10-langfuse-propagate-attributes-fix
mode: single
repository: codemie
---
# Assistant and workflow evaluation runs execute every dataset item — Story

**Date**: 2026-12-10
**Status**: Approved
**Architecture review**: intent, 2026-12-10, 7bc5a0ee2ca7
**Ticket**: EPMCDME-18890

---

## Context

- The assistant evaluation (`POST /v1/assistants/<id>/evaluate`) and the workflow evaluation (`POST /v1/workflows/<id>/evaluate`) check the Langfuse connection and the dataset, answer 200 and queue the experiment as a background task. The ticket reports that every dataset item then fails: the log shows "'Langfuse' object has no attribute 'propagate_attributes'", and the run items in Langfuse carry that error as output, with near-zero latency and no cost. The assistant or workflow is never run for the item. It was reproduced on current main (codemie-enterprise 2.3.50, langfuse 4.15.2) and seen on the preview environment's `autotests_dataset` back to 2026-11-30.
- Both evaluations attach a per-item session id and the assistant or workflow id to the traces of each item. They do this by calling a method on the Langfuse client object that the Langfuse SDK v4 no longer has; in v4 it is a function of the SDK itself. The calls sit at one line in each of `assistant_evaluation_service.py` and `workflow_evaluation_service.py` and run before the assistant or workflow starts, so the whole item fails. The values passed (session, id) are right.
- The failure is invisible to the caller: the endpoints return 200 and the error is raised inside the background task, per item. The ticket says it affects every release since the evaluation feature (EPMCDME-15430, 2026-10-06) and states that the code never worked on the SDK it shipped with. The same two lines exist on `release/2.49`, `2.64`, `2.67` and `2.70`, each with langfuse 4.15.2 locked (code check of 2026-12-10).
- The existing unit tests of both evaluations use mock Langfuse clients that accept any method name, and assert the wrong call, so they could not fail. The ticket says the test-harness evaluation tests check only the synchronous response; `codemie-test-harness` is not in this workspace and that could not be checked. `langfuse` is not a direct dependency: it arrives with the optional enterprise package, and an existing test requires the evaluation module to load without it.
- Another mechanism that sets session and trace attributes exists in the platform (`get_langfuse_trace_context`, used by agent traces), but it takes no metadata and so does not carry the assistant or workflow id. The same defect class remains in the LLM proxy trace export (`start_span`, EPMCDME-18280, story `2026-12-08-llm-proxy-langfuse-start-observation`); a code search of `src/` found no other v3-style Langfuse client call. `codemie-ui`, `codemie-sdk` and `codemie-code` do not use the Langfuse client (the SDK only posts to the endpoints) and are not affected.

---

## Complexity

**Size**: M (17/36) · **Recommended flow**: sdlc-standard

One change-owning repository and two near-identical call sites, but technical risk is high: the Langfuse v4 call could not be checked here, it must be reachable without the optional package, and the tests have to fail on a wrong SDK call, which no existing test does; the fix is then backported to four release branches.

---

## Story

**As a** CodeMie platform user who evaluates an assistant or a workflow against a Langfuse dataset, **I want** every dataset item to actually run the assistant or workflow and be recorded in the experiment with its real output, latency and cost **so that** I can compare runs and trust the evaluation results, and so that a Langfuse SDK change that breaks an evaluation is caught by the tests before release.

---

## Background

Anyone who starts an evaluation on a platform release that includes the evaluation feature gets a 200 answer and then an experiment whose items all show an error, no real output and zero cost. There is no sign of the problem in the response, so people find it only by opening Langfuse. The evaluation feature has not produced a usable result since it shipped on 2026-10-06, and the Langfuse upgrade work (EPMCDME-14346, EPMCDME-18274) has no criterion that exercises an evaluation run.

---

## Acceptance Criteria

- [ ] AC1: Given Langfuse is configured and a dataset with several items exists, when an assistant evaluation is started for it, then each item runs the assistant, and its run item in Langfuse is linked to the experiment and shows the assistant's real output, a latency above zero and its cost.
- [ ] AC2: Given the same setup, when a workflow evaluation is started, then each item runs the workflow, and its run item shows the workflow's real output, a latency above zero and its cost, linked to the experiment.
- [ ] AC3: Given an evaluation run (assistant or workflow), when the traces of one item are viewed in Langfuse, then each item's traces show that item's own session id and the id of the assistant (`assistant_id`) or workflow (`workflow_id`), and no two items share a session.
- [ ] AC4: Given an evaluation run on the current platform, when the API log is read, then it contains no "has no attribute 'propagate_attributes'" error for any item.
- [ ] AC5: Given unit tests of the assistant and the workflow evaluation that run in CI, when the Langfuse SDK no longer offers the call the evaluation makes to attach session and id to the traces, or the evaluation calls it with the wrong target or arguments, then the tests fail. The same holds for every other Langfuse client or SDK call the two evaluation tasks make (dataset lookup, experiment run), checked against the real SDK's own API rather than a mock that accepts anything. The tests run in the CI of the `codemie` repository, they fail rather than skip when the SDK is missing, and CI is set up so that the SDK is present where they run.
- [ ] AC6: Given a deployment without the enterprise package (so without Langfuse), when the platform starts and when an evaluation is requested, then the platform starts as before and the request is answered as before (the "Langfuse not configured" refusal), with no new error.
- [ ] AC7: Given Langfuse is configured but the named dataset does not exist, or the assistant or workflow does not exist, when an evaluation is requested, then the same synchronous error answers as before this change.
- [ ] AC8: Given an item whose assistant or workflow run fails (for example a model error, or a workflow execution that ends in a failed status), when the evaluation runs, then that item is marked failed in Langfuse with the real error, not shown as a completed run with an empty or error-text answer, and the remaining items still run.

---

## Out of Scope

- NG1: Fixing the LLM proxy trace export (`start_span`, EPMCDME-18280); it has its own story and ticket.
- NG2: Changing what an evaluation request accepts or answers: request and response shapes, the endpoints, and the `codemie-sdk` and `codemie-ui` clients.
- NG3: Making the evaluation endpoints report per-item failures or the queued experiment's progress to the caller; they keep answering 200 after validation. No follow-up ticket exists for this.
- NG4: Adding evaluation checks to `codemie-test-harness`, whose repository is not in this workspace. AC5 covers the CI guard in the `codemie` repository; no follow-up ticket exists for a harness check of run items.
- NG5: Changing the Langfuse upgrade story (EPMCDME-14346) or its release checklist.
- NG6: Defining which release branches are supported. The backport (D2) covers only branches that exist and contain the defect.
- NG7: Moving other Langfuse trace paths (agents, workflows' LangChain callback) to a different mechanism.

---

## Decisions

- D1: Does this story include a sweep for other v3-style Langfuse client calls? → Yes, as the ticket says: the 2026-12-10 code search found only the two evaluation calls and the proxy export (NG1); the search is repeated when the fix is made, and a further hit is reported to the ticket, not fixed here — proposed by PO: the ticket asks for the sweep as cheap, and the sibling ticket EPMCDME-18280 owns the proxy case (technical-analysis.md, Consumers of Changed Contracts).
- D2: Where is it delivered? → Fix on main, then backport to each existing release branch that contains the defective calls (origin has `release/2.49`, `2.64`, `2.67` and `2.70`, all with the two lines unchanged) — proposed by PO: the ticket asks for the same branches as EPMCDME-18280, "if confirmed", and the repository has no policy naming the supported ones; the same choice was taken in the 2026-12-08 story (D3).
- D3: Are the session id and the assistant or workflow id kept as they are today? → Yes (AC3): only the way they are attached to the traces changes, not the values or what they mean — proposed by PO: the ticket says the arguments are already correct and only the call target is wrong.
- D4: Is the verification against a real Langfuse (run items with real output, latency and cost) part of the story? → Yes, as a check on a deployment with Langfuse that the person delivering each branch runs and records on EPMCDME-18890 before that branch's backport is released (AC1, AC2); the CI guard is AC5, since a unit test cannot show real latency and cost — proposed by PO: the ticket names this check, the analysis notes that only a real run shows the fix works, and architecture review (AR-3) found it had no owner or gate.
- D5: Does the story check that the Langfuse v4 call really exists with the arguments the ticket states? → Yes: before the fix is accepted, the installed SDK is read to confirm the call, where it is exported and its arguments; AC5 then guards it — proposed by PO: architecture review (AR-3); the facts come only from the ticket and could not be verified in this workspace.
- D6: Is an item whose run ends in a recorded failure (not a raised error) marked failed? → Yes (AC8). The workflow executor records a failed run and returns normally, so before the fix could be reached it never mattered; once items run, a failed workflow would otherwise look like a completed answer — proposed by PO: architecture review (AR-2).
- D7: How do the two evaluations attach the session id and the assistant or workflow id to the traces? → Through one shared helper in the platform's Langfuse integration layer, called by both evaluations, that does nothing when Langfuse is unavailable (not a direct SDK call in each service). Whether the assistant evaluation still passes its own session id when the agent path already sets the same session is checked in the spec (AC3 holds either way) — user (architecture review AR-1)

---

## Open Questions

- None

---

## Constraints

- Single change-owning repository: `codemie`. No catalogue (`AGENTS.md` / `CLAUDE.md`) exists at the workspace root, so no landing order or owner approvals were found.
- Facts the ticket states about the Langfuse v4 SDK (the call is a function of the SDK, where it is exported, and its arguments) and about the closed enterprise package could not be verified in this workspace (neither is installed). The implementation must check them against the installed SDK; AC5 enforces this.
- An existing test requires the evaluation module to load without `langfuse` installed; AC6 keeps that guarantee.
- The ticket cites `assistant_evaluation_service.py:147`; on main it is at `:146` (workflow `:140` matches), the same on `release/2.49`, `2.64`, `2.67` and `2.70`.
- The ticket and the code check disagree on nothing else; `codemie-test-harness` and the Jira tickets EPMCDME-18280, -14346, -18274 and -15430 were not readable.

---

## Sources

- Jira EPMCDME-18890 (fetched through the CodeMie Jira assistant) · documents
- `docs/stories/2026-12-08-llm-proxy-langfuse-start-observation/story.md` · documents
- `docs/stories/2026-12-02-langfuse-upgrade/story.md` · documents
