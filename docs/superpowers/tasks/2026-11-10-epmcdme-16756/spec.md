# EPMCDME-16756: Checkpoint every workflow

## Intent and context

Enable continuation from the latest completed step after a lost worker, without a pause point. The approved story supplies the requirements. A step is a graph node execution, or a parallel super-step. Scope: `codemie`.

Today the saver attaches only with `interrupt_before`, keeps the latest checkpoint in the PostgreSQL execution row and writes the whole row. Resume loads the latest definition (`technical-analysis.md`, §2). The flag/enterprise-bridge story is a prerequisite; do not assume it has merged.

## Approach and constraints

Use the existing store and manual-resume path with the rules below. Store complete state and write only the checkpoint column in `put`. The server-side saver records the `update_date` of the definition loaded by the graph that wrote the latest checkpoint in its existing serialized metadata. Measure costs rather than set a budget.

R10 rules out per-workflow opt-in; a new store, history and partial parallel writes are out of scope. Precompiled graphs must meet the same execution-specific rules. Keep checkpoint payloads out of list and detail responses; check existing contracts in planning.

Never commit the pre-existing `.codemie/codemie-cli.config.json`.

## Acceptance criteria

1. With enterprise recovery enabled, a workflow without pauses stores the state after its first completed step. (story AC1)
2. Each further completed step replaces it with that step's messages and context store, including the final state. (story AC2)
3. A completed five-step execution retains exactly one checkpoint, the latest. (story AC3)
4. If step three fails, the stored state is from after step two. (story AC4)
5. A completed parallel super-step's checkpoint includes all branch results. (story AC5)
6. If one parallel branch fails after a sibling finishes, the checkpoint remains the state before that super-step, without the sibling's partial result. (story AC6)
7. A sub-workflow stores its checkpoint under its own execution ID. (story AC7)
8. A serialized state over 1 MB is stored whole, not as a truncation marker, and reads back unchanged. (story AC8)
9. Each `put` performs one column-scoped UPDATE of `checkpoints` only, without writing status, output, history or other columns. (story AC9)
10. When abort and `put` overlap, both commit orders on a local PostgreSQL stand retain `ABORTED` and the latest committed checkpoint, including when the abort writer read the old checkpoint before `put` committed; the executor's next abort check sees `ABORTED`.
11. A precompiled pooled sub-workflow uses the same saver rules as any other execution, with the flag both on and off. (story AC11)
12. Manual resume of a non-pause workflow stopped after step two continues at step three, without repeating steps one or two. (story AC12)
13. The same holds when step three failed and the step-two checkpoint exists. (story AC13)
14. With the flag on, an `interrupt_before` workflow pauses before the same state and retains today's interrupted status. (story AC14)
15. An interrupted execution's last output can still be edited and the edited run resumed. (story AC15)
16. A non-interrupted execution with only a step checkpoint cannot have its last output edited; rejection occurs before any write.
17. With the flag off, an `interrupt_before` workflow still interrupts, accepts edits and resumes as today. (story AC17)
18. After a restart with the flag off, manual resume of an execution checkpointed after step two while on continues at step three without repeating prior steps. (story AC18)
19. That resumed execution continues checkpointing: after step three, the latest checkpoint contains its state despite the flag being off. (story AC19)
20. With the flag off, resuming a workflow **without** `interrupt_before` and without a checkpoint attaches no saver and stores no checkpoint. A pause-enabled workflow retains its existing interrupt-based saver rule even without a checkpoint.
21. The backend definition-check function returns “may have changed” when the current `workflow.update_date` is later than the definition timestamp captured in the latest checkpoint's metadata, including a save without a YAML change.
22. It returns “not changed” when the current and captured timestamps are equal.
23. Only the server-side saver writes the metadata timestamp, using the definition loaded by the graph actually writing the checkpoint. A missing key or unparseable value returns “unknown”, including for legacy checkpoints.
24. A missing workflow or checkpoint remains an error distinct from “may have changed”, “not changed” and “unknown”; a missing timestamp in an existing checkpoint is not treated as a missing checkpoint.
25. A possible definition change does not block or add confirmation to manual resume. (story AC25)
26. Compare the same small and large workflows with the flag off and on; attach results to EPMCDME-16756, including step count, final and maximum checkpoint bytes, mean and maximum write time, database statements per step including step-record writes, and total run time for each run. (story AC26)
27. At least one measured run has a state larger than 1 MB. (story AC27)
28. The result identifies workflows, step counts, state sizes and repeatable measurement steps; it sets no pass/fail threshold. (story AC28)
29. For a new non-pause execution with the flag false, no saver or checkpoint is added and per-step database writes remain as today. (story AC29)
30. A missing `features:workflowRecovery` component behaves as flag off. (story AC30)
31. The open-source edition with the flag mistakenly true does not add a saver to a new non-pause workflow and otherwise behaves as flag off. (story AC31)
32. The change adds neither partial parallel writes, generation fencing, checkpoint history, checkpoint cleanup nor changes to pause logic. (story AC32)
33. Every other execution-row writer, including status, output, history and child-execution updates, preserves `checkpoints` rather than writing a stale copy. Intentional checkpoint operations, including an eligible last-output edit, remain checkpoint writers.
34. For streaming and background manual resume, verify the execution's `workflow_id` matches the URL workflow before history mutation, checkpoint access, scheduling or other side effects; reject mismatches. Existing authorization rules otherwise remain unchanged.
35. Before any output-edit write, verify the execution belongs to the URL workflow, the state belongs to that execution, and its execution status is `INTERRUPTED`; reject any mismatch or other status without changing state, thought or checkpoint.
36. Do not enable the recovery flag in production until the deferred guard provides single ownership for overlapping resumes and a still-live old worker. Do not block resume solely because the execution is running (`IN_PROGRESS` in the current model): that status can persist after worker loss.
37. The signal must not return a false “not changed” when the definition changed after it was loaded by the graph that wrote the latest checkpoint. Exception: two saves with the same `update_date` are an accepted residual risk.

For runs with no checkpoint, report size and write time as not applicable.

## Decisions

- D1: Global recovery flag for every workflow over per-workflow persistence opt-in, to satisfy R10 — user.
- D2: The 2026-10-26 design over outdated FR pages 3.1 and 4 — user.
- D3: Existing execution-row store and latest checkpoint over a new table or history.
- D4: Discard partial parallel results over saving sibling writes; an unfinished super-step can rerun — user.
- D5: Compare the current workflow `update_date` with the timestamp written by the server-side saver for the definition loaded by the graph that wrote the latest checkpoint, rather than with execution creation or checkpoint time. Equal → “not changed”, later current time → “may have changed”, missing or unparseable metadata value → “unknown”. This signals a change since graph loading, not compatibility or the provenance of prior state. Two saves with the same `update_date` are an accepted residual risk; no hash, additional identity data, column or migration is needed — user, answers AR-1.
- D6: Checkpoint sub-workflows independently over relying on the parent execution.
- D7: Report costs without a pass/fail budget over an invented threshold.
- D8: Store complete checkpoints over truncating them, including above 1 MB.
- D9: Leave behavior for executions started before enablement unspecified over imposing migration behavior.
- D10: Use the edition and flag rule over enabling the core saver unconditionally.
- D11: On resume, retain the saver when a checkpoint already exists over disabling it solely because the flag is now off — user.
- D12: Restrict last-output editing to correctly associated interrupted executions over extending it to all checkpointed runs — user, answers AR-4.
- D13: Update only the `checkpoints` column in `put` and prevent other row writers from modifying it over whole-row stale merges — user, answers AR-2.
- D14: Enable new per-step checkpointing only for enterprise with the flag on over enabling it in open source — user.
- Reject mismatched resume workflow/execution associations without changing other permissions — user, answers AR-3.
- Defer the guard to EPMCDME-16777 (16778/16779) and prohibit production flag activation until it is available, rather than treating running status as a guard — user, answers AR-5.
- Preserve pause-enabled saver attachment with the flag off and no checkpoint over applying AC20 to pause workflows — user, answers AR-6.
- Report absent checkpoint measurements as not applicable over zero.

## Non-goals

- Stale-owner generation fencing: deferred to EPMCDME-16777 (16778/16779); production activation waits for the guard. (story NG1)
- Persisting partial parallel-branch writes; `put_writes` remains a no-op. (story NG2)
- Recovery policy, blocking or confirmation for changed definitions. (story NG3)
- Defining behavior for executions started before enablement. (story NG4)
- Checkpoint history or cleanup of finished executions. (story NG5)
- Changing checkpoint-write failure behavior. (story NG6)
- A cost budget or checkpoint-size cap. (story NG7)
- A per-workflow persistence switch. (story NG8)
- Atomicity across the state, thought and checkpoint writes of output editing.
- New database columns or migrations for the definition timestamp.
- Definition compatibility checks, provenance of earlier execution state, hashes or additional identity data for the signal.

## Dependencies and risks

- Verify the flag/enterprise-bridge prerequisite provides edition and flag signals.
- EPMCDME-16717's backend !4735, SDK #67, UI !2260 and harness #40 were open when checked on 2026-11-10. They concern recovery status contracts, not this story's checkpointing prerequisite; later integration must account for them without assuming they are merged.
- Full-state writes are unbounded; database and storage costs are unknown until measured. Checkpoint retention and generation fencing remain separate concerns.
- Accepted signal risk: two definition saves can share the same `update_date` and produce a false “not changed”.
- The deferred guard's ability to prevent simultaneous execution and duplicate external effects, not just stale writes, is unverified; verify it before production activation.
- Output-edit association and status checks precede writes but do not make the subsequent multi-record edit atomic; partial updates on later failure remain possible.
