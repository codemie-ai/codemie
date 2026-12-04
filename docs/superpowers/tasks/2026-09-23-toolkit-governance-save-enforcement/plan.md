# Toolkit Governance — Save-Time Enforcement Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Reject any assistant, skill, or workflow save that persists a toolkit/tool the governance policy does not approve, at every one of the ten save paths that store a toolkit/tool selection.

> **Amendment (post-plan, reflects current staged state):** the feature flag gating this
> policy was later renamed from `features:toolkitGovernance` to `features:toolkitManagement`
> (flag id, declared label, and the policy router's path/tag only — see
> `docs/superpowers/tasks/2026-09-21-toolkit-governance-policy/plan.md`'s own amendment).
> Nothing in this plan is affected: every task here calls `resolve_toolkit_policy()`, which
> reads the flag internally, rather than naming the flag id directly.

**Architecture:** Two new functions in `toolkit_governance_service.py` — `enforce_toolkit_policy()` (toolkit+tools shape) and `enforce_toolkit_policy_for_tools()` (workflow tool-name shape, resolved via `ToolsService.find_toolkit_for_tool`) — both built on `resolve_toolkit_policy()`. Each save site calls the appropriate one directly, independently, mirroring `MCPAccessControlService.validate_on_save()`. No decorator, no shared hook.

**Tech Stack:** Python, FastAPI, SQLModel, pytest + `unittest.mock`.

**Spec:** `docs/superpowers/tasks/2026-09-23-toolkit-governance-save-enforcement/spec.md`

**Commit per task using the repository's existing convention.**

## Global Constraints

- Flag off, or no policy row → zero behavior change, zero extra table reads beyond `resolve_toolkit_policy()`'s own short-circuit.
- Both new functions raise `ValidationException` (`codemie.core.exceptions`), not `ExtendedHTTPException`.
- Rejection message: `"Toolkit '{toolkit}' is not approved by platform policy."` / `"Tool '{tool}' in toolkit '{toolkit}' is not approved by platform policy."`
- Every save-site check runs before the write it guards, so a reject leaves storage untouched.
- No decorator/DI hook; no change to policy storage, the flag, deployment-template validation, or any UI.
- `import_skill()` gains exactly one new optional frontmatter field (`toolkits`) — nothing else widens.

## Review Focus

- A policy entry with `tools=None` (allow-all for that toolkit) must not reject any tool inside it — only an unlisted toolkit or an unlisted tool under a restricted entry rejects.
- `request.toolkits` empty/`None` on assistant or skill create/update must skip the check entirely (nothing to violate), not raise.
- A workflow tool name that resolves to no toolkit (`ToolsService.find_toolkit_for_tool` raises `ValueError`) must not crash `enforce_toolkit_policy_for_tools` — it's existing availability validation's concern, not this story's.
- Skill attach (single or bulk) of a skill with `toolkits=None`/`[]` must succeed — there is nothing stored to violate.
- Marketplace publish with `settings=None` or `settings.toolkits=None` must run no check and leave the sub-assistant's existing toolkits untouched.

---

### Task 1: Enforcement functions in `toolkit_governance_service.py`

**Files:**
- Modify: `src/codemie/service/toolkit_governance_service.py` (add after `resolve_toolkit_policy()`, ~line 71)
- Test: `tests/codemie/service/test_toolkit_governance_service.py`

**Interfaces:**
- Produces: `enforce_toolkit_policy(toolkits: list[ToolKitDetails], user: User) -> None`, `enforce_toolkit_policy_for_tools(tool_names: list[str], user: User) -> None`. Both call `resolve_toolkit_policy()` (no args) first and return immediately when it is `None` or `approved_toolkits` is empty.

Test-first: yes — a non-empty policy restricting `Git` to `{git_read_file}` rejects `enforce_toolkit_policy([ToolKitDetails(toolkit="Git", tools=[ToolDetails(name="git_clone")])], user)` with `ValidationException` naming `git_clone` and `Git`.

- [ ] **Step 1: Write failing tests** in `test_toolkit_governance_service.py`: (a) flag-off/no-policy → both functions no-op (mock `resolve_toolkit_policy` to return `None`, assert no exception and, for the `_for_tools` variant, that `ToolsService` is never touched); (b) unapproved toolkit rejects; (c) approved toolkit with `tools=None` (allow-all) does not reject any tool name under it; (d) unapproved tool under a restricted entry rejects; (e) `enforce_toolkit_policy_for_tools` resolves a name via a patched `ToolsService.find_toolkit_for_tool` and delegates to the same approved-map check; (f) a name where `find_toolkit_for_tool` raises `ValueError` is skipped without raising; (g) `enforce_toolkit_policy([], user)` under a restrictive non-empty policy does not raise — an empty toolkits list has nothing to violate.
- [ ] **Step 2: Run** `pytest tests/codemie/service/test_toolkit_governance_service.py -v` — confirm the new tests fail (function not defined).
- [ ] **Step 3: Implement**, inserting after `resolve_toolkit_policy()`:

```python
def _check_entry(toolkit: str, tool: str | None, approved: dict[str, list[str] | None]) -> None:
    if toolkit not in approved:
        raise ValidationException(f"Toolkit '{toolkit}' is not approved by platform policy.")
    allowed_tools = approved[toolkit]
    if tool is not None and allowed_tools is not None and tool not in allowed_tools:
        raise ValidationException(f"Tool '{tool}' in toolkit '{toolkit}' is not approved by platform policy.")


def enforce_toolkit_policy(toolkits: list[ToolKitDetails], user: User) -> None:
    policy = resolve_toolkit_policy()
    if policy is None or not policy.approved_toolkits:
        return
    approved = {entry.toolkit: entry.tools for entry in policy.approved_toolkits}
    for item in toolkits:
        if not item.tools:
            _check_entry(item.toolkit, None, approved)
        for tool in item.tools:
            _check_entry(item.toolkit, tool.name, approved)


def enforce_toolkit_policy_for_tools(tool_names: list[str], user: User) -> None:
    policy = resolve_toolkit_policy()
    if policy is None or not policy.approved_toolkits:
        return
    from codemie.service.tools.tool_service import ToolsService

    approved = {entry.toolkit: entry.tools for entry in policy.approved_toolkits}
    for tool_name in tool_names:
        try:
            toolkit_info = ToolsService.find_toolkit_for_tool(user, tool_name)
        except ValueError:
            continue
        _check_entry(toolkit_info["toolkit"], tool_name, approved)
```

  Add `from codemie.core.exceptions import ValidationException` and `from codemie.rest_api.models.assistant import ToolKitDetails` to the existing import block (module already has `from __future__ import annotations`, so the `ToolKitDetails` import is annotation-only — verify no import cycle when run).
- [ ] **Step 4: Run** the same test command — confirm all pass.
- [ ] **Step 5: Commit.**

---

### Task 2: Wire assistant create/update

**Files:**
- Modify: `src/codemie/rest_api/routers/assistant.py:730-747` (`create_assistant`), `:836-887` (`update_assistant`)
- Test: `tests/codemie/rest_api/routers/test_assistant.py`

**Interfaces:** Consumes `enforce_toolkit_policy` from Task 1.

Test-first: yes — with `enforce_toolkit_policy` patched to raise `ValidationException`, `create_assistant(request, user)` propagates it and `Assistant(...)`/`.save()` is never reached.

- [ ] **Step 1:** Add failing tests in `test_assistant.py`: call `create_assistant`/`update_assistant` directly (mirroring the existing router-unit-test style, mocking `project_access_check`, `_validate_integrations_or_response`/`_validate_assistant_integrations`, `MCPAccessControlService.sanitize_for_save`, `Assistant`/`repository.update`) with `enforce_toolkit_policy` patched to raise; assert the exception propagates and the persistence call was never made. Add a second test per function with `enforce_toolkit_policy` unpatched but `resolve_toolkit_policy` mocked to return `None`, asserting the save proceeds unchanged.
- [ ] **Step 2:** Run `pytest tests/codemie/rest_api/routers/test_assistant.py -v` — confirm failures.
- [ ] **Step 3:** In `create_assistant()`, call `enforce_toolkit_policy(request.toolkits or [], user)` immediately before line 745 (`Assistant(**request.model_dump(...))`). In `update_assistant()`, call `enforce_toolkit_policy(request.toolkits or [], user)` immediately before line 887 (`repository.update(assistant, request, user)`) — `request.toolkits` is the full replacement list the PUT body carries, so this is already the "final state" check. Import `enforce_toolkit_policy` from `codemie.service.toolkit_governance_service`.
- [ ] **Step 4:** Run the same command — confirm passes.
- [ ] **Step 5:** Commit.

---

### Task 3: Wire assistant version rollback

**Files:**
- Modify: `src/codemie/service/assistant/assistant_version_service.py` (`rollback_to_version`, ~line 223-298)
- Test: `tests/codemie/service/assistant/test_assistant_version_service_critical.py`

**Interfaces:** Consumes `enforce_toolkit_policy` from Task 1.

Test-first: yes — `rollback_to_version` on a target version whose stored `toolkits` are unapproved raises `ValidationException` before `new_config.save()` is called.

- [ ] **Step 1:** Add a failing test patching `enforce_toolkit_policy` to raise, asserting `new_config.save` (mock `AssistantConfiguration.save`) is never invoked.
- [ ] **Step 2:** Run `pytest tests/codemie/service/assistant/test_assistant_version_service_critical.py -v` — confirm failure.
- [ ] **Step 3:** Call `enforce_toolkit_policy(target_config.toolkits or [], user)` right before line 298 (`new_config.save()`), after `target_config` is fetched (line 260) — checking the version being restored to, not the current live state.
- [ ] **Step 4:** Run — confirm pass.
- [ ] **Step 5:** Commit.

---

### Task 4: Wire skill create/update, extend import frontmatter parsing

**Files:**
- Modify: `src/codemie/service/skill_service.py` — `create_skill()` (:465-508), `update_skill()`/`_build_skill_updates()` (:577-599, :601+), `FrontmatterResult` (:67-72), `_parse_frontmatter()` (:670-727), `import_skill()` (:766-831)
- Test: `tests/codemie/service/test_skill_service.py`

**Interfaces:** Consumes `enforce_toolkit_policy` from Task 1. Produces: `FrontmatterResult` gains a fourth field `toolkits: list[ToolKitDetails] | None = None`.

Test-first: yes — `create_skill(request, user)` with an unapproved `request.toolkits` raises `ValidationException` before `SkillRepository.create(skill_data)` is called.

- [ ] **Step 1:** Add failing tests: (a) `create_skill` rejects when `enforce_toolkit_policy` raises, `SkillRepository.create` never called; (b) `create_skill` with `resolve_toolkit_policy` mocked to return `None` persists unchanged (flag-off/no-policy coverage for the skill domain); (c) `update_skill` rejects the same way when the update sets `toolkits`, and is a no-op check when it doesn't (`"toolkits" not in updates`); (d) `_parse_frontmatter` on content with a `toolkits:` YAML block returns it on `FrontmatterResult.toolkits`; on content without one, returns `None` (existing behavior unchanged); (e) `import_skill` on a file whose frontmatter has an unapproved `toolkits` entry raises `ValidationException` (via the `create_skill` it calls).
- [ ] **Step 2:** Run `pytest tests/codemie/service/test_skill_service.py -v` — confirm failures.
- [ ] **Step 3:** In `create_skill()`, call `enforce_toolkit_policy(request.toolkits or [], user)` before line 508 (`SkillRepository.create(skill_data)`). In `update_skill()`, after `_build_skill_updates()` builds `updates`, call `enforce_toolkit_policy(updates["toolkits"], user)` only when `"toolkits" in updates`, before the update persists. Add `toolkits: list[ToolKitDetails] | None = None` to `FrontmatterResult`; in `_parse_frontmatter()`, read `metadata.get("toolkits")` and parse it into `list[ToolKitDetails]` when present (`None` when absent, matching today's `name`/`description` extraction shape), and return it as the new `FrontmatterResult` field. In `import_skill()`, pass `toolkits=result.toolkits` into the `SkillCreateRequest` built at line 822 — `create_skill()`'s own check then covers import.
- [ ] **Step 4:** Run — confirm pass.
- [ ] **Step 5:** Commit.

---

### Task 5: Wire skill attach (single + bulk)

**Files:**
- Modify: `src/codemie/service/skill_service.py` — `attach_skill_to_assistant()` (:874-935), `bulk_attach_skill_to_assistants()` (:937+)
- Test: `tests/codemie/service/test_skill_service.py`

**Interfaces:** Consumes `enforce_toolkit_policy` from Task 1.

Test-first: yes — `attach_skill_to_assistant` on a skill whose **stored** `toolkits` are unapproved raises before `assistant.skill_ids` is mutated, even though the attach request itself carries no toolkit data.

- [ ] **Step 1:** Add failing tests for both functions: patch `enforce_toolkit_policy` to raise, assert `assistant.update`/no attach happens; and a passing case where the skill's `toolkits` is `None`/`[]` (no check violation, attach proceeds).
- [ ] **Step 2:** Run `pytest tests/codemie/service/test_skill_service.py -v` — confirm failures.
- [ ] **Step 3:** In `attach_skill_to_assistant()`, after the skill is fetched and access-checked (~line 916), call `enforce_toolkit_policy(skill.toolkits or [], user)` before line 922 mutates `assistant.skill_ids`. In `bulk_attach_skill_to_assistants()`, call `enforce_toolkit_policy(skill.toolkits or [], user)` once, right after the shared skill fetch/access check (~line 969), before the per-assistant attach loop — the same skill is checked once, not per target.
- [ ] **Step 4:** Run — confirm pass.
- [ ] **Step 5:** Commit.

---

### Task 6: Wire workflow create/update

**Files:**
- Modify: `src/codemie/service/workflow_service.py` — `create_workflow()` (:132-163), `update_workflow()`/`_update_workflow_values()` (:179-186, :757-782)
- Test: `tests/codemie/service/test_workflow_service.py`

**Interfaces:** Consumes `enforce_toolkit_policy_for_tools` from Task 1. Helper: collect names via `[t.tool for t in (workflow_config.tools or [])] + [t.name for a in (workflow_config.assistants or []) for t in (a.tools or [])]` (`WorkflowTool.tool`, `WorkflowAssistantTool.name` — different attribute names, both string tool names).

Test-first: yes — `create_workflow(workflow_config, user)` with an unapproved tool in `workflow_config.tools` raises `ValidationException` before `workflow_config.save()`; same for an unapproved tool nested in a `WorkflowAssistant.tools` step.

- [ ] **Step 1:** Add failing tests: (a) create rejects on a top-level `WorkflowTool` violation; (b) create rejects on a per-step `WorkflowAssistant.tools` violation; (c) update rejects the same way using the final `stored_config` state after field updates apply; (d) flag-off/no-policy leaves both unchanged.
- [ ] **Step 2:** Run `pytest tests/codemie/service/test_workflow_service.py -v` — confirm failures.
- [ ] **Step 3:** In `create_workflow()`, build the combined tool-name list per the Interfaces helper and call `enforce_toolkit_policy_for_tools(names, user)` before line 139 (`workflow_config.save(refresh=True)`). In `_update_workflow_values()`, after all field assignment (including the conditional `stored_config.parse_execution_config()` at line 774) and before its caller's persistence completes, build the same list from `stored_config` and call `enforce_toolkit_policy_for_tools(names, user)` — this checks the final merged state, not just the delta, matching the assistant/skill update rule.
- [ ] **Step 4:** Run — confirm pass.
- [ ] **Step 5:** Commit.

---

### Task 7: Wire marketplace sub-assistant publish

**Files:**
- Modify: `src/codemie/rest_api/routers/assistant.py` — `_apply_sub_assistant_settings()` (:1610-1642), `_publish_single_sub_assistant()` (:1645-1670, its one call site)
- Test: `tests/codemie/rest_api/routers/test_assistant_marketplace.py`

**Interfaces:** Consumes `enforce_toolkit_policy` from Task 1. Produces: `_apply_sub_assistant_settings(sub_assistant: Assistant, settings: Optional[SubAssistantPublishSettings], user: User) -> bool` (adds the `user` parameter).

Test-first: yes — publishing with `settings.toolkits` set to an unapproved selection raises `ValidationException` before `sub_assistant.toolkits` is assigned, and `sub_assistant.update()` is never called.

- [ ] **Step 1:** Add a failing test calling `_apply_sub_assistant_settings(sub_assistant, settings, user)` directly with `enforce_toolkit_policy` patched to raise; assert `sub_assistant.toolkits` is unchanged. Add a passing case with `settings=None` and one with `settings.toolkits=None` — both must skip the check entirely (patch `enforce_toolkit_policy` and assert it is never called).
- [ ] **Step 2:** Run `pytest tests/codemie/rest_api/routers/test_assistant_marketplace.py -v` — confirm failures.
- [ ] **Step 3:** Add `user: User` as a third parameter to `_apply_sub_assistant_settings`; at line 1630, before `sub_assistant.toolkits = settings.toolkits`, call `enforce_toolkit_policy(settings.toolkits, user)` only inside the existing `if settings.toolkits is not None:` branch. Update the one call site at line 1670 to `_apply_sub_assistant_settings(sub_assistant, settings, user)` (`user` is already in scope in `_publish_single_sub_assistant`).
- [ ] **Step 4:** Run — confirm pass.
- [ ] **Step 5:** Commit.

---

### Task 8: Cross-path enforcement test

**Files:**
- Test: `tests/codemie/service/test_toolkit_governance_enforcement_crosspath.py` (new)

**Interfaces:** Consumes the wiring from Tasks 2-7 — no production code changes.

Test-first: yes — this task *is* the test: submitting the same unapproved toolkit/tool selection through all ten call sites (assistant create, assistant update, assistant rollback, skill create, skill update, skill attach single, skill attach bulk, workflow create, workflow update, marketplace sub-assistant publish) rejects it at every one, with a policy fixture patched once and reused; the test is written to fail if any single call site's guard is removed.

- [ ] **Step 1:** Write the test module: one shared `resolve_toolkit_policy`-returning fixture (approved: `Git` with `tools=["git_read_file"]` only), one shared unapproved payload (`toolkit="Git", tool="git_clone"`), and ten sub-tests/parametrized cases — one per call site — each invoking that site's function directly with the minimal mocks Tasks 2-7's own tests already established, asserting `ValidationException` in every case.
- [ ] **Step 2:** Run `pytest tests/codemie/service/test_toolkit_governance_enforcement_crosspath.py -v` — all ten cases pass against the already-wired code from Tasks 2-7 (no implementation step needed here; if any case fails, its owning task's wiring is incomplete — fix there, not here).
- [ ] **Step 3:** Commit.
