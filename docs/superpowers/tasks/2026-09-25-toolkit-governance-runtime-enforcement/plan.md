# Toolkit Governance — Runtime Enforcement Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the toolkit governance policy apply at every run-time route a tool can be reached through — chat/assistant run, ad-hoc chat toolkits, skill-contributed toolkits, automatic tool selection, workflow steps, the tool invocation API, and hedging — not only at save time.

> **Amendment (post-plan, reflects current staged state):** the hedging route (Task 6 /
> spec section 4) has since been reverted — see the note on Task 6 below. Routes 1–3 and 5–7
> remain as planned.

**Architecture:** Two enforcement shapes reusing the existing, already-tested `resolve_toolkit_policy()` read contract. Filter-and-continue (new `filter_toolkits_by_policy`) sits at the single chat/assistant choke point (`ToolkitService.get_tools()`), dropping only the blocked tool. Raise-and-refuse reuses the *existing* `enforce_toolkit_policy_for_tools` directly at the workflow tool-step, tool-invocation-API, and hedging call sites — no new raise-shaped primitive is needed anywhere. A new owner-notification channel (`toolkit_governance_warnings.py`, mirroring `mcp/auth_warnings.py`'s shape but fully independent) reports what the chat-run filter dropped.

**Tech Stack:** Python, FastAPI, pytest, `unittest.mock`.

**Spec:** `docs/superpowers/tasks/2026-09-25-toolkit-governance-runtime-enforcement/spec.md`

## Global Constraints

- Every new call site calls `resolve_toolkit_policy(user)` fresh/uncached (already the behavior of `enforce_toolkit_policy_for_tools`; the new `filter_toolkits_by_policy` must do the same) — no task may cache a policy result across requests.
- Flag-off or no-policy-set is zero behavior change on all five routes (`resolve_toolkit_policy()` returns `None`).
- No route mutates stored configuration (`assistant.toolkits`, skill records, workflow config, `hedging_config`) — every check reads only the resolved run-time list/tool-name.
- Do NOT touch: `config/customer/customer-config.yaml`, `customer_config_declarations.py`, `save_policy`/`_persist`/`_validate`/`get_policy` in `toolkit_governance_service.py`, or any of the ten save-path call sites (`assistant.py`, `assistant_version_service.py`, `skill_service.py`, `workflow_service.py`) — all merged, out of scope.
- The new warnings module has zero import coupling with `codemie.service.mcp.auth_warnings` in either direction — independent ContextVar, independent key.
- Do NOT touch `HedgingToolService.invoke_provider_tool()` or any DSP/provider-tool path.
- Do NOT change `SmartToolSelector`'s internal selection logic — regression test only.
- No user-facing screen/UI changes.
- Commit per task using the repository's existing convention (`.ai-run/guides/standards/git-workflow.md`).

## Review Focus

- Ambiguous bare tool name (same name in two available toolkits) at a raise-shaped route must fail closed as `ValidationException`, not surface `AmbiguousToolNameError` unhandled or silently pick one toolkit — inherited from `enforce_toolkit_policy_for_tools` itself (already tested); Tasks 4/5/6 reuse it unchanged, no new test needed to re-prove it.
- A tool name that fails lookup entirely (`ValueError`, "tool not found") must not be treated as governance-approved by omission — `enforce_toolkit_policy_for_tools` silently skips it, so the pre-existing "tool not found" error elsewhere in each call chain (not governance) is still what a caller sees — covered implicitly since Tasks 4/5/6 add the governance call without removing any existing not-found handling.
- An approved toolkit entry with `tools=None` (whole toolkit approved) vs `tools=[...]` (only listed tools approved) must both filter correctly, including trimming a partially-approved toolkit's `tools` list rather than dropping the whole entry — Task 2.
- Flag-off / no-policy-set must be a true no-op — identical tool lists, zero warnings recorded — across all five routes in the same pass — Task 7.
- A blocked hedge tool that is also present in the assistant's own configured toolkits for the same turn must be reported exactly once (via route 1's fallback to `get_tools()`), not duplicated by `HedgingToolService` itself — Task 6.

---

### Task 1: Owner-notification warnings channel

**Files:**
- Create: `src/codemie/service/toolkit_governance_warnings.py`
- Test: `tests/codemie/service/test_toolkit_governance_warnings.py`

**Interfaces:**
- Produces: `record_toolkit_governance_warning(warning: dict[str, Any]) -> None`, `get_toolkit_governance_warnings(*, clear: bool = True) -> list[dict[str, Any]]`, `clear_toolkit_governance_warnings() -> None`.

- [ ] **Step 1: Write the failing tests**

```python
from codemie.service.toolkit_governance_warnings import (
    clear_toolkit_governance_warnings,
    get_toolkit_governance_warnings,
    record_toolkit_governance_warning,
)

def test_record_and_get_clears_by_default():
    clear_toolkit_governance_warnings()
    record_toolkit_governance_warning({"toolkit": "Git", "tool": "git_clone", "reason": "not approved"})
    assert get_toolkit_governance_warnings() == [{"toolkit": "Git", "tool": "git_clone", "reason": "not approved"}]
    assert get_toolkit_governance_warnings() == []  # cleared on read

def test_get_without_clear_preserves_entries():
    clear_toolkit_governance_warnings()
    record_toolkit_governance_warning({"toolkit": "Jira", "tool": None, "reason": "not approved"})
    assert get_toolkit_governance_warnings(clear=False) == [{"toolkit": "Jira", "tool": None, "reason": "not approved"}]
    assert get_toolkit_governance_warnings(clear=True) == [{"toolkit": "Jira", "tool": None, "reason": "not approved"}]
```

- [ ] **Step 2: Run to verify failure** — `pytest tests/codemie/service/test_toolkit_governance_warnings.py -v` — expect `ModuleNotFoundError`.

- [ ] **Step 3: Implement the module** — mirror `src/codemie/service/mcp/auth_warnings.py` (ContextVar-backed, `default=None`, copy-append-set pattern) exactly in shape, independent ContextVar name `"toolkit_governance_warnings"`, no import from `codemie.service.mcp.auth_warnings`.

```python
from __future__ import annotations
from contextvars import ContextVar
from typing import Any

_toolkit_governance_warnings: ContextVar[list[dict[str, Any]] | None] = ContextVar(
    "toolkit_governance_warnings", default=None
)

def clear_toolkit_governance_warnings() -> None:
    _toolkit_governance_warnings.set([])

def record_toolkit_governance_warning(warning: dict[str, Any]) -> None:
    warnings = list(_toolkit_governance_warnings.get() or [])
    warnings.append(dict(warning))
    _toolkit_governance_warnings.set(warnings)

def get_toolkit_governance_warnings(*, clear: bool = True) -> list[dict[str, Any]]:
    warnings = list(_toolkit_governance_warnings.get() or [])
    if clear:
        clear_toolkit_governance_warnings()
    return warnings
```

- [ ] **Step 4: Run to verify pass** — same command — expect PASS.

- [ ] **Step 5: Commit**

**Test-first: yes — `test_record_and_get_clears_by_default`, `test_get_without_clear_preserves_entries` fail with `ModuleNotFoundError` before the module exists.**

---

### Task 2: `filter_toolkits_by_policy` primitive

**Files:**
- Modify: `src/codemie/service/toolkit_governance_service.py:107` (add after `enforce_toolkit_policy_for_tools`)
- Test: `tests/codemie/service/test_toolkit_governance_service.py`

**Interfaces:**
- Consumes: `resolve_toolkit_policy(user)` (existing, unchanged).
- Produces: `FilteredToolkits(approved: list[ToolKitDetails], blocked: list[dict])` (`NamedTuple`) and `filter_toolkits_by_policy(toolkits: list[ToolKitDetails], user) -> FilteredToolkits`, importable from `codemie.service.toolkit_governance_service`.

- [ ] **Step 1: Write the failing tests**

```python
from unittest.mock import patch
from codemie.rest_api.models.assistant import ToolDetails, ToolKitDetails
from codemie.rest_api.models.toolkit_governance_policy import ToolkitGovernancePolicy, ToolkitPolicyEntry
from codemie.service.toolkit_governance_service import filter_toolkits_by_policy

def _policy(entries):
    return ToolkitGovernancePolicy(approved_toolkits=entries)

@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_no_policy_is_noop(mock_resolve):
    mock_resolve.return_value = None
    toolkits = [ToolKitDetails(toolkit="Git", tools=[ToolDetails(name="git_clone")])]
    result = filter_toolkits_by_policy(toolkits, user=object())
    assert result.approved == toolkits
    assert result.blocked == []

@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_whole_toolkit_not_approved_is_dropped(mock_resolve):
    mock_resolve.return_value = _policy([ToolkitPolicyEntry(toolkit="Jira", tools=None)])
    toolkits = [ToolKitDetails(toolkit="Git", tools=[ToolDetails(name="git_clone")])]
    result = filter_toolkits_by_policy(toolkits, user=object())
    assert result.approved == []
    assert result.blocked == [
        {"toolkit": "Git", "tool": None, "reason": "Toolkit 'Git' is not approved by platform policy."}
    ]

@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_partially_approved_toolkit_trims_tools(mock_resolve):
    mock_resolve.return_value = _policy([ToolkitPolicyEntry(toolkit="Git", tools=["git_clone"])])
    toolkits = [ToolKitDetails(toolkit="Git", tools=[ToolDetails(name="git_clone"), ToolDetails(name="git_push")])]
    result = filter_toolkits_by_policy(toolkits, user=object())
    assert [t.name for t in result.approved[0].tools] == ["git_clone"]
    assert result.blocked == [
        {"toolkit": "Git", "tool": "git_push", "reason": "Tool 'git_push' in toolkit 'Git' is not approved by platform policy."}
    ]

@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_whole_toolkit_approved_when_tools_is_none(mock_resolve):
    mock_resolve.return_value = _policy([ToolkitPolicyEntry(toolkit="Git", tools=None)])
    toolkits = [ToolKitDetails(toolkit="Git", tools=[ToolDetails(name="git_clone"), ToolDetails(name="git_push")])]
    result = filter_toolkits_by_policy(toolkits, user=object())
    assert result.approved == toolkits
    assert result.blocked == []
```

- [ ] **Step 2: Run to verify failure** — `pytest tests/codemie/service/test_toolkit_governance_service.py -k filter_toolkits -v` — expect `ImportError`.

- [ ] **Step 3: Implement** — add below `enforce_toolkit_policy_for_tools` (after line 132), reusing the same `approved` dict shape `enforce_toolkit_policy` builds (line 98):

```python
from typing import NamedTuple

class FilteredToolkits(NamedTuple):
    approved: list[ToolKitDetails]
    blocked: list[dict]

def filter_toolkits_by_policy(toolkits: list[ToolKitDetails], user: User) -> FilteredToolkits:
    """Drop unapproved toolkits/tools; keep the rest. Never raises."""
    policy = resolve_toolkit_policy(user)
    if policy is None or not policy.approved_toolkits:
        return FilteredToolkits(approved=list(toolkits), blocked=[])
    approved_map = {entry.toolkit: entry.tools for entry in policy.approved_toolkits}
    kept: list[ToolKitDetails] = []
    blocked: list[dict] = []
    for item in toolkits:
        if item.toolkit not in approved_map:
            blocked.append({"toolkit": item.toolkit, "tool": None,
                             "reason": f"Toolkit '{item.toolkit}' is not approved by platform policy."})
            continue
        allowed_tools = approved_map[item.toolkit]
        if not item.tools or allowed_tools is None:
            kept.append(item)
            continue
        keep_tools = [t for t in item.tools if t.name in allowed_tools]
        for t in item.tools:
            if t.name not in allowed_tools:
                blocked.append({"toolkit": item.toolkit, "tool": t.name,
                                 "reason": f"Tool '{t.name}' in toolkit '{item.toolkit}' is not approved by platform policy."})
        if keep_tools:
            kept.append(item.model_copy(update={"tools": keep_tools}))
    return FilteredToolkits(approved=kept, blocked=blocked)
```

- [ ] **Step 4: Run to verify pass** — same command — expect PASS.

- [ ] **Step 5: Commit**

**Test-first: yes — the four tests above fail with `ImportError` before `filter_toolkits_by_policy` exists.**

---

### Task 3: Route 1 — chat/assistant run choke point

**Files:**
- Modify: `src/codemie/service/tools/toolkit_service.py:531-534` (insert filter call), `:1023-1034` (add forwarding method + constant)
- Test: `tests/codemie/service/tools/test_toolkit_service.py`

**Interfaces:**
- Consumes: `filter_toolkits_by_policy` (Task 2), `record_toolkit_governance_warning`, `get_toolkit_governance_warnings` (Task 1).
- Produces: `ToolkitService.TOOLKIT_GOVERNANCE_WARNINGS_METADATA_KEY = "toolkit_governance_warnings"` (module constant), `ToolkitService._forward_toolkit_governance_warnings_to_request(cls, request)`.

This task's tests reuse the file's own `TestToolkitService` class fixtures (`mock_assistant`, `mock_request`, `mock_user`, all already defined at `test_toolkit_service.py:37-79`) and the file's own established `get_tools()` mocking pattern (`patch.object(ToolkitService, 'get_core_tools', return_value=[...])`, `patch.object(ToolkitService, 'add_context_tools', return_value=[])`, `patch.object(ToolkitService, '_get_tools', return_value=[])`, as used by every existing `test_get_tools_*` test in this class, e.g. `test_get_tools_adds_workspace_image_tool_when_enabled`).

- [ ] **Step 1: Write the failing tests** (add as methods on `TestToolkitService`):

```python
@patch("codemie.service.tools.toolkit_service.resolve_toolkit_policy")
def test_get_tools_drops_unapproved_toolkit_keeps_rest(self, mock_resolve, mock_assistant, mock_request, mock_user):
    from codemie.rest_api.models.toolkit_governance_policy import ToolkitGovernancePolicy, ToolkitPolicyEntry
    from codemie.rest_api.models.assistant import ToolDetails, ToolKitDetails
    mock_resolve.return_value = ToolkitGovernancePolicy(
        approved_toolkits=[ToolkitPolicyEntry(toolkit="FileSystem", tools=None)]
    )
    mock_assistant.toolkits = [
        ToolKitDetails(toolkit="FileSystem", tools=[ToolDetails(name="read_file")]),
        ToolKitDetails(toolkit="Git", tools=[ToolDetails(name="git_clone")]),
    ]
    with patch.object(ToolkitService, "get_core_tools", return_value=[]) as mock_core:
        with patch.object(ToolkitService, "add_context_tools", return_value=[]):
            with patch.object(ToolkitService, "_get_tools", return_value=[]):
                ToolkitService.get_tools(
                    assistant=mock_assistant, request=mock_request, user=mock_user,
                    llm_model="gpt-4", request_uuid="test-uuid",
                )
    passed_toolkits = mock_core.call_args.kwargs["assistant_toolkits"]
    assert [tk.toolkit for tk in passed_toolkits] == ["FileSystem"]
    assert mock_request.metadata["toolkit_governance_warnings"] == [
        {"toolkit": "Git", "tool": None, "reason": "Toolkit 'Git' is not approved by platform policy."}
    ]

@patch("codemie.service.tools.toolkit_service.resolve_toolkit_policy")
def test_get_tools_skill_contributed_unapproved_toolkit_is_dropped(self, mock_resolve, mock_assistant, mock_request, mock_user):
    from codemie.rest_api.models.toolkit_governance_policy import ToolkitGovernancePolicy, ToolkitPolicyEntry
    from codemie.rest_api.models.assistant import ToolDetails, ToolKitDetails
    mock_resolve.return_value = ToolkitGovernancePolicy(approved_toolkits=[ToolkitPolicyEntry(toolkit="FileSystem", tools=None)])
    mock_assistant.toolkits = []
    skill_toolkit = ToolKitDetails(toolkit="Git", tools=[ToolDetails(name="git_clone")])
    with patch.object(ToolkitService, "_merge_skill_toolkits", return_value=[skill_toolkit]):
        with patch.object(ToolkitService, "get_core_tools", return_value=[]) as mock_core:
            with patch.object(ToolkitService, "add_context_tools", return_value=[]):
                with patch.object(ToolkitService, "_get_tools", return_value=[]):
                    ToolkitService.get_tools(
                        assistant=mock_assistant, request=mock_request, user=mock_user,
                        llm_model="gpt-4", request_uuid="test-uuid",
                    )
    assert mock_core.call_args.kwargs["assistant_toolkits"] == []

@patch("codemie.service.tools.toolkit_service.resolve_toolkit_policy")
def test_get_tools_smart_selection_added_toolkit_is_filtered(self, mock_resolve, mock_assistant, mock_request, mock_user):
    from codemie.rest_api.models.toolkit_governance_policy import ToolkitGovernancePolicy, ToolkitPolicyEntry
    from codemie.rest_api.models.assistant import ToolDetails, ToolKitDetails
    mock_resolve.return_value = ToolkitGovernancePolicy(approved_toolkits=[ToolkitPolicyEntry(toolkit="FileSystem", tools=None)])
    mock_assistant.toolkits = []
    mock_assistant.skill_ids = []
    unapproved = ToolKitDetails(toolkit="Git", tools=[ToolDetails(name="git_clone")])
    with patch("codemie.service.tools.toolkit_service.ToolkitLookupService") as mock_lookup:
        mock_lookup.build_search_query_with_history.return_value = "q"
        mock_lookup.get_tools_by_query.return_value = [unapproved]
        with patch.object(ToolkitService, "get_core_tools", return_value=[]) as mock_core:
            with patch.object(ToolkitService, "add_context_tools", return_value=[]):
                with patch.object(ToolkitService, "_get_tools", return_value=[]):
                    ToolkitService.get_tools(
                        assistant=mock_assistant, request=mock_request, user=mock_user,
                        llm_model="gpt-4", request_uuid="test-uuid", smart_tool_selection_enabled=True,
                    )
    assert mock_core.call_args.kwargs["assistant_toolkits"] == []

def test_forward_toolkit_governance_warnings_does_not_collide_with_mcp_key(self, mock_request):
    from codemie.service.toolkit_governance_warnings import record_toolkit_governance_warning
    from codemie.service.mcp.auth_warnings import record_mcp_auth_warning
    mock_request.metadata = {}
    record_mcp_auth_warning({"server": "jira", "reason": "auth expired"})
    record_toolkit_governance_warning({"toolkit": "Git", "tool": None, "reason": "not approved"})
    ToolkitService._forward_mcp_auth_warnings_to_request(mock_request)
    ToolkitService._forward_toolkit_governance_warnings_to_request(mock_request)
    assert mock_request.metadata["mcp_auth_warnings"] == [{"server": "jira", "reason": "auth expired"}]
    assert mock_request.metadata["toolkit_governance_warnings"] == [{"toolkit": "Git", "tool": None, "reason": "not approved"}]
```

- [ ] **Step 2: Run to verify failure** — `pytest tests/codemie/service/tools/test_toolkit_service.py -k "unapproved_toolkit or skill_contributed_unapproved or smart_selection_added_toolkit or toolkit_governance_warnings" -v` — expect FAIL (unapproved toolkits still present / metadata key missing / `AttributeError` on `_forward_toolkit_governance_warnings_to_request`).

- [ ] **Step 3: Implement**
  - Add imports to `toolkit_service.py`: `from codemie.service.toolkit_governance_service import filter_toolkits_by_policy` and `from codemie.service.toolkit_governance_warnings import get_toolkit_governance_warnings, record_toolkit_governance_warning`.
  - At `toolkit_service.py:531`, right after `selected_toolkits = cls._augment_toolkits_with_feature_flags(...)` and before `tools.extend(cls.get_core_tools(...))` (line 533), insert:
    ```python
    filtered = filter_toolkits_by_policy(selected_toolkits, user)
    selected_toolkits = filtered.approved
    for blocked_entry in filtered.blocked:
        record_toolkit_governance_warning(blocked_entry)
    ```
  - Add module-level `TOOLKIT_GOVERNANCE_WARNINGS_METADATA_KEY = "toolkit_governance_warnings"` beside the existing `MCP_AUTH_WARNINGS_METADATA_KEY`.
  - Add `_forward_toolkit_governance_warnings_to_request`, identical shape to `_forward_mcp_auth_warnings_to_request` (`toolkit_service.py:1026-1034`) but reading `get_toolkit_governance_warnings(clear=True)` and writing under `TOOLKIT_GOVERNANCE_WARNINGS_METADATA_KEY`.
  - Call `cls._forward_toolkit_governance_warnings_to_request(request)` at `toolkit_service.py:1023`, right beside the existing `cls._forward_mcp_auth_warnings_to_request(request)` call.

- [ ] **Step 4: Run to verify pass** — same command — expect PASS.

- [ ] **Step 5: Commit**

**Test-first: yes — the four tests above fail before the filter call and forwarding method exist.**

---

### Task 4: Route 2 — workflow tool-step

**Files:**
- Modify: `src/codemie/workflows/nodes/tool_node.py:196-222` (insert check before line 214)
- Test: `tests/codemie/workflows/test_tool_node_context.py`

**Interfaces:**
- Consumes: `enforce_toolkit_policy_for_tools(tool_names, user)` (existing, unchanged).

This task's test reuses the file's own module-level fixtures (`mock_user`, `mock_workflow_config`, `mock_thought_queue`, `mock_callbacks`, `mock_workflow_execution_service` at `test_tool_node_context.py:50-107`, where `mock_workflow_config.tools = [mock_tool_config]` and `mock_tool_config.tool = "test_tool"`) and the same `@patch("codemie.workflows.nodes.tool_node.VirtualAssistantService")` / `ToolkitService` / `ToolsService` decorator pattern used by `test_tc_tnc_014_regular_tool_node_no_limit_when_not_configured` (`test_tool_node_context.py:882-946`).

- [ ] **Step 1: Write the failing test**

```python
@patch("codemie.workflows.nodes.tool_node.enforce_toolkit_policy_for_tools")
@patch("codemie.workflows.nodes.tool_node.VirtualAssistantService")
@patch("codemie.workflows.nodes.tool_node.ToolkitService")
@patch("codemie.workflows.nodes.tool_node.ToolsService")
def test_execute_regular_tool_raises_when_tool_not_approved(
    mock_tools_service, mock_toolkit_service, mock_virtual_assistant_service, mock_enforce,
    mock_workflow_execution_service, mock_thought_queue, mock_callbacks, mock_user, mock_workflow_config,
):
    from codemie.core.exceptions import ValidationException
    mock_enforce.side_effect = ValidationException(
        "Tool 'test_tool' in toolkit 'Git' is not approved by platform policy."
    )
    workflow_state = WorkflowState(
        id="tool_node", task="Execute tool", next=WorkflowNextState(state_id="next"), tool_id="tool_1"
    )
    node = ToolNode(
        callbacks=mock_callbacks, workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue, workflow_state=workflow_state,
        workflow_config=mock_workflow_config, user=mock_user, execution_id="exec_123",
    )
    with pytest.raises(ValidationException):
        node._execute_regular_tool({"context_store": {}, "messages": []})
    mock_enforce.assert_called_once_with(["test_tool"], mock_user)
    mock_tools_service.find_tool_from_config.assert_not_called()
```

- [ ] **Step 2: Run to verify failure** — `pytest tests/codemie/workflows/test_tool_node_context.py -k not_approved -v` — expect FAIL (no call made, no raise, `find_tool_from_config` still runs).

- [ ] **Step 3: Implement** — in `_execute_regular_tool` (`tool_node.py:194-222`), immediately before the `tool = ToolsService.find_tool_from_config(...)` call at line 214, add:
  ```python
  enforce_toolkit_policy_for_tools([self._tool_config.tool], self.user)
  ```
  Add `from codemie.service.toolkit_governance_service import enforce_toolkit_policy_for_tools` to the imports. No warnings-channel write here — this route is raise-shaped.

- [ ] **Step 4: Run to verify pass** — same command — expect PASS.

- [ ] **Step 5: Commit**

**Test-first: yes — `test_execute_regular_tool_raises_when_tool_not_approved` fails before the call is wired in (no exception raised, `find_tool_from_config` called instead).**

---

### Task 5: Route 3 — tool invocation API

**Files:**
- Modify: `src/codemie/service/tools/tool_execution_service.py:108-116` (hoist check into `invoke()`)
- Test: `tests/codemie/service/tools/test_tool_execution_service.py`, `tests/codemie/rest_api/routers/test_tool.py`

**Interfaces:**
- Consumes: `enforce_toolkit_policy_for_tools(tool_names, user)` (existing, unchanged).

The service-level test reuses the existing `Mock(spec=ToolInvokeRequest)` / `Mock(spec=User)` pattern already used by `test_invoke_with_direct_creds`/`test_invoke_with_system_integration` (`test_tool_execution_service.py:43-76`). The router-level test reuses `test_tool.py`'s existing `mock_user`/`mock_auth_header`/`mock_authenticate` fixtures and its `patch("codemie.rest_api.routers.tool.ToolExecutionService")` pattern — the router's `/invoke` handler already catches every exception and returns `ToolInvokeResponse(error=str(e))` with HTTP 200 (confirmed at `src/codemie/rest_api/routers/tool.py:121-122`, and exercised today by `test_invoke_tool_error`, `test_tool.py:158-173`), so a governance refusal surfaces the same way, not as a 4xx.

- [ ] **Step 1: Write the failing tests**

```python
# tests/codemie/service/tools/test_tool_execution_service.py
@patch("codemie.service.tools.tool_execution_service.enforce_toolkit_policy_for_tools")
def test_invoke_raises_when_tool_not_approved(mock_enforce):
    from codemie.core.exceptions import ValidationException
    mock_enforce.side_effect = ValidationException("not approved")
    mock_request = Mock(spec=ToolInvokeRequest)
    mock_request.tool_creds = {"api_key": "test-key"}
    mock_user = Mock(spec=User)
    with pytest.raises(ValidationException):
        ToolExecutionService.invoke(mock_request, "git_clone", mock_user)
    mock_enforce.assert_called_once_with(["git_clone"], mock_user)
```

```python
# tests/codemie/rest_api/routers/test_tool.py
def test_invoke_tool_unapproved_returns_governing_reason(mock_auth_header, mock_authenticate):
    from codemie.core.exceptions import ValidationException
    request_data = {
        "tool_args": {"arg1": "value1"}, "tool_attributes": {}, "project": "test_project",
        "llm_model": LLMService.BASE_NAME_GPT_41_MINI,
    }
    with patch("codemie.rest_api.routers.tool.ToolExecutionService") as mock_service:
        mock_service.invoke.side_effect = ValidationException(
            "Tool 'git_clone' in toolkit 'Git' is not approved by platform policy."
        )
        response = client.post("/v1/tools/git_clone/invoke", headers=mock_auth_header, json=request_data)
    assert response.status_code == 200
    response_data = response.json()
    assert response_data["output"] is None
    assert "not approved by platform policy" in response_data["error"]
```

- [ ] **Step 2: Run to verify failure** — `pytest tests/codemie/service/tools/test_tool_execution_service.py tests/codemie/rest_api/routers/test_tool.py -k approved -v` — expect FAIL (no `ValidationException` raised / `enforce_toolkit_policy_for_tools` never called).

- [ ] **Step 3: Implement** — at `tool_execution_service.py:108`, as the first line inside `invoke()`, before the `_is_file_dependent_tool` branch:
  ```python
  enforce_toolkit_policy_for_tools([tool_name], user)
  ```
  Add `from codemie.service.toolkit_governance_service import enforce_toolkit_policy_for_tools` to the imports. Neither `invoke_tool_with_direct_creds` nor `invoke_tool_with_system_integration` needs any change — the check runs once, before either is reached.

- [ ] **Step 4: Run to verify pass** — same command — expect PASS.

- [ ] **Step 5: Commit**

**Test-first: yes — `test_invoke_raises_when_tool_not_approved` and `test_invoke_tool_unapproved_returns_governing_reason` fail (no raise / no error message) before the hoisted call exists.**

---

### Task 6: Route 4 — hedging

> **Amendment (post-plan, reflects current staged state): this task has been reverted.**
> `HedgingToolService.get_tool_definition`/`instantiate` and `HedgedAssistantHandler` are back
> to their pre-Task-6 signatures (no `user` param), `is_tool_approved_by_policy`'s import was
> removed from `hedging_tool_service.py`, and `TestGetToolDefinitionGovernance` was deleted
> from `test_hedging_tool_service.py`. The steps below describe the enforcement as originally
> implemented, now undone; kept for history, not as a current blueprint. Routes 1–3 and 5–7
> (Tasks 2–5, 7) are unaffected and remain enforced as described.

**Files:**
- Modify: `src/codemie/service/tools/hedging_tool_service.py:37-59` (thread optional `user`, add check), `src/codemie/rest_api/handlers/hedged_handler.py:181` (pass `self.user`)
- Test: `tests/codemie/service/tools/test_hedging_tool_service.py`

**Interfaces:**
- Consumes: `enforce_toolkit_policy_for_tools(tool_names, user)` (existing, unchanged).
- Produces: `HedgingToolService.get_tool_definition(tool_name, user=None)`, `HedgingToolService.instantiate(hedging_cfg, user=None)` — `user` is added as an **optional, defaulted** keyword param (`User | None = None`, mirroring `resolve_toolkit_policy`'s own `user=None` convention) specifically so the file's existing tests (`TestGetToolDefinition`, `TestInstantiate`, `test_tool_execution_service.py:93-161`, which call both methods without a `user` arg) keep passing unmodified: `resolve_toolkit_policy(None)` still resolves the flag first and short-circuits to `None` in this repo's default (flag-off) test configuration, so the existing calls stay no-ops.

- [ ] **Step 1: Write the failing test** — first, in a throwaway `python -c` snippet or a debugger, confirm which attribute on the objects `toolkit_provider.get_hedgeable_toolkits()` returns carries the toolkit's identity (the file's own test helper `_make_toolkit` at `test_hedging_tool_service.py:35-42` builds a `Mock()` with only `.tools` set — the real `ToolKit` object's toolkit-name attribute must be confirmed against `codemie_tools/base/models.py`'s actual `ToolKit` class before writing the assertion below; do not assume `toolkit.toolkit` vs `toolkit.name` without checking it directly). Then add to `test_hedging_tool_service.py`:

```python
class TestGetToolDefinitionGovernance:
    @patch("codemie.service.tools.hedging_tool_service.enforce_toolkit_policy_for_tools")
    def test_raises_when_toolkit_not_approved(self, mock_enforce):
        from codemie.core.exceptions import ValidationException
        mock_enforce.side_effect = ValidationException("not approved")
        toolkit = _make_toolkit("my_tool")
        with patch("codemie.service.tools.hedging_tool_service.toolkit_provider") as mock_tp:
            mock_tp.get_hedgeable_toolkits.return_value = [toolkit]
            with pytest.raises(ValidationException):
                HedgingToolService.get_tool_definition("my_tool", user=Mock())
        mock_enforce.assert_called_once_with(["my_tool"], mock_enforce.call_args.args[1])

    def test_existing_calls_without_user_still_work(self):
        """Regression: TestGetToolDefinition/TestInstantiate call without `user`; must keep passing."""
        expected_class = Mock()
        toolkit = _make_toolkit("my_tool", tool_class=expected_class)
        with patch("codemie.service.tools.hedging_tool_service.toolkit_provider") as mock_tp:
            mock_tp.get_hedgeable_toolkits.return_value = [toolkit]
            result = HedgingToolService.get_tool_definition("my_tool")
        assert result is expected_class
```

- [ ] **Step 2: Run to verify failure** — `pytest tests/codemie/service/tools/test_hedging_tool_service.py -k governance -v` — expect FAIL (`TypeError` on unexpected `user` kwarg, or no raise).

- [ ] **Step 3: Implement**
  - Change signature to `get_tool_definition(cls, tool_name: str, user: User | None = None) -> Type[CodeMieHedgeTool] | None`. Once the matching tool is found in the loop over `toolkit_provider.get_hedgeable_toolkits()` (`hedging_tool_service.py:40-43`), call `enforce_toolkit_policy_for_tools([tool_name], user)` before returning `tool.tool_class` — this raises `ValidationException` if the tool's toolkit is not approved, and is a no-op (per `enforce_toolkit_policy_for_tools`'s own `resolve_toolkit_policy() is None` short-circuit) when `user` is `None` and/or the flag is off.
  - Change `instantiate(cls, hedging_cfg: HedgingConfig, user: User | None = None) -> CodeMieHedgeTool` — pass `user` through to `cls.get_tool_definition(tool_name, user)`.
  - Add `from codemie.rest_api.security.user import User` (if not already imported) and `from codemie.service.toolkit_governance_service import enforce_toolkit_policy_for_tools` to the imports.
  - In `hedged_handler.py:181`, change `HedgingToolService.instantiate(cfg)` to `HedgingToolService.instantiate(cfg, self.user)`. Do not touch the surrounding `try/except Exception` (lines 180-187) — it already treats any raise as "no fast tool available" and falls through to the standard agent pipeline, which is the desired fallback.
  - Do NOT modify `invoke_provider_tool()` (lines 97-140) — out of scope.
  - Do NOT add any call to `record_toolkit_governance_warning` in this file — the fallback to route 1's `get_tools()` reports the blocked tool there if it's still present in the assistant's configured toolkits.

- [ ] **Step 4: Run to verify pass** — same command — expect PASS.

- [ ] **Step 5: Commit**

**Test-first: yes — `test_raises_when_toolkit_not_approved` fails before the check is added; `test_existing_calls_without_user_still_work` pins the no-breakage requirement and must be run before and after the change to confirm it never regresses.**

---

### Task 7: Cross-route flag-off / no-policy regression

**Files:**
- Create: `tests/codemie/service/test_toolkit_governance_runtime_enforcement_crosspath.py`

**Interfaces:**
- Consumes: all five routes wired in Tasks 3–6 (this task adds no new production code).

- [ ] **Step 1: Write the failing tests** — one sub-test per route, mirroring `tests/codemie/service/test_toolkit_governance_enforcement_crosspath.py`'s existing save-time structure (one test class/function per call site, shared "policy off" setup), each patching the exact `resolve_toolkit_policy`/`enforce_toolkit_policy_for_tools` import path used inside the module under test to return `None` and asserting the tool used in Tasks 3–6's own fixtures is still present / still executes, with zero warnings recorded:

```python
from unittest.mock import Mock, patch
import pytest
from codemie.rest_api.models.assistant import Assistant, ToolDetails, ToolKitDetails
from codemie.rest_api.security.user import User
from codemie.core.models import AssistantChatRequest
from codemie.service.tools.toolkit_service import ToolkitService
from codemie.service.toolkit_governance_warnings import get_toolkit_governance_warnings


def _make_assistant_and_request():
    assistant = Mock(spec=Assistant)
    assistant.id = "a1"; assistant.name = "A"; assistant.project = "p"
    assistant.toolkits = [ToolKitDetails(toolkit="Git", tools=[ToolDetails(name="git_clone")])]
    assistant.context = []; assistant.assistant_ids = []; assistant.skill_ids = []
    assistant.mcp_servers = []; assistant.llm_model_type = "gpt-4"
    assistant.enable_image_generation = False; assistant.created_by = None
    request = Mock(spec=AssistantChatRequest)
    request.text = "t"; request.history = []; request.top_k = 5; request.tools_config = []
    request.conversation_id = "c1"; request.mcp_server_single_usage = False
    request.enable_web_search = None; request.enable_code_interpreter = None
    request.enable_image_generation = None; request.image_generation_model = None
    request.metadata = {}
    user = Mock(spec=User)
    user.id = "u1"; user.is_admin = False; user.is_maintainer = False; user.is_admin_or_maintainer = False
    return assistant, request, user


@patch("codemie.service.tools.toolkit_service.resolve_toolkit_policy")
def test_get_tools_unchanged_when_policy_off(mock_resolve):
    mock_resolve.return_value = None
    assistant, request, user = _make_assistant_and_request()
    with patch.object(ToolkitService, "get_core_tools", return_value=[]) as mock_core:
        with patch.object(ToolkitService, "add_context_tools", return_value=[]):
            with patch.object(ToolkitService, "_get_tools", return_value=[]):
                ToolkitService.get_tools(
                    assistant=assistant, request=request, user=user, llm_model="gpt-4", request_uuid="u",
                )
    assert [tk.toolkit for tk in mock_core.call_args.kwargs["assistant_toolkits"]] == ["Git"]
    assert "toolkit_governance_warnings" not in (request.metadata or {})
    assert get_toolkit_governance_warnings() == []
```

Route 2 (`tool_node.py`), route 3 (`tool_execution_service.py`), and route 4 (`hedging_tool_service.py`) each get one analogous sub-test in this same file: patch `resolve_toolkit_policy` to `None` at that module's own import path, call the wired entry point (`node._execute_regular_tool(...)`, `ToolExecutionService.invoke(...)`, `HedgingToolService.instantiate(...)`) with an unapproved tool name from Tasks 4–6's own fixtures, and assert it completes without raising and without recording any warning — reusing each task's own fixture-construction code (`ToolNode(...)` from Task 4, `Mock(spec=ToolInvokeRequest)`/`Mock(spec=User)` from Task 5, `_make_toolkit(...)`/`HedgingConfig(...)` from Task 6) rather than inventing new fixtures.

> **Amendment (post-plan, reflects current staged state):** Task 6's revert left the route-4
> sub-test here (`test_hedging_instantiate_unchanged_when_policy_off`) stale — it still calls
> `HedgingToolService.instantiate(cfg, Mock())` with the now-removed `user` positional arg,
> which raises `TypeError` against the current `instantiate(cls, hedging_cfg)` signature.
> Flagged, not fixed as part of this doc update.

- [ ] **Step 2: Run to verify failure** — `pytest tests/codemie/service/test_toolkit_governance_runtime_enforcement_crosspath.py -v` — expect PASS-or-FAIL depending on whether Tasks 3–6 preserved the existing `resolve_toolkit_policy() is None` short-circuit; a FAIL here means an earlier task's flag-off path regressed and must be fixed in that task's own call site, not in `toolkit_governance_service.py`.

- [ ] **Step 3: No new production code** — this task is pure verification.

- [ ] **Step 4: Run to verify pass** — same command — expect PASS.

- [ ] **Step 5: Commit**

**Test-first: yes — `test_get_tools_unchanged_when_policy_off` and its three route-2/3/4 siblings are written to fail if any wired call site does not preserve the `None`-policy short-circuit; on a correct Tasks 3–6 implementation they pass on first run, which is itself the proof the short-circuit was preserved.**
