# Technical Research

**Task**: workflow execution status enum PostgreSQL OpenAPI
**Generated**: 2026-11-05
**Research path**: codegraph

---

## 1. Original Context

EPMCDME-16720 backend execution statuses RECOVERING and NEEDS_TRIAGE: extend existing execution status enum with both values unchanged existing members including INTERRUPTED, add idempotent PostgreSQL enum migration with safe no-op downgrade, update OpenAPI baseline, expose values as execution overall_status and state status; no runtime code sets them, irrespective of feature flag; reject invalid strings.

Approved story: `docs/superpowers/tasks/2026-11-05-epmcdme-16720/story.md` (full acceptance criteria, out-of-scope items and decisions).

---


## 2. Codebase Findings

### Existing Implementations

**Store and expose execution and state status**
- `src/codemie/core/workflow_models/workflow_execution.py:31-38,103-121,149-154,300-308,373-384,410`: shared `WorkflowExecutionStatusEnum` has seven members: `IN_PROGRESS="In Progress"`, `NOT_STARTED="Not Started"`, `INTERRUPTED="Interrupted"`, `FAILED="Failed"`, `SUCCEEDED="Succeeded"`, `ABORTED="Aborted"`, `AUTHENTICATION_REQUIRED="AUTHENTICATION_REQUIRED"`. Both table fields default to NOT_STARTED; execution response, state responses and a `last_execution_status` response field use the same enum. Neither requested member exists yet. Consumers are enumerated below.
- `src/external/alembic/versions/177bddc22c57_create_workflow_execution_states.py:28-58` creates `workflowexecutionstatusenum` with six **member names** and uses it for state status; `61378ecc7214_create_workflow_executions.py:28-46` reuses it for overall status. `d2e3f4a5b6c7_add_authentication_required_to_workflow_status_enum.py:35-40` adds AUTHENTICATION_REQUIRED with `IF NOT EXISTS` and a `pass` downgrade. These are migration source facts, not evidence of a particular deployed database.
- `src/codemie/rest_api/models/base.py:36-53,514-546` forces model validation during table-object construction; `save`/`update` call the generic `validate_fields` hook, then persist through a session. Its default hook at :71-72 returns an empty string. `src/codemie/clients/postgres.py:98-128,143-157` builds the PostgreSQL connection and sets schema search path.
- `src/codemie/rest_api/routers/workflow_executions.py:175-208,211-234,545-569` exposes execution list, execution detail, and paginated state list separately; the detail builds an enum-typed response after authorization and cost hydration. `src/codemie/service/workflow_service.py:624-664` converts list rows to execution responses; `src/codemie/service/workflow_execution/workflow_execution_states_index_service.py:27-69` loads, filters and converts state rows. State-output route :695-710 returns output and truncation, not status.
- `tests/codemie/rest_api/router_guards/baselines/openapi.json:35623-35634` contains the seven JSON enum **values**. `test_openapi_snapshot.py:15-37` compares the complete generated guarded-app schema as exact text and is enterprise-marked. `regenerate_baselines.py:15-25,43-47` writes both OpenAPI and route-precedence baselines.

**Keep runtime behavior and reject unknown statuses**
- `src/codemie/service/workflow_execution/workflow_execution_service.py:71-73,130-174,258-290,293-352` has explicit status transitions, cleanup, abort, interrupt, auth-required and finish logic. Finish preserves AUTHENTICATION_REQUIRED and ABORTED but otherwise writes SUCCEEDED. `src/codemie/service/workflow_execution/startup_recovery.py:25-39,121-154` only considers its enumerated terminal parents and IN_PROGRESS/INTERRUPTED children.
- `src/codemie/service/conversation/history_materializer.py:29-34,97-126,130-140,157-210` exposes `execution_status`, treats only IN_PROGRESS as live and hides output-less states outside its fixed visible set. `src/codemie/service/workflow_execution/workflow_execution_history_formatter.py:69-95` treats every status except IN_PROGRESS and NOT_STARTED as completed for history. `src/codemie/workflows/nodes/state_processor_node.py:140-150,173-187` filters defaults to three statuses and treats only NOT_STARTED and IN_PROGRESS as incomplete. `src/codemie/workflows/nodes/sub_workflow_node.py:141-167` handles INTERRUPTED, ABORTED and FAILED specially and otherwise clears the active child and returns output.
- Model and response fields are enum-typed, with validation on construction. The persisted PostgreSQL columns use a native enum. Exact behavior of invalid assignment after object construction and every save/read path was not executed or established; the generic `validate_fields` hook itself does not validate enum membership.

### Decisions Already in the Code
- Shared native PostgreSQL type for both columns, rather than separate types or unconstrained strings: initial migrations above; reason not recorded. DB labels use member names while API enum values are human-readable for six legacy members; these are distinct representations.
- The AUTHENTICATION_REQUIRED migration uses unconditional `ADD VALUE IF NOT EXISTS` and no-op downgrade, rather than rebuilding the type: precedent at `d2e3f4a5b6c7...py:35-40`; reason not recorded. It has no flag check.
- Response classes inherit/share the same status enum rather than defining separate response enums (`workflow_execution.py:103-108,300-308,373-384`); no reason recorded.
- Runtime behavior uses explicit status comparisons and sets, not an exhaustive central state classifier; `finish` and history have fall-through behavior as described above. No general reason recorded.
- `CommonBaseModel.__init__` toggles the SQLModel table flag to validate constructor data, while persistence calls a generic hook; assignment-time validation and DB validation are distinct boundaries (`base.py:43-53,71-72,514-546`).

### Task Statements Checked Against the Code
- **Holds**: seven current enum members, including INTERRUPTED with value `Interrupted`; both requested labels are absent from that declaration (`workflow_execution.py:31-38`).
- **Holds**: execution and state response contracts use `overall_status` and `status`, respectively; they are separate endpoints (`workflow_executions.py:211-234,545-569`).
- **Holds as precedent, not as implementation**: AUTHENTICATION_REQUIRED migration is idempotent by SQL syntax, flag-independent, and has a no-op downgrade (`d2e3f4a5b6c7...py:35-40`). Actual database execution and PostgreSQL transaction/rollout conditions were not checked.
- **Keeps mechanisms in place**: no runtime producer or flag change and no abort/startup/history behavior changes; consumers include finish, orphan recovery, conversation materialization, history formatter, state processor and sub-workflow handler listed above. Once values are externally present, existing fall-throughs still apply.
- **Unverified**: invalid strings rejected on *every* save/read boundary; typed construction and native enum exist, but assignment and database/API behavior were not executed. Verify boundaries separately; do not assume the generic persistence hook revalidates the field.
- **Unverified**: requested round-trip of new labels, repeated upgrade, downgrade and both flag settings: the labels/migration do not yet exist and no tests or database operations were run.
- **Holds within searched repository paths**: no `workflowRecovery` declaration found in `src/codemie` and `config`; `features:workspaceScriptBridge` is an existing unrelated flag (`src/codemie/service/customer_config_declarations.py:258`, `config/customer/customer-config.yaml:328`). No claim about other repositories or deployed configuration.

### Consumers of Changed Contracts
- Shared enum export: `src/codemie/core/workflow_models/__init__.py:47,89`; fields and models above retain the same legacy members but will admit more enum values if extended.
- Execution read and list: `workflow_executions.py:175-234`, `workflow_service.py:624-664`; state list and export: `workflow_executions.py:545-569` and `WorkflowExecutionStatesIndexService.run`, also called by `state_processor_node.py:173-182`. New values are not currently readable as enum members.
- Conversation: `history_materializer.py:97-126,130-140,183-210`, `src/codemie/rest_api/models/conversation.py:222` (string field), and `src/codemie/rest_api/routers/conversation/messages.py:261-275` (editing requires INTERRUPTED). Existing comparisons will not treat new labels as IN_PROGRESS or INTERRUPTED.
- Runtime: `workflow_execution_service.py:37-39,71-73,130-174,190-203,258-352,389-448,665-677`; `startup_recovery.py:25-39,121-154`; `src/codemie/workflows/workflow.py:1283,1301`; `src/codemie/workflows/nodes/base_node.py:317-319,362-393,414-425,762`; `sub_workflow_node.py:141-167`; `state_processor_node.py:140-150,173-187`. Explicit branches/defaults do not acquire new semantics automatically.
- History and observability: `workflow_execution_history_formatter.py:69-95`; `workflow_service.py:371,528-536` (creates IN_PROGRESS; last output selects SUCCEEDED states); `src/codemie/service/monitoring/workflow_monitoring_service.py:72-86` reads overall status for metrics. New-label behavior beyond direct field propagation is not verified.
- API schema: `tests/codemie/rest_api/router_guards/baselines/openapi.json:35623-35634`; existing snapshot consumer compares the whole schema. External SDK/UI consumers were not examined in this repository.

### Architecture and Layers Affected
- Domain/model: workflow execution enum and shared SQLModel/Pydantic models. Persistence: PostgreSQL native enum and Alembic. API: FastAPI response models and OpenAPI baseline. Existing workflow lifecycle, history and monitoring consume the contract.

### Integration Points
- SQLModel/SQLAlchemy sessions use `PostgresClient`; FastAPI detail and state routes invoke service/model reads. External service calls are not needed to define the enum; the detail read additionally hydrates cost.

### Patterns and Conventions
- Existing migration uses Alembic `op.execute` with PostgreSQL `ADD VALUE IF NOT EXISTS`; no-op downgrade. Existing response models use enum annotations and model construction; snapshot uses canonical full-schema comparison.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/data/database-patterns.md`: Alembic lives under `src/external/alembic/versions/`; check migration heads. `.ai-run/guides/api/rest-api-patterns.md`: response models and snapshot guard. `.ai-run/guides/workflows/langgraph-workflows.md`: existing executor/node boundaries. `.ai-run/guides/development/configuration-patterns.md`: feature gating conventions. `.ai-run/guides/quality-gates.md`: explicit-only test policy.
- Approved local story defines the scope and criteria. The older analysis was context only; findings above are from current source and observed repository files.

### Architectural Decisions
- Story D4 specifies unconditional irreversible enum extension; D9 specifies the exact uppercase strings; D8 distinguishes the flag regression guard from the API read proof.

### Derived Conventions
- Migration type labels are names, while API schema uses enum values. The baseline regeneration utility writes two files, not just the OpenAPI file.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/core/workflow_models/test_workflow_execution.py`: existing model, progress and response coverage; `tests/codemie/rest_api/routers/test_workflow_executions.py`: execution/state router coverage; `tests/codemie/service/workflow_execution/test_workflow_execution_service.py` and `test_startup_recovery.py`: lifecycle and recovery; `tests/codemie/workflows/nodes/test_sub_workflow_node.py`: child behavior; `tests/codemie/service/test_history_materializer.py`: history; `tests/codemie/rest_api/router_guards/test_openapi_snapshot.py`: exact OpenAPI baseline.

### Testing Framework and Patterns
- `pyproject.toml:197` declares pytest `^8.3.1`; model tests use fixtures and mocked sessions. The OpenAPI guard is enterprise-marked and requires the enterprise package (`test_openapi_snapshot.py:33-37`). No tests were run or written in this research.

### Coverage Gaps
- No coverage for the two not-yet-defined values can be established from current code. Live migration idempotence, no-op downgrade, persisted execution/state API round trip and invalid assignment/persistence remain unverified; no claim of exhaustive test discovery.

---

## 5. Configuration and Environment

### Environment Variables
- `PG_URL` or `POSTGRES_USER`, `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DB`, `POSTGRES_PASSWORD`, plus `DEFAULT_DB_SCHEMA` configure the existing client (`src/codemie/clients/postgres.py:98-128,143-157`).

### Configuration Files
- `pyproject.toml:19,31,68,71,136,145,197` declares Python 3.12–3.13, FastAPI, SQLModel, Alembic, Pydantic, SQLAlchemy and pytest. The migration tree is `src/external/alembic/versions/`.

### Feature Flags and Deployment Concerns
- The relevant search of `src/codemie` and `config` found no `workflowRecovery`; the existing auth-status migration has no feature-flag dependency. `b7e2d4f6a8c1` is an existing revision whose identifier has no textual child reference in the versions directory; a full Alembic head graph was not executed, so single-head status is unverified.

---

## 6. Risk Indicators

- Existing lifecycle/history mechanisms kept by the task have non-exhaustive status branches; `finish` overwrites other statuses as SUCCEEDED, history formatter counts them as completed, and sub-workflow handling falls through (Section 2). These matter if another actor writes the values later.
- The migration is irreversible by the approved no-op downgrade; existing DB labels are names, API labels are values. Live idempotence, schema/search path, transaction and mixed-version rollout were not verified.
- Invalid enum rejection is not established uniformly for mutation-after-construction, save and API read; `validate_fields` is a no-op by default.
- `regenerate_baselines.py` writes route precedence as well as OpenAPI; unrelated dirty changes and the story's enum-only baseline constraint require care.
- Alembic single-head status and deployed database state were not checked; source revision references alone are insufficient.

---

## 7. Summary for Complexity Assessment

The requested contract crosses the shared domain/SQLModel enum, PostgreSQL Alembic enum type, and FastAPI/OpenAPI response baseline. Both execution and state already share one database type and enum; the AUTHENTICATION_REQUIRED migration provides a flag-independent, idempotent-SQL and no-op-downgrade precedent. The current execution detail and state list are separate read paths.

Existing pytest coverage includes model, router, lifecycle, startup recovery and snapshot areas, but no tests were run or written. Existing runtime consumers have status-specific sets and fall-throughs; the story deliberately leaves them in place. Invalid-string behavior at all persistence boundaries, migration execution, mixed-version rollout, and the current Alembic head graph remain unverified.

---

## 8. External References

None named by the task outside this repository. The approved story is local at `docs/superpowers/tasks/2026-11-05-epmcdme-16720/story.md` and was read.
