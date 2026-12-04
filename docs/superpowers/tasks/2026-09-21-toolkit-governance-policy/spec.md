# Spec: Built-in Toolkit Governance Policy (Contract Only)

## Story

As a platform administrator, I want the approved list of built-in toolkits and tools to be a
stored platform decision, so there is one authoritative answer to "which toolkits and tools may
be used here" for every save and run-time check to read later.

This slice defines and stores that contract. It enforces nothing — no save-time or run-time
check reads it yet (later stories).

## Feature flag

> **Amendment (post-plan, reflects current staged state):** the flag id, its declared label,
> and the policy router's path/tag were later renamed from `toolkitGovernance`/"Toolkit
> Governance"/`/toolkit-governance/policy` to `toolkitManagement`/"Toolkit Management"/
> `/toolkit-management/policy`. Internal names (`toolkit_governance_service.py`,
> `ToolkitGovernancePolicy`, the `toolkit_governance_policy` table) were not renamed.

Add `features:toolkitManagement` as a new `SettingDeclaration` (SWITCH field) in
`src/codemie/service/customer_config_declarations.py`'s `DECLARATIONS` tuple, mirroring the
`WEB_SEARCH` / `SCHEDULERS` entries, plus a matching entry in
`config/customer/customer-config.yaml` (`enabled: false`). Declaring it here — not only in
YAML — is what lets an admin turn it on without a redeploy (`OverrideCache` publish/refresh,
same as every other declared flag). Off is the shipped default: `CustomerConfig.is_feature_enabled("toolkitManagement")`
returns `False` when unset, matching every other `features:*` flag.

Unrelated: `features:tool_permissions` governs tool-call confirmation, not availability — not
touched here.

## Policy store

A new dedicated SQLModel table, `toolkit_governance_policy` (module
`src/codemie/rest_api/models/toolkit_governance_policy.py`, Alembic migration under
`src/external/alembic/versions/`), analogous to `MCPConfig` — the customer-config declarations'
field vocabulary (SWITCH/INPUT/TEXTAREA, `DynamicConfig.value` capped at 10000 chars) has no
list/object field type, so the approved-list payload cannot live there. The flag above only gates
*whether* the store is consulted; the list itself lives here, platform-wide, single row.

A new service module (analogous to `mcp_config_service.py`) owns validation, persistence and
audit for this table.

### Data shape

```
ToolkitPolicyEntry:
  toolkit: str              # matches ToolSet value / toolkit_class.get_definition().toolkit
  tools: list[str] | None   # None = every tool of this toolkit is approved (now and later);
                             # a list = only these tool names of THIS toolkit are approved

ToolkitGovernancePolicy:
  approved_toolkits: list[ToolkitPolicyEntry]
```

Tool names are interpreted only within their owning toolkit entry, never globally — this is what
lets two toolkits expose a same-named tool and be governed independently (no compound identity
type exists in `toolkit_provider.py`/`models.py` today; the policy schema supplies the
disambiguation the registry itself doesn't).

**Unset vs. empty are different states and must stay distinguishable through the whole path:**
no row ever written resolves to "governance has no opinion" — every shipped toolkit/tool stays
available, matching today's behavior. A row with `approved_toolkits: []` is a configured,
maximally-restrictive policy — nothing built-in is approved. This is what makes "a new toolkit
shipped later is unavailable until approved" hold even when an admin's existing non-empty list
simply doesn't mention it yet.

## Resolution contract

A resolution function, e.g. `resolve_toolkit_policy() -> ToolkitGovernancePolicy | None`, is the
one read call any future save/run-time check (and this story's own tests) will use. It checks
`customer_config.is_feature_enabled("toolkitManagement")` first and returns `None` — a "governance
not in effect" sentinel — without touching the policy table at all when the flag is off. This is
a structural requirement, not just a behavioral one: off must mean zero store reads. When the flag
is on and no row exists, it returns a policy equivalent to "everything available" (or `None` with
the same caller-visible meaning — the plan stage picks the concrete sentinel; the contract is
"caller cannot tell governance apart from being off, except that the flag reads true").

## Write endpoint

One new router exposing:
- `PUT` — full-replacement write of `approved_toolkits` (replace, not merge, mirroring
  `customer_config_service.save_setting`). Validates every submitted `toolkit` against
  `toolkit_provider.get_available_toolkits()` and every submitted tool name against that
  toolkit's actual current tools; an unknown id rejects the whole write with 400 and leaves the
  stored policy unchanged. On success, records an activity-audit event under a new
  `ActivityDomain.TOOLKIT_GOVERNANCE` (new domain — this store is explicitly separate from
  customer-config's).
- `GET` — returns the current stored policy verbatim (empty/absent state included), so the
  writer can confirm their own write immediately and later stages have something to call.

Both routes are gated by the existing `admin_access_only` dependency (checks
`user.is_admin_or_maintainer` despite its name; already used by `mcp_config.py` /
`dynamic_config.py`). A project admin alone does not qualify, per
`tests/codemie/rest_api/security/test_customer_config_write_guard.py`'s established pattern. A
non-admin/maintainer write attempt is refused (403) and the stored policy is unchanged — no new
RBAC primitive is needed.

## Acceptance criteria

- Flag off → resolution reports governance not in effect; zero reads against the policy table.
- Flag declared in `customer_config_declarations.py` → toggling it takes effect without a
  redeploy (existing `OverrideCache` mechanism).
- Flag on, no policy row → resolution reports every shipped toolkit/tool available, unchanged
  from today.
- Admin/maintainer PUTs an approved list → it becomes the effective policy without a redeploy
  (plain DB read or an equivalent cache, no restart required).
- Approving a toolkit with a narrowed `tools` list approves only those tools of that toolkit.
- Two toolkits with a same-named tool, approved in only one → approved for that toolkit's entry
  only.
- A later-shipped toolkit is absent from an existing non-empty approved list → unavailable until
  explicitly added.
- Non-admin/non-maintainer PUT → 403, stored policy unchanged.

Test precedents to extend: `tests/codemie/rest_api/security/test_customer_config_write_guard.py`
(RBAC pattern), `tests/codemie/service/tools/test_toolkit_web_search_flag.py` and the
`test_customer_config_*` suite (flag pattern).

## Non-goals

- Enforcing this policy on assistant saves or at run time — later stories.
- Any user-facing screen for curating the approved list.
- Provider toolkits, plugin tools and chat add-ons — stay platform-wide and ungoverned, as today.
- Any project-level policy layer — governance is platform-wide only.
- A discovery/listing endpoint for "what toolkits exist to be governed" — the admin sources ids
  from the existing `ToolSet` enum and toolkit definitions directly.
- Changing `codemie_tools/base/toolkit_provider.py` or `models.py` — read-only inputs here.
