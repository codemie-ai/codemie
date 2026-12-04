# Spec: Governance-filtered discovery for GET /assistants/tools and GET /assistants/hedgeable_tools

## Problem

Toolkit governance already blocks unapproved toolkits/tools at save time and at runtime (`src/codemie/service/toolkit_governance_service.py`), but the two discovery endpoints a client uses to populate "what tools can I pick" when configuring an assistant — `GET /assistants/tools` and `GET /assistants/hedgeable_tools` (`src/codemie/rest_api/routers/assistant.py:504-526`) — still return the full, unfiltered catalog. A user can select something discovery shows as available and have it rejected later by enforcement. This spec closes that gap by making the two discovery endpoints apply the same resolved governance policy that enforcement already uses, while still letting an admin see the full, unfiltered catalog for a governance-administration frontend page.

> **Amendment (post-plan, reflects current staged state):** `GET /assistants/hedgeable_tools`'s
> filtering has since been reverted (see the note on Task 2 in `plan.md`) — it unconditionally
> returns `ToolsInfoService.get_hedgeable_tools_info(user=user)` again, with no
> `include_unapproved` param. Everything below describing `GET /assistants/hedgeable_tools`'s
> filtering/bypass behavior reflects the original design, not the current code. `GET
> /assistants/tools` is unaffected and still filters as specified.

## Approach

### Governance filtering (default behavior)

Add governance filtering at the router layer only, in `get_tools` and `get_hedgeable_tools`. Each handler, after obtaining its catalog from `ToolsInfoService` as it does today, additionally resolves the caller's governance policy and filters the catalog against it before returning:

- Drop any toolkit absent from the policy's approved set.
- For a toolkit that is approved but has a tool-level restriction, keep the toolkit and prune its `tools` list to only the approved tool names.
- Leave an approved toolkit with no tool-level restriction unchanged.
- When governance is disabled or no policy row exists (`resolve_toolkit_policy` returns `None`, or returns a policy whose `approved_toolkits` is empty), apply no filtering — the response is byte-for-byte what it is today.

The exact mechanism for reconciling the two catalogs' different shapes — `get_tools_info(show_for_ui=True)` returns plain `dict` entries, `get_hedgeable_tools_info()` returns live `ToolKit` pydantic instances, and the existing filter primitive `filter_toolkits_by_policy` (`toolkit_governance_service.py:188`) is written against pydantic `ToolKitDetails`/`ToolDetails` — is an implementation choice for the planning stage, not fixed here. Any mechanism chosen (adapting the catalog into the existing pydantic shape before filtering, or an equivalent non-raising filter) must satisfy one hard constraint: **it must not change the observable behavior of `filter_toolkits_by_policy`'s existing caller, `ToolkitService.get_tools` (`toolkit_service.py:538-544`), or of any other caller of `get_tools_info`/`get_hedgeable_tools_info`.** Both endpoints already declare `response_model=list[ToolKit]`, so returning filtered pydantic instances or filtered dicts are equally valid from the router's contract — FastAPI serializes either through that response model.

Both routes resolve the policy per the authenticated `user` already passed into their current `ToolsInfoService` calls, consistent with how every other governance call site resolves policy.

No new observability is added for discovery-time filtering (no logging, no warning channel analogous to the chat flow's `request.metadata["toolkit_governance_warnings"]`): these are plain GETs with no request/response channel for that, and nothing in the ticket asks for it. Filtering here is silent, matching `filter_toolkits_by_policy`'s own "never raises, just drops" contract.

### Admin bypass: full, unfiltered catalog for the governance admin page

Both endpoints additionally accept a boolean query parameter, `include_unapproved` (default `false`), named consistently with this router's existing boolean-flag query params (e.g. `include_tool_errors` at `assistant.py:969`). When `include_unapproved=true` **and** the caller is authorized, governance filtering is skipped entirely for that request and the handler returns the full catalog exactly as it does today with no `include_unapproved` param at all — i.e. this is a bypass of the new filtering added by this spec, not a third filtering mode.

Authorization for the bypass reuses the existing admin/maintainer check already in this codebase: `User.is_admin_or_maintainer` (`src/codemie/rest_api/security/user.py:93`, backed by `is_admin_or_maintainer()` in `src/codemie/rest_api/security/permissions.py`) is the same check that already gates the governance policy admin endpoints, `PUT`/`GET /v1/toolkit-management/policy` (renamed post-plan from `/v1/toolkit-governance/policy`), via the `admin_access_only` dependency (`src/codemie/rest_api/security/authentication.py:180`, wired in `src/codemie/rest_api/routers/toolkit_governance.py:42,56`). No new role, permission, or admin concept is introduced — this task reuses the role that is already the authorization boundary for the rest of the toolkit-governance feature.

Because the bypass is conditional on the query parameter while `admin_access_only` as a FastAPI dependency enforces unconditionally, the handler must perform the role check itself only when `include_unapproved=true` (e.g. by checking `user.is_admin_or_maintainer` directly, or by invoking the same logic `admin_access_only` encapsulates) rather than adding `admin_access_only` to the route's unconditional `dependencies=`. Whether that is a direct property check, a call to a shared helper, or a refactor of `admin_access_only` into a reusable predicate is an implementation choice for the planning stage.

When `include_unapproved=true` is supplied by a caller who is **not** admin/maintainer, the request is rejected with `403 Forbidden`, matching this codebase's existing pattern for a role-gated capability: `admin_access_only` and `_deny_unless_admin_or_maintainer` (`authentication.py:180,194`) both raise rather than silently falling back to a degraded response when the role check fails. A silent fallback to the filtered response would be the one behavior with no precedent anywhere this role check is already used in this router family.

## Acceptance Criteria

- Governance enabled + policy exists, no `include_unapproved` param (or `include_unapproved=false`): `GET /assistants/tools` returns only toolkits/tools approved by the resolved policy.
- Governance enabled + policy exists, no `include_unapproved` param (or `include_unapproved=false`): `GET /assistants/hedgeable_tools` returns only toolkits/tools approved by the resolved policy.
- A toolkit approved with a partial tool list: both endpoints keep the toolkit and prune `tools` to the approved subset.
- Governance disabled (flag off, or no policy row): both endpoints return exactly what they return today — no behavior change.
- Every other caller of `ToolsInfoService.get_tools_info` / `get_hedgeable_tools_info` enumerated in `technical-analysis.md` §2 (settings-config enrichment in `_build_assistant_detail_response`, governance's own `_validate()` and `_resolve_hedge_only_toolkit_for_tool()` fallback, `tool_service.py`, the legacy `tool.py` route, workflow validation, the AI-generator services, ES toolkit indexing, the one-time migration script) continues to receive the full, unfiltered catalog, unchanged.
- `include_unapproved=true`, caller has `is_admin_or_maintainer == True`: `GET /assistants/tools` returns the full, unfiltered catalog — identical to the response with no governance filtering applied — regardless of governance flag state or policy content.
- `include_unapproved=true`, caller has `is_admin_or_maintainer == True`: `GET /assistants/hedgeable_tools` returns the full, unfiltered catalog, same as above.
- `include_unapproved=true`, caller does **not** have `is_admin_or_maintainer`: the request is rejected with `403 Forbidden` on both endpoints; the response body is not the filtered catalog or any catalog at all.
- `include_unapproved` omitted or `false`, for any caller including an admin/maintainer: behavior is unchanged from the governance-filtering ACs above — the bypass only activates when explicitly requested.

## Non-Goals

- Defining, storing, or administering the approved-toolkit list or the `toolkitManagement`
  feature flag (renamed post-plan from `toolkitGovernance`) — already shipped in the prior
  policy story.
- Save-time rejection of an unapproved selection — already shipped.
- Run-time blocking of an already-stored, unapproved selection — already shipped.
- Deployment-template validation at startup.
- Any user-facing UI change, including the admin page itself — this spec covers only the backend bypass the admin page will call.
- Changing `ToolsInfoService.get_tools_info`/`get_hedgeable_tools_info` themselves, or any other caller's behavior — filtering (and its bypass) is scoped to the two router handlers (or a wrapper used exclusively by them).
- Adding a warnings/observability channel for filtered-out discovery entries.
- Changing `filter_toolkits_by_policy`'s existing contract for its existing caller (`ToolkitService.get_tools`).
- Introducing a new "governance-admin" role, permission, or scope distinct from the existing admin/maintainer role — the bypass reuses `User.is_admin_or_maintainer`, the same check already gating `/v1/toolkit-management/policy`.
- Extending the `include_unapproved` bypass, or admin-role gating, to any endpoint other than these two.

## Addendum: Workflow tool toolkit display (`GET /workflows/id/{workflow_id}`)

> **Added post-spec (reflects current staged state):** tracked in this same task folder
> because it belongs to the EPMCDME-15095 toolkit-governance epic, not because it extends
> the discovery-filter scope above. Unlike `GET /assistants/tools`/`GET
> /assistants/hedgeable_tools`, this is not a filtering feature — it never removes a tool
> from a response. It adds a display-only `toolkit` field so a workflow-editing or
> governance-review UI can show which toolkit each configured tool step belongs to,
> including a tool currently blocked by governance policy.

### Problem

A workflow's tool steps (`WorkflowTool`) and an assistant's nested tools
(`WorkflowAssistantTool`) are stored and returned by name only (`tool`/`name`), with no
toolkit grouping. A governance-review UI inspecting an existing workflow — including one
that references a tool later blocked by policy — has no way to show which toolkit a tool
belongs to without re-deriving it client-side.

### Approach

`GET /workflows/id/{workflow_id}` (`get_workflow` in `src/codemie/rest_api/routers/workflow.py`)
resolves each tool's toolkit after loading the workflow config and before returning it:

- A new in-memory-only `toolkit: Optional[str] = None` field is added to both
  `WorkflowAssistantTool` and `WorkflowTool` (`workflow_models.py`). It is not persisted —
  it is populated fresh on every `GET` by `_enrich_tools_with_toolkit_metadata`.
- For every top-level tool in `workflow_config.tools` and every tool nested in
  `workflow_config.assistants[*].tools`, the handler calls
  `ToolsService.find_toolkit_for_tool(user, tool_name)` — the existing unfiltered,
  policy-blind lookup — and sets `.toolkit` from its result.
- Using the policy-blind lookup (not `filter_toolkits_by_policy` or any governance-aware
  resolver) is deliberate: a tool currently blocked by governance must still resolve to its
  real toolkit name for display, rather than appearing unresolvable.
- A `WorkflowTool` with `mcp_server` set is skipped — it is not a governed toolkit catalog
  entry, so no lookup is attempted.
- A `ValueError` (tool genuinely unresolvable) is swallowed silently; `toolkit` stays
  `None`. Any other exception is logged as a warning and swallowed; `toolkit` stays `None`.
  Toolkit-metadata resolution must never fail the request.

### Acceptance Criteria

- `GET /workflows/id/{workflow_id}` includes `toolkit` on every top-level tool step and
  every assistant-nested tool in the response.
- A tool approved by governance policy and a tool currently blocked by governance policy
  both resolve to their real toolkit name — this endpoint's lookup is unfiltered.
- A tool step with `mcp_server` set returns `toolkit: null` and never calls
  `find_toolkit_for_tool`.
- A genuinely unresolvable tool name returns `toolkit: null` without raising.
- An unexpected error from the lookup is logged and returns `toolkit: null` without
  raising or failing the request.
- A top-level tool and a different tool nested in an assistant both resolve correctly in
  the same response — one's resolution/mutation does not affect the other.
- A workflow with no tools and no assistants returns successfully without calling the
  resolver.

## Open Risks

- `filter_toolkits_by_policy` has never been exercised against a plain-dict catalog item or a bare `codemie_tools.base.models.ToolKit` instance (only against `ToolKitDetails`/`ToolDetails`); whichever reconciliation mechanism the plan picks will need new test coverage proving it, since there is no existing test to extend.
- Neither discovery endpoint has any existing test today (flag-on or flag-off), so this work establishes first-time baseline coverage simultaneously with governance coverage — there's no pre-existing "unfiltered" test to diff against for the flag-off acceptance criterion.
- No existing test in this codebase exercises a query-param-conditional role check inline in a handler body; the only precedent for `is_admin_or_maintainer`/`admin_access_only` is unconditional, route-level `dependencies=` gating (`toolkit_governance.py`). The plan will need new tests for both the allow branch (admin + param) and the reject branch (non-admin + param), since no existing test is close enough to extend.
- Whether the planning stage implements the conditional admin check as a direct `user.is_admin_or_maintainer` read, a call into the same logic `admin_access_only` wraps, or a small refactor to share the predicate between the dependency and the inline check, is left open deliberately — all three are consistent with this spec and the choice has no behavioral consequence for the ACs above.
