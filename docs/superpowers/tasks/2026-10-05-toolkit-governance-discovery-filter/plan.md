# Governance-Filtered Discovery Endpoints Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make `GET /assistants/tools` and `GET /assistants/hedgeable_tools` return only toolkit-governance-approved toolkits/tools by default, with an admin-only `include_unapproved=true` bypass that returns today's full catalog unchanged.

> **Amendment (post-plan, reflects current staged state):** Task 2 (`GET /assistants/hedgeable_tools`
> filtering) has since been reverted — see the note on Task 2 below. Task 1
> (`GET /assistants/tools`) is unaffected and still filters as planned.

> **Addition (post-plan, reflects current staged state):** Task 3 below adds toolkit
> display metadata to `GET /workflows/id/{workflow_id}`. It is tracked in this same task
> folder because it belongs to the EPMCDME-15095 toolkit-governance epic, not because it
> extends the discovery-filter goal stated above — it is a display-only addition, not a
> filtering change, and touches `workflow.py`/`workflow_models.py` only.

**Architecture:** Both handlers already call `ToolsInfoService.get_tools_info`/`get_hedgeable_tools_info` and are the only code touched. A new query param gates a new inline admin check; when the bypass isn't requested, the existing non-raising `filter_toolkits_by_policy` (`toolkit_governance_service.py:188`) is applied. `get_tools_info` returns dicts, so they are validated into `ToolKit` instances first (the same shape `filter_toolkits_by_policy` already duck-types against and the same shape `response_model=list[ToolKit]` already restricts the response to); `get_hedgeable_tools_info` already returns live `ToolKit` instances and needs no conversion. Neither `ToolsInfoService` nor `filter_toolkits_by_policy` nor `ToolkitService.get_tools` is modified, so none of the ~9 other callers enumerated in `technical-analysis.md` §2 are affected.

**Tech Stack:** FastAPI router (`src/codemie/rest_api/routers/assistant.py`), pytest + unittest.mock (direct function-call style tests matching `tests/codemie/rest_api/routers/test_assistant.py`).

**Spec:** `docs/superpowers/tasks/2026-10-05-toolkit-governance-discovery-filter/spec.md`

Commit per task using the repository's existing convention (see `.ai-run/guides/standards/git-workflow.md`); do not invent a commit-message format.

## Global Constraints

- Filtering/bypass logic lives only in `get_tools`/`get_hedgeable_tools` (or a helper used exclusively by them) — never in `ToolsInfoService` or `filter_toolkits_by_policy`.
- The bypass check must be an inline handler-body check, not `admin_access_only` added to `dependencies=` (that dependency is unconditional; the bypass is conditional on `include_unapproved`).
- A non-admin passing `include_unapproved=true` gets `403`, never a silent fallback to the filtered catalog.
- No new logging/metadata/warnings channel for discovery-time filtering.
- Reuse `user.is_admin_or_maintainer` exactly — no new role/permission concept.

## Review Focus

- `include_unapproved=false` explicitly passed (not just omitted) by a non-admin must still behave as the default filtered path, not trip the 403 — the check must gate on `include_unapproved` being true, not merely present.
- A toolkit entry whose `tools` is an empty list (`[]`) vs `None` must both be treated as "no tool-level restriction" when approved, per `_check_entry`'s documented contract — the dict-to-`ToolKit` conversion must not turn `tools: []` into something that reads as "no tools approved."
- Governance enabled but the resolved policy's `approved_toolkits` is `[]` (empty, not missing) must be a no-op, same as flag-off — `filter_toolkits_by_policy` already encodes this; a test must pin it for both endpoints so a future change can't regress it unnoticed.
- `include_unapproved=true` by an admin must return the exact pre-conversion catalog (raw dicts for `get_tools`, raw `ToolKit` list for `get_hedgeable_tools`) — not catalog that was converted-then-reassembled, which could silently drop fields `ToolKit` doesn't declare.
- The two endpoints must not drift from each other in behavior for the same policy/role inputs, since both apply the identical governance+bypass contract — tests for the second endpoint should mirror the first endpoint's cases rather than inventing a different subset.

---

## Task 1: Governance filtering + admin bypass for `GET /assistants/tools`

**Files:**
- Modify: `src/codemie/rest_api/routers/assistant.py:504-515` (handler), plus a new module-level helper near it.
- Modify: `src/codemie/rest_api/routers/assistant.py` imports — add `filter_toolkits_by_policy` from `codemie.service.toolkit_governance_service`.
- Test: `tests/codemie/rest_api/routers/test_assistant.py` (new test class near other `get_tools`-adjacent tests).

**Interfaces:**
- Produces: `_require_admin_for_unapproved(user: User, include_unapproved: bool) -> None` — raises `ExtendedHTTPException(code=403, ...)` iff `include_unapproved` is true and `user.is_admin_or_maintainer` is false; no-op otherwise. Task 2 reuses this unchanged.
- Consumes: `filter_toolkits_by_policy(toolkits, user) -> FilteredToolkits(approved, blocked)` (`toolkit_governance_service.py:188`, unchanged); `ToolKit.model_validate(dict)` (`codemie_tools/base/models.py:192`).

Test-first: yes — `test_get_tools` cases: (a) flag-off/no-policy returns the unconverted catalog unchanged; (b) policy with a partially-approved toolkit returns that toolkit present with `tools` pruned to the approved subset and a fully-unapproved toolkit absent; (c) `include_unapproved=true` + `user.is_admin_or_maintainer=True` returns the full raw catalog regardless of policy; (d) `include_unapproved=true` + non-admin raises `403` and `ToolsInfoService.get_tools_info` is never reached for filtering.

- [ ] Write the four failing tests in `tests/codemie/rest_api/routers/test_assistant.py`, patching `codemie.rest_api.routers.assistant.ToolsInfoService.get_tools_info` and `codemie.rest_api.routers.assistant.filter_toolkits_by_policy`, calling `get_tools(request=Mock(), user=<built user>, include_unapproved=<bool>)` directly.
- [ ] Run `pytest tests/codemie/rest_api/routers/test_assistant.py -k get_tools -v`; confirm all four fail (import error on `filter_toolkits_by_policy` not yet imported, or `include_unapproved` not accepted).
- [ ] Add the import and implement:

```python
def _require_admin_for_unapproved(user: User, include_unapproved: bool) -> None:
    if include_unapproved and not user.is_admin_or_maintainer:
        raise ExtendedHTTPException(
            code=status.HTTP_403_FORBIDDEN,
            message="Access denied",
            details="Admin or Maintainer role is required to view unapproved toolkits.",
            help="Contact an administrator for elevated access.",
        )
```

  Rewrite `get_tools` (replacing `assistant.py:510-515`):

```python
def get_tools(
    request: Request,
    user: User = Depends(authenticate),
    include_unapproved: bool = Query(False, description="Admin/Maintainer only: skip governance filtering."),
):
    """Returns all available tools, filtered by toolkit governance policy unless include_unapproved=true."""
    _require_admin_for_unapproved(user, include_unapproved)
    tools_info = ToolsInfoService.get_tools_info(show_for_ui=True, user=user)
    if include_unapproved:
        return tools_info
    catalog = [ToolKit.model_validate(item) for item in tools_info]
    return filter_toolkits_by_policy(catalog, user).approved
```

- [ ] Run `pytest tests/codemie/rest_api/routers/test_assistant.py -k get_tools -v`; confirm all four pass.
- [ ] Commit.

## Task 2: Governance filtering + admin bypass for `GET /assistants/hedgeable_tools`

> **Amendment (post-plan, reflects current staged state): this task has been reverted.**
> `get_hedgeable_tools` is back to `def get_hedgeable_tools(request: Request, user: User =
> Depends(authenticate)):` with no `include_unapproved` param and no call to
> `filter_toolkits_by_policy` — it now returns `ToolsInfoService.get_hedgeable_tools_info(user=user)`
> directly, and its docstring was simplified to `"""Returns tools that support request hedging
> (extend CodeMieHedgeTool)."""`. The four tests this task added
> (`TestGetHedgeableTools` in `test_assistant.py`, including the CR-002 regression test
> `test_real_filter_prunes_live_base_toolkit_catalog`) were removed. `GET /assistants/tools`
> (Task 1) keeps its filtering unchanged — only this endpoint reverted. The steps below describe
> the filtering as originally implemented, now undone; kept for history, not as a current
> blueprint.

**Files:**
- Modify: `src/codemie/rest_api/routers/assistant.py:518-526`.
- Test: `tests/codemie/rest_api/routers/test_assistant.py`.

**Interfaces:**
- Consumes: `_require_admin_for_unapproved` (Task 1, unchanged); `filter_toolkits_by_policy` (unchanged). No conversion step — `get_hedgeable_tools_info` already returns `list[ToolKit]`.

Test-first: yes — `test_get_hedgeable_tools`, mirroring Task 1's four cases against this endpoint: (a) flag-off/no-policy no-op; (b) partial-tool-approval pruning on a live-`ToolKit`-sourced catalog (proving the no-conversion path also prunes correctly); (c) admin bypass returns the full raw `list[ToolKit]`; (d) non-admin bypass attempt raises `403`.

- [ ] Write the four failing tests, patching `codemie.rest_api.routers.assistant.ToolsInfoService.get_hedgeable_tools_info` and `.filter_toolkits_by_policy`, calling `get_hedgeable_tools(request=Mock(), user=<built user>, include_unapproved=<bool>)` directly.
- [ ] Run `pytest tests/codemie/rest_api/routers/test_assistant.py -k get_hedgeable_tools -v`; confirm all four fail.
- [ ] Rewrite `get_hedgeable_tools` (replacing `assistant.py:524-526`):

```python
def get_hedgeable_tools(
    request: Request,
    user: User = Depends(authenticate),
    include_unapproved: bool = Query(False, description="Admin/Maintainer only: skip governance filtering."),
):
    """Returns tools that support request hedging, filtered by toolkit governance policy unless include_unapproved=true."""
    _require_admin_for_unapproved(user, include_unapproved)
    tools_info = ToolsInfoService.get_hedgeable_tools_info(user=user)
    if include_unapproved:
        return tools_info
    return filter_toolkits_by_policy(tools_info, user).approved
```

- [ ] Run `pytest tests/codemie/rest_api/routers/test_assistant.py -k get_hedgeable_tools -v`; confirm all four pass.
- [ ] Commit.

## Task 3: Resolve toolkit metadata for workflow tool display (`GET /workflows/id/{workflow_id}`)

> **Added post-plan (reflects current staged state):** not part of the original
> discovery-filter scope — tracked here because it belongs to the same EPMCDME-15095
> toolkit-governance epic. This is a display-only addition: it never removes a tool from
> the response, unlike Task 1/2's filtering. See the matching addendum in `spec.md`.

**Files:**
- Modify: `src/codemie/core/workflow_models/workflow_models.py` — add `toolkit: Optional[str] = None` to `WorkflowAssistantTool` and `WorkflowTool`.
- Modify: `src/codemie/rest_api/routers/workflow.py` — new module-level helper `_enrich_tools_with_toolkit_metadata`, called from `get_workflow` (`GET /workflows/id/{workflow_id}`) after `WorkflowService.get_workflow` resolves the config, before the response is returned.
- Test: `tests/codemie/core/workflow_models/test_workflow_models.py`, `tests/codemie/rest_api/routers/test_workflow.py`.

**Interfaces:**
- Produces: `_enrich_tools_with_toolkit_metadata(workflow_config: WorkflowConfig, user: User) -> None` — mutates each top-level `WorkflowTool` and each assistant-nested `WorkflowAssistantTool` in place, setting `.toolkit` from `ToolsService.find_toolkit_for_tool(user, tool_name).get("toolkit")`.
- Consumes: `ToolsService.find_toolkit_for_tool` (`codemie.service.tools.tool_service`) — the existing unfiltered, policy-blind toolkit lookup, deliberately not `filter_toolkits_by_policy` or any governance-aware resolver, so a tool currently blocked by governance still resolves to its real toolkit name instead of being unresolvable.

Behavior:
- A `WorkflowTool` with `mcp_server` set is skipped entirely (no lookup call) — MCP-backed tool steps aren't governed toolkit catalog entries.
- `ValueError` from the lookup (tool genuinely unresolvable) is swallowed; `toolkit` stays `None` — reported separately by existing availability checks, not duplicated here.
- Any other exception from the lookup is logged as a warning and swallowed; `toolkit` stays `None` — a toolkit-metadata failure must never fail the `GET /workflows/id/{workflow_id}` request.
- Top-level `workflow_config.tools` and every assistant's `tools` list are each enriched independently; one tool's resolution outcome must not affect another's.
- An empty/absent `tools`/`assistants` list is a no-op — the resolver is never called.

- [x] Add `toolkit: Optional[str] = None` to `WorkflowAssistantTool` and `WorkflowTool` in `workflow_models.py`.
- [x] Implement `_enrich_tools_with_toolkit_metadata` in `workflow.py` and call it from `get_workflow`.
- [x] Add model tests: `toolkit` defaults to `None` and round-trips through `model_dump()` for both `WorkflowTool` and `WorkflowAssistantTool`.
- [x] Add router tests covering: an approved tool resolves its toolkit; a governance-blocked tool still resolves its toolkit (the actual bug this closes); `ValueError` → `toolkit: None`, no raise; an unexpected exception → `toolkit: None`, logged, no raise; an MCP-backed tool step skips the lookup entirely; a top-level tool and an assistant-nested tool both resolve independently in the same response; no tools/assistants → resolver never called.
- [x] Commit.
