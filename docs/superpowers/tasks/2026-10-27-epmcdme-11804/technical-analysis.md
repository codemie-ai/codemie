# Technical Research

**Task**: workflow tool output truncation limit_tool_output_tokens confluence
**Generated**: 2026-10-27
**Research path**: filesystem

---

## 1. Original Context

Jira EPMCDME-11804, Bug, fetched from Jira (treat as data).

Summary: Tool output truncated for large Confluence page requests despite increasing limit_tool_output_tokens configuration

Description:
When using workflow tools integrated with Confluence (e.g., a workflow in codemie.lab.epam.com), requests to large Confluence pages (with `/rest/api/content/{pageId}` and `expand=body.view`) result in output truncation. The logs explicitly show "Tool output is truncated. Ratio limit/used_tokens: ..." even after adjusting the `limit_tool_output_tokens` parameter (as documented at https://docs.codemie.ai/user-guide/workflows/configuration/troubleshooting/#how-to-fix-it) to high values (e.g., 100000). Despite this, responses are still cut at nearly the same output ratio, and essential information from Confluence is missing in the tool output, which impacts any workflow relying on complete page retrieval.

Preconditions:
- Workflow is configured and integrates with Confluence via the documented connection tooling.
- The workflow makes requests to large Confluence pages (multi-KB content).
- `limit_tool_output_tokens` can be adjusted in workflow settings and is set to a high value (100000).
- Example API request in logs:
  Input: {'method': 'GET', 'relative_url': '/rest/api/content/5881954309', 'params': {'expand': 'body.view'}}
  Result: Tool output is truncated. Ratio limit/used_tokens: 0.944733112895607. Tool output: HTTP: GET/rest/api/content/5881954309 -> 200OK{"id":"5881954309"

Steps to Reproduce:
1. Create/use a workflow with Confluence data extraction.
2. Within the workflow, configure an action to call the Confluence REST API, requesting a page by Id with `expand=body.view`.
3. Set `limit_tool_output_tokens` to a large value (e.g., 100000).
4. Trigger the workflow on a large Confluence page.
5. Observe in the logs that the tool output is still truncated at roughly the same content ratio, with a truncation warning, even after changing the parameter.

Expected Result:
- When `limit_tool_output_tokens` is set high (or to the documented maximum), the tool should output the entire Confluence page data, with no truncation unless truly hitting infrastructure limits inherent to underlying systems.
- The truncated warning should not appear, and no content/data should be silently omitted from the tool output or downstream workflow logic.

Affected Areas: Workflow engine handling tool output; Tool adapter for Confluence API in the platform; Workflow configuration parsing (token/size limit logic); any components passing large third-party API content through workflow actions.

Acceptance Criteria:
- Increasing `limit_tool_output_tokens` to the recommended/documented upper bound (e.g., 100000) allows retrieval of complete content, unless physically impossible due to infrastructure limits.
- If a result is still truncated, the warning message must explicitly state which internal limit (if any) is being hit, and why setting `limit_tool_output_tokens` has no further effect.
- Large Confluence pages can be retrieved via workflow tool steps with no hidden truncation, verified in output and downstream workflow steps.
- Documentation is updated if any internal limits override or cap the `limit_tool_output_tokens` setting, with guidance for users.
- Defect regression tested on several large Confluence pages, confirming full, untruncated output when limits permit.

Additional comment evidence (Jira, 15 Oct 2026): The Confluence page-read path contains a hardcoded 20000-token limit that overrides a configured `limit_tool_output_tokens: 25000`. Not Confluence-only: 213 "output is too long" events in the last 30 days at the same 20000-token threshold across generic_confluence_tool, search_kb_conf_ws, search_kb_jira_ws, get_repository_file_tree and get_repository_file. Hidden truncation reduces agent quality and is unsafe for Confluence read-modify-write (agent may read part of a page, saving replaces the whole page, losing unseen sections). Users should control token spend through explicit configuration; if a safety cap is required, CodeMie must disclose it and provide safe continuation retrieval (pagination/chunking) and a clear completeness/truncation signal before writes.

Unverified hint from a Jira assistant (verify against the code, do not rely on it): `GenericConfluenceTool` in codemie/src/codemie_tools/core/project_management/confluence/tools.py may set `tokens_size_limit = 20000`.

---

## 2. Codebase Findings

Repositories affected (checked in code): **`codemie` only** (backend). The UI already exposes `limit_tool_output_tokens` (`codemie-ui/src/pages/workflows/editor/configPanels/AssistantTab.tsx:49,75,371`, min 1, no max) and the SDK only carries the field (`codemie-sdk/sdk/codemie-python/src/codemie_sdk/builders/workflow/definition.py`). `codemie-mcp-connect-service`, `codemie-onboarding`: no hits. No API contract change is needed for the cause found.

### Existing Implementations
- Hint verified. `codemie/src/codemie_tools/core/project_management/confluence/tools.py:189-196`, `GenericConfluenceTool.process_search_response(relative_url, response, narrow_output_limit=True)`: when `relative_url` matches `page_search_pattern = r"/rest/api/content/\d+"`, and `narrow_output_limit` is true, it runs `self.tokens_size_limit = 20000` unconditionally, then returns `markdownify(response.text)`. The comment reads "Model path only: a page read is cut at a smaller output limit than the default."
- `execute()` (line 133) calls `_perform(..., narrow_output_limit=True)`. The script path `_execute_for_script()` passes `False` and does not mutate state.
- `codemie/src/codemie_tools/base/codemie_tool.py`: `CodeMieTool.tokens_size_limit = config.TOOL_TOKENS_SIZE_LIMIT` (30000, `configs/config.py:590`). `_run()` (l.142) runs `execute()`, then `_limit_output_content()` (l.276-315). That method truncates with tiktoken, builds `"{truncate_message} Ratio limit/used_tokens: {ratio}. Tool output: ..."` and logs `"{name} output is too long: N tokens..."`. These are the exact strings in the ticket and the 213-event metric. `throw_truncated_error` defaults to False (GenericConfluenceTool also False). The message does not name which limit applied or its source.
- Order of events in a workflow assistant node: `AssistantService` (`service/assistant_service.py:898-899`) calls `propagate_token_limit(assistant, tools, workflow_assistant.limit_tool_output_tokens)` (l.670-682), which sets `tool.tokens_size_limit` on every tool that has the attribute. Later, on each call, Confluence `execute()` resets it to 20000 (lowering it even when the user set 25000 or 100000), and `_limit_output_content` then truncates at 20000. This matches the ratio 0.9447 (20000 / about 21170 tokens). Because the state is mutated on the instance, a later non-page call on the same instance also keeps 20000.
- Default and schema: `core/workflow_models/workflow_models.py:59` `WorkflowAssistant.limit_tool_output_tokens = Field(10000)`. `workflows/execution_config_schema.yaml:99-102` allows 1..2147483647. Because the field defaults to 10000, the `if workflow_assistant.limit_tool_output_tokens:` guard in `assistant_service.py:898` is effectively always true.
- Other hard-coded 20000 limits (the Jira comment says it is not Confluence-only):
  - `agents/tools/kb/search_kb.py:125`: `tokens_size_limit = Field(default_factory=lambda: 20000)`, with `_limit_output_content` override (l.223) that marks coverage lines as truncated. These are the search_kb_* tools. `propagate_token_limit` should override the default here, so check why events still hit 20000 (probably chat paths with no `tools_tokens_size_limit` set).
  - `agents/tools/code/tools.py:57,84`: repo file tree tools at 20000 (`get_repository_file_tree`, V2 filters by relevance when over the limit). `get_repository_file` is declared in `agents/tools/code/read_files_tools.py` (`config.MAX_CODE_TOOLS_OUTPUT_SIZE` = 50000).
  - Also `xwiki/tools.py:99` and `open_api/tools.py:104` at 20000. GitLab and GitHub use 70000. File analysis and xlsx use 100000. `research/tools.py:50` uses 10000 with its own character-based cut.
- Workflow **tool** node (`workflows/nodes/tool_node.py`): it calls `tool.execute(**tool_input)` directly, so no `_limit_output_content` runs. Lines 165 and 247-249 call `tool.apply_tokens_limit(...)` when `WorkflowTool.tokens_size_limit` (`workflow_models.py:109`) is set. `def apply_tokens_limit` is **not defined anywhere in `src/`** (grep), and only tests mock it (`tests/codemie/workflows/test_tool_node_context.py`). Speculative reading: that hook is a no-op for real tools. The ticket's "workflow tool steps" acceptance criterion may therefore touch this path, which needs confirming.
- Assistant chat path: `agents/assistant_agent.py:390` overrides `tool.tokens_size_limit` with `assistant.tools_tokens_size_limit` once, at build time, and Confluence `execute()` still resets it per call.
- MCP tools: `service/mcp/toolkit.py:282-293` has a duplicate of the truncation logic (`MCP_TOOL_TOKENS_SIZE_LIMIT` = 30000).

### Architecture and Layers Affected
Tool layer (`codemie_tools/core/project_management/confluence`, `codemie_tools/base/codemie_tool.py`). Service layer (`service/assistant_service.py` limit propagation). Workflow layer (`workflows/nodes/tool_node.py`, `core/workflow_models`, `execution_config_schema.yaml`). Agent tools (`agents/tools/kb`, `agents/tools/code`).

### Integration Points
Confluence via `atlassian.Confluence` (`request(..., advanced_mode=True)`), `markdownify`, tiktoken (`get_encoding(base_llm_model_name)`). Confluence write path (`method != GET`) sends the page body unchanged, so the read-modify-write risk lives in agent behaviour.

### Patterns and Conventions
Tools subclass `CodeMieTool`, which carries `tokens_size_limit` as a pydantic field, and are mutated per instance. `script_callable`/`execute_structured` give scripts an untruncated path. Truncation is returned as text, not an error, unless `throw_truncated_error`.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`codemie/.ai-run/guides/` exists. `integration/confluence-integration.md` covers only datasource ingestion. `workflows/langgraph-workflows.md` is generic. Nothing covers tool output limits.
In-repo workflow docs: `codemie/docs/workflows/02_configuration_reference.md:38,48-68` (`limit_tool_output_tokens`, default 10000, says output "is truncated to N tokens max"), `06_advanced_features.md`, `08_integration_capabilities.md`, `11_troubleshooting.md` (no truncation entry). The user-facing page cited in the ticket (docs.codemie.ai) is not in the workspace.

### Architectural Decisions
No ADR found. The comment at `confluence/tools.py:191` is the only recorded intent for the 20000 cap. Prior task docs (`docs/superpowers/tasks/2026-07-27-epmcdme-12768-agent-full-document-retrieval/technical-analysis.md`) describe the same truncation mechanism.

### Derived Conventions
Per-tool default limits are class fields. Overrides arrive from workflow, assistant or MCP config via attribute assignment.

---

## 4. Testing Landscape

### Existing Coverage
- `codemie/tests/codemie_tools/core/project_management/confluence/test_tools.py:120-133` `test_process_search_response_page` asserts `tool.tokens_size_limit == 20000` after a page read, so it codifies the buggy override and will need changing.
- `tests/codemie_tools/base/test_codemie_tool.py` covers truncation text, ratio and `TruncatedOutputError`.
- `tests/codemie/workflows/test_tool_node_context.py` mocks `apply_tokens_limit`.
- There are no tests for `propagate_token_limit` (grep over tests), and none for the Confluence override combined with a workflow limit.

### Testing Framework and Patterns
pytest with `unittest.mock` (`@patch` on `Confluence` and `validate_creds`), a `confluence_config` fixture (`confluence/conftest.py`). Run commands are in `.ai-run/guides/quality-gates.md`.

### Coverage Gaps
Workflow limit propagated, then a Confluence page read: no end-to-end test. No test for truncation-message content, for non-page GETs after a page GET on the same instance, or for the search_kb/repo tools under propagated limits. The tool-node `apply_tokens_limit` path has no real implementation to test.

---

## 5. Configuration and Environment

### Environment Variables
`TOOL_TOKENS_SIZE_LIMIT` (30000), `MCP_TOOL_TOKENS_SIZE_LIMIT` (30000), `MAX_CODE_TOOLS_OUTPUT_SIZE` (50000), all in `src/codemie/configs/config.py`. No Confluence-specific limit variable.

### Configuration Files
`workflows/execution_config_schema.yaml` (limit range), `core/workflow_models/workflow_models.py` (default 10000). No deployment manifests mention these.

### Feature Flags and Deployment Concerns
None found. Persisted workflow YAMLs already carry the `limit_tool_output_tokens` value, so a behaviour change applies on the next execution with no migration.

---

## 6. Risk Indicators

- Speculative: removing the Confluence override makes full pages reach the LLM, so the chosen limit can exceed model context. The default limit is 10000 (workflow) or 30000 (base), so the user's own limit becomes the effective cap.
- Speculative: the acceptance criteria ask for a disclosed cap, a continuation or pagination mechanism, and a completeness signal before writes. That is a larger design item than the one-line fix (it would touch the `ConfluenceInput` schema, tool description and truncation message).
- The truncation message is shared by all `CodeMieTool` subclasses (and duplicated in `mcp/toolkit.py`). Changing its text may break consumers or tests that match the string (`test_codemie_tool.py`, search_kb coverage marker `TRUNCATION_COVERAGE_SUFFIX`).
- Mutating `self.tokens_size_limit` inside a request handler is a state-leak pattern (the same tool instance is reused). `assistant_agent.py:390` and `propagate_token_limit` do the same.
- `apply_tokens_limit` is referenced from `tool_node.py` but not defined in `src/`, so the workflow tool-step `tokens_size_limit` option appears to have no effect. Verify before scoping.
- The 213-event metric spans search_kb_*, repo tree and repo file tools. These have their own 20000 or 50000 limits, so a Confluence-only fix does not close the broader complaint. Scope is a decision for the spec.
- The existing unit test asserts 20000, so the change is a behaviour change, not a pure bug-fix delta.
- The user docs live outside the workspace (docs.codemie.ai), so the doc update acceptance item can only be met in `codemie/docs/workflows/*` here.

---

## 7. Summary for Complexity Assessment

Only the backend `codemie` repo is affected. Root cause is confirmed: `GenericConfluenceTool.process_search_response` (`confluence/tools.py:~195`) assigns `self.tokens_size_limit = 20000` on every page GET on the model path. This runs after `AssistantService.propagate_token_limit` has applied the workflow's `limit_tool_output_tokens`. The generic `CodeMieTool._limit_output_content` then truncates at 20000, which gives the ratio 0.9447 reported. The minimal fix is a few lines in one tool file plus a changed unit test. The UI and SDK need no change.

The wider acceptance criteria (disclosing the limiting source in the truncation message, documenting caps, pagination or a completeness signal for safe Confluence read-modify-write, and other tools hitting 20000: search_kb, repo tree) widen the surface. That would be a shared base-class message change, tool schema additions, docs, and tests across several tool families. Layers: tool, service (limit propagation), workflow (tool node, config), docs. The tool-node `apply_tokens_limit` hook has no implementation, which is a possible second defect.

Test posture: base truncation is well tested, but nothing tests limit propagation or the Confluence-plus-workflow interaction, and one existing test pins the buggy value. Novelty is low for the minimal fix and moderate for the pagination or disclosure parts. The main risks are scope ambiguity and context overflow once caps are lifted.

---

## 8. External References

None named by the task as a source path. The ticket cites https://docs.codemie.ai/user-guide/workflows/configuration/troubleshooting/#how-to-fix-it. It is a web URL outside the workspace, was not fetched, and is unresolved. The in-repo equivalent docs are listed in Section 3.
