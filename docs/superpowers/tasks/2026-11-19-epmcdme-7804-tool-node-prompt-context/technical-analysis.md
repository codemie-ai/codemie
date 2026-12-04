# Technical Research

**Task**: workflow code-interpreter tool-node prompt (EPMCDME-7804)
**Generated**: 2026-11-19
**Research path**: filesystem

---

## 1. Original Context

Ticket EPMCDME-7804 (https://jiraeu.epam.com/browse/EPMCDME-7804)

Summary: Enable prompt passing as command argument or environment variable for tokenless workflow state logic in Code Interpreter tool

Description: Workflow designers currently must use AI agents even for simple preprocessing, object inspection, or deterministic logic steps. This feature enables prompt passing as a command argument or environment variable for any Code Interpreter tool-based state. This allows tokenless, non-AI steps for object inspection, value extraction, or reusable scripting logic. Users can run verification, data extraction, or enrichment before (or instead of) costly AI tasks.

Example configuration:
```yaml
states:
- id: tokenless-step
  tool_id: python
  tool_args:
    python_script: >
      user = json.loads($prompt)"
      // some logic returning json
  next:
    condition: ...
    # or
    switch: ...
tools:
- id: python
  tool: python_repl_code_interpreter
```
`$prompt` is directly accessible in the script, so processing runs without invoking AI-powered logic.

Preconditions: workflow system on CodeMie/AI/RUN; workflows use states configured with `python_repl_code_interpreter`; a prompt is provided at the workflow state.
Scenarios: (1) define a workflow state using the Code Interpreter tool with a script that needs prompt/object input; (2) pass the prompt as an argument or env variable to the script logic; (3) the non-AI script performs deterministic processing; (4) output may guide later AI steps.
Expected: prompt accessible inside code-based workflow states; tokenless steps for basic logic.
Affected areas: workflow execution engine; state/step config for tokenless logic; Code Interpreter tool param passing; documentation for design patterns.

Acceptance Criteria:
1. Prompt can be injected as an argument or env variable into any Code Interpreter state.
2. Tokenless computational steps are possible (object inspection, validation, etc.) without AI consumption.
3. Workflows can differentiate reusable logic vs. AI steps.
4. No regressions for AI invocation or existing workflow states.
5. Documentation includes sample configuration for tokenless and AI-based steps.

Known context from ticket comments: an earlier attempt (draft MR !4013) exists; JOBS-mode injection was descoped (ARG_MAX / etcd size limit risk) - only SHARED mode in scope; user-controlled USER_INPUT injected into sandbox subprocess env needs null-byte and UTF-8 surrogate sanitization; open question whether the Transform node could be used instead. Check whether any of that already exists on the current branch (EPMCDME-7804_code-interpreter-prompt-arg) vs main.

---

## 2. Codebase Findings

### Existing Implementations

Purpose A: a workflow state runs deterministic code with no LLM call.
- `src/codemie/workflows/nodes/tool_node.py:44` `ToolNode` - runs a configured tool directly (no LLM). Dispatches MCP vs regular (`execute`, l.~82). Regular path builds a virtual assistant, finds the tool via `ToolsService.find_tool_from_config` / `find_tool_with_access` (l.~200), sets `tool.input_files` (l.~213), calls `_execute_tool_with_args` (l.~245) which resolves `tool_args` through `_get_tool_args` (l.~410) and `tool.execute(**tool_input)`.
- `_get_tool_args`: context = `context_store` (or sub-namespace `input_key`); when `FIRST_STATE_IN_ITERATION` and `task` is a dict, task is merged. Values resolved by `process_values` (`codemie/service/tools/dynamic_value_utils.py`) - Jinja-style `{{key}}` substitution into `tool_args`. No `$prompt` token handling and no reference to `USER_INPUT` in the file.
- `src/codemie_tools/data_management/code_executor/code_executor_tool.py:188` `CodeExecutorTool` (tool name `code_executor`, `tools_vars.py` `CODE_EXECUTOR_TOOL`). `execute(self, code, export_files=None)` (l.415). Sandbox only (`ExecutionMode.SANDBOX`); `SandboxMode.JOBS` branch at l.~497, otherwise shared session. Script wrapped by `sandbox_guard.build_guarded_python_script(customer_code, workspace_root, ...)` (`sandbox_guard.py:27`) - no env/prompt parameter. Gated by `CODE_EXECUTOR_ENABLED` (l.74). `__init__` ignores `config` kwarg and calls `CodeExecutorConfig.from_env()` (comment in tool_node.py l.~208).
- `python_repl_code_interpreter` no longer exists as a tool: alembic `src/external/alembic/versions/k5l6m7n8o9p0_deprecate_python_repl_code_interpreter.py` renames it to `code_executor` in toolkits JSONB, workflows `tools` JSONB, and `yaml_config` text. Downgrade is a no-op.
- Script-step precedent: `execute_workspace_script` (`codemie_tools/data_management/workspace/execute_workspace_script_tool.py`, `workspace_script_runner.py`) used as a ToolNode step; tests in `tests/codemie/workflows/test_tool_node_script_step.py`. Separate tool, runs workspace scripts via `BatchJobRunner`.

Purpose B: user prompt of the workflow run available to a step.
- `src/codemie/workflows/constants.py:60` `USER_INPUT = "user_input"`; seeded into graph inputs at `workflow.py:1234,1239` (`USER_INPUT: self.user_input`). Consumers: `transform_node.py:54,95,240,269` (`input_source: user_input`), `sub_workflow_node.py:177`. ToolNode does not read it.
- `src/codemie/workflows/nodes/transform_node.py` - deterministic, no-LLM node with `input_source` options including `user_input`; the existing non-AI mechanism for value extraction/mapping (not a Python executor).

Other touched code: `src/codemie/core/workflow_models/workflow_models.py:112` `WorkflowTool` (fields `tool_args`, `input_key`, `tool_result_json_pointer`, `resolve_dynamic_values_in_response`, `tokens_size_limit`, `tool_access`; `WorkflowState` at :393). `workflows/utils/utils.py:239` `get_context_store_from_state_schema`.

### Decisions Already in the Code
- Tool args are passed as typed keyword args validated against the tool `args_schema`; unexpected kwargs fail (`inspect.signature(tool.execute).bind`, tool_node.py l.~290) -> `ValueError(INVALID_SIGNATURE_ERROR)`. Any new `CodeExecutorTool.execute` parameter must be in its input schema (`get_code_executor_input_schema`, code_executor_tool.py:110).
- Runtime-only tool fields are set by direct assignment after tool creation (tool_node.py l.~208, `tool.input_files`). That is the convention for injecting per-run context into the executor. Recorded in the comment there; guide `.ai-run/guides/agents/agent-tools.md` (pattern for `exclude=True` runtime-context fields exists only on the earlier branch, see below).
- Tool args are templated, not injected into the process: the script text goes through `process_values` before execution.
- Sandbox env is built from `CodeExecutorConfig.from_env()`, not per-call.

### Task Statements Checked Against the Code
- "tool: python_repl_code_interpreter": contradicted - tool renamed/migrated to `code_executor` (alembic k5l6m7n8o9p0; `tools_vars.py`). The YAML `tool_args` key `python_script` in the example is also not the executor's parameter (`code`).
- "`$prompt` directly accessible in the script": contradicted for current code - no `$prompt`/`USER_INPUT` handling in `tool_node.py`, `code_executor_tool.py`, or `sandbox_guard.py` (grep).
- "Check whether anything already exists on the current branch vs main": the branch `EPMCDME-7804_code-interpreter-prompt-arg` has no EPMCDME-7804 commit in HEAD (`git log --grep=7804 HEAD` empty); working tree changes are only `.ai-run/sdlc-factory/doctor.json` and `.codemie/codemie-cli.config.json`. HEAD is 102 commits ahead of local `main` (unrelated work). The earlier attempt lives only on `origin/EPMCDME-7804_tool-node-prompt-context-v2` (18 commits past merge-base 19f2704613). Commits `a1268bbaa0`, `3bc9620697` (descope JOBS USER_INPUT), `fa0e57577a` (str() coercion) are NOT ancestors of HEAD.
- Earlier attempt contents (diff vs merge-base, for reference, not on HEAD): `tool_node.py` +6 lines, `workflow.py` +2, `code_executor_tool.py` +5, `sandbox_guard.py` +33 (embeds env value into guarded script; 32KB cap in a1268bbaa0), tests in `test_tool_node_context.py`, `test_code_executor_tool.py`, `test_sandbox_guard.py`, guides `agent-tools.md`, `langgraph-workflows.md` (+33). Not verified against current HEAD, which has diverged (sandbox_guard/code_executor changed since).
- "JOBS mode descoped; SHARED only": holds as a recorded decision on the v2 branch (3bc9620697); `CodeExecutorTool` currently has both branches (`SandboxMode.JOBS` at l.~497) so the code does not yet encode it.
- "Null-byte / surrogate sanitization needed": unverified in current code - no sanitizer found (grep for `\x00`/surrogate in code_executor and workflows returned nothing relevant); the v2 branch commits mention it.
- "Transform node could be used instead": holds as an existing option for non-AI extraction (`transform_node.py`, `input_source: user_input`) but it is not a Python executor; keeps Transform in place as the existing no-LLM mechanism (consumers: workflows using `transform` states).
- MR !4013: unverified (outside repo).

### Consumers of Changed Contracts
- `CodeExecutorTool.execute` signature / input schema: called by ToolNode (`tool_node.py` `tool.execute(**tool_input)`), agents (LangChain tool via `FileSystemToolkit`, `codemie_tools/data_management/file_system/toolkit.py`), `workspace/toolkit.py`; tests `tests/codemie_tools/.../test_code_executor_tool.py`. Adding a parameter affects assistant/agent prompts that render the schema.
- `build_guarded_python_script`: consumers `code_executor_tool.py`, `workspace_script_runner.py` (workspace variant `build_guarded_workspace_script`, sandbox_guard.py:67), `test_sandbox_guard.py`.
- `USER_INPUT` state key: `workflow.py`, `transform_node.py`, `sub_workflow_node.py`.
- `ToolNode._get_tool_args`/`process_values`: all workflow tool states (MCP and regular), tests `test_tool_node_context.py`, `test_dynamic_value_resolution.py`, `test_tool_node_*.py`.
- Persisted YAML using the old tool name: migrated by k5l6m7n8o9p0; validators in `workflows/config_yaml_validation.py`, `execution_config_schema.yaml` (not read in detail).

### Architecture and Layers Affected
Workflow engine node (`workflows/nodes/tool_node.py`, `workflow.py` state input), tool layer (`codemie_tools/data_management/code_executor/*`), workflow config models/schema validation, docs/guides.

### Integration Points
ToolNode -> `ToolsService` / `VirtualAssistantService` -> `CodeExecutorTool` -> sandbox session (K8s shared pod or JOBS via `batch_job_runner.py`). Env var `CODE_EXECUTOR_ENABLED`, `CODE_EXECUTOR_EXECUTION_MODE`.

### Patterns and Conventions
Pydantic `args_schema`; runtime fields via direct assignment on tool; logging of values avoided in ToolNode (`_log_validation_failure` never logs values); Apache license headers; `tests/codemie/workflows/test_tool_node_*.py` per-concern test files.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/workflows/langgraph-workflows.md`, `.ai-run/guides/agents/agent-tools.md`, `.ai-run/guides/agents/custom-tool-creation.md`, `src/codemie_tools/data_management/code_executor/README.md` (ToolNode/script step mention at l.~413). Not read in full. No existing `$prompt` documentation found on HEAD.

### Architectural Decisions
JOBS-mode descope recorded only in commit 3bc9620697 on the v2 remote branch. Migration docstring records the tool deprecation.

### Derived Conventions
See Patterns above.

---

## 4. Testing Landscape

### Existing Coverage
`tests/codemie/workflows/test_tool_node_context.py`, `test_tool_node_script_step.py`, `test_tool_node_running_user.py`, `test_tool_node_write_retry.py`, `test_tool_node_exchange_validation.py`, `test_dynamic_value_resolution.py`; code_executor tests incl. `test_code_executor_tool.py`, `test_sandbox_guard.py` under tests for `codemie_tools`.

### Testing Framework and Patterns
pytest (`pytest.ini`); MagicMock/patch of sandbox runner (`_FakeBatchJobRunner` in script-step test); real ToolNode seam.

### Coverage Gaps
No test for `USER_INPUT`/prompt into a code_executor step on HEAD.

---

## 5. Configuration and Environment

### Environment Variables
`CODE_EXECUTOR_ENABLED`, `CODE_EXECUTOR_EXECUTION_MODE`, `STANDALONE` (code_executor_tool.py:70-75); sandbox mode via `CodeExecutorConfig.from_env()` (`code_executor/models.py`).

### Configuration Files
`src/codemie/workflows/execution_config_schema.yaml` (workflow YAML schema).

### Feature Flags and Deployment Concerns
`CODE_EXECUTOR_ENABLED` gates the tool. JOBS mode passes payload via job spec (ARG_MAX / etcd limits cited in ticket; not verified in code).

---

## 6. Risk Indicators

- Ticket YAML uses removed tool name `python_repl_code_interpreter` and param `python_script`; the real tool is `code_executor(code)`. See Task Statements.
- Prior work exists only on `origin/EPMCDME-7804_tool-node-prompt-context-v2`, based on an old merge-base; sandbox_guard/code_executor/tool_node have since changed, so a cherry-pick may conflict. Not on HEAD or main.
- Transform node (`transform_node.py`) already serves non-AI value extraction from `user_input`; see Existing Implementations.
- `CodeExecutorTool` is shared with agents and workspace scripts; schema/guard changes reach all (Consumers section).
- Speculative: user-controlled prompt embedded in script text or env needs null-byte/surrogate handling and a size bound; no sanitizer exists today.
- Speculative: SHARED vs JOBS behaviour divergence if JOBS is descoped but still reachable.
- `process_values` templating of `tool_args` may interact with literal `$prompt`/braces in scripts (not tested).

---

## 7. Summary for Complexity Assessment

Nothing for EPMCDME-7804 is present on the current branch or on main: HEAD has no ticket commits, and ToolNode, CodeExecutorTool and sandbox_guard have no prompt/`USER_INPUT` handling. The prior attempt is a separate remote branch (about 9 files, ~300 lines incl. tests and guides) forked from an older base. The ticket's tool name `python_repl_code_interpreter` was migrated to `code_executor`.

Layers touched: workflow node (`tool_node.py`, state input from `workflow.py`), tool layer (`code_executor_tool.py`, `sandbox_guard.py`), docs/guides. Patterns for runtime-field injection exist; no new technology. The change surface is small but crosses the tools package shared with agents, and involves sandbox security (untrusted input in env/script).

Test posture: good ToolNode and sandbox_guard test infrastructure exists; no test covers prompt injection. Key risks: stale prior branch, the old tool name, shared tool contract, input sanitization.

---

## 8. External References

None named by the task as filesystem paths. Jira ticket and MR !4013 are URLs/outside this repo and were not accessed; the only local trace is `origin/EPMCDME-7804_tool-node-prompt-context-v2` (git objects, read via `git diff --stat` only).
