# Spec: Toolkit Governance — Save-Time Enforcement

## Problem

`toolkit_governance_service.resolve_toolkit_policy()` already defines and stores the approved-toolkit
policy (prior story, this branch), but nothing reads it at save time. Any assistant, skill, or
workflow save can still persist a toolkit/tool the policy forbids. This story wires enforcement into
every save path that persists a toolkit or tool selection, so an unapproved selection is rejected
before it reaches storage.

## Approach

Add two small enforcement functions to `toolkit_governance_service.py` and call one of them at each
save site, mirroring the existing `MCPAccessControlService.validate_on_save()` pattern: independent,
explicit calls at each call site (no decorator, no dependency-injection hook), because that is the
established shape for cross-cutting save-time policy checks in this codebase and keeps each call site
individually testable — which is what the "remove a guard, a test fails" AC requires.

### Shared enforcement contract

- `enforce_toolkit_policy(toolkits: list[ToolKitDetails], user: User) -> None` — the core check, for
  the assistant/skill shape (`toolkit: str` + `tools: list[ToolDetails]`).
  - Calls `resolve_toolkit_policy(user)`. `None` (flag off, or no policy row) → return immediately,
    zero further work — this is what satisfies "flag off / no policy set → behaves exactly as today."
  - Empty `approved_toolkits` on a non-`None` policy → allow-all (existing documented convention) →
    return.
  - Otherwise, for each entry in `toolkits`: if its `toolkit` name is not a key in the policy's
    approved-toolkit map, raise. If the matching policy entry's `tools` is not `None` (a tool
    subset), and any tool name in the request is absent from that subset, raise.
- `enforce_toolkit_policy_for_tools(tool_names: list[str], user: User) -> None` — the workflow
  adapter. Calls `resolve_toolkit_policy(user)` first and returns immediately on `None`/allow-all,
  same as above, *before* doing any tool-to-toolkit resolution (so flag-off costs nothing extra).
  Otherwise resolves each name via `ToolsService.find_toolkit_for_tool(user, tool_name)` and delegates
  the resolved `(toolkit, tool)` pairs to the same approved-map check `enforce_toolkit_policy` uses.
  A tool name that resolves to no toolkit is not this function's concern (existing availability
  validation already rejects unknown tools elsewhere).

Both raise `ValidationException` (from `codemie.core.exceptions`), matching
`MCPAccessControlService.validate_on_save()` — the precedent already called at the same save sites —
rather than `ExtendedHTTPException`, which stays reserved for the governance policy's own CRUD router.
Message shape, reusing `_validate()`'s existing wording:
`"Toolkit '{toolkit}' is not approved by platform policy."` /
`"Tool '{tool}' in toolkit '{toolkit}' is not approved by platform policy."`

### Call sites

| Site | Payload checked | Notes |
|---|---|---|
| `assistant.py` `create_assistant()` | `request.toolkits` | Before `Assistant(**request.model_dump())` persists. |
| `assistant.py` `update_assistant()` | resulting `toolkits` to be persisted | Check the final list being saved, not just the delta, so a partial update can't smuggle in an unapproved entry left over from a prior save. |
| `assistant_version_service.py` `rollback_to_version()` | target version's stored `toolkits` | The only version-service site needing its own call — `create_initial_version()`/`create_new_version()` receive an already-checked payload from create/update and need no separate call. |
| `skill_service.py` `create_skill()` | `request.toolkits` | Also covers `import_skill()`, which delegates here (see below) — no separate import check. |
| `skill_service.py` `update_skill()` | resulting `toolkits`: the update's, or the skill's stored ones when the update omits them | Same "final state" rule as assistant update — a content-only update of a skill that still uses an unapproved tool is rejected. |
| `skill_service.py` `attach_skill_to_assistant()` | target skill's **already-stored** `toolkits` | Re-validates persisted data against the *current* policy — the attach request carries no toolkit data itself. Catches a skill approved when created whose toolkit was since removed from policy. |
| `skill_service.py` `bulk_attach_skill_to_assistants()` | same, per skill in the batch | Same stored-data check, applied per target. |
| `workflow_service.py` `create_workflow()` | every tool name in `WorkflowConfig.tools` and each `WorkflowAssistant.tools` | Via `enforce_toolkit_policy_for_tools`; both the top-level and per-step locations must be covered. |
| `workflow_service.py` `update_workflow()` | same | Same coverage as create. |
| `assistant.py` `_apply_sub_assistant_settings()` | `settings.toolkits`, when not `None` | Checked immediately before `sub_assistant.toolkits = settings.toolkits`, so a rejection never mutates `sub_assistant`. |

**Skill import**: `SkillService._parse_frontmatter()` currently extracts only `name`/`description`.
Extend it (and `FrontmatterResult`) to optionally read a `toolkits` field from the YAML frontmatter,
same shape as `SkillCreateRequest.toolkits`, defaulting to `None`/absent exactly as today when the
field is missing (no behavior change for any existing import file with no such field). Wire the
parsed value into the `SkillCreateRequest` that `import_skill()` builds and passes to `create_skill()`
— import gets coverage through `create_skill()`'s own check, not a bespoke one.

## Testing

Each call site above gets its own seam test asserting the guard fires there specifically (policy
present + unapproved selection → save rejected with a message naming the tool/toolkit and mentioning
platform policy), per this repo's "Seam Tests for Policy Helpers" convention — this is the mechanism
that satisfies "remove a guard, at least one test fails." Additionally: one test per feature domain
confirming flag-off and no-policy-set both leave saves untouched, and one cross-path test submitting
the same unapproved selection through all ten call sites confirming every one rejects it.

## Acceptance Criteria

- Flag off → every save path behaves exactly as today (zero policy reads beyond the existing
  short-circuit in `resolve_toolkit_policy()`).
- Unapproved toolkit/tool on assistant create/update → rejected, message names the tool and cites
  platform policy.
- Same for skill create/update/import.
- Skill attach (single and bulk) of a skill whose stored toolkits are unapproved → rejected.
- Workflow create/update with an unapproved tool in a top-level or per-step tool list → rejected,
  message names the tool.
- The same unapproved selection, submitted through every one of the ten call sites in turn, is
  rejected by all of them.
- Deleting any one call site's guard fails at least one test.
- No policy set → every save (assistant, skill, workflow) succeeds exactly as today.

## Non-goals

- Defining, storing, or changing the approved-toolkit policy or the `features:toolkitManagement`
  flag (renamed post-plan from `features:toolkitGovernance`) — both already exist and are
  read-only inputs to this story.
- Run-time blocking of selections already persisted before this story ships.
- Deployment-template validation at startup.
- Any user-facing screen or UI change.
- Widening `import_skill()`'s frontmatter schema beyond the single optional `toolkits` field needed
  to make the import AC enforceable.
- A generic decorator/dependency-injection enforcement hook — call sites invoke the shared functions
  directly, matching the `MCPAccessControlService` precedent.
