---
schema_version: 1
id: workflow-recovery-execution-registry
mode: single
repository: codemie
children: []
---
# Registry of active workflow executions and local capacity — Story

**Date**: 2026-11-02
**Status**: Approved
**Architecture review**: intent, 2026-11-03, 882f6f2dd513
**Ticket**: EPMCDME-16735

Part of FR-20261015-001 Recoverable Workflow Execution, Jira story JBBMAFR-9 (client BJB). FR page: https://kb.epam.com/spaces/JBBMAFR/pages/2972487338. Requirements: R2, R3. Design: spec of 2026-10-26 (`FR-20261015-001-recoverable-workflow-execution-spec.md`, attachment of the FR page), sections 8.2, 10 and 18.7. Depends on the story "Feature flag, enterprise bridge and service configuration for workflow recovery".

---

## Context

- FR page: https://kb.epam.com/spaces/JBBMAFR/pages/2972487338. Requirements R2, R3. Design (spec sections 8.2, 10, 18.7): a workflow execution runs as a thread in the API pod. A recovery service from the `codemie-enterprise` package runs in each enterprise pod. Any pod with free capacity can take a lost execution. Capacity is local to the pod and is not published in the heartbeat (spec 10). The lease of an execution is renewed only while the execution has a live entry in the local registry of active executions of the pod (spec 8.2). Everything is behind the flag `features:workflowRecovery`, off by default.
- Today the platform has no registry or counter of running executions in a pod. The database status `IN_PROGRESS` is cluster-wide and does not say which pod runs an execution. Spec 18.7 leaves open how the registry counts normal starts, manual resumes, streaming runs and recovery launches.
- An execution is started in four ways today: a normal start and a manual resume, each in background mode (FastAPI BackgroundTasks) or in streaming mode (the producer thread pool). A fifth start exists outside the list of the FR: the workflow evaluation service runs a workflow through the same executor. All of them end in one run method of the workflow executor. There is no recovery launch yet.
- The run ends in three visible ways (success, failure, interrupt for user confirmation). An error raised during the set-up at the top of the run method skips its final `finally` block. Abort is cooperative: it sets the status `ABORTED` in the database and nodes poll it. A client disconnect in streaming mode closes the response stream and does not stop the thread. The code has no execution timeout, no watchdog and no thread handle, and a Python thread cannot be stopped from outside.
- A streaming launch is lazy: the thread is submitted when the response body is first read, while the database status is already `IN_PROGRESS`. Resume has no check against an execution that is already running.
- Normal starts are not limited by anything today. The producer pool allows 20 threads. The limit `WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD` (default 5, spec 11.1) is defined by the prerequisite story. In that story the port member `has_local_capacity` raises a "not implemented" error until this story.
- The shipped container image runs one server process, so a count per process is a count per pod there.

---

## Complexity

**Size**: L (21/36) · **Recommended flow**: sdlc-standard

A new in-process registry with slot reservation, reached from five launch points that end in one run method, in one repository. No registry exists today, no pattern covers leak-safe release or concurrent counting, and existing tests mock the executor.

---

## Story

**As a** platform team member, **I want** every pod to know exactly which executions it runs now and whether it can take one more, **so that** a pod does not take more work than it can run and does not keep the lease of an executor whose run has ended.

---

## Background

The platform has two ways to start an execution on a pod and no shared account of what runs there. Recovery needs two local facts. First: how many executions this pod runs, so that it does not take a lost execution when it is full. Second: which executions are really alive here, so that the lease of a dead executor is not renewed only because the pod itself is alive. This story delivers both facts and the capacity check. It does not renew leases and does not claim executions. Those are separate stories.

---

## Acceptance Criteria

Meaning of the terms: a *run* is one execution of the workflow executor on this pod, from the moment its thread starts to work to the moment the run method ends. An *entry* is the record of one run in the registry. The *count* is the number of live entries. "Flag on" means `features:workflowRecovery` is true.

**Counting the launch kinds (flag on)**

- [ ] Given no run on the pod, when a normal start in background mode runs, then while it runs the count is 1 and its execution id has a live entry.
- [ ] Given no run on the pod, when a normal start in streaming mode runs, then while it runs the count is 1 and its execution id has a live entry.
- [ ] Given no run on the pod, when a manual resume in background mode runs, then while it runs the count is 1 and its execution id has a live entry.
- [ ] Given no run on the pod, when a manual resume in streaming mode runs, then while it runs the count is 1 and its execution id has a live entry.
- [ ] Given no run on the pod, when an executor is run by calling its background run or its streaming run directly (the way a recovery launch will do), then it is counted as 1. No launcher has to register the run itself.
- [ ] Given no run on the pod, when the workflow evaluation service runs a workflow, then it is counted as 1 while it runs.
- [ ] Given a streaming request whose response body is never read, when time passes, then no entry is created and the count does not change, because no thread runs. (Regression guard, true by construction.)
- [ ] Given a run for an execution id that already has a live run (a second resume of a running execution), when it starts, then the count is 2, and the execution id stays live until the second run also ends.
- [ ] Given a root run that starts a sub-workflow, when the child run executes in the thread of its parent, then the count stays 1 and the child execution id gets no entry of its own (D17).

**Leaving the registry**

- [ ] Given a live entry, when the run ends with success, then the entry is removed and the count falls by 1.
- [ ] Given a live entry, when the run ends with an error, then the entry is removed, the count falls by 1, and the execution id has no live entry.
- [ ] Given a live entry, when the run ends with an interrupt for user confirmation, then the entry is removed.
- [ ] Given a run that fails during the set-up at the top of the run method (before its main body), when it ends, then no entry stays and the count is back to the value before the start.
- [ ] Given a live entry, when an abort request sets the status `ABORTED`, then the entry stays until the run method ends, and is removed at that moment.
- [ ] Given a streaming run, when the client disconnects, then the entry stays until the run method ends.
- [ ] Given a run whose entry was removed, when the removal is called a second time, then the count does not change and never becomes negative.
- [ ] Given a run blocked in a model or tool call that does not return, when time passes, then its entry stays live and counted (known limit, D3).
- [ ] Given 50 runs that start and end at the same time on different threads, when all have ended, then the count is exactly 0, and it was never negative nor above 50 during the test.

**Live entry lookup (for the lease story)**

- [ ] Given a run that is live, when the registry is asked about its execution id, then it answers "live".
- [ ] Given a run that has ended (success, error, interrupt), when the registry is asked about its execution id, then it answers "not live" at once, while the pod keeps running and its heartbeat is written.
- [ ] Given an execution id that never ran on this pod, when the registry is asked about it, then it answers "not live".
- [ ] Given the backend port, when `is_execution_live(execution_id)` is called, then it returns the answer of this lookup as `true` or `false` and does not raise the "not implemented" error. The member is added to the port protocol in `codemie-enterprise` with a package release (D16).

**Local capacity**

- [ ] Given `WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD` is 5 and the count is 4, when `has_local_capacity` is asked, then it is true.
- [ ] Given the limit is 5 and the count is 5, when `has_local_capacity` is asked, then it is false (the check is strictly "count less than limit").
- [ ] Given the limit is 5 and the count is 7 because of normal starts, when `has_local_capacity` is asked, then it is false, and no normal start or manual resume was rejected because of the limit.
- [ ] Given the limit is set to another valid value in the environment (for example 2) and the count is 2, when `has_local_capacity` is asked, then it is false.
- [ ] Given `has_local_capacity` was false, when one run ends and the count falls below the limit, then the next call is true, without a restart.
- [ ] Given the port of the prerequisite story, when `has_local_capacity` is called, then it returns true or false and does not raise the "not implemented" error. Given any other member that is still a stub, then it still raises that error.

**Reserving a slot**

- [ ] Given the limit is 5 and the count is 4, when a caller reserves a slot, then the count becomes 5 at once and `has_local_capacity` is false, although no run has started.
- [ ] Given a reserved slot, when the run starts, then the reservation becomes the entry of that run and the count stays the same (no double count).
- [ ] Given a reserved slot, when the caller releases it because the run did not start, then the count falls by 1.
- [ ] Given the limit is 5 and the count is 4, when two callers reserve at the same time, then exactly one gets the slot and the other is refused, and the count is 5.
- [ ] Given the limit is 5 and the count is 5, when a caller reserves a slot, then it is refused and the count does not change.
- [ ] Given a reservation was released or turned into an entry, when it is released a second time, then the count does not change and never becomes negative.

**One process per pod**

- [ ] Given the flag on and `WORKERS` above 1, when the backend starts, then one warning is logged that the capacity count is per process, and the backend keeps running. (The check reads `WORKERS` only; a `--workers` flag or `WEB_CONCURRENCY` given to the server command is not seen.)
- [ ] Given the flag on and `WORKERS` equal to 1, when the backend starts, then this warning is not logged.
- [ ] Given the flag off and `WORKERS` above 1, when the backend starts, then this warning is not logged.

**Capacity is not published**

- [ ] Given the registry changes (runs start and end) with the flag on, when Redis is inspected, then the registry has written nothing to Redis, and the heartbeat record of this pod has no field about count, slots or limit.

**Flag off, editions, scope**

- [ ] Given the flag false, when a normal start, a manual resume, a streaming run and an evaluation run are made, then no entry is created, the count stays 0, and their responses and results are the same as before this story.
- [ ] Given the flag false, when the backend runs, then the registry writes nothing to Redis and the launch paths show no new log line per run.
- [ ] Given the code of this story, when it is reviewed, then it contains no lease renewal (EPMCDME-16757 calls `is_execution_live`), no claim, no write to Redis, no timeout or watchdog for runs, and no attempt to stop a thread.

---

## Out of Scope

- Lease renewal in Redis (separate story of the FR). This story only answers "does this execution id have a live entry".
- Claim of a lost execution (separate claim story). This story gives the claim story the reservation of a slot (D14) and does not call it from any launch path.
- Detection of hung or zombie threads, and any timeout for a run (D3). Idea for later: see D4.
- A limit for normal starts and manual resumes. The limit gates recovery claims only (D5).
- `is_draining` and the drain window (planned-drain story).
- Metrics and operator views of the registry (spec 15).

---

## Decisions

- D1: Which design? → The design of the spec of 2026-10-26, sections 8.2, 10 and 18.7. No other design is proposed — user
- D2: FR pages 3.1 and 4 (table `workflow_execution_recovery`, signed internal request, `next_attempt_at`) are outdated and are not a design source — user
- D3: How does the registry count a hung or zombie thread? → An entry lives from the start of the run to the end of the run method, on every way out (success, error, interrupt, error in set-up). A hung thread keeps its slot and its live entry, so its lease is still renewed. This is a known limit of this story: the code has no timeout or watchdog and a thread cannot be stopped from outside. The registry removes the entry of a dead executor, because a dead executor ends its run method — user (open question of the FR, spec 18.7)
- D4: Is there a later option for hung threads? → Idea, not in this story: after N seconds without progress the entry is marked "suspect". The lease is no longer renewed, the detector sees the execution as lost (heartbeat fresh, lease stale, spec 8.2) and another pod resumes it. The slot stays taken while the thread lives, and stale owners must be stopped by the generation fence. It needs a new threshold setting and a progress signal, and zombie slots can fill a pod until restart. It is a possible separate story if hung executions become a real problem. No such story exists in the FR list today. Spec 8.2 speaks of a "dead or leaked executor": this story delivers the dead executor (run ended), and a leaked one (run never ends) only partly — user
- D5: Do normal starts and manual resumes obey the limit? → No. They are counted and never rejected. The limit decides only whether a pod takes a recovered execution (spec 8.5 claim condition, spec 10). The count can be above the limit — proposed by PO: spec 8.5 and 10 name only claims; the code has no limit on normal starts today and the FR does not ask for one
- D6: Is `has_local_capacity` a reservation? → No. It reads the current count. Holding a slot is a separate operation (D14) — proposed by PO: spec 8.5 puts the capacity check inside the claim steps
- D7: When does a run begin and end in the registry? → It begins when the run method of the executor starts on its thread and ends when that method ends. A streaming request that is never read starts no thread and has no entry — proposed by PO: the launch is lazy in the code, and the spec 8.2 condition is "live executor"
- D8: Where is counting done? → In the run itself (child runs of a sub-workflow are not counted, D17), so that every launch path is counted without its own code: normal start, manual resume (background and streaming), the evaluation run, and later recovery launches. The exact place is decided at implementation — proposed by PO: all launch paths end in the same run method in the code, and spec 18.7 asks that all four kinds are counted
- D9: How are two runs of one execution id counted? → Each run is one entry. The execution id is live while at least one of its runs is live — proposed by PO: manual resume has no check against an already running execution in the code, and each run occupies a thread
- D10: Does the registry work when the flag is off? → No. With the flag off nothing is counted and the launch paths behave as today. The flag is read at start-up (prerequisite story), so the state cannot change while the backend runs — proposed by PO: spec 5 says all recovery behaviour is behind the flag
- D11: Is the capacity published in the heartbeat? → No. Capacity stays local (spec 8.5 and 10: "No capacity information is stored in pod heartbeat") — user
- D12: Where does the count live? → In the memory of the process. It is not stored in the database or in Redis, because it must be the real state of this pod and must vanish when the pod dies — proposed by PO: spec 8.2 (entry of a dead executor must not live on) and spec 10
- D13: Which setting gives the limit? → `WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD` of the prerequisite story (default 5). The other setting `WORKFLOW_MAX_CONCURRENCY` is the node concurrency of one workflow and is not used here. The producer pool size (20) is a technical bound of threads; the new limit is a recovery policy for claims — proposed by PO: the names are close in the code and mean different things; architecture review
- D14: Does the registry let a caller hold a slot before the run starts? → Yes. The registry offers reserve (counts at once, refused when the count is at the limit, atomic under concurrent callers), turn into the entry of the run, and release. The claim story uses it, so no second counter is needed. No launch path of this story calls reserve; normal starts and resumes are never refused (D5) — user (architecture review AR-1, recommended option)
- D15: Is the count per pod or per process? → Per process. The supported setup is one server process per pod (the shipped image runs one). No deployment with more than one process is known. When the flag is on and `WORKERS` is above 1, the backend logs a warning at start that the capacity count is per process — user (architecture review AR-3, option A)
- D16: How does the package read the live entry lookup? → Through the port member `is_execution_live(execution_id) -> bool`. This story implements it in the backend port and adds it to the protocol in the package, with a package release. The lease loop of EPMCDME-16757 calls it — user (2026-11-04, review fixes)
- D17: Are the child runs of a sub-workflow counted? → No. A child run (it has a `parent_execution_id`) runs in the thread of its parent and takes no thread of its own, so only the root run counts against the capacity — user (2026-11-04, review fixes)
- D18: Who catches a hung thread that keeps its live entry? → Nobody automatically, unless `stall_timeout` is set. This is accepted as a documented limit; EPMCDME-16805 platform contract documents it in the operations guide. Spec 8.2 and R2 need a text fix; decided by the FR team (2026-11-04), spec owner to confirm — user (2026-11-04, review fixes)

---

## Open Questions

- None

---

## Constraints

- One server process per pod (D15). The count is in the memory of the process.
- Repository: `codemie`. In `codemie-enterprise` only the port member `is_execution_live` is added to the protocol, with a package release (D16).
- This story needs the flag, the port `RecoveryBackendPort` and the setting `WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD` from the prerequisite story. They are not in the repository yet.
- Lease renewal (a later story) must use the lookup of this story and not a second source of liveness.
- Plan note: decide whether an entry ends before or after the 30-second drain of the thought consumer at the end of the run method. A streaming run has the status `IN_PROGRESS` before its thread exists and has no entry and no lease until the thread starts.

---

## Sources

- `codemie` · repository
- `codemie/docs/stories/2026-11-02-workflow-recovery-execution-registry/technical-analysis.md` · documents
- FR page https://kb.epam.com/spaces/JBBMAFR/pages/2972487338 and its spec attachment (read: sections 8.2, 8.5, 10, 11.1, 18) · external
