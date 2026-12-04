# Technical Research

**Task**: toolkit governance runtime enforcement across chat, skills, workflows, tool invocation API, automatic tool selection, hedging
**Generated**: 2026-09-25T00:00:00Z
**Research path**: filesystem

---

## 1. Original Context

Story

As a platform administrator,
I want built-in tools the policy does not approve to refuse to load, with a reason their owner can see,
so that the policy applies to everything already built and to every way a tool can be reached, not only to what is saved from now on.

Background

A policy enforced only on save leaves every stored assistant, skill and workflow untouched, and tools reached without a save — an attached skill, a workflow step, a direct invocation — would keep working indefinitely. This slice is what makes toolkit governance real rather than prospective, and it carries the highest risk in the toolkit feature because it touches every run-time route that can introduce a tool.

The routes are more numerous than they first appear: a chat request can supply its own toolkits for an ad-hoc assistant, and the platform can add tools by itself through automatic tool selection and through request hedging.

Acceptance Criteria

[ ] Given features:toolkitGovernance is off, when anything runs by any of the routes below, then no tool is withheld and behaviour is exactly as it is today.
[ ] Given an assistant already uses a tool that is no longer approved, when it runs, then that tool is not made available to the model, its approved tools still work, its stored configuration is left unchanged, and the owner is told which tool was blocked and which policy blocked it.
[ ] Given a tool is being blocked, when an administrator later approves it again, then it works again without the owner having to re-add it.
[ ] Given a skill that uses an unapproved tool is attached to an assistant that was never re-saved, when the assistant runs, then that tool is not made available.
[ ] Given a workflow step uses an unapproved tool, when the workflow runs, then that step is refused with the governing reason.
[ ] Given a tool is not approved, when it is invoked directly through the tool invocation API, then the call is refused with the governing reason.
[ ] Given a tool is not approved, when it would be reached any other way at run time — a chat request supplying its own toolkits, automatic tool selection, or request hedging — then it is not made available.
[ ] Given an administrator changes the policy, when the next conversation turn or workflow run starts, then the change applies without restarting the platform.
[ ] Given no toolkit policy is set, when assistants, skills and workflows run, then every tool loads exactly as it does today.

Out of Scope
Defining or storing the approved list and the feature flag. That is the toolkit-policy story.
Save-time rejection. That is the save-path enforcement story.
Proactively notifying owners that a stored selection has been blocked. Owners are told when they run or open the thing.
Any user-facing screen.

Note: a sibling task at `docs/superpowers/tasks/2026-09-23-toolkit-governance-save-enforcement/` and `docs/superpowers/tasks/2026-09-21-toolkit-governance-policy/` already researched and implemented the related save-path enforcement and policy-storage slices of this same feature. Both are merged into the current branch's history (commits confirmed present in `src/`). This task is scoped to runtime enforcement only.

---

## 2. Codebase Findings

### Existing Implementations

**Governance foundation already merged on this branch (from the two sibling stories)**:
- `src/codemie/service/toolkit_governance_service.py` — the module this task builds on.
  - `resolve_toolkit_policy(user=None)` (line 54): the one flag-gated read. Returns `None` when `customer_config.is_feature_enabled("toolkitGovernance")` is off or no policy row is stored (both mean "everything available"); returns a `ToolkitGovernancePolicy` otherwise. `user` is accepted but currently unused (policy is platform-wide).
  - `_check_entry(toolkit, tool, approved)` (line 80): the shared per-entry check — raises `ValidationException` if the toolkit isn't in the approved dict, or if `tool` is given and the toolkit's approved-tools list is non-`None` and doesn't contain it.
  - `enforce_toolkit_policy(toolkits: list[ToolKitDetails], user)` (line 89): validates a whole `ToolKitDetails` list, **raises** `ValidationException` on the first violation. Already wired into 8 of the 10 save-path call sites (see below) — this is a reject-the-whole-save shape, not a filter.
  - `enforce_toolkit_policy_for_tools(tool_names: list[str], user)` (line 107): resolves each bare tool name to its toolkit via `ToolsService.find_toolkit_for_tool(user, tool_name, strict=True)`, then `_check_entry`s it. Raises `ValidationException` on the first violation (or on an ambiguous tool name across toolkits, via `AmbiguousToolNameError`). Already wired into workflow save (`create_workflow`/`update_workflow` in `workflow_service.py`). Silently skips (does not raise) a tool name that `ValueError`s during lookup (tool not found at all).
  - Both `enforce_*` functions return immediately (no-op) when `resolve_toolkit_policy()` returns `None` or an empty `approved_toolkits` list — matching "flag off → zero behavior change".
  - **Neither function is filter-shaped**: both raise-and-abort on the first violation. The AC for this task needs a different shape at chat run time ("that tool is not made available to the model, its approved tools still work") — see Risk Indicators.
- `src/codemie/rest_api/models/toolkit_governance_policy.py` — `ToolkitPolicyEntry(toolkit: str, tools: list[str] | None)`, `ToolkitGovernancePolicy(approved_toolkits: list[ToolkitPolicyEntry])`.
- `src/codemie/service/customer_config_declarations.py` (`TOOLKIT_GOVERNANCE` declaration) and `config/customer/customer-config.yaml` (`features:toolkitGovernance`, default `enabled: false`) — the flag this task must also read (never modify).
- `src/codemie/service/tools/tool_service.py` `ToolsService.find_toolkit_for_tool(user, tool_name, *, strict=False)` (line 168) — already extended by the save-enforcement story with a `strict=True` mode that raises `AmbiguousToolNameError` (a `ValueError` subclass) instead of silently picking the last-matching toolkit when a bare tool name exists in more than one available toolkit. This is the exact mechanism any run-time, name-only tool resolution (workflow tool steps, tool invocation API, hedging) must reuse to "fail closed" per the existing precedent's own docstring.

**Ten save-path call sites already wired (context — not this task's surface, but the shape to imitate/avoid)**, per `tests/codemie/service/test_toolkit_governance_enforcement_crosspath.py`'s own enumeration and confirmed live via `grep enforce_toolkit_policy`:
1. `assistant.py` `create_assistant()` (line 746), 2. `update_assistant()` (line 883) — both call `enforce_toolkit_policy(request.toolkits or [], user)`.
3. `assistant_version_service.py` `AssistantVersionService.rollback_to_version()` (line 299).
4–5. `skill_service.py` `create_skill()` (line 513), `update_skill()` (line 649).
6–7. `skill_service.py` `attach_skill_to_assistant()` (line 966), `bulk_attach_skill_to_assistants()` (line 1024) — both re-check the skill's already-stored `toolkits` at attach time.
8–9. `workflow_service.py` `create_workflow()` (line 143), `update_workflow()` (line 797) — both call `enforce_toolkit_policy_for_tools(tool_names, user)`.
10. `assistant.py` `_apply_sub_assistant_settings()` (line 1642, marketplace sub-assistant publish).

### Architecture and Layers Affected

**The single chat/assistant-run choke point** — `src/codemie/service/tools/toolkit_service.py`, `ToolkitService`:
- `get_tools()` (line 466) is the one method every assistant run (saved assistant, virtual/ephemeral assistant, workflow-step virtual assistant) calls to assemble its tool list. It:
  1. Calls `_merge_skill_toolkits(assistant)` (line 399) — unions `assistant.toolkits` with `toolkit` entries contributed by every skill in `assistant.skill_ids` (via `SkillContributionsResolver.resolve_skills_for_assistant`), de-duplicated by toolkit name. **This is the exact "skill attached but assistant never re-saved" surface the AC names** — the skill's stored toolkit selection is read fresh on every run, not cached from save time.
  2. If `selected_toolkits` is empty and `smart_tool_selection_enabled` is True, calls `ToolkitLookupService.get_tools_by_query(query=...)` (line 522) — **this is "automatic tool selection"**: a semantic-search lookup that can add toolkits/tools the assistant author never configured.
  3. Calls `_augment_toolkits_with_feature_flags()` (line 213) — adds Research/FileSystem toolkits based on request-level feature flags (`enable_web_search`, `enable_code_interpreter`), independent of the governance check.
  4. Calls `get_core_tools(assistant_toolkits=selected_toolkits, ...)` (line 534) → `_initialize_toolkit_tools()` (line 649) → `_initialize_tool()` (line 696) per tool, which resolves the tool/toolkit definition via `ToolMetadataService._get_tool_and_toolkit_definitions` and instantiates it.
  5. Calls `_get_tools()` (line 958) → `add_tools_with_creds()` (line 1119), which re-derives `toolkit_methods` and calls `filter_tools()` (line 1379) to keep only tools actually selected.
- `add_tools_with_creds()` (line 1092) is the other place a toolkit's tool factory actually runs (`toolkit_method(assistant, user, llm_model, request_uuid, request)`), for the non-`get_core_tools` toolkit family (Research, PlatformTools, FileSystem, provider toolkits, plugin).
- `get_core_tools()` (line 634) is reused by three run-time callers beyond the main chat flow: `ToolsService.find_tool_from_config()` (workflow tool-step execution), `ToolExecutionService.get_tool_with_system_integration()` → `_get_vcs_tools()` (tool invocation API), and `ToolsService.find_tool_by_invoke_request()`.

**Ad-hoc/ephemeral assistant chat request** — `src/codemie/rest_api/routers/assistant.py` `ask_virtual_assistant()` (line 964), `POST /v1/assistants/virtual/model`:
- Docstring: "Run inference using an inline assistant definition without a database record. The assistant configuration is provided entirely in the request body." **This is the "chat request can supply its own toolkits for an ad-hoc assistant" route named in the story's Background.**
- Request model `VirtualAssistantChatRequest` (`src/codemie/rest_api/models/assistant.py:1457`) carries `toolkits: list[ToolKitDetails]` directly (line 1491, default `[]`) and `smart_tool_selection_enabled: bool` (line 1526).
- The router builds `assistant = Assistant.model_construct(..., toolkits=request.toolkits, ...)` (line 987) — `model_construct` bypasses Pydantic validation/save, so **this path never touches any save-time `enforce_toolkit_policy` call**; the assistant is never persisted (no `.save()` call anywhere in this handler). It is then dispatched to the same underlying chat execution as a saved assistant (`_ask_virtual_assistant`, line 1032), which — like any other assistant run — eventually reaches `ToolkitService.get_tools()`.

**Workflow run-time tool resolution** (distinct from workflow *save-time* validation):
- `src/codemie/workflows/workflow.py` `WorkflowExecutor.validate_workflow()` (line 222) calls `validate_workflow_config_resources_availability(workflow_config, user)` (line 277) — but this is invoked only from the workflow create/update routers at **save** time (confirmed by the sibling save-enforcement research and by this method's own "no actions required" validation-executor construction) and by `validate_workflow_and_draw` (line 295, diagram/preview). It is not re-invoked by actual workflow execution.
- `src/codemie/workflows/nodes/tool_node.py` `_execute_regular_tool()` (line 178) is the **run-time** path for a workflow step whose task is a direct tool call (not an assistant sub-step): it calls `VirtualAssistantService.create_from_tool_config()` (line 196) to build an ephemeral `VirtualAssistant` with `toolkits=[toolkit_details]` (toolkit resolved via `ToolsService.get_toolkit_from_workflow_tool_config` → `find_toolkit_for_tool`, non-strict), then `ToolsService.find_tool_from_config()` (line 214) — which internally calls `ToolkitService.get_core_tools()` — to obtain and execute the tool. **No governance check exists anywhere in this call chain today.**
- `src/codemie/service/assistant/virtual_assistant_service.py` `VirtualAssistantService`:
  - `create_from_virtual_asst_config()` (line 42) — used for a workflow step whose task is a full assistant sub-step (`WorkflowAssistant`); resolves `toolkits` via `ToolsService.get_toolkits_from_assistant_tool_config()` (one `ToolKitDetails` per configured tool, via `find_toolkit_for_tool` non-strict) and builds a `VirtualAssistant`. This assistant then flows through the same `AssistantService.build_agent_for_workflow()` (`src/codemie/service/assistant_service.py:770`) → `ToolkitService.get_tools()` path as any other assistant run.
  - `create_from_tool_config()` (line 63) — the single-tool variant `tool_node.py` uses.
  - `create_from_tool_invocation()` (line 80) — used by the tool invocation API (below).

**Tool invocation API** — `src/codemie/rest_api/routers/tool.py` `POST /v1/tools/{tool_name}/invoke` (line 105) → `ToolExecutionService.invoke()` (`src/codemie/service/tools/tool_execution_service.py:108`). **This is the "invoked directly through the tool invocation API" route.** Two distinct sub-paths, neither governed today:
- `invoke_tool_with_direct_creds()` (line 144) — taken when `request.tool_creds` is present without `integration_alias`. Resolves the tool via `ToolDiscoveryService.find_tool_by_name(tool_name)` and `_create_toolkit_instance()` directly — **does not go through `ToolkitService` or `ToolsService.find_toolkit_for_tool` at all**, so a governance check placed only inside `ToolkitService`/`ToolsService` would miss this sub-path entirely.
- `invoke_tool_with_system_integration()` (line 241) — the default path. Calls `VirtualAssistantService.create_from_tool_invocation()` (resolves the toolkit via `ToolsService.get_toolkit()`, non-strict `find_toolkit_for_tool` under the hood) to build a throwaway `VirtualAssistant`, then `get_tool_with_system_integration()` (line 225) → either `_get_context_tools()` (KB/code/VCS-specific resolution, itself calling `find_toolkit_for_tool` non-strict at line 302 and, for VCS, `ToolkitService.get_core_tools()` via `_get_vcs_tools()` at line 470/477) or `ToolsService.find_tool_by_invoke_request()` (line 237) which also calls `ToolkitService.get_core_tools()`.
- The router itself only checks `tool_name in config.HTTP_BLOCKED_TOOLS` (line 111) before dispatching — the one existing precedent for "refuse this tool name outright with a 403" at this exact endpoint.

**Automatic tool selection — two independent mechanisms, not one**:
- Inside `ToolkitService.get_tools()`: `ToolkitLookupService.get_tools_by_query()` (line 522), gated on `smart_tool_selection_enabled` and only triggered when `selected_toolkits` is empty (no toolkits configured at all) — covered by the same `get_core_tools()` choke point once `selected_toolkits` is populated.
- `src/codemie/agents/smart_tool_selector.py` `SmartToolSelector` — a separate, LLM-driven selector instantiated in `src/codemie/agents/smart_react_agent.py` (~line 94) with `tool_registry=tool_registry_obj.registry`. It calls `ToolkitLookupService.get_tools_by_query(..., tool_names_filter=available_tool_names)` (line 120) to narrow an **already-assembled** tool registry down to the most relevant few per turn — it does not introduce tools that were not already in the registry, so if the registry itself is already governance-filtered upstream (at `get_core_tools`/`get_tools`), `SmartToolSelector` inherits that filtering for free; it does not appear to need its own independent enforcement call, only unaffected/no-regression coverage.

**Request hedging — a fully separate resolution path, bypasses `ToolkitService` entirely**:
- `src/codemie/rest_api/handlers/hedged_handler.py` `HedgedAssistantHandler` — races a "fast-path" tool invocation against the full agent pipeline. Fast-path tool comes from `self.assistant.hedging_config` (a `HedgingConfig`, `src/codemie/rest_api/models/hedging.py`, persisted on the `Assistant` model per `src/external/alembic/versions/r7s8t9u0v1w2_add_hedging_config_to_assistants.py`).
- `src/codemie/service/tools/hedging_tool_service.py` `HedgingToolService.get_tool_definition(tool_name)` (line 38) and `instantiate(hedging_cfg)` (line 47): resolve an internal hedge tool by scanning `toolkit_provider.get_hedgeable_toolkits()` (`src/codemie_tools/base/toolkit_provider.py`) directly — **this is the raw built-in registry, not `ToolsInfoService`/`ToolkitService`/`ToolsService`, and has no governance awareness at all today.** A `provider_tool` (external DSP tool) variant, `invoke_provider_tool()` (line 97), resolves via `Provider.get_by_fields()` and is out of scope for *built-in* toolkit governance (provider toolkits are explicitly excluded per the policy story's own scope note).

### Integration Points

- `resolve_toolkit_policy(user)` is the one read call this task must thread into every route above; every existing call site imports it directly from `codemie.service.toolkit_governance_service`.
- `ToolsService.find_toolkit_for_tool(user, tool_name, strict=True)` is the existing, already-tested mechanism for resolving a bare tool name to its toolkit with fail-closed ambiguity handling — the natural tool for any run-time, name-only enforcement point (workflow tool-step, tool invocation API, hedging), mirroring how `enforce_toolkit_policy_for_tools` already uses it for workflow save.
- `SkillContributionsResolver.resolve_skills_for_assistant(assistant)` (used inside `_merge_skill_toolkits`) is what makes the "skill attached, assistant never re-saved" AC observable at run time — governance filtering placed at or after `_merge_skill_toolkits`'s output naturally covers this case without any skill-specific code.
- `customer_config.is_feature_enabled("toolkitGovernance")` — read transitively through `resolve_toolkit_policy()`; no direct call needed by this task's own code.
- `MCPAccessControlService` (`src/codemie/service/mcp/access_control.py`) has a `filter_for_runtime` method name pattern (per the sibling policy-story's research) that is the closest existing precedent in this codebase for a **filtering** (not raising) run-time policy check — worth checking directly as a shape template, though this research pass did not read its body.

### Patterns and Conventions

- **Raise-and-abort vs. filter-and-continue are two different existing shapes in this codebase**, and the AC for this task needs both, at different call sites:
  - Raise-and-abort (`ValidationException`) fits: tool invocation API ("the call is refused"), workflow step ("that step is refused with the governing reason") — both are single-tool, single-outcome operations where the existing `enforce_toolkit_policy_for_tools` shape (or something very close to it) is a direct fit.
  - Filter-and-continue fits: assistant/chat run ("that tool is not made available to the model, its approved tools still work") — this is **not** what either existing `enforce_*` function does; both raise on first violation, which would fail the entire chat turn rather than dropping one tool. A new function (or a new call shape) is needed for this route; nothing in `toolkit_governance_service.py` today returns "the approved subset" rather than raising.
- **Feature-flag-gated, zero-cost-when-off**: `resolve_toolkit_policy()` returns `None` with zero table reads when the flag is off — any new run-time check should preserve this same short-circuit to satisfy "no tool is withheld... behaviour is exactly as it is today" when off.
- **`MCP_AUTH_WARNINGS_METADATA_KEY` / `_forward_mcp_auth_warnings_to_request()`** (`toolkit_service.py`, line 88 and 1027) is a directly relevant, already-working precedent for "the owner is told" without a dedicated notification system: MCP auth warnings collected during tool assembly are stashed into `request.metadata[MCP_AUTH_WARNINGS_METADATA_KEY]` and surfaced back to the caller through the existing response/metadata channel. A governance-blocked-tool message could plausibly reuse this exact mechanism (or a sibling metadata key) to satisfy "the owner is told which tool was blocked and which policy blocked it" without a new screen.
- **No shared enforcement seam across the run-time routes**, same as the save-time story found: `ToolkitService.get_tools()`, `tool_node.py`'s `_execute_regular_tool()`, `ToolExecutionService.invoke()`'s two sub-paths, and `HedgingToolService.instantiate()` are four structurally different call chains with no common choke point today — a run-time policy check will need at least as many distinct call sites as the save-time story needed (which required ten), and possibly more given the two-shape (raise vs. filter) requirement above.

---

## 3. Documentation Findings

### Guides and Architecture Docs

- `.ai-run/guides/agents/langchain-agent-patterns.md`, `.ai-run/guides/agents/agent-tools.md`, `.ai-run/guides/agents/tool-overview.md` — P0/P1 guides for "Agents & Tools" tasks per `AGENTS.md`'s task classifier; not read in full during this pass but directly relevant to where a filter-shaped check belongs inside the tool-assembly pipeline (`ToolkitService`).
- `.ai-run/guides/workflows/langgraph-workflows.md` — P0 guide for workflow node/execution changes (`tool_node.py`); relevant to how `_execute_regular_tool()` should surface a governance refusal at a workflow step.
- `.ai-run/guides/development/error-handling.md` — governs which exception type/shape a "refused" outcome should use; the sibling save-enforcement research already flagged that `ValidationException` (MCP precedent) and `ExtendedHTTPException` (governance policy's own `_validate`) disagree — this task inherits the same open question for its own raise-shaped call sites (tool invocation API, workflow step).
- `.ai-run/guides/testing/testing-patterns.md` — "Seam Tests for Policy Helpers" (quoted in full in the sibling save-enforcement `technical-analysis.md`, Section 2) — directly applicable again here: each of this task's run-time call sites needs its own dedicated test proving the guard is actually wired, not just a unit test of a shared helper.
- Not otherwise read in depth this pass; each is named here so spec/plan load the correct P0 guide per `AGENTS.md`'s "Check Guides First" rule.

### Architectural Decisions

- `toolkit_governance_service.py`'s own module docstring (quoted in Section 2) now states both `enforce_toolkit_policy` and `enforce_toolkit_policy_for_tools` are "wired into every assistant/skill/workflow **save** path" — explicitly scoping today's enforcement to save, consistent with this task's Background framing ("A policy enforced only on save...").
- No ADR or guide addresses the filter-vs-raise distinction this task's routes actually need, or how a blocked tool should be surfaced to an owner at run time (the "owner is told" AC) — this is open ground for the spec stage, though the MCP-auth-warnings metadata-forwarding pattern (Section 2) is a concrete, working precedent already in the same file (`toolkit_service.py`) that a spec could adopt directly.

### Derived Conventions

- Every existing governance call site imports `enforce_toolkit_policy`/`enforce_toolkit_policy_for_tools` (or, for tests, `resolve_toolkit_policy`) via a module-qualified path (`codemie.service.toolkit_governance_service.X`) and is unit-tested by patching that exact import path inside the *consuming* module (per `test_toolkit_governance_enforcement_crosspath.py`'s own docstring) — the same pattern should extend to any new run-time call sites and any new filter-shaped function this task adds to `toolkit_governance_service.py`.
- `find_toolkit_for_tool(..., strict=True)` failing closed on an ambiguous tool name (rather than guessing) is the established convention for any tool-name-only resolution feeding a governance decision — should extend to whichever new run-time call sites resolve a bare tool name (workflow tool-step, tool invocation API, hedging), not just the already-covered workflow save path.

---

## 4. Testing Landscape

### Existing Coverage

- `tests/codemie/service/test_toolkit_governance_service.py` — unit tests for `resolve_toolkit_policy`, `enforce_toolkit_policy`, `enforce_toolkit_policy_for_tools`, `_check_entry`, `save_policy`. No run-time route is exercised here.
- `tests/codemie/service/test_toolkit_governance_enforcement_crosspath.py` — the ten-site save-path cross-check (Section 2, "Ten save-path call sites"). Its own docstring explicitly enumerates only save-time sites; none of this task's run-time routes appear in it.
- `tests/codemie/service/tools/test_toolkit_service.py` — existing coverage of `ToolkitService` (not read in full this pass; the natural home for a `get_tools()`/`get_core_tools()`-level governance filter test).
- `tests/codemie/service/tools/test_tool_execution_service.py` — existing coverage of `ToolExecutionService` (natural home for tool-invocation-API governance tests, both `invoke_tool_with_direct_creds` and `invoke_tool_with_system_integration` sub-paths).
- `tests/codemie/rest_api/routers/test_tool.py` — router-level tests for `/v1/tools/{tool_name}/invoke` (natural home for an end-to-end "refused with governing reason" test at this endpoint, mirroring the existing `HTTP_BLOCKED_TOOLS` 403 test if one exists there).
- `tests/codemie/rest_api/routers/test_assistant.py` — contains references to `ask_virtual_assistant`/`virtual/model` (confirmed via grep); natural home for the ad-hoc-toolkits-in-chat-request governance test.
- `tests/codemie/workflows/test_tool_node_context.py`, `tests/codemie/service/tools/test_find_tool_from_config_execution_id.py` — existing coverage of `tool_node.py`'s `_execute_regular_tool()` / `ToolsService.find_tool_from_config()`; natural home for the workflow-run-time-step governance test.
- `tests/codemie/service/tools/test_hedging_tool_service.py`, `tests/codemie/rest_api/handlers/test_hedged_handler.py`, `tests/codemie/service/monitoring/test_hedging_monitoring_service.py` — existing hedging coverage; none references toolkit governance (confirmed: no `toolkit_governance`/`resolve_toolkit_policy` hits under any hedging-named test file).
- No test file anywhere under `tests/` currently references `resolve_toolkit_policy`, `enforce_toolkit_policy`, or `enforce_toolkit_policy_for_tools` outside the save-path files listed above (confirmed via the earlier repo-wide grep for `resolve_toolkit_policy` returning only save-enforcement and policy-story files plus the service module itself).

### Testing Framework and Patterns

- pytest with `unittest.mock.patch`/`MagicMock`, patching the exact import path used inside the module under test (established by every governance test file so far).
- `test_toolkit_governance_enforcement_crosspath.py` is the direct structural template for this task's own cross-path test module: one dedicated sub-test class per run-time call site, all submitting the same "approved toolkit, unapproved tool within it" payload (`UNAPPROVED_TOOLKIT = ToolKitDetails(toolkit="Git", tools=[ToolDetails(name="git_clone")])`), asserting the specific guard call happened and persistence/execution never happened — reusable almost verbatim for a run-time equivalent, adjusted for filter-vs-raise semantics per site.

### Coverage Gaps

- **Every run-time route named in this task's AC is currently untested for governance**: `ToolkitService.get_tools()`/`get_core_tools()` (assistant/chat run, including skill-contributed toolkits and smart-tool-selection-added toolkits), `ask_virtual_assistant()` (ad-hoc chat toolkits), `tool_node.py`'s `_execute_regular_tool()` (workflow step run), both `ToolExecutionService.invoke()` sub-paths (tool invocation API), and `HedgingToolService.instantiate()`/`get_tool_definition()` (hedging) — this is a complete greenfield surface, matching the sibling save-enforcement story's own framing of its (different) surface as greenfield.
- No existing test asserts what happens to a chat turn when one of an assistant's already-approved tools is blocked but others are not (the "approved tools still work" AC) — this scenario has no existing analog anywhere in the tool-assembly test suite to extend from.
- No existing test exercises `SmartToolSelector` (`agents/smart_tool_selector.py`) at all under any governance-adjacent scenario (no test file found for it — `tests/**/*smart_tool_selector*` returned nothing).

---

## 5. Configuration and Environment

### Environment Variables

- No new environment variables expected. `features:toolkitGovernance` (existing) is read transitively via `resolve_toolkit_policy()` → `customer_config.is_feature_enabled("toolkitGovernance")`, resolved from `config/customer/customer-config.yaml` with the standard `FEATURE_TOOLKIT_GOVERNANCE` env override auto-derived by `_apply_feature_env_override()` (per the policy story's research) — this task only reads the flag, never redefines it, per its own Out of Scope note.

### Configuration Files

- `config/customer/customer-config.yaml` — already declares `features:toolkitGovernance` (default `enabled: false`); no change expected here.
- `src/codemie/service/customer_config_declarations.py` — already declares `TOOLKIT_GOVERNANCE`; no change expected here.

### Feature Flags and Deployment Concerns

- `features:toolkitGovernance` gates every enforcement path in this task the same way it gates save-time enforcement — off by default, so "flag off → identical behavior" is the default production posture until an admin opts in, and every new run-time call site must preserve `resolve_toolkit_policy()`'s existing "zero table reads when off" short-circuit.
- The "applies without restarting the platform" AC is satisfied for free by the existing `resolve_toolkit_policy()` contract: it reads the DB row fresh (via `_load_record()`, no caching) on every call, gated only by the already-dynamic customer-config flag resolution (`OverrideCache`, per the policy story's research) — this task's new run-time call sites inherit that property automatically as long as they call `resolve_toolkit_policy()` per-turn/per-run rather than caching its result across requests.

---

## 6. Risk Indicators

- **The two existing enforcement functions are the wrong shape for the chat run-time route.** `enforce_toolkit_policy` and `enforce_toolkit_policy_for_tools` both raise `ValidationException` on the first violation and abort entirely. The AC for an assistant run explicitly requires the opposite: drop only the blocked tool, keep the rest of the assistant's tools working, and let the turn proceed. Speculative: this likely means a new filter-shaped function (returning the approved subset, or the subset plus a list of blocked-tool records for the "owner is told" surface) is needed in `toolkit_governance_service.py`, separate from the two raise-shaped functions already there — reusing `_check_entry`'s logic but not its raising callers.
- **No shared choke point across the five/six run-time routes**, mirroring (and arguably exceeding) the save-time story's own "no shared enforcement seam" risk: `ToolkitService.get_tools()`/`get_core_tools()` covers assistant/chat run, skill-contributed toolkits, ad-hoc `ask_virtual_assistant` toolkits, and workflow-assistant-substep runs (via `build_agent_for_workflow`) in one place, but `tool_node.py`'s `_execute_regular_tool()` (workflow tool-step), both sub-paths of `ToolExecutionService.invoke()` (tool invocation API), and `HedgingToolService.instantiate()` (hedging) are each structurally separate and need their own explicit call. Missing one is the AC's own named risk ("Given a save path is expected to enforce the policy... at least one test fails" — no equivalent AC line exists for run-time paths in this story, but the crosspath test file precedent suggests the same discipline is expected).
- **`invoke_tool_with_direct_creds()` never resolves a toolkit at all today.** It goes straight from `tool_name` to `ToolDiscoveryService.find_tool_by_name()` → toolkit instantiation, bypassing `ToolsService.find_toolkit_for_tool` entirely. Any governance check for this sub-path must add its own toolkit resolution (or reuse `find_toolkit_for_tool(strict=True)` independently), since there is no existing call in this path to hook onto.
- **Hedging resolves tools from the raw `toolkit_provider.get_hedgeable_toolkits()` registry, not from `ToolsInfoService`/`ToolkitService`.** This is the same raw registry the toolkit-policy story's own research flagged as *not* the source of truth `ToolkitGovernancePolicy` validates against (`ToolsInfoService.get_tools_info()` is, per `toolkit_governance_service._validate()`'s own docstring) — a governance check placed at `HedgingToolService.instantiate()`/`get_tool_definition()` needs to resolve the hedge tool's *toolkit* identity in a way that is comparable to how the policy's `approved_toolkits` keys are named, which this research did not confirm lines up 1:1 with `get_hedgeable_toolkits()`'s toolkit grouping.
- **"The owner is told which tool was blocked and which policy blocked it" has no obvious response channel for a streaming chat turn.** The closest working precedent, `_forward_mcp_auth_warnings_to_request()`/`MCP_AUTH_WARNINGS_METADATA_KEY` (`toolkit_service.py`), stashes a warning into `request.metadata` for the caller to read back — but this research did not trace how (or whether) that metadata key is actually surfaced to a human-visible place in the streaming NDJSON response or the final `BaseModelResponse`; confirming that end-to-end plumbing is likely needed before assuming this mechanism satisfies the AC as-is.
- **Workflow run-time refusal ("that step is refused with the governing reason") has no existing per-step error-surfacing precedent traced in this pass.** `tool_node.py` raises plain `ValueError`s on failure (e.g., `_execute_mcp_tool`'s "Tool not found" error at line 155); how a workflow step's failure is reported back to whatever is watching the workflow run (UI, API caller) was not researched in this pass and should be confirmed before the spec commits to reusing `ValidationException`/`ExtendedHTTPException` uniformly across both the tool-invocation-API and workflow-step routes.
- **`SmartToolSelector` (agents/smart_tool_selector.py) has no existing test file** (`tests/**/*smart_tool_selector*` found nothing) — if this task's plan touches it directly (rather than relying on it inheriting an already-filtered upstream registry), there is no existing test scaffolding to extend.

---

## 7. Summary for Complexity Assessment

This task touches at least five structurally distinct run-time call chains with no shared choke point today: (1) `ToolkitService.get_tools()`/`get_core_tools()` in `src/codemie/service/tools/toolkit_service.py`, which already covers saved-assistant chat, skill-contributed toolkits (via `_merge_skill_toolkits`), ad-hoc `ask_virtual_assistant` toolkits, and workflow-assistant-substep runs in one place, making it the single highest-leverage insertion point; (2) `src/codemie/workflows/nodes/tool_node.py`'s `_execute_regular_tool()`, the separate workflow-tool-step run-time path; (3) and (4) the two sub-paths inside `ToolExecutionService.invoke()` (`src/codemie/service/tools/tool_execution_service.py`) behind the `/v1/tools/{tool_name}/invoke` router, one of which (`invoke_tool_with_direct_creds`) does not resolve a toolkit at all today; and (5) `HedgingToolService.instantiate()`/`get_tool_definition()`, which reads the raw built-in toolkit registry directly, bypassing every other tool-assembly abstraction in the codebase. Two sibling stories (toolkit-policy definition, save-path enforcement) are already merged on this branch and provide a working, well-tested `resolve_toolkit_policy()` read contract plus a directly reusable `_check_entry`/`find_toolkit_for_tool(strict=True)` foundation — so the policy-resolution piece is solid, but none of it is wired to any run-time route yet.

The core technical novelty is not the policy read (that is done and tested) but the *shape* mismatch this task surfaces: the two existing enforcement functions (`enforce_toolkit_policy`, `enforce_toolkit_policy_for_tools`) both raise-and-abort on first violation, which is the right shape for the tool-invocation-API and workflow-step routes ("the call/step is refused") but the wrong shape for the assistant chat-run route, which needs a filter-and-continue behavior ("that tool is not made available... its approved tools still work") that does not exist anywhere in the codebase yet. A second open question — how a blocked tool is surfaced to the owner ("told which tool was blocked and which policy blocked it") for a route that does not fail outright — has one plausible working precedent (`_forward_mcp_auth_warnings_to_request`'s metadata-forwarding pattern) but its end-to-end visibility to a human was not confirmed in this research pass.

Test coverage for every route this task touches is currently zero specifically for governance (confirmed by repo-wide grep: no test outside the save-path files references any governance function), though each route already has an existing, non-governance test file to extend (`test_toolkit_service.py`, `test_tool_execution_service.py`, `test_tool.py`, `test_assistant.py`, `test_tool_node_context.py`/`test_find_tool_from_config_execution_id.py`, `test_hedging_tool_service.py`), and the sibling save-enforcement story's own `test_toolkit_governance_enforcement_crosspath.py` is a directly reusable structural template (one dedicated sub-test per call site, shared unapproved-tool fixture) for whatever the spec designates as this task's equivalent per-route enforcement points.

---

## 8. External References

None named by the task. The task's own text names the two sibling tasks (`docs/superpowers/tasks/2026-09-23-toolkit-governance-save-enforcement/` and `docs/superpowers/tasks/2026-09-21-toolkit-governance-policy/`) as prior art within this same repository, not as an external source of truth — both were read in full in Section 1/2 above (their `technical-analysis.md` files) and cross-checked directly against the current source (`toolkit_governance_service.py`, `tool_service.py`, the ten save-path call sites, and the `test_toolkit_governance_enforcement_crosspath.py` test file) rather than treated as unverified claims.
