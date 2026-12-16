---
schema_version: 1
id: workflow-recovery-checkpoint-every-workflow
mode: single
repository: codemie
children: []
---
# Checkpoint after every step for every workflow — Story

**Date**: 2026-11-03
**Status**: Approved
**Architecture review**: intent, 2026-11-03, 438549849b5e
**Ticket**: EPMCDME-16756

Part of FR-20261015-001 Recoverable Workflow Execution, Jira story JBBMAFR-9 (client BJB). FR page: https://kb.epam.com/spaces/JBBMAFR/pages/2972487338. Requirement: R10. Design: spec of 2026-10-26 (`FR-20261015-001-recoverable-workflow-execution-spec.md`, attachment of the FR page), sections 1 and 6.1, and the Investigation page of the FR. Depends on the story "Feature flag, enterprise bridge and service configuration for workflow recovery".

---

## Context

- FR page: https://kb.epam.com/spaces/JBBMAFR/pages/2972487338. Requirement R10: "Persisted state for every workflow: the state of every execution is persisted after every completed step, whatever the workflow's configuration". R10 is a client requirement. It is not in the acceptance criteria of the spec (section 16), and it is in scope in the Investigation page ("Checkpoint for every workflow": today "interrupt_before only"). Design (spec 1 and 6.1): Postgres and the existing checkpoint store stay the source of truth for resumable workflow state; no new recovery table. Everything is behind the flag `features:workflowRecovery`, off by default.
- Today a checkpoint saver is attached to a workflow only when at least one of its states has `interrupt_before`. All other workflows run with no checkpoint, so the platform cannot continue them after the pod that runs them disappears (spec 1: "Some workflows are not checkpointed after every completed step, so automatic resume is not always safe").
- The saver keeps only the latest checkpoint of an execution. It stores it as a JSON column of the execution row in Postgres, and every write rewrites that row. A write costs two reads and one update, done in the worker thread. The saver does not store partial results of parallel branches: that part is a no-op, and the Investigation page says it stays so. A step that was running when the pod disappeared is run again on resume (at-least-once, spec 3.2).
- The checkpoint is the only source for resume. The state of a checkpoint is not size-limited today. The 1 MB limit that exists in the code applies to step records and to the interrupt snapshot, not to the checkpoint. No measurement of write cost or checkpoint size exists in the repository or in the FR documents. The Investigation page lists both as open.
- The definition of a workflow has no version and no hash. It has the last update time and a history of its YAML. Manual resume loads the latest definition, so a resumed run can use a definition that is newer than its checkpoint.
- The flag is read from the customer configuration. A missing component reads as off. The prerequisite story adds the flag `features:workflowRecovery`. The Investigation page says that turning the flag on protects only executions started afterwards.
- A comment on the Overview page of the FR (Oleksandr Cherevach, 2026-10-19, no answer) proposes a per-workflow persistence flag that is off by default, to reduce cost. It conflicts with R10 (D1).

---

## Complexity

**Size**: M (17/36) · **Recommended flow**: sdlc-standard

One condition at graph build plus a flag read and a small lookup function in one repository; the saver already works for the pause case. The cost is in the unmeasured write cost, parallel and sub-workflow behaviour, and tests that only mock the saver today.

---

## Story

**As a** workflow author, **I want** the state of any workflow I build to be saved after every completed step when workflow recovery is on, **so that** a run that was interrupted by a lost pod can later continue from its last step, whatever the workflow's configuration.

---

## Background

Only workflows with a pause point (`interrupt_before`) have a saved state today. For every other workflow, the platform has nothing to continue from after a pod is lost, so such an execution stays `IN_PROGRESS` or has to start over by hand. The author must not need to add a pause point to get this safety. With the flag off, everything must work as it does today, including the cost.

---

## Acceptance Criteria

Meaning of the terms: a *step* is one completed node execution of the workflow graph (a super-step when branches run in parallel). "Flag on" means the enterprise edition with `features:workflowRecovery` true (D14). The *checkpoint* is the saved state of an execution that manual resume reads. "Today" means the behaviour before this story.

**Checkpoint after every step (flag on)**

- [ ] Given a workflow without any `interrupt_before` state and the flag on, when its first step completes, then the execution has a stored checkpoint with the state after that step.
- [ ] Given the same workflow, when each further step completes, then the stored checkpoint holds the state after that step (messages and context store of that step), and the state after the last step when the workflow ends.
- [ ] Given a workflow of 5 steps, when it has run to the end, then one checkpoint is stored for the execution (the latest), not five.
- [ ] Given a workflow whose third step fails, when the run ends with an error, then the stored checkpoint holds the state after the second step.
- [ ] Given a workflow with parallel branches, when all branches of a step complete, then the checkpoint holds the results of all of them.
- [ ] Given a parallel step where one branch completes and a sibling branch fails, when the run ends, then the checkpoint is the state before that step and does not hold the result of the completed branch (partial results of parallel branches are not saved, D4).
- [ ] Given a workflow that runs as a sub-workflow, when its steps complete, then its checkpoint is stored under its own execution id (D6).
- [ ] Given a step whose state is larger than 1 MB when serialized, when the step completes, then the checkpoint holds the whole state and not a truncation marker, and reading it back gives the same state (D8).
- [ ] Given a checkpoint write by `put`, when it runs, then it is one column-scoped UPDATE of the `checkpoints` column only; status, output, history and the other columns of the row are not written (D13).
- [ ] Given an abort that commits `ABORTED` while a `put` of the same execution runs, when both have finished, then the row stays `ABORTED` and the next abort check of the executor sees it (D13).
- [ ] Given a sub-workflow graph that the workflow pool compiled in advance, when it runs with the flag on and with the flag off, then it gets a saver by the same rule as any other execution.

**Resume uses the checkpoint (flag on)**

- [ ] Given an execution of a workflow without `interrupt_before` that stopped after step 2 of 5 and has a checkpoint, when it is resumed by the manual resume, then it continues with step 3 and does not run steps 1 and 2 again.

- [ ] Given a workflow without `interrupt_before` whose third step failed and that has a checkpoint after step 2, when the author resumes it by the manual resume, then it continues with step 3 and does not run steps 1 and 2 again.

**Workflows with `interrupt_before`**

- [ ] Given a workflow with an `interrupt_before` state and the flag on, when it runs, then it stops before the same state as it does today, and the execution has the status it has today for an interrupted run.
- [ ] Given such an interrupted execution and the flag on, when the author edits the output of the last state and resumes, then the edit is saved and the run continues, as it does today.
- [ ] Given a workflow without `interrupt_before` and the flag on, when the author tries to edit the output of the last state, then the edit endpoint behaves as today for an execution that is not interrupted (D12).
- [ ] Given a workflow with an `interrupt_before` state and the flag off, when it runs, interrupts and is edited and resumed, then it behaves as today.

**Flag turned off after the start (restart in between)**

- [ ] Given an execution that has a checkpoint after step 2 written while the flag was on, and the flag is now off, when the author resumes it by the manual resume, then it continues with step 3 and does not run steps 1 and 2 again.
- [ ] Given the same resumed execution, when step 3 completes, then the stored checkpoint holds the state after step 3, although the flag is off.
- [ ] Given an execution with no stored checkpoint and the flag off, when it is resumed, then no saver is attached and no checkpoint is stored.

**Definition changed after the checkpoint**

- [ ] Given a checkpoint saved at time T and a workflow definition whose last update time is later than T, when the platform asks the backend function of D5 about this execution, then the answer is "may have changed".
- [ ] Given a workflow definition whose last update time is earlier than T or equal to T, when the platform asks, then the answer is "not changed".
- [ ] Given a workflow that was saved after T without any change of its YAML, when the platform asks, then the answer is "may have changed" (a known limit, D5).
- [ ] Given a workflow that no longer exists or has no checkpoint, when the platform asks, then the answer is an error that is different from both "may have changed" and "not changed".
- [ ] Given an execution whose definition may have changed, when it is resumed by the manual resume, then it is resumed as today. This story blocks nothing and asks for no confirmation (D5).

**Measurement of the cost**

- [ ] Given the same workflow run with the flag off and with the flag on, when the measurement is done on a small workflow and on a large one, then a written result, attached to the Jira task EPMCDME-16756, states for each run: the number of steps, the size in bytes of the checkpoint after the last step and its largest size, the time of one checkpoint write (average and largest), the number of database statements per step (including the step record write), and the total run time.
- [ ] Given the measurement, when it is done, then it includes one run whose state is larger than 1 MB.
- [ ] Given the measurement result, when it is read, then it names the workflows that were used, how many steps and how large a state each has, and how to repeat the measurement. It sets no pass or fail limit (D7).

**Flag off, editions, scope**

- [ ] Given the flag false and a new execution of a workflow without `interrupt_before`, when it runs, then no checkpoint saver is attached, no checkpoint is stored, and the database writes per step are the same as today.
- [ ] Given the customer configuration has no component `features:workflowRecovery`, when a workflow without `interrupt_before` runs, then it behaves as with the flag off.
- [ ] Given the open-source edition and the flag true by mistake, when a workflow without `interrupt_before` runs, then no checkpoint saver is attached and it behaves as with the flag off (D14).
- [ ] Given the code of this story, when it is reviewed, then it contains no storage of partial results of parallel branches, no write guard by generation, no history of checkpoints, no cleanup of checkpoints, and no change to the pause logic of `interrupt_before`.

---

## Out of Scope

- Protection of the checkpoint write against a stale owner (generation fence): EPMCDME-16777 write guard.
- Storing partial results of parallel branches (`put_writes`): stays a no-op, as the Investigation page says.
- What recovery does with a changed definition (for example, to send it to `NEEDS_TRIAGE`), and any block or confirmation on resume: later stories (D5).
- Behaviour for executions that started before the flag was turned on (spec 18, item 12): open in the spec, not decided here (D9).
- A history of checkpoints and the cleanup of checkpoints of finished executions: the saver keeps the latest only, and no cleanup exists today.
- Behaviour when a checkpoint write fails: not changed by this story.
- A cost limit or a cap on checkpoint size. The measurement gives the numbers first (D7, D8).
- A per-workflow switch for persistence (D1).

---

## Decisions

- D1: Design and the comment on the Overview page → The design of the spec of 2026-10-26, sections 1 and 6.1, with R10: with the flag on, every workflow is checkpointed after every completed step. There is no per-workflow switch. The proposal of a per-workflow persistence flag (off by default, to reduce cost) is not taken, because it contradicts R10 ("every workflow, whatever the workflow's configuration"). Cost is limited by the global flag and measured in this story. The idea can return if the measurement shows a cost problem. The requester answers the comment on the FR page — user
- D2: FR pages 3.1 and 4 (table `workflow_execution_recovery`, signed internal request, `next_attempt_at`) are outdated and are not a design source — user
- D3: Where is the checkpoint stored? → Where it is today: on the execution row in Postgres, latest checkpoint only. No new table (spec 6.1). The saver is attached to every workflow when the flag is on and is not attached when the flag is off — proposed by PO: spec 6.1 and the Investigation page ("it must be attached to every workflow")
- D4: Partial results of parallel branches → Not saved. A step that was running when the pod disappeared is run again on resume, which is the at-least-once guarantee of the FR (spec 3.2) — user (Investigation page: `put_writes` stays a no-op)
- D5: How is a changed definition detected? → By time: the definition may have changed if its last update time is later than the checkpoint time. Nothing new is stored. The check can give false alarms, because the update time also changes when a workflow is saved without a change. A false alarm is the safe side. This story adds one backend function: the execution id goes in, and one of "may have changed", "not changed" or an error comes out. The checkpoint time is the timestamp stored in the checkpoint, not the update time of the execution row. The later stories decide what recovery and manual resume do with the answer. Manual resume stays as today — user
- D12: Which executions can have the output of the last state edited? → Only interrupted executions, as today. The endpoint is not widened to executions that only have a step checkpoint — proposed by PO: architecture review (AR-3); the plan checks the guard of the endpoint
- D6: Do sub-workflows get checkpoints? → Yes. A sub-workflow is a separate execution with its own execution id, and R10 says every execution — proposed by PO: R10 and the way the code runs sub-workflows as separate executions (to be confirmed in the plan)
- D7: Does the measurement have pass or fail limits? → No. The measurement only reports the cost on a small and on a large workflow, and the requester decides if the cost is acceptable. No cost budget is given in the FR — proposed by PO: the Investigation page lists cost and size as open questions and gives no limit
- D8: Is the size of a checkpoint cut? → No. A cut checkpoint cannot be used for resume. Large states are stored whole, and the measurement shows how large they get — proposed by PO: the code replaces a state larger than 1 MB with a marker in other places, and a marker would make the checkpoint unusable
- D9: What about executions that started before the flag was turned on? → Not covered here, and no criterion checks it. What a resume with no checkpoint does is not verified; the plan checks it. The Investigation page says the flag protects only executions started afterwards, and the spec leaves the migration open (spec 18, item 12) — proposed by PO: Investigation page and spec 12
- D10: Which edition and flag decide the checkpoint? → The edition and the flag decide (D14): only the enterprise edition with the flag on checkpoints after every step. The saver itself is part of the core backend and needs no enterprise package. In the open-source edition with the flag true by mistake, nothing changes (spec 12) — proposed by PO: spec 12 says only that the enterprise recovery module is not loaded in that case; changed by D14
- D11: When is the flag read, and what if it is off at resume? → The flag is read when the graph of an execution is built, and it changes only after a restart (prerequisite story). A restart can happen between the start of an execution and its resume, so the flag alone does not decide at resume: when the execution already has a stored checkpoint, the saver is attached and keeps writing, even if the flag is now off. An execution with no stored checkpoint follows the flag and behaves as today. This matches spec 12: turning the flag off lets running managed executions finish if safe — user (architecture review AR-1, recommended option)
- D13: How does `put` write the checkpoint? → As a column-scoped UPDATE of the `checkpoints` column only, not as a write of the full row. So an abort that commits during a `put` stays `ABORTED`, also for unmanaged executions that the write guard does not cover — user (2026-11-04, review fixes)
- D14: Which edition checkpoints after every step? → Only the enterprise edition with the flag on. The open-source edition behaves as today, also with the flag true by mistake — user (2026-11-04, review fixes)

---

## Open Questions

- None

---

## Constraints

- Single repository: `codemie`. No change in `codemie-enterprise`.
- This story needs the flag `features:workflowRecovery` of the prerequisite story. It is not in the repository yet.
- Plan notes (to check at planning, they are not decisions): (1) the saver writes the whole execution row today, so a checkpoint write can overwrite newer status or output written by other code (for example an abort); this story makes `put` a column-scoped write (D13). (2) The function that edits the output of the last state assumes the shape of an interruption checkpoint; check it still holds. (3) What the graph does at resume with no checkpoint and no saver is not verified. (4) Whether the saver is called once per step when branches run in parallel is not verified; add a map/iteration workflow to the parallel checks, because a map node repeats whole on resume. (5) A sub-workflow node writes the active sub-execution id on the parent row while the parent saver rewrites that row each step: add it to note 1. (6) Check which response models expose the checkpoints field (the API baseline lists it), and keep the large field out of list and detail responses. (7) The workflow pool compiles pooled sub-workflow graphs in advance through `_compile_graph` with no execution context; the plan decides how the saver rule reaches them.

---

## Sources

- `codemie` · repository
- `codemie/docs/stories/2026-11-03-workflow-recovery-checkpoint-every-workflow/technical-analysis.md` · documents
- FR page https://kb.epam.com/spaces/JBBMAFR/pages/2972487338, its spec attachment (read: sections 1, 3.2, 6.1, 12, 16, 18) and its Overview and Investigation pages · external
