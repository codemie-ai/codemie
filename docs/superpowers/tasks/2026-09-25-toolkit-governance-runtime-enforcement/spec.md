# Toolkit Governance — Runtime Enforcement

## Problem

Toolkit governance is currently enforced only at save time (two sibling stories, already
merged). Every run-time route that can introduce a tool — a saved assistant's chat run, an
ad-hoc assistant supplied entirely in the request, a skill attached without re-saving its
owning assistant, a workflow step, the tool invocation API, automatic tool selection, and
request hedging — still loads unapproved tools unconditionally. This spec makes the policy
apply everywhere a tool can be reached, not only to what is saved from now on.

> **Amendment (post-plan, reflects current staged state):** the hedging route's enforcement
> (section 4 below) has since been reverted; see the note there. Routes 1–3 and 5–7 are
> unaffected.

## Approach

Two enforcement shapes, chosen per the story's own AC wording:

- **Filter-and-continue** — drop the blocked tool, keep the rest, let the run proceed. Applies
  to every surface that funnels through the assistant chat-run choke point (saved assistant,
  ad-hoc/virtual chat toolkits, skill-contributed toolkits, both automatic-tool-selection
  mechanisms, workflow-assistant-substeps) and to hedging.
- **Raise-and-refuse** — abort the single operation with the governing reason. Applies to the
  workflow tool-step and both tool-invocation-API sub-paths, reusing the existing raise-shaped
  precedent (`enforce_toolkit_policy_for_tools`, `ValidationException`).

### New primitive

A filter-shaped function is added to `toolkit_governance_service.py`, beside `_check_entry`/
`enforce_toolkit_policy`, reusing `_check_entry`'s per-entry logic without raising:

```
def filter_toolkits_by_policy(toolkits: list[ToolKitDetails], user) -> FilteredToolkits:
    """Returns the approved subset of `toolkits` (each entry's `tools` trimmed to approved
    names) plus the list of what was dropped (toolkit, tool, reason). No-ops — returns
    `toolkits` unchanged, blocked=[] — when resolve_toolkit_policy(user) is None, matching
    the existing enforce_* short-circuit."""
```

### New primitive — owner-notification channel

The "owner is told which tool was blocked and which policy blocked it" AC needs its own
write-side channel, dedicated to toolkit governance rather than reused from an unrelated one.
`src/codemie/service/mcp/auth_warnings.py`'s ContextVar-backed collect / clear-on-read /
forward-into-`request.metadata` pattern is a working, already-adopted precedent for exactly
this problem shape — but that module, its ContextVar name (`"mcp_auth_warnings"`), and its
metadata key (`MCP_AUTH_WARNINGS_METADATA_KEY = "mcp_auth_warnings"`) are MCP-specific end to
end. This story is about built-in tools, not MCP, so it gets its **own** module, following the
same pattern with no import from the MCP one:

```
# src/codemie/service/toolkit_governance_warnings.py — new module, mirrors auth_warnings.py's
# shape exactly; independent ContextVar, independent of the MCP module.

_toolkit_governance_warnings: ContextVar[list[dict[str, Any]] | None] = ContextVar(
    "toolkit_governance_warnings", default=None
)

def record_toolkit_governance_warning(warning: dict[str, Any]) -> None: ...
def get_toolkit_governance_warnings(*, clear: bool = True) -> list[dict[str, Any]]: ...
```

`toolkit_service.py` gets a sibling constant, `TOOLKIT_GOVERNANCE_WARNINGS_METADATA_KEY =
"toolkit_governance_warnings"`, and a `_forward_toolkit_governance_warnings_to_request()`
method shaped exactly like the existing `_forward_mcp_auth_warnings_to_request()` — same
mechanism (collect during tool assembly, forward into `request.metadata` under its own key
once per run, clear on read), disjoint key, disjoint ContextVar, no cross-import either
direction.

## Per-route design

### 1. Chat / assistant run — `ToolkitService.get_tools()`

Call `filter_toolkits_by_policy` once, on the union of configured and auto-selected toolkits,
immediately before `get_core_tools()` (toolkit_service.py:534) — after `_merge_skill_toolkits()`
(line 399) and after `ToolkitLookupService.get_tools_by_query()` (line 522, automatic-selection
mechanism #1) have both already contributed their entries. One insertion point covers every
surface that reaches this method: saved assistants, `ask_virtual_assistant()`'s ad-hoc toolkits
(assistant.py:964 — never persisted, reaches this same `get_tools()`), skill-contributed
toolkits (read fresh every run via `_merge_skill_toolkits`, so a skill attached without a
re-save is covered automatically), and workflow-assistant-substeps (`build_agent_for_workflow`
→ same `get_tools()`). `SmartToolSelector` (automatic-selection mechanism #2) needs no code
change — it narrows an already-filtered registry — only a regression test confirming it never
reintroduces a blocked tool.

Blocked entries (`{toolkit, tool, reason}` per entry, recorded via
`record_toolkit_governance_warning()` as `filter_toolkits_by_policy` drops each one) are
surfaced through the new dedicated channel described above:
`_forward_toolkit_governance_warnings_to_request()` reads and clears them and stashes the list
into `request.metadata[TOOLKIT_GOVERNANCE_WARNINGS_METADATA_KEY]`, called at the same point in
`get_tools()` where `_forward_mcp_auth_warnings_to_request()` already runs today (toolkit_service.py:1023).
Same response/metadata mechanism as the MCP precedent, own key, own ContextVar. No new
notification system, no new screen.

### 2. Workflow tool-step — `tool_node.py::_execute_regular_tool()`

Before `ToolsService.find_tool_from_config()` (line 214), resolve the toolkit via
`find_toolkit_for_tool(user, tool_name, strict=True)` (fail-closed on ambiguity, matching
workflow save-time's own convention) and run the existing raise-shaped check so the step
raises with toolkit+policy identification — the same failure shape the step already uses for
other errors (e.g. its "Tool not found" `ValueError`). This route is raise-shaped: the step
aborts and the governing reason travels in the raised exception itself, so nothing is written
to the new toolkit-governance-warnings channel here — that channel exists for the
filter-and-continue routes, where the run keeps going and the blocked entry would otherwise go
unreported.

### 3. Tool invocation API — `ToolExecutionService.invoke()`

Both sub-paths lack a shared chokepoint, so both need their own call, ideally hoisted to the
top of `invoke()` (line 108) so it runs once before branching:
- `invoke_tool_with_direct_creds()` (line 144) resolves no toolkit today at all; the added
  `find_toolkit_for_tool(strict=True)` + raise-shaped check is new machinery for this sub-path.
- `invoke_tool_with_system_integration()` (line 241) is otherwise covered transitively wherever
  it reaches `get_core_tools()` or `find_tool_by_invoke_request()`, but hoisting the check to
  `invoke()`'s entry avoids depending on either branch's internals.

Also raise-shaped, same reasoning as route 2: the call is refused outright and the reason is
carried by the raised exception, not by the warnings channel.

### 4. Hedging — `HedgingToolService`

> **Amendment (post-plan, reflects current staged state):** this route's enforcement has
> been reverted. `HedgingToolService.get_tool_definition()`/`instantiate()` no longer take a
> `user` param, no longer call `is_tool_approved_by_policy`/`enforce_toolkit_policy_for_tools`,
> and `HedgedAssistantHandler` no longer passes `self.user` through. The governance-specific
> tests this route added (`TestGetToolDefinitionGovernance` in
> `test_hedging_tool_service.py`) have been removed. Routes 1–3 and 5–7 below are unaffected.
> Note: `tests/codemie/service/test_toolkit_governance_runtime_enforcement_crosspath.py`'s
> `test_hedging_instantiate_unchanged_when_policy_off` still calls
> `HedgingToolService.instantiate(cfg, Mock())` with the now-removed `user` arg and was not
> updated alongside this revert — flagged, not fixed here.

`get_tool_definition()` / `instantiate()` (lines 38, 47) resolve from the raw
`toolkit_provider.get_hedgeable_toolkits()` registry. Add a filter-shaped check: if the
resolved hedge tool's toolkit is not approved, return the same "no hedge tool available" result
already used when no hedge config matches, so `HedgedAssistantHandler` falls through to the
standard agent pipeline — which applies route 1's filtering independently on the same turn.
Because that fallback lands back on route 1's `get_tools()` for the same turn, the blocked hedge
tool (if still present in the assistant's configured/auto-selected toolkits) is reported there
through the same channel; `HedgingToolService` itself does not write to the warnings channel —
it has no request/metadata object in scope at this point, and duplicating the report would be
redundant with route 1's.

## Cross-cutting

- Every new call site calls `resolve_toolkit_policy(user)` fresh, uncached — this alone
  satisfies "policy change applies on the next turn/run without a restart," and "administrator
  re-approves → works again without re-adding," since nothing here writes back to storage.
- Flag-off or no-policy-set: every new call site inherits the existing `None` short-circuit —
  zero behavior change, zero extra table reads, on all five routes.
- No route mutates stored configuration (`assistant.toolkits`, skill records, workflow config)
  — filtering and raising both operate only on the resolved run-time list.

## Non-goals

- Defining or storing the approved list or the feature flag (toolkit-policy story, merged).
- Save-time rejection (save-path enforcement story, merged).
- Any owner notification beyond the response/metadata channel described above — no new
  notification system, no proactive push, no reuse of the unrelated MCP-auth-warnings channel.
- Any new or changed user-facing screen.
- Provider/DSP hedge tools (`invoke_provider_tool`) — excluded from built-in toolkit governance
  per the policy story's own scope.
- Changing `SmartToolSelector`'s internal selection logic.

## Testing approach

One dedicated test per call site — saved-assistant chat, ad-hoc chat toolkits, skill-attached
tool, smart-selection regression, workflow tool-step, both tool-invocation-API sub-paths,
hedging — in the existing homes the analysis names (`test_toolkit_service.py`,
`test_assistant.py`, `test_tool_node_context.py`, `test_tool_execution_service.py`,
`test_tool.py`, `test_hedging_tool_service.py`), mirroring
`test_toolkit_governance_enforcement_crosspath.py`'s per-site structure. Plus one flag-off /
no-policy regression pass exercising all five routes to prove zero behavior change. Plus a unit
test for the new `toolkit_governance_warnings` module itself (record/get/clear-on-read),
mirroring the existing coverage pattern for `auth_warnings.py`, and one test confirming
`ToolkitService` forwards its collected entries under
`TOOLKIT_GOVERNANCE_WARNINGS_METADATA_KEY` and that this key never collides with
`MCP_AUTH_WARNINGS_METADATA_KEY` in the same response.

## Open risks

- Hedge-tool toolkit-name alignment: whether `get_hedgeable_toolkits()`'s grouping matches
  `ToolkitGovernancePolicy.approved_toolkits` keys (validated elsewhere against
  `ToolsInfoService.get_tools_info()`) is unconfirmed and must be verified during
  implementation, not assumed.
- Where `request.metadata[TOOLKIT_GOVERNANCE_WARNINGS_METADATA_KEY]` is actually consumed or
  rendered downstream (which UI surface or API caller reads response metadata) was not traced
  end-to-end in Stage 1 research. Because this is a new, purpose-built key rather than a reuse
  of the MCP channel, there is no existing renderer to inherit; this spec establishes the write
  side only (collect → forward into metadata, mirroring the MCP pattern's own working
  precedent) and leaves confirming or wiring the read/render side to implementation, consistent
  with this story's own scope boundary that excludes any new UI.
- Exact exception type/HTTP status for the two raise-shaped routes is left to implementation:
  reuse `ValidationException` for consistency with the existing save-time precedent; final
  HTTP mapping follows whatever handler already converts it today.
