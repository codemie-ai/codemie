# Technical Research

**Task**: workflow iteratee context-variables jinja
**Generated**: 2026-12-04
**Research path**: codegraph

---

## 1. Original Context

EPMCDME-12619 bug "Sometimes Context Variables Are Not Resolved in a Workflow"):
Inside iteratee states (iteration over a collection), context variables ({{var}}) sometimes stay unresolved; identical config/payload runs differ. Expected: context variables resolve reliably in every run; logs contain enough detail to trace context variable substitution in iteratee runs (iteration number, keys resolved, keys missing). Root cause must be identified, confirmed by a test that fails before and passes after.

Scope decided by user: fix the Jinja render failure + fallback/substitution logging ONLY. The shared parallel_context race for max_concurrency>1 is OUT of scope (separate follow-up). Note: ticket's earlier analysis (race) was disproved for reported runs (max_concurrency: 1, single item).

Reproduced root cause (from a prior investigation, verify against code, do not assume): AgentNode.get_task (src/codemie/workflows/nodes/agent_node.py ~L128-146) appends `Current task: {item}` (stringified dict) to the prompt BEFORE rendering; when resolve_dynamic_values_in_prompt is true the whole string goes through process_string -> process_values -> _resolve_source_values -> _resolve_dynamic_values (src/codemie/service/tools/dynamic_value_utils.py ~L447-466) doing Template(value).render(ctx). Invalid Jinja in item text (e.g. Jira wiki `{{TI: In Progress}}`) makes Template() raise; except returns raw value so ALL placeholders stay literal, only logger.warning. Valid-Jinja like `{{Applied}}` silently renders empty. `{%`/`{#` likely triggers. Repro files and notes: docs/superpowers/tasks/2026-12-04-EPMCDME-12619/findings.md, repro.py. Also check whether other callers repeat the pattern (tool_node.py ~L489, base_node.py ~L673, other process_string users), existing tests (tests/codemie/workflows/test_agent_node_context.py, test_iteration_map_reduce.py), and logging conventions.

---

## 2. Codebase Findings

### Existing Implementations

Purpose A: resolve `{{var}}` context variables in an agent state's prompt, per iteration.
- `AgentNode.get_task` `src/codemie/workflows/nodes/agent_node.py:110-146`. Takes `workflow_state.task` (or "-"). If `current_task_key` is set, appends `"\nCurrent task: {current_task}"` (L133-134, item stringified); else appends `File attached:` lines. Then, only if `resolve_dynamic_values_in_prompt and task != "-"`, builds ctx = `get_context_store_from_state_schema(state_schema)` (`src/codemie/workflows/utils/utils.py:242`, returns the live `context_store` dict, not a copy), does `ctx.update(current_task)` when the item is a dict (L143), and calls `process_string(source=task, context=ctx)` (L144). The item text is therefore part of the string rendered as a template. Note `dynamic_vals_context.update(current_task)` mutates the shared store dict in place (item keys leak into `context_store` for that state object).
- `AgentNode._readable_input_context` `agent_node.py:148-155`: same ctx build but with `dict(...)` copy; used for contract input reads, not for rendering.
- `process_string` `src/codemie/service/tools/dynamic_value_utils.py:313-344` -> `process_values` L410-444 -> `_consolidate_context` L352 -> `_recursively_resolve_values` L382 (flag `ENABLE_RECURSIVE_RESOLUTION = True`, L348) -> `_resolve_source_values` L397 -> `_resolve_dynamic_values` L447-466.
- `_resolve_dynamic_values` L447-466: (1) if `dynamic_values.get(key)` is not None returns it (key is `"string_value"` for process_string); (2) non-str returned as is; (3) `Template(value).render(dynamic_values)` with plain `jinja2.Template` (L22, L460), default Undefined (missing var renders as empty, no error); (4) `except Exception` -> `logger.warning(f"Failed to render template for key '{key}': {e}")` and returns the raw `value`. Warning carries only the key name (`string_value`), not node, iteration, or placeholder names. Whole string is all-or-nothing: one syntax error leaves every placeholder literal.
- `_resolve_source_values` L397-407: outer `except Exception` -> `logger.error(...)`, keeps original value.
- Recursive resolution of the context values themselves: `_resolve_dynamic_values_recursively` L287, `_resolve_single_key` L265-284, `_resolve_template_with_context` L216-236 (`Template(template_str).render(context)`, raises `TemplateResolutionError`; caller logs `logger.warning(f"Failed to resolve key '{key}': {e}")` and keeps the original value for that key). So context VALUES are also rendered as templates: a value containing `{{TI: In Progress}}` stays unrendered (warning), valid-Jinja `{{Applied}}` in a value renders empty. `_recursively_resolve_values` L382-394 logs warning/error and returns unresolved dict on failure.
- Other callers of the same pipeline (same pattern: arbitrary text rendered as a Jinja template with fallback to raw):
  - `src/codemie/workflows/nodes/tool_node.py:518` `process_values(tool_args, ctx)`; ctx at L505-516 is `dict(context_store)` or `input_key` namespace, plus the item dict (`TASK_KEY`) when `FIRST_STATE_IN_ITERATION`. Item text is not appended to a rendered string here; only tool_args values are rendered (but item values enter ctx and are rendered recursively).
  - `tool_node.py:552` `process_string(source=result, ...)` for `resolve_dynamic_values_in_response` (tool OUTPUT text rendered as template; same failure mode with arbitrary tool output).
  - `tool_node.py:144` and `agent_node.py:237` MCP arg preprocessors (`process_string` with `initial_dynamic_vals`).
  - `src/codemie/service/mcp/toolkit_service.py:2039-2072` `_process_string_with_placeholders`; `src/codemie/rest_api/handlers/hedged_handler.py:192-193`; `src/codemie/service/tools/hedging_tool_service.py:128` (non-workflow callers).
  - `base_node.py:673` is `exclude_prior_messages` (message history), unrelated to rendering; the earlier ~L673 pointer does not repeat the pattern.
- Separate Jinja path (not the same code): `src/codemie/workflows/jinja_template_renderer.py:32-87` `TemplateRenderer.render_template_batch` using `render_secure_template` (`src/codemie/core/template_security.py`) for state_processor summaries; it raises `TemplateSyntaxError` after `logger.error` rather than falling back. Also `transform_node.py`, `state_processor_node.py`, `contracts/jinja_analysis.py` use Jinja (not read in detail).

Purpose B: log enough to trace substitution in iteratee runs (iteration number, keys resolved, keys missing).
- Today: only the generic warning/error lines above. No log of which `{{names}}` were found, resolved or missing; no iteration number or node id in them. Missing variables render silently as empty (default Jinja Undefined).
- Iteration data available at the node: `ITERATION_NODE_NUMBER_KEY`, `OUTER_ITERATION_NODE_NUMBER_KEY`, `TOTAL_ITERATIONS_KEY`, `CURRENT_TASK_KEY` imported in `agent_node.py:26-32`; `base_node.py:304` passes `iteration_number=state_schema.get(ITERATION_NODE_NUMBER_KEY)` to a call; `agent_node.get_node_name` (L317+) builds a display name with iteration (test `test_tc_anc_007`). `src/codemie/workflows/contracts/jinja_analysis.py` exists as Jinja variable analysis for the contract linker (not read; may hold a placeholder-name extractor).

Other touched code: `src/codemie/core/workflow_models/workflow_models.py:416` `WorkflowState.resolve_dynamic_values_in_prompt: bool = False`; `workflow_models.py:124`/`:123` `WorkflowTool.resolve_dynamic_values_in_response`.

### Decisions Already in the Code
- Fallback on any render exception returns the raw input (`dynamic_value_utils.py:464-466`, `:404-406`, `:279-284`). Reason: none found. Locked by test `tests/codemie/service/tools/test_dynamic_value_utils.py:156-162` (`{{invalid syntax` stays as is) and `test_resolve_template_error_handling`. Any change to fallback semantics must reconcile with these.
- Undefined variables render as empty string: test `test_process_string_with_missing_template_var` (`test_dynamic_value_utils.py:60`) asserts it. Reason: none found.
- The item is appended to the prompt before rendering (`agent_node.py:133-144`); decision (order) recorded nowhere. The item is stored as a Python dict stringified via f-string (single-quote repr).
- `dynamic_value_utils` uses plain `jinja2.Template`, not `render_secure_template` (`core/template_security.py`) that other workflow code uses; reason none found.
- Convention for logging: `from codemie.configs import logger`, f-string messages, one actionable message with IDs/context, severity matched to impact, no secrets (`.ai-run/guides/development/logging-patterns.md`). Existing dynamic-value logs use `logger.warning` for template failures.
- Item keys merged into the ctx by `ctx.update(current_task)` (agent_node L142-143) and into `dynamic_vals_context` in tool_node L513-516; direction: stored as one dict under `current_task_key`, needed as flat keys.

### Task Statements Checked Against the Code
- "get_task appends `Current task: {item}` before rendering" - holds (`agent_node.py:133-134` before `:140-144`).
- "process_string -> process_values -> _resolve_source_values -> _resolve_dynamic_values does Template(value).render(ctx)" - holds (`dynamic_value_utils.py:313,410,397,447,460-461`).
- "Invalid Jinja makes Template() raise; except returns raw value so all placeholders stay literal, only logger.warning" - holds (`:464-466`).
- "Valid Jinja like `{{Applied}}` silently renders empty" - holds by code (default Undefined; test at `test_dynamic_value_utils.py:60` asserts empty for missing var). Not executed by me.
- "`{%`/`{#` likely triggers" - unverified (not executed; plain `Template` parses both as Jinja syntax, so an unbalanced `{%`/`{#` raises `TemplateSyntaxError` by library behavior; verify by running).
- "Other callers repeat the pattern (tool_node ~L489, base_node ~L673)" - tool_node: holds at L518 (`process_values`) and L552 (`process_string` on tool output); base_node L673: contradicted (`exclude_prior_messages`, no rendering).
- "Race on shared parallel_context out of scope; reported runs max_concurrency 1 / single item" - unverified here (reported runs live outside the repo); out of scope per user. Not investigated.
- "Run 76 never inspected" (from findings.md) - unverified, outside repo.
- Decision "fix Jinja render failure + logging only" keeps the existing fallback-to-raw mechanism and the shared `_resolve_dynamic_values` pipeline in place (consumers below).

### Consumers of Changed Contracts
Candidate shared contracts: `process_string` / `process_values` / `_resolve_dynamic_values` return-on-failure behavior and logging; `get_task` output string.
- `process_string`/`process_values` consumers: `agent_node.py:144,237`; `tool_node.py:144,518,552`; `mcp/toolkit_service.py:2072`; `hedged_handler.py:192-193`; `hedging_tool_service.py:128`.
- `_resolve_dynamic_values` direct tests: `tests/codemie/service/tools/test_dynamic_value_utils.py` (`test_resolve_*`, L156-213 incl. error handling and filters/conditionals).
- Tests through process_values/_resolve_source_values: `tests/codemie/workflows/test_dynamic_value_resolution.py`; `tests/codemie/workflows/validation/test_contract_jinja.py` (references process_string).
- `get_task` consumers: `AgentNode.execute` (`agent_node.py:105-107`, passed as `workflow_input` to `assistant.invoke_task`); tests `tests/codemie/workflows/test_agent_node_context.py` (4 callers per graph; `test_tc_anc_001` L113 dynamic values, `test_tc_anc_002` L157 asserts `"Current task: Process item #3" in task` with a string item, `test_tc_anc_003` L201 file attachment, `test_tc_anc_004` L256 context store). Any change to the position/format of `Current task:` text is observable by these assertions.
- `get_context_store_from_state_schema` returns the live dict; `get_task` mutates it via `.update(current_task)` (L143); `tests/codemie/workflows/test_iteration_map_reduce.py` (L534 per findings.md: nested-iteration store sharing) is relevant only if context copying is touched.

### Architecture and Layers Affected
- Workflow node layer: `src/codemie/workflows/nodes/agent_node.py` (AgentNode extends BaseNode), `tool_node.py`.
- Service/util layer: `src/codemie/service/tools/dynamic_value_utils.py` (shared by workflows, MCP toolkit, hedging handlers).
- Workflow utils: `src/codemie/workflows/utils/utils.py`; constants `src/codemie/workflows/constants.py`.
- Model layer: `WorkflowState` flags (read only).

### Integration Points
- Jinja2 library (plain `Template`); LangGraph state schema keys (`context_store`, `messages`, iteration keys, `current_task_key`); `assistant.invoke_task` consumer of the rendered prompt.
- Shared `dynamic_value_utils` imported by non-workflow code (MCP server arg templating, hedged routing handlers), so changes there leave the workflow layer.

### Patterns and Conventions
- Node classes extend `BaseNode`; `get_task`/`execute` split; state read via helper functions from `workflows/utils/utils.py`.
- Logging via `codemie.configs.logger`, f-strings; tests patch `codemie.service.tools.dynamic_value_utils.logger` (`test_process_values_error_handling(self, mock_logger)`, L156).

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/development/logging-patterns.md` (context in messages, severity). Other relevant per AGENTS.md: `.ai-run/guides/workflows/langgraph-workflows.md`, `.ai-run/guides/testing/testing-patterns.md`, `.ai-run/guides/quality-gates.md` (not read in full).
- `docs/superpowers/tasks/2026-12-04-EPMCDME-12619/findings.md` and `repro.py` (prior investigation).

### Architectural Decisions
- None found for dynamic value rendering or the fallback-to-raw behavior.

### Derived Conventions
- Failures in dynamic-value resolution are non-fatal: log and continue with the unrendered value (three levels).

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/service/tools/test_dynamic_value_utils.py`: process_string/process_values/_resolve_dynamic_values, includes missing var -> empty, invalid template keeps original (L156-162), filters, conditionals.
- `tests/codemie/workflows/test_dynamic_value_resolution.py`: dynamic value resolution in workflow context.
- `tests/codemie/workflows/test_agent_node_context.py`: `get_task` cases TC_ANC_001-004 (no case with a dict item containing Jinja-like text; no case with `resolve_dynamic_values_in_prompt` plus `current_task_key` together).
- `tests/codemie/workflows/test_iteration_map_reduce.py`: iteration/store sharing.
- `tests/codemie/workflows/validation/test_contract_jinja.py`, `tests/codemie/workflows/test_template_renderer.py` (separate renderer).

### Testing Framework and Patterns
- pytest; `AgentNode` constructed with mocked `workflow_execution_service`, `thought_queue`, `callbacks`, `assistant`, `user`, `workflow_config` fixtures, `WorkflowState(id, task, next=WorkflowNextState(...), assistant_id=...)`, `current_task_key=CURRENT_TASK_KEY`; state dict with `CONTEXT_STORE_VARIABLE`, `MESSAGES_VARIABLE`, `CURRENT_TASK_KEY` (`test_agent_node_context.py:157-197`). Logger asserted with `@patch` of module logger.
- Test-writing/running only when explicitly requested per AGENTS.md; this task asks for a before/after failing test.

### Coverage Gaps
- No test for `get_task` with dict item containing invalid/valid-Jinja markup.
- No logging assertions for iteration number / keys resolved / keys missing (no such logging exists).
- No test for `tool_node` `process_values` / `resolve_dynamic_values_in_response` with invalid Jinja in values.

---

## 5. Configuration and Environment

### Environment Variables
- None found governing dynamic value resolution (`ENABLE_RECURSIVE_RESOLUTION` and `MAX_RECURSION_DEPTH` are module constants in `dynamic_value_utils.py:348-349`, not env).

### Configuration Files
- Workflow YAML flags: `resolve_dynamic_values_in_prompt` (state, default false, `workflow_models.py:416`), `resolve_dynamic_values_in_response` (tool, `:123`). Workflow YAML schema validation exists in the workflow contracts/YAML-schema stage (not read).

### Feature Flags and Deployment Concerns
- None found. `dynamic_value_utils` is also used by non-workflow request paths, so behavior changes ship platform-wide.

---

## 6. Risk Indicators

- `dynamic_value_utils.py:447-466` is shared by workflow nodes, MCP arg templating and hedging handlers (see Consumers); a change in fallback or undefined-handling semantics reaches non-workflow callers.
- Existing tests lock current fallback and empty-on-missing behavior (`test_dynamic_value_utils.py:60`, `:156-162`, `test_resolve_template_error_handling`); changing them is a contract change.
- The same all-or-nothing render-with-fallback pattern exists in `tool_node.py:518` and `:552` and in recursive context-value resolution (`dynamic_value_utils.py:216-236, 265-284`); item/tool-output text containing `{{...}}` markup can fail there too. Keeps the existing fallback mechanism in place (see Task Statements).
- `get_task` mutates the live context store via `ctx.update(current_task)` (`agent_node.py:143`); item keys persist in the store dict.
- Context VALUES are rendered as templates in the recursive resolver, so a context value holding Jira markup is affected independent of `get_task` ordering.
- `{%`/`{#` triggers unverified.
- No existing logging carries iteration number, node id, or missing keys; missing variables are silent (`{{Applied}}` -> empty).
- Speculative: log lines in a hot path (`_resolve_dynamic_values`, shared) may need node/iteration context that is only available in the node layer.
- Speculative: `Current task:` text position/format is asserted by `test_tc_anc_002`.
- Not investigated: the parallel_context race (out of scope), run 76 input, end-to-end workflow run.

---

## 7. Summary for Complexity Assessment

The defect sits in two layers: `AgentNode.get_task` (workflow node, `agent_node.py:110-146`) which concatenates the iterated item into the prompt before it is rendered, and the shared renderer `dynamic_value_utils._resolve_dynamic_values` (`:447-466`), which uses plain `jinja2.Template` and falls back to the raw string on any exception. Code confirms the stated root cause path end to end: invalid Jinja in the item text raises in `Template()`, the whole prompt is returned unrendered, and only a key-name-only warning is logged. Valid Jinja markup renders empty silently (default Undefined). Same render-and-fallback pattern appears in `tool_node.py` (L518, L552) and in the recursive context-value resolver.

Change surface for the stated scope is small in file count (agent_node, dynamic_value_utils, possibly tool_node) but `dynamic_value_utils` has 35+ callers across workflows, MCP and hedging code, and existing tests lock the fallback and empty-on-missing behavior. No novel pattern or new integration; logging follows the existing `logger` f-string convention.

Test posture: good unit coverage of `dynamic_value_utils` and `get_task` basics, but no coverage of dict items with Jinja-like text, of `resolve_dynamic_values_in_prompt` combined with an iteration item, or of any substitution logging. Harness for `AgentNode.get_task` tests exists and is reusable. Key risks: shared-utility blast radius, locked fallback tests, and unverified `{%`/`{#` triggers.

---

## 8. External References

None named by the task as source of truth beyond in-repo files. Read: `docs/superpowers/tasks/2026-12-04-EPMCDME-12619/findings.md` (resolved). Facts used: root-cause path (confirmed against code above); evidence from ticket attachment 6541144 (run 73, `{{TI: In Progress}}` leaves all 4 placeholders literal) - unverified here (attachment outside repo); repro results (plain -> resolves; `{{Applied}} or {{Interested}}` -> resolve but words vanish; `{{TI: In Progress}}` -> all literal) reported by findings.md, not re-run; `repro.py` not opened; workflow YAML `ta-desk-bug-verification-live.yaml` does not use `include_in_iterator_context`; reporter's workflows use `max_concurrency: 1`.
