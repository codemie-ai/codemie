# EPMCDME-16735 — Registry of active workflow executions and local capacity — Spec

**Story**: `story.md` in this folder (requirements, ACs, D1–D18 settled). **Analysis**: `technical-analysis.md`.
**Repo**: `codemie`, branch `EPMCDME-16735` from S1 `EPMCDME-16767_workflow-recovery-pod-loss`, MR into S1.

**Superseded in the story (2026-11-12 — user)**: the package-release part of D16, the last clause of the Live entry
lookup AC (story AC22) and Constraints bullets 2–3. `is_execution_live` is already in the package Protocol on
enterprise branch `EPMCDME-16758` (!84); there is no enterprise MR and no release; `codemie` pins that branch by git ref.
The flag, port and setting are already in S1 (`port.py:34`, `config.py:614`).

## Intent

Each pod must know which workflow executions run in its process now and how many, so recovery can (a) refuse to claim
when the pod is full and (b) renew the lease of an execution only while its run is live. This spec delivers the
in-memory registry, the capacity check, slot reservation, and the two port members the package needs. It does not
renew leases or claim executions.

## Design

**Registry** — a new process-wide singleton in `src/codemie/workflows/execution_registry.py` (the workflow engine
writes it, the backend port reads it). State under one `threading.Lock`: live run entries (one per run, keyed by a
per-run handle, carrying the execution id) and pending reservations (at most one per execution id). Count = live
entries + pending reservations. Operations are in memory only: no blocking, no I/O, no Redis or DB writes.
Interface (new):

```python
class ExecutionRegistry:
    def run(self, execution_id: str) -> ContextManager[None]                  # counts one root run; no-op when disabled or nested
    def reserve(self, execution_id: str, limit: int) -> Reservation | None    # None = refused: count >= limit, or the id already has a pending reservation
    def release(self, reservation: Reservation) -> None                       # idempotent; acts only on its own object; no-op once converted
    def count(self) -> int
    def is_live(self, execution_id: str) -> bool                              # True while >= 1 run entry for the id
    def has_capacity(self, limit: int) -> bool                                # count < limit (strict)
```

`reserve` and `has_capacity` use one private `count < limit` comparison under the lock; the caller passes the limit,
read from `WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD` as the port does, so the engine module does not read a recovery
setting. A caller of `reserve` must `release` in a `finally` (stated in the docstring); there is no expiry. A run for
an id with a pending reservation converts that reservation into the run's entry (count unchanged). A reservation alone
is never "live" for `is_live` — only a run is. Intended caller (claim story, not a contract here): `resume_locally`
reserves at entry and a refusal hands the claim back, or the claim story adds reserve/release members to the Protocol
in its own enterprise MR.

**Where runs are counted** — `WorkflowExecutor._execute_workflow_stream` (`workflows/workflow.py:967-1062`) enters
`with registry.run(execution_id):` as its first statement, before the set-up block (:983-1015), and the whole method
body runs inside it. Every way out (success, error, interrupt, set-up error) removes the entry, and every launch path
(start/resume in background/streaming mode, evaluation, a direct `stream()` by a future recovery launch) is counted
with no launcher code. The entry ends when the run method ends, i.e. after the 30 s thought-consumer drain (D7).
The internal begin/end operations are private.

**Children are not counted (D17)** — a `ContextVar` holds the current `RunHandle` or `None`. `run()` is a no-op when it
is already set (nested run); a root run sets it to its handle. On exit `run()` removes the entry first and resets the
token second, each in its own `try`, so one failure cannot skip the other; a reused `producer_executor` thread
(`utils.py:246`, no context copy) never keeps a stale marker. Sub-workflow children (`sub_workflow_node.py:99,136`)
run inside the parent's context, so they are skipped. A `ContextVar` (not `threading.local`) also covers a child run
in a context-copied worker thread. Moving the existing user/workflow-id/origin set-up into this scope is not required.

**Liveness contract** — an execution is live from the moment its run enters the registry until the run method ends.
A hold taken before that (the manual-resume claim in the route, EPMCDME-16759 / !4834) is not live and is not renewed
while the run waits for a worker.

**Flag (D10)** — one helper enables the registry and logs the WORKERS warning. `attach_workflow_recovery` calls it at
the point where it reads the flag once (`bridge.py:141-145`), before `start_workflow_recovery` and its early returns,
so a bridge start failure leaves counting on. Disabled: `run()` is a no-op, no log line. The registry does not read
the flag per run; the existing per-run read at `workflow.py:1141` is untouched.

**WORKERS warning (D15)** — in that helper, when the flag is on and `config.WORKERS > 1`, log one warning that the
capacity count is per process; start-up continues.

**Port** (`enterprise/workflow_recovery_service/port.py`) — `has_local_capacity()` returns
`registry.has_capacity(config.WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD)` (setting read per call);
`is_execution_live(execution_id)` returns `registry.is_live(execution_id)`. Both sync, thread-safe, no I/O, as the
package Protocol (`models.py:108`) and lease loop (`lease_loop.py:68-76`) require. Other stubs keep raising.

**Operations note for the limit** — next to `WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD`: every root run counts, user
runs and each evaluation item; a pod with that many or more runs claims nothing, and recovery waits until some pod
drops below the limit.

**Enterprise pin** — `pyproject.toml:57` git ref moves from branch `EPMCDME-16729` to `EPMCDME-16758` (Protocol member,
MR !84). Lock regenerated only with `uvx --from poetry==2.4.0 poetry lock`. No `codemie-enterprise` change.

## Acceptance criteria

1. Flag on: each launch kind — normal start and manual resume in background and streaming mode, a direct
   background/streaming run, an evaluation run — makes the count 1 and its id live while it runs (story AC1, AC2, AC3,
   AC4, AC5, AC6).
2. A streaming response never read creates no entry (story AC7).
3. A second run of a live id makes the count 2; the id stays live until both end (story AC8).
4. A sub-workflow child run adds no entry; count stays 1 (story AC9).
5. The entry is removed on success, error, interrupt and set-up failure; it stays through abort and client disconnect
   until the run method ends; a second removal changes nothing; a hung run keeps its entry (story AC10, AC11, AC12,
   AC13, AC14, AC15, AC16, AC17). After a run that failed in set-up, a root run on the same reused thread is counted.
6. 50 concurrent runs end with count exactly 0, never negative nor above 50 (story AC18).
7. Lookup answers live / not live at once after the end / not live for an unknown id (story AC19, AC20, AC21).
8. Port `is_execution_live` returns that lookup as bool and does not raise; only the backend port changes, the package
   member already exists on enterprise branch `EPMCDME-16758`.
9. `has_local_capacity` is `count < limit` for the configured limit, sees drops without restart, never rejects normal
   starts or resumes, and no longer raises; other stubs still raise (story AC23, AC24, AC25, AC26, AC27, AC28).
10. Reserve counts at once, converts into the run's entry without double count, releases by 1, is refused at the
    limit, gives exactly one winner to two concurrent callers at count 4 / limit 5, and a second release is a no-op
    (story AC29, AC30, AC31, AC32, AC33, AC34). A second reserve of an id with a pending reservation is refused, and
    a release acts only on its own reservation.
11. One warning when flag on and `WORKERS > 1`; none when `WORKERS == 1` or flag off (story AC35, AC36, AC37).
12. The registry writes nothing to Redis; the heartbeat has no capacity field (story AC38).
13. Flag off: no entry, count 0, unchanged responses, no Redis writes, no new per-run log line (story AC39, AC40).
14. No lease renewal, claim, Redis write, run timeout/watchdog or thread stop in the diff (story AC41).
15. `test_port.py:32-37` asserts the new `has_local_capacity` behaviour; `pyproject.toml`/`poetry.lock` pin
    `EPMCDME-16758`, lock made with Poetry 2.4.0. The MR description states that `is_execution_live` in the package
    Protocol comes from codemie-enterprise !84 and that the pin on `EPMCDME-16758` is temporary.
16. A bridge start failure leaves the registry enabled (test).

## Non-goals

- Lease renewal in Redis (story NG1).
- Claim of a lost execution; no launch path calls reserve (story NG2).
- Hung/zombie thread detection or any run timeout (story NG3).
- A limit on normal starts and manual resumes (story NG4).
- `is_draining` and the drain window (story NG5).
- Metrics and operator views of the registry (story NG6).
- Any change in `codemie-enterprise` or a package release (pin by git ref instead).
- Changing the per-run flag read at `workflow.py:1141`.
- A test-harness run for this sub-task.

## Decisions

- Registry module in `src/codemie/workflows/` over `enterprise/workflow_recovery_service/` — where engine-written, port-read state lives.
- Registry scope around the whole run method over wrapping only the inner try — how a set-up failure still releases.
- Entry ends after the 30 s thought-consumer drain over before it — the story plan note on drain ordering.
- `ContextVar` nesting marker over a parent link on the executor or a DB read of `parent_execution_id` — how children are excluded in-process.
- One context manager `registry.run()` over a public `begin_run`/`end_run` pair — how entry removal and marker reset keep one fixed exit order.
- The `ContextVar` holds the `RunHandle` over a boolean — what the nesting marker carries.
- Reservation keyed by execution id and converted by that id's run over passing a reservation object through the executor — how a reserved slot becomes the run's entry.
- A second reserve of an id with a pending reservation is refused over overwriting it — the duplicate-id rule.
- The caller passes the limit to `reserve` over the registry reading the setting — where the limit for reserve comes from.
- No expiry on reservations; the caller releases in `finally` over an expiry timer — how a lost release is avoided.
- A reservation is not live, and a hold taken before the run starts is not renewed over counting a pending start as live — the liveness contract handed to the lease/takeover story.
- Registry enabled once at the start-up flag read over a per-run flag read — the D10 conflict noted in the analysis.
- Registry enabled independent of recovery-service start success over tying it to a running service — what happens when the bridge fails open.
- Limit read on each `has_local_capacity` call over caching it at start-up — how the configured limit is seen.
- No `codemie-enterprise` change; pin branch `EPMCDME-16758` by git ref over a package release — user
- No test-harness run for this sub-task — user

## Open risks

- `EPMCDME-16759` (!4834) also edits the port and the pin; merge order into S1 decides who rebases.
- A bug in `is_execution_live` is swallowed by the lease loop as "not live" (`lease_loop.py:71-76`); unit tests must cover it.
- Customer config can change the flag at runtime; the registry keeps its start-up value until restart (D10).
- Whether a sub-workflow child always runs in the parent's context (not a fresh one) is taken from `workflow.py:1011-1015`; a test must confirm.
- A manual resume claimed in the route (!4834) and queued for a worker longer than `lease_stale_after` (90 s) is not renewed; once takeover exists it can run twice. The lease/takeover story owner must choose: move the resume claim to run start, or count a pending start of a held id as live (for example, the route reserves and `is_live` is true for a pending reservation of that id).
- Check-then-claim across the Protocol stays open until the claim story picks its reserve path (in `resume_locally` with claim hand-back, or new Protocol members).
- A manual resume of an id with a pending reservation converts that reservation; the claim story must allow for it.
