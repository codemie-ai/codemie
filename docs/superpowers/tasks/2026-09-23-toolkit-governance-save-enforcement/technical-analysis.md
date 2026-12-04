# Technical Research

**Task**: toolkit governance assistant skill workflow
**Generated**: 2026-09-23T00:00:00Z
**Research path**: filesystem

---

## 1. Original Context

Story: As a platform administrator, I want every save that stores a toolkit or tool selection to be checked against the approved list, so that an unapproved tool cannot be stored at all, whichever screen, API call or script performed the save.

Background: This is where the toolkit policy becomes real for data that is persisted. A rejection at save time is the cheapest to enforce and the easiest to explain to the person who hit it.

The save surface is wider than assistants alone: skill import and skill attach, assistant version restore and marketplace publish all persist a tool selection without going through the obvious create/update path. A workflow is a special case — it stores the tool without its toolkit, so the check has to resolve which toolkit a named tool belongs to.

Acceptance Criteria:
- Given features:toolkitGovernance is off, when any of the save paths below is exercised, then nothing is checked and every save behaves exactly as it does today.
- Given a toolkit or tool is not approved, when I create or update an assistant that uses it, then the save is rejected and the message names the tool and states that platform policy caused it.
- Given a toolkit or tool is not approved, when I create, update or import a skill that uses it, then the save is rejected with a comparable message.
- Given a skill uses an unapproved tool, when I attach it to one assistant or to several at once, then the attach is rejected with a comparable message.
- Given a workflow step uses an unapproved tool, when I create or update the workflow, then the save is rejected and the message names the tool — even though the workflow stores the tool without its toolkit.
- Given a policy is in effect, when the same unapproved selection is submitted through each save path in turn — assistant create and update, skill create, update and import, skill attach, workflow create and update, assistant version restore and marketplace publish — then every path rejects it and none accepts what another rejects.
- Given a save path is expected to enforce the policy, when its guard is removed, then at least one test fails.
- Given no toolkit policy is set, when I save assistants, skills and workflows, then every save succeeds exactly as it does today.

Out of Scope: Defining or storing the approved list and the feature flag (that is the toolkit-policy story — assume it already exists: a features:toolkitGovernance flag and an approved-toolkits policy store/lookup are already implemented on the branch EPMCDME-15095_toolkit-governance-policy, which is the current branch). Run-time blocking of already-stored selections (that is a separate future story). Deployment-template validation at startup. Any user-facing screen.

This is a follow-on story to EPMCDME-15095 (toolkit governance policy), which already added the policy definition/storage and a PUT/GET router for it, plus catalog validation. This new story needs to find and instrument every save path that persists a toolkit/tool selection: assistant create/update, assistant version restore, skill create/update/import, skill attach (single and bulk), workflow create/update, and marketplace publish.

---

## 2. Codebase Findings

### Existing Implementations

**Toolkit governance foundation (already on this branch, per EPMCDME-15095 commits `307c115`…`11566c4`)**:
- `src/codemie/service/toolkit_governance_service.py` — owns `resolve_toolkit_policy()`, the single contractual read for future save/run-time enforcement. Returns `None` when the flag is off or no row is stored (both mean "everything available"); returns a `ToolkitGovernancePolicy` with `approved_toolkits: list[ToolkitPolicyEntry]` otherwise. The module docstring states explicitly: "This module does not enforce the policy anywhere itself."
- `src/codemie/rest_api/models/toolkit_governance_policy.py` — `ToolkitPolicyEntry(toolkit: str, tools: list[str] | None)` (`tools=None` means every tool of that toolkit is approved), `ToolkitGovernancePolicy(approved_toolkits: list[ToolkitPolicyEntry] = [])`, and the SQLModel table `ToolkitGovernancePolicyRecord`.
- `src/codemie/rest_api/routers/toolkit_governance.py` — PUT/GET `/v1/toolkit-governance/policy`, admin-only, calling `save_policy()`/`get_policy()`.
- `src/codemie/service/customer_config_declarations.py` (`TOOLKIT_GOVERNANCE`, lines 171-182) and `config/customer/customer-config.yaml` (`features:toolkitGovernance`, default `enabled: false`) — the feature flag, read via `customer_config.is_feature_enabled("toolkitGovernance")`.
- `src/codemie/service/activity/activity_models.py` — `ActivityDomain.TOOLKIT_GOVERNANCE` / `ActivityEntityType.TOOLKIT_GOVERNANCE_POLICY` already exist for audit events; no additional activity constants exist yet for a save-time rejection event.

**Save paths this story must instrument** (all confirmed to persist a toolkit/tool selection, none currently call `resolve_toolkit_policy()`):
- `src/codemie/rest_api/routers/assistant.py:730` `create_assistant()` and `:836` `update_assistant()` — persist `request.toolkits` (`list[ToolKitDetails]`, model at `src/codemie/rest_api/models/assistant.py:159`, fields `toolkit: str`, `tools: list[ToolDetails]`) via `Assistant(**request.model_dump(...))` / `repository.update(assistant, request, user)`.
- `src/codemie/service/assistant/assistant_version_service.py` — `create_initial_version()` (line 37), `create_new_version()` (line 82), and `rollback_to_version()` (line 223, the "assistant version restore" path, invoked by the router at `assistant.py:3063` `rollback_assistant_version()`). All three build an `AssistantConfiguration` carrying `toolkits=...` and call `config.save()`; `rollback_to_version()` also writes the target version's toolkits back onto the live `assistant` record via `update_assistant_config_fields()`.
- `src/codemie/service/skill_service.py` — `create_skill()` (line 465, stores `toolkits=request.toolkits`), `update_skill()` (line 602, via `_build_skill_updates()` at line 591 which carries `request.toolkits` through when set), `import_skill()` (line 767, delegates to `create_skill()` but the frontmatter parser `_parse_frontmatter()` at line 670 extracts **only** `name`/`description` — the built `SkillCreateRequest` at line 822 sets no `toolkits`, so today's import path never carries a toolkit/tool selection to check; see Risk Indicators), `attach_skill_to_assistant()` (line 874) and `bulk_attach_skill_to_assistants()` (line 938) — both add `skill_id` to `assistant.skill_ids` without re-reading `skill.toolkits`, i.e. the already-stored toolkit selection on the target skill is what would need re-validating against the current policy at attach time.
- `src/codemie/service/workflow_service.py` — `create_workflow()` (line 132) and `update_workflow()` (line 179), invoked from `src/codemie/rest_api/routers/workflow.py:377` `create_workflow()` and `:443` `update_workflow()`. Workflow tool selections live in `WorkflowConfig.tools: list[WorkflowTool]` (parsed from `yaml_config` by `parse_execution_config()` in `src/codemie/core/workflow_models/workflow_config.py:245`) and in each `WorkflowAssistant.tools` (assistant-shaped sub-steps). A `WorkflowTool` carries `tool: str` (a tool name) with **no toolkit field** — confirming the story's framing that workflow tool selections must be resolved to a toolkit before a policy check is possible.
- `src/codemie/rest_api/routers/assistant.py:1471` `publish_assistant_to_marketplace()` — does not itself change `toolkits` on the primary assistant (only sets `is_global`/`categories`), but delegates sub-assistant publishing to `_publish_sub_assistants()` (line 1714) → `_publish_single_sub_assistant()` (line 1645) → `_apply_sub_assistant_settings()`, which the docstring at line 1482 states processes "toolkits, mcp_servers, categories, is_global" per sub-assistant before `sub_assistant.update(refresh=True)`.

### Architecture and Layers Affected

- **REST API / router layer**: `src/codemie/rest_api/routers/assistant.py`, `skill.py`, `workflow.py` — each save endpoint currently calls only credential/category/MCP validation before persisting.
- **Service layer**: `assistant_service.py`, `assistant/assistant_version_service.py`, `skill_service.py`, `workflow_service.py` — where the persisted objects (`Assistant`, `AssistantConfiguration`, `Skill`, `WorkflowConfig`) are constructed and saved.
- **Tool resolution layer**: `src/codemie/service/tools/tool_service.py` (`ToolsService.find_toolkit_for_tool(user, tool_name)`, line 157) and `src/codemie/service/tools/tools_info_service.py` (`ToolsInfoService.get_tools_info()`, already used by `toolkit_governance_service._validate()` as the toolkit/tool catalog) — the two existing lookups a workflow-tool-to-toolkit resolution and a save-time governance check would both depend on.
- **Governance service** (new call surface, existing module): `toolkit_governance_service.resolve_toolkit_policy()` is the one designed hook; no other module reads it yet.

### Integration Points

- `resolve_toolkit_policy()` reads `customer_config.is_feature_enabled("toolkitGovernance")` (feature flag) and `ToolkitGovernancePolicyRecord` (DB row) — both already implemented, in scope only to *read*, per the story's "Out of Scope" note.
- `ToolsService.find_toolkit_for_tool(user, tool_name)` — already used by `src/codemie/workflows/validation/resources.py` (lines 358, 394) and `src/codemie/workflows/config_resources_validation.py` (line 191, inside `_is_tool_available()`) to resolve a workflow tool name to its toolkit dict for *availability* validation (raises `ValueError` if the tool does not exist anywhere). This is the exact mechanism the story references for resolving "which toolkit a named tool belongs to" for workflows.
- `validate_workflow_config_resources_availability()` (`src/codemie/workflows/config_resources_validation.py:254`) is invoked from `WorkflowExecutor.validate_workflow()` (`src/codemie/workflows/workflow.py:277`), which both `create_workflow` and `update_workflow` routers call before persisting — this is the existing save-time validation seam for workflows.
- `MCPAccessControlService.validate_on_save(mcp_servers)` (`src/codemie/service/mcp/access_control.py:97`) is the closest existing precedent for a cross-cutting save-time policy check: it is called independently from `assistant.py` (`create_assistant`/`update_assistant`, via `sanitize_for_save`), `skill_service.py` (`create_skill`/`update_skill`, via `sanitize_for_save`), and `workflow.py` router (`create_workflow`/`update_workflow`, via `_collect_workflow_mcp_servers`). It raises `ValidationException` (a `ValueError` subclass) rather than `ExtendedHTTPException`; `toolkit_governance_service._validate()` currently raises `ExtendedHTTPException(code=400, ...)` instead — the two existing precedents disagree on exception type for a save-time 400.

### Patterns and Conventions

- **Feature-flag gate before any DB read**: `resolve_toolkit_policy()` checks `customer_config.is_feature_enabled(...)` first and returns `None` (zero table reads) when off — matches the "nothing is checked... every save behaves exactly as it does today" AC when the flag is off.
- **Validate-before-persist**: `toolkit_governance_service.save_policy()` and `MCPAccessControlService.validate_on_save()` both validate entirely before any write, so a reject leaves the stored record untouched — same shape the AC implies for reject-at-save.
- **Independent call-site guards, no shared decorator**: MCP validation is called separately at each of the 3+ save paths rather than through one shared decorator/dependency — each router/service method invokes `MCPAccessControlService` directly. The same shape is the likely template for toolkit governance, given the codebase has no generic "pre-save policy hook" abstraction across `Assistant`/`Skill`/`WorkflowConfig`.
- **Catalog validated via `ToolsInfoService.get_tools_info(user=actor)`**: this is the same catalog the UI/assistant tool picker and `toolkit_governance_service._validate()` already use — the natural source of "known toolkits/tools" for any new save-time check.
- **`Seam Tests for Policy Helpers`** (`.ai-run/guides/testing/testing-patterns.md`): explicitly calls out that a shared helper needs one test *per call site* asserting the boundary is enforced there, not just a unit test of the helper in isolation — directly matches the AC "Given a save path is expected to enforce the policy, when its guard is removed, then at least one test fails."

---

## 3. Documentation Findings

### Guides and Architecture Docs

- `.ai-run/guides/development/error-handling.md` — mandates `ValidationException`/`ExtendedHTTPException` (not bare `Exception`) for user-facing errors, and that error messages "describe the failure that actually happened" (branch per failure mode, don't interpolate absent values). Both existing precedents (`ValidationException` for MCP, `ExtendedHTTPException` for the governance policy write itself) are registered exception types per `src/codemie/rest_api/main.py:804`.
- `.ai-run/guides/architecture/service-layer-patterns.md` — orchestration belongs in feature-scoped services (`assistant_service.py`, `workflow_service.py`, `skill_service.py`), not routers; the story's save paths already follow this split.
- `.ai-run/guides/testing/testing-patterns.md` — "Seam Tests for Policy Helpers" section (quoted above) is the closest documented guidance to the "guard removed → test fails" AC.
- `.ai-run/guides/data/database-patterns.md`, `repository-patterns.md` — not read in depth; relevant only if persistence shape changes, which this story does not require (no new schema).

### Architectural Decisions

- `toolkit_governance_service.py` module docstring and `resolve_toolkit_policy()` docstring (commit `9d84a73`) are the closest thing to a recorded decision: they define the *contract* future save/run-time enforcement must use — `None` = no opinion, non-`None` policy with `approved_toolkits=[]` = allow-all, non-empty list = restrict to exactly that list (commit `11566c4` "Document empty approved_toolkits as allow-all, not deny-all").
- No ADR or guide addresses *how* a save-path check should be wired in (decorator vs. per-call-site guard vs. dependency injection); this is left to the implementing story, consistent with the existing MCP precedent of per-call-site guards.

### Derived Conventions

- Error responses for save-time rejection should name the offending toolkit/tool and the reason (matching `error-handling.md`'s "Accurate Error Details" and the AC's "names the tool and states that platform policy caused it") — `toolkit_governance_service._validate()`'s existing `Unknown toolkit` / `Unknown tool for toolkit` messages are a directly reusable message shape/precedent.
- Feature-flag-gated checks return early with zero side effects when off, matching `resolve_toolkit_policy()`'s own "flag off → `None`, zero table reads" contract.

---

## 4. Testing Landscape

### Existing Coverage

- `tests/codemie/service/test_toolkit_governance_service.py` — covers `resolve_toolkit_policy()` (flag off / no row / empty row / stale non-empty list) and `save_policy()` validation (duplicate/unknown toolkit/tool), all via `@patch` on `customer_config`, `_load_record`, `_persist`, `_audit`, `ToolsInfoService`. No test in this file exercises any save path outside the policy router itself — confirms the module's own claim that "no save/run-time enforcement reads this policy yet."
- `tests/codemie/rest_api/models/test_toolkit_governance_policy.py`, `tests/codemie/rest_api/routers/test_toolkit_governance_router.py` — cover the model/router only.
- Assistant save-path tests exist at `tests/codemie/rest_api/routers/test_assistant.py`, `test_assistant_marketplace.py`, `test_assistant_mcp_tools.py`, `test_assistant_plugin_tools.py`, and service-level tests under `tests/codemie/service/test_assistant_service_*.py` and `tests/codemie/service/assistant/test_assistant_version_service*.py` (including `test_assistant_version_service_critical.py`, likely the closest analog for a rollback/restore test).
- Skill save-path tests exist at `tests/codemie/service/test_skill_service.py` and `tests/codemie/rest_api/routers/test_skill_router.py` — not read in full, but these are the natural homes for create/update/import/attach coverage.
- Workflow save-path tests exist at `tests/codemie/service/test_workflow_service.py` and `tests/codemie/rest_api/routers/test_workflow.py`, `test_workflow_marketplace_router.py`.

### Testing Framework and Patterns

- pytest with `unittest.mock.patch`/`MagicMock`, module-level `@patch("codemie.service.toolkit_governance_service.X")` targeting the exact import path used inside the module under test (not the origin module) — see every test in `test_toolkit_governance_service.py`.
- Tests construct minimal fixture objects directly (`ToolkitGovernancePolicyRecord(...)`, `SimpleNamespace`) rather than a shared factory for this domain.

### Coverage Gaps

- No test anywhere currently asserts that a toolkit/tool policy is enforced at any of the seven named save paths (assistant create/update, assistant version restore, skill create/update/import, skill attach single/bulk, workflow create/update, marketplace publish) — this entire surface is greenfield for this story.
- `import_skill()`'s current frontmatter parser (`_parse_frontmatter`, `skill_service.py:670`) extracts only `name`/`description`; there is no existing test (or code path) exercising a toolkit/tool selection arriving via import, which the AC nonetheless requires be checked.
- No test exists for `_publish_single_sub_assistant()` / `_apply_sub_assistant_settings()` applying an unapproved toolkit during marketplace publish.

---

## 5. Configuration and Environment

### Environment Variables

- No new environment variables. `features:toolkitGovernance` is read through `customer_config.is_feature_enabled("toolkitGovernance")`, which resolves from `config/customer/customer-config.yaml` (`- id: "features:toolkitGovernance"` / `enabled: false`, lines 149-151) with a dynamic-config override key derivable via `build_key()` in `customer_config_declarations.py` (`CUSTOMER_CONFIG__FEATURES__TOOLKIT_GOVERNANCE`), same mechanism as `features:webSearch` and `features:schedulersView`.

### Configuration Files

- `config/customer/customer-config.yaml` — declares the flag default (already present, off).
- `src/codemie/service/customer_config_declarations.py` — `TOOLKIT_GOVERNANCE` `SettingDeclaration` (already present, lines 171-182), registered in `DECLARATIONS`.

### Feature Flags and Deployment Concerns

- `features:toolkitGovernance` is the single flag gating all enforcement; default off means the AC "flag off → nothing is checked" is the default production behavior until an admin opts in.
- No Dockerfile, deploy-template, or CI reference to `toolkitGovernance` found — consistent with "Deployment-template validation at startup" being explicitly out of scope.

---

## 6. Risk Indicators

- **Seven distinct save paths, no shared enforcement seam**: `MCPAccessControlService.validate_on_save()` is called independently at each of its ~3 save sites rather than through one shared hook; toolkit governance has more save paths (assistant create/update, version restore/rollback, skill create/update/import, skill attach single+bulk, workflow create/update, marketplace publish/sub-assistant publish) with no existing common choke point. Speculative: missing a call site is the dominant risk this story's own AC anticipates ("Given a save path is expected to enforce the policy, when its guard is removed, then at least one test fails").
- **Workflow tool-to-toolkit resolution has no policy hook yet**: `ToolsService.find_toolkit_for_tool(user, tool_name)` exists and is already used for *availability* validation in `config_resources_validation.py`, but nothing there currently consults `resolve_toolkit_policy()`. Speculative: resolving a workflow tool's toolkit will need to happen inside or alongside the existing `_is_tool_available`/`validate_workflow_config_resources_availability` flow, and must also cover `WorkflowAssistant.tools` (per-assistant-step tools inside a workflow), not only top-level `WorkflowConfig.tools`.
- **`import_skill()` does not currently carry a toolkit/tool selection at all**: the frontmatter parser only extracts `name`/`description`; the AC requires import to be checked, but there is nothing in the current code path for a governance check to inspect unless import's scope is later widened, or unless the check is meant to apply if/when toolkits do arrive via import content. This is a functional gap between the AC's wording and the current import implementation, not something this research can resolve — flagged for the spec stage.
- **Skill attach re-validates already-stored data, not new input**: `attach_skill_to_assistant()`/`bulk_attach_skill_to_assistants()` don't touch `skill.toolkits` — the AC's "attach is rejected" implies re-checking the skill's already-persisted toolkit selection against the *current* policy at attach time, which is a different shape of check (read stored data, not validate incoming request) than every other save path in this story.
- **Two disagreeing exception conventions in directly relevant precedent code**: `MCPAccessControlService.validate_on_save()` raises `ValidationException` (a `ValueError`), while `toolkit_governance_service._validate()` (in the very policy this story consumes) raises `ExtendedHTTPException(code=400, ...)`. Picking one, and matching how each of the 7+ call sites already surfaces a 400 today, needs to be resolved by the spec/plan stage rather than assumed.
- **Marketplace publish's sub-assistant path applies settings including toolkits via `_apply_sub_assistant_settings()`** (`assistant.py`, referenced from `_publish_single_sub_assistant`, line 1645) — not fully read line-by-line in this research; its exact toolkit-mutation shape should be confirmed before the spec commits to a specific injection point.
- **No test currently exercises any of these 7 save paths against a toolkit policy** — full coverage gap, consistent with the story being greenfield enforcement work on top of a policy-definition story.

---

## 7. Summary for Complexity Assessment

This story touches the REST API and service layers across three feature domains — assistants (`assistant.py` router + `assistant_service.py` + `assistant/assistant_version_service.py`), skills (`skill.py` router + `skill_service.py`), and workflows (`workflow.py` router + `workflow_service.py` + the existing workflow validation pipeline in `workflows/config_resources_validation.py`/`workflows/validation/resources.py`) — plus the marketplace sub-assistant publish path. Seven-plus distinct save call sites must each gain a policy check: assistant create/update, assistant version restore (rollback), skill create/update/import, skill attach (single and bulk), workflow create/update, and marketplace publish (including per-sub-assistant settings). The one already-built dependency, `toolkit_governance_service.resolve_toolkit_policy()`, is a clean, already-tested read contract, so this story is enforcement wiring rather than new policy-storage design — but the wiring surface is wide and heterogeneous: assistants/skills carry `toolkit + tools` pairs directly, while workflows carry only a tool name and require the existing `ToolsService.find_toolkit_for_tool()` resolution, and skill attach must re-check an already-stored selection rather than new input.

Technical novelty is low for the core check (the same `ToolsInfoService.get_tools_info()`-backed catalog and `ExtendedHTTPException`/`ValidationException` shapes already exist in this codebase, in the very policy module and its MCP-governance precedent), but integration breadth is the main driver of size: no shared "pre-save policy hook" abstraction exists today, so each of the ~7 save paths needs its own call and its own test, matching the guide's documented "Seam Tests for Policy Helpers" requirement and the story's own AC that removing any one guard must fail a test. Two precedent modules disagree on exception type (`ValidationException` vs `ExtendedHTTPException`), which the spec needs to resolve explicitly rather than inherit inconsistently per call site.

Test coverage for this specific surface is currently zero — `test_toolkit_governance_service.py` covers only the policy CRUD, not any consumer — so every one of the AC's acceptance scenarios needs new tests, and the existing save-path test files (`test_assistant.py`, `test_skill_service.py`, `test_workflow_service.py`, `test_assistant_version_service_critical.py`, etc.) are the natural homes for them. The clearest open risk for planning is the mismatch between the AC's expectation that skill *import* be checked and the current importer not parsing any toolkit/tool data from the imported file at all — this needs spec-level resolution rather than assumption.

---

## 8. External References

None named by the task. The task references the toolkit-policy story (EPMCDME-15095) and its branch (the current branch, `EPMCDME-15095_toolkit-governance-policy`) as prior work to build on, not as an external document — this was researched directly via `git log`/`git show` on the current repository's commit history (commits `307c115` through `11566c4`) and by reading the resulting source files (`src/codemie/service/toolkit_governance_service.py`, `src/codemie/rest_api/models/toolkit_governance_policy.py`, `src/codemie/rest_api/routers/toolkit_governance.py`, `src/codemie/service/customer_config_declarations.py`), all cited in Section 2 above.
