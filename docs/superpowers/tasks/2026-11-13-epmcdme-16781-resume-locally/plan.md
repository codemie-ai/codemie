# EPMCDME-16781 shared resume_locally service Implementation Plan

**Goal:** one sync `resume_locally` service called by manual resume now and by the port (launcher later). Spec: `spec.md`. Commit per task using the repository's existing convention. No Alembic revision (head stays `c7d2e9a4b1f6`). PG tests run with `TEST_LOCAL_PG_URL` (pattern: `tests/codemie/core/workflow_models/test_recovery_generation_guard.py`, `pg_engine` fixture).

**Findings that settle the spec's open risks**
- `set_recovery_generation(id, N, N+1)` (`workflow_execution.py:305`) is already the N->N+1 CAS (flag-independent, `OwnershipLostError` on mismatch). No new primitive.
- Package `operator_resume(id, expected)` (`record_store.py:241`): record generation becomes expected+1, owner stays null, this pod holds nothing. `claim(id, gen, automatic=False)` applies only for that exact generation, so the triage claim uses expected+1. `manual_resume` returns `ResumeResult(result, generation=N+1)`.
- Pin: `pyproject.toml:57` branch `EPMCDME-16758`, locked `973c8cf` (2.3.50). The workspace checkout is on `EPMCDME-16816`, so it is not evidence of the pin. Task 5 checks the installed `RecoveryBackendPort` signatures in a test, not the checkout.
- `resume_execution=True` callers in src: `workflow_executions.py:493` (goes through the service, Task 4) and `sub_workflow_node.py:97` (child row, keeps its own `start_progress`, `progress_written` False). In tests: `test_workflow_on_start.py:92`, `test_workflow_state_transitions.py:533,617` (default False, unchanged). `stream_executor`: no hit anywhere.
- Existing router tests (`test_resume_workflow_execution.py:213-232`) keep "refused claim on a non-IN_PROGRESS row, or IN_PROGRESS with no live owner, still runs". So the service takes a caller predicate; liveness stays in the router.
- Semaphore bound: `WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD` (`config.py:614`, default 5). It was not measured; the implementer must not pick another number.

## Task 1: Hooks return the claimed generation
**Files:** `enterprise/workflow_recovery_service/hooks.py:112-124`; tests `tests/enterprise/workflow_recovery_service/test_hooks.py:89-143,255`, `test_execution_record_real_redis.py:107,132`, `tests/codemie/workflows/test_ownership.py:42`.
- `manual_resume_claim` returns `ClaimOutcome(result, generation)`: `APPLIED` (generation N+1), `NOT_APPLIED`, `UNMANAGED` (no service only), `ERROR` (exception; today it is `UNMANAGED`). Add `operator_resume_claim(execution_id, expected_generation)`: `operator_resume`, then `claim(id, expected+1, automatic=False)`; either step refused gives `NOT_APPLIED`; exception gives `ERROR`.
- Update the listed tests to the new type.
- Test-first: yes — `manual_resume_claim` with a mocked service returns `ClaimOutcome("applied", 4)` for generation 4, `ERROR` on exception; `operator_resume_claim` returns `NOT_APPLIED` and calls no `claim` when `operator_resume` is refused.

## Task 2: `progress_written` flag on the executor
**Files:** `workflows/workflow.py:347-362` (init, default False), `:1319`; test `tests/codemie/workflows/test_workflow_on_start.py`.
- In the resume branch of `on_workflow_start` skip `start_progress` when `self.progress_written`; `_acquire_ownership()` still runs.
- Test-first: yes — resume `on_workflow_start` with `progress_written=True` does not call `start_progress`; with the default it does (sub-workflow child case).

## Task 3: The service core
**Files:** new `src/codemie/service/workflow_recovery/{__init__,resume_locally}.py`; test `tests/codemie/service/workflow_recovery/test_resume_locally.py`.
```python
class ResumeSource(StrEnum): MANUAL; AUTOMATIC; OPERATOR
class ResumeResult(StrEnum): STARTED; NOT_APPLIED; ERROR
@dataclass
class ResumeLocallyOutcome: result: ResumeResult; reason: str | None; value: Any  # what start returned

def resume_locally(execution_id, source, prepare, start, held_generation=None,
                   proceed_if_refused=None) -> ResumeLocallyOutcome
```
- `prepare(ownership) -> executor` builds everything that can fail (summary, user message, executor); `start(executor)` only schedules or returns. The service never raises and makes no liveness decision.
- Order: read row; claim by source (MANUAL: `manual_resume_claim`; OPERATOR: `operator_resume_claim` from the row generation; AUTOMATIC: no claim, use `held_generation`); when applied, `set_recovery_generation(id, row_generation, claimed)`; `Ownership(held=claimed)`; `prepare`; set `executor.progress_written = True`; `row.overall_status = IN_PROGRESS` through `ownership.write_row` (OPERATOR with the flag off: `clear_generation=True`); `start`.
- Refused: if `proceed_if_refused` is set and returns True, run as unmanaged (write under the row generation), else `NOT_APPLIED`. `ERROR` claim or any other exception: `release_claim_on_error` semantics (claimed only), result `ERROR`; `prepare` failure writes nothing. `OwnershipLostError` anywhere: `NOT_APPLIED`, reason `ownership_lost`, no release.
- If `start` raises after the write: restore `previous_status` with `ownership.write_row`, log if that loses ownership, release the claim, `ERROR`.
- Test-first: yes — unit tests with mocked hooks for AC 1-3, 7, 9, 10; PG tests (`pg_engine`) for AC 4-6: row N / held N+1 writes IN_PROGRESS without `OwnershipLostError`; triage lost claim leaves `NEEDS_TRIAGE`; two threads resuming one `NEEDS_TRIAGE` row give one `STARTED`.

## Task 4: Router becomes a thin caller
**Files:** `rest_api/routers/workflow_executions.py:433-515`, `:86-104`; tests `test_resume_workflow_execution.py`, `test_workflow_executions_headers.py`, `test_workflow_checkpoint_guards.py:278`.
- Keep permission, autonomous check, row read and `validate_execution_workflow` in the router. Source is `OPERATOR` when the row is `NEEDS_TRIAGE`, else `MANUAL`. `prepare` wraps summary, `append_user_message_on_resume(..., ownership=ownership)`, stream queues and `create_executor(resume_execution=True)`; `start` returns the streaming response or adds the background task. `proceed_if_refused` is today's rule (non-IN_PROGRESS, or not `is_owned_by_running_pod`). Map `NOT_APPLIED` to the 409 (same message), `ERROR` to the 500. Drop `_release_claim_unless_taken_over`.
- Test-first: yes — existing router tests, with the hook mocks changed to `ClaimOutcome`, stay green; new: a `NEEDS_TRIAGE` row resumes through the `OPERATOR` source; an `ERROR` claim returns 500 and starts nothing.

## Task 5: Port wrapper and signature alignment
**Files:** `enterprise/workflow_recovery_service/port.py:43-53`; `tests/enterprise/workflow_recovery_service/test_port.py`.
- `resume_locally(execution_id, generation)` awaits `asyncio.to_thread(service_core, AUTOMATIC, held_generation=generation)` inside a module semaphore of `WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD`; it raises on `ERROR` and returns on `STARTED` or `NOT_APPLIED`. `prepare` and `start` come from an optional `callbacks_factory` constructor argument; without it the method raises `WorkflowRecoveryNotImplementedError` (the launcher supplies it later). Align `mark_execution_recovering(execution_id, reason, generation)` and `list_recovery_candidates(status)` and add `is_execution_live`, taken from the installed package Protocol. The `mark_execution_*` bodies stay raising.
- Test-first: yes — a fake factory shows no second claim and the passed generation reaches the service; the semaphore limits concurrent calls; `inspect.signature` of each port member equals the installed `RecoveryBackendPort` member (skip when the package is absent); `mark_execution_*` still raise.
