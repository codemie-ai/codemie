# Technical Research

**Task**: toolkit governance policy store, customer-config feature flag, admin/maintainer RBAC write endpoint, built-in toolkit/tool registry
**Generated**: 2026-09-21T00:00:00Z
**Research path**: filesystem

---

## 1. Original Context

Story: As a platform administrator, I want the approved list of built-in toolkits and tools to be a stored platform decision, so that there is one authoritative answer to "which toolkits and tools may be used here" for every save and run-time check to read.

Background: Built-in toolkit governance is a separate feature from MCP catalogue governance, with its own switches and its own store; neither feature blocks the other. The whole feature sits behind one new customer-config flag, features:toolkitGovernance. Off is the shipped default (today's behaviour everywhere). The flag must also be declared in customer_config_declarations.py — that registry currently holds only features:webSearch and features:schedulersView, so a flag merely added to the YAML still needs a redeploy to take effect. features:tool_permissions already exists and is unrelated (governs tool-call confirmation policy, not tool availability).

This slice defines the contract and enforces nothing. Covers only toolkits shipped with the platform; provider toolkits, plugin tools and chat add-ons are unchanged. Governance is an opt-in approved list — no list means everything stays available; once a list is set, anything not on it (including future toolkits) is unavailable. Approval works at toolkit and individual-tool level — toolkits/tools must be identified precisely enough to key a policy on, since two toolkits can expose a tool of the same name. Only admins/maintainers can write the policy; the effective policy must resolve without a redeploy.

Out of scope: enforcing the policy on saves/run time (later stories), any user-facing screen, provider toolkits/plugin tools/chat add-ons, project-level policy layer.

---

## 2. Codebase Findings

### Existing Implementations

**Customer-config feature-flag mechanism** (the piece `features:toolkitGovernance` must join):
- `src/codemie/service/customer_config_declarations.py` — the registry the story names directly. Currently holds exactly four declarations: `CHAT_DISCLAIMER`, `RELEASE_NOTES_RECENT_COUNT`, `WEB_SEARCH` (`features:webSearch`), `SCHEDULERS` (`features:schedulersView`), collected in the `DECLARATIONS` tuple. Each `SettingDeclaration` carries a `component_id`, `label`, `description`, and a list of `FieldDeclaration` (`name`, `type` ∈ {SWITCH, INPUT, TEXTAREA}, `max_length`, `pattern`, `markup`). `by_component_id()` / `by_key()` are the lookup functions; `build_key()` derives the dynamic-config row key (`CUSTOMER_CONFIG__FEATURES__TOOLKIT_GOVERNANCE` for `features:toolkitGovernance`).
- `src/codemie/configs/customer_config.py` — `CustomerConfig` singleton (`customer_config`) loaded from `config/customer/customer-config.yaml`. `is_feature_enabled(feature_key)` resolves `features:<feature_key>` and defaults to `False` (disabled) when the component is absent — the mechanism that makes "off" the default for an undeclared/unset flag. `_apply_feature_env_override()` auto-derives a `FEATURE_<SCREAMING_SNAKE>` env override for any `features:*` YAML component (no explicit registration needed for the env override itself). `get_feature_setting(feature_key, setting_name, default)` reads an arbitrary extra field from a feature's resolved settings — already used this way by `tool_permissions_service.py` for `min_tool_call_policy`, so a feature can carry more than a boolean today.
- `src/codemie/configs/component_resolution.py` — the shared resolve rule (`resolve`, `resolve_all`, `apply_override`) that layers a published in-process `_snapshot` (DB overrides) over YAML per field. `ComponentSetting` allows extra fields (`extra="allow"`) but only `bool | str | None`-typed named fields plus arbitrary extras — there is no first-class list/object field type in the SWITCH/INPUT/TEXTAREA vocabulary.
- `src/codemie/service/customer_config_service.py` — the write path: `save_setting()` / `reset_setting()` validate a payload against its `SettingDeclaration` (`validate_and_sanitize`, rejecting undeclared fields), persist as a JSON string via `DynamicConfigService.aset()` under the declaration's derived key, `refresh_overrides()` to republish the in-process snapshot, and write an activity-audit event (`ActivityDomain.CUSTOMER_CONFIG`). `OverrideCache` (TTL from `config.CUSTOMER_CONFIG_CACHE_TTL_SECONDS`) is what lets a write resolve without a redeploy: the writing pod invalidates immediately, other pods pick it up within the TTL, and a DB outage falls back to the last good snapshot (then YAML).
- `src/codemie/rest_api/routers/customer_config.py` — `GET /v1/config` (public, resolved+enabled components only), `GET /v1/config/declarations`, `PUT/DELETE /v1/config/declarations/{component_id}` gated by `Depends(require_customer_config_write)`.
- `config/customer/customer-config.yaml` — lines 125–309 list ~20 `features:*` entries (`features:webSearch`, `features:schedulersView`, `features:tool_permissions`, etc.) plus non-prefixed governance toggles such as `mcpCustomServersDisabled` (line 252, default `false`).

**RBAC for platform-wide writes** (the pattern for the new write endpoint):
- `src/codemie/rest_api/security/authentication.py` — `admin_access_only` (despite its name, checks `user.is_admin_or_maintainer`, used already by `mcp_config.py` and `dynamic_config.py` routers), `require_customer_config_write` / `_deny_unless_admin_or_maintainer` (customer-config-specific alias of the same check, logs `domain="customer_config"`), `admin_or_maintainer_access_only`, `maintainer_access_only`. All raise `ExtendedHTTPException(code=403, ...)`.
- `src/codemie/rest_api/security/permissions.py` — `is_admin_or_maintainer(user)`, the single predicate (`user.is_admin or user.is_maintainer`) all the above call through `User.is_admin_or_maintainer` (`src/codemie/rest_api/security/user.py`).
- `src/external/alembic/versions/9b1c2d3e4f5a_add_users_is_maintainer.py` — the migration that added `is_maintainer` to the `users` table; a project admin (`admin_project_names`) explicitly does **not** qualify for platform-wide writes (asserted by `test_customer_config_write_guard.py::test_project_admin_may_not_write`).

**Built-in toolkit/tool registry** (what the approved list must be able to name):
- `src/codemie_tools/base/toolkit_provider.py` — the actual registry. `get_available_toolkits()` discovers every `DiscoverableToolkit` subclass by recursively scanning the `codemie_tools` package (`__CODEMIE_TOOLS_ALLOWED_PACKAGES`); `get_toolkit(name)` finds one by matching `toolkit_class.get_definition().toolkit == name`; `get_tools()` flattens every toolkit's `ToolKit.tools` into one global list; **`get_tool(name)` matches by tool name alone across all toolkits, with no toolkit qualifier** — the first toolkit whose tool list contains that name wins.
- `src/codemie_tools/base/models.py` — `ToolSet(str, Enum)` lists the built-in toolkit identifiers (`GIT`, `RESEARCH`, `DATA_MANAGEMENT`, `VISION`, `CLOUD`, `PLUGIN`, `ADMIN`, `ACCESS_MANAGEMENT`, `PROJECT_MANAGEMENT`, `OPEN_API`, etc. — string values like `"Git"`, `"Research"`). `Tool(BaseModel)` has `name`, `label`, `description`, `deprecated`, `settings_config`; `ToolKit(BaseModel)` has `toolkit: str`, `tools: List[Tool]`, `is_external: bool`. Neither model carries a compound `(toolkit, tool)` identity type today — a `Tool` is identified by `name` alone once detached from its `ToolKit`.
- `src/codemie/service/tools/tool_metadata_service.py` — `ToolMetadataService._get_tool_and_toolkit_definitions(tool_name, toolkit_name)` looks up the toolkit class by `toolkit_name` but resolves the **tool** definition via the toolkit-agnostic `toolkit_provider.get_tool(tool_name)` — i.e. the current runtime lookup path does not disambiguate a tool name that exists in two toolkits. `INTERNAL_TOOLKITS = (ToolSet.PLUGIN.value, ToolSet.GIT.value)` marks toolkits treated specially elsewhere.
- `src/codemie/service/tools/toolkit_service.py` — `ToolkitService` is the consumer that would eventually enforce a governance policy (out of scope here): `get_toolkit_methods()` maps `ToolSet` values to factory lambdas, `_initialize_tool()` / `_initialize_toolkit_tools()` walk an assistant's configured `ToolKitDetails`/`Tool` list and call `ToolMetadataService._get_tool_and_toolkit_definitions` per tool, `filter_tools()` keeps only tools the assistant actually selected. None of this path currently reads any governance/approval state.
- `src/codemie/rest_api/models/assistant.py` — `ToolKitDetails(ToolKit)` (adds `settings`, `auto_credentials_lookup`) is how a toolkit selection is actually persisted on an `Assistant`.

**Analogous "separate feature, own store" precedent** (MCP catalogue governance, explicitly named in the story as the sibling feature):
- `mcpCustomServersDisabled` in `customer-config.yaml` is a bare boolean switch (not even under `features:`), read via `customer_config.is_component_enabled("mcpCustomServersDisabled")` in `src/codemie/service/mcp/access_control.py` (`MCPAccessControlService.validate_on_save` / `filter_for_runtime`). The actual governed catalogue is not the customer-config system at all — it's the dedicated `MCPConfig` SQLModel table (`src/codemie/rest_api/models/mcp_config.py`, `__tablename__ = "mcp_configs"`, fields `is_active`, `is_public`, `is_system`, JSONB `config`/`categories`), CRUD'd through `src/codemie/rest_api/routers/mcp_config.py` under `Depends(admin_access_only)`, and served by `src/codemie/service/mcp_config_service.py`. This is the concrete precedent for "one boolean customer-config switch gates a feature whose real policy data lives in its own dedicated table with its own admin-only router" — the shape the story asks for.
- `src/codemie/rest_api/models/dynamic_config.py` — the generic key/value store underlying customer-config overrides. `DynamicConfig.value` is `SQLField(max_length=10000)`, stored as a JSON string per declared component; this is the ceiling on what could be squeezed through the declarations mechanism versus a purpose-built table.

### Architecture and Layers Affected

- **Configuration layer**: `customer_config_declarations.py` (new declaration), `config/customer/customer-config.yaml` (new YAML entry), `customer_config.py` / `component_resolution.py` (read path, unchanged).
- **API layer**: a new router (or an existing one extended) for the write endpoint, following `customer_config.py` / `mcp_config.py` / `dynamic_config.py` conventions (`APIRouter`, `Depends(authenticate)`, an admin/maintainer dependency).
- **Service layer**: a new service analogous to `customer_config_service.py` (validation, persistence, refresh-without-redeploy) or `mcp_config_service.py` (dedicated-table CRUD), depending on how the policy store is shaped.
- **Data layer**: either the existing `DynamicConfig` generic table (if the policy fits its string-value/10000-char constraint and declaration vocabulary) or a new SQLModel table analogous to `MCPConfig` (if the policy needs structured toolkit/tool identity records) — this is a design decision, not something the codebase already answers.
- **Security layer**: reuse of `admin_access_only` / `require_customer_config_write`-style dependency; no new RBAC primitive appears necessary since `is_admin_or_maintainer` already exists.
- **Built-in toolkit/tool registry**: `codemie_tools/base/toolkit_provider.py` and `models.py` are read-only inputs to this story (the source of truth for which toolkits/tools exist to be governed) — this story does not change them, since enforcement is out of scope.

### Integration Points

- `customer_config.is_feature_enabled("toolkitGovernance")` is the read call any future enforcement code (and this story's own tests) will use to check the flag.
- `DynamicConfigService` (`src/codemie/service/dynamic_config_service.py`) is the existing async/sync CRUD layer over the `dynamic_config` table — both the customer-config override path and any bespoke policy-store path that reuses key/value storage would go through it.
- `toolkit_provider.get_available_toolkits()` / `get_tools()` / `ToolSet` are the enumeration the admin-facing "list what's governable" surface (if built) or the policy's own validation (rejecting an unknown toolkit/tool id) would call.
- `ActivityEventCreate` / `activity_event_repository` (`src/codemie/service/activity/activity_repository.py`) is the audit-trail pattern `customer_config_service.py` already uses for setting changes (`ActivityDomain.CUSTOMER_CONFIG`); no `ActivityDomain` exists yet for toolkit governance specifically.

### Patterns and Conventions

- Feature IDs: `features:<camelCaseKey>`; `build_key()` deterministically derives the storage key from the id.
- A `SettingDeclaration` is the unit of "editable dynamic config"; fields are constrained to SWITCH (bool) / INPUT (str) / TEXTAREA (str, optional markdown). There is no declared field type for a list of ids or a structured object — any richer approved-list payload has historically been given its own table (`MCPConfig`) rather than forced through this declaration vocabulary.
- Read-through-write consistency: `customer_config_service.list_settings()` reads via `_load_overrides()` directly (bypassing the TTL cache) so an admin sees their own write immediately; the TTL cache (`OverrideCache`) is only for the hot read path.
- RBAC dependency is applied at the router (`Depends(...)` in the route decorator or router-level `dependencies=[...]`), never inline in a service method for these platform-wide settings — `DynamicConfigService.delete()`'s inline `_validate_admin` is the one exception/legacy spot, and even `dynamic_config.py`'s router additionally declares `admin_access_only` at the router level.
- Migrations follow a five/six-character hex-ish revision id + descriptive suffix (`u3v4w5x6y7z8_add_tool_permissions_and_pending_checkpoint.py`, `u2v3w4x5y6z7_add_is_auditor_to_users.py`, `x1y2z3a4b5c6_add_scheduler_runs_table.py`) under `src/external/alembic/versions/`.

---

## 3. Documentation Findings

### Guides and Architecture Docs

- `.ai-run/guides/development/configuration-patterns.md` — customer-config / feature-flag conventions (P0 for the flag piece of this task per `AGENTS.md`'s task classifier, "Development" and "Configuration" rows).
- `.ai-run/guides/api/rest-api-patterns.md` and `.ai-run/guides/api/endpoint-conventions.md` — FastAPI router conventions for the new write endpoint (P0/P1 for "API").
- `.ai-run/guides/data/database-patterns.md` and `.ai-run/guides/data/repository-patterns.md` — SQLModel/session conventions if a new table is chosen for the policy store (P0/P1 for "Database").
- `.ai-run/guides/development/security-patterns.md` — auth/permission conventions (P0 for "Security").
- Not opened in full during this research pass; each is named here so the spec/plan stage loads the P0 guide for whichever category it drives from, per `AGENTS.md`'s "Check Guides First" rule.

### Architectural Decisions

- No ADR exists specifically for toolkit governance. The closest recorded precedent is the MCP-catalogue governance pair already in production: `mcpCustomServersDisabled` (customer-config boolean) + `MCPConfig` (dedicated table with `is_active`/`is_public`) — an unwritten but consistently-applied decision that a governance policy's *data* does not live inside the generic customer-config override system once it is more than a flag.
- `docs/superpowers/runs/20260820-1318-EPMCDME-13983-dynamic-customer-config/design.md` and `requirements.md` document the original design of the dynamic-customer-config / declarations system this story extends — relevant background for why `customer_config_declarations.py` exists as a registry at all (the file's own docstring: "A component absent from this registry is served from YAML only... Making a component dynamic means appending a declaration here — no API, schema or frontend change is required").

### Derived Conventions

- New platform-wide boolean feature: add one `SettingDeclaration` to `customer_config_declarations.py`'s `DECLARATIONS` tuple (mirrors `WEB_SEARCH`/`SCHEDULERS`), add a matching YAML entry, default `enabled: false`.
- New platform-wide RBAC-gated write surface: new/extended `APIRouter` under `/v1/...`, `Depends(authenticate)` plus an admin-or-maintainer dependency (either import `admin_access_only` or add a governance-specific alias like `require_customer_config_write`), a service module owning validation + persistence + audit, and — if resolving without redeploy is required for values beyond the boolean flag itself — the same publish/cache/refresh discipline `customer_config_service.py` and `OverrideCache` demonstrate.

---

## 4. Testing Landscape

### Existing Coverage

- `tests/codemie/service/test_customer_config_declarations.py`, `tests/codemie/service/test_customer_config_service.py`, `tests/codemie/service/test_customer_config_refresh.py`, `tests/codemie/rest_api/routers/test_customer_config_router.py`, `tests/codemie/configs/test_customer_config.py`, `tests/codemie/configs/test_customer_config_override.py`, `tests/codemie/configs/test_component_resolution.py` — full-stack coverage of the existing flag/declaration/override mechanism this story's flag will join.
- `tests/codemie/rest_api/security/test_customer_config_write_guard.py` — exercises the real `require_customer_config_write` guard (admin passes, maintainer passes, project-admin and plain user are rejected with 403) — the direct template for testing the new write endpoint's RBAC.
- `tests/codemie/service/tools/test_toolkit_web_search_flag.py` — an existing precedent for a toolkit-related feature-flag test.
- `tests/codemie/service/tools/test_toolkit_service.py`, `tests/codemie/service/tools/test_tool_metadata_service.py`, `tests/codemie/service/tools/test_missing_integration_tool.py` — coverage of the toolkit/tool registry and resolution path this story's policy would eventually gate (not this slice).
- `tests/codemie/service/test_tool_permissions_service.py`, `tests/codemie/rest_api/models/test_tool_permissions_config.py` — coverage of the unrelated `features:tool_permissions` feature the story explicitly disambiguates from.

### Testing Framework and Patterns

- `pytest` with `pytest.mark.asyncio` for async service/router code; `unittest.mock.patch`/`MagicMock` for patching `customer_config` and `config`.
- `test_customer_config_write_guard.py`'s `_user(**overrides)` factory and `_request(user)` helper (building a `MagicMock` request with `request.state.user`) is the direct pattern for new RBAC tests.
- Router tests typically override FastAPI dependencies (`app.dependency_overrides`) rather than hitting the real guard — hence the write-guard test file's own docstring warning that only it exercises the real dependency.

### Coverage Gaps

- No existing test names a toolkit/tool "approval" or "governance" concept anywhere in the test tree (confirmed by the grep for `approved.*list|allow.*list|policy_store` returning no toolkit-governance hits).
- No test exists yet for `features:toolkitGovernance` (does not exist) or for any new policy-store table/service this story introduces — this is greenfield within an established testing pattern, not a coverage regression.
- The `(toolkit, tool)`-name-collision scenario the story calls out has no existing test or even existing runtime disambiguation (`toolkit_provider.get_tool()` is name-only) — worth flagging for the spec since the storage/identification scheme has nothing to validate against today.

---

## 5. Configuration and Environment

### Environment Variables

- `FEATURE_TOOLKIT_GOVERNANCE` would be auto-derived by `_apply_feature_env_override()` once `features:toolkitGovernance` exists in the YAML — no `config.py` change needed for the flag itself, consistent with every other `features:*` entry.
- `config.CUSTOMER_CONFIG_CACHE_TTL_SECONDS` governs how quickly a written override (including this new flag, once toggled through the standard mechanism) becomes visible on other pods.

### Configuration Files

- `config/customer/customer-config.yaml` — needs a new `features:toolkitGovernance` entry (default `enabled: false`), placed alongside the other `features:*` entries (lines 125–309).
- `src/codemie/service/customer_config_declarations.py` — needs the new `SettingDeclaration` added to `DECLARATIONS`, per the story's explicit instruction that the YAML alone is not enough to make the flag resolve without a redeploy.

### Feature Flags and Deployment Concerns

- `features:toolkitGovernance` ships **off** by default (today's behaviour), matching every other flag's off-by-default-when-absent semantics via `is_feature_enabled`.
- No Dockerfile/CI/deploy-template reference to toolkit governance exists yet (expected — this is a new feature).
- Secrets management is not implicated: nothing in this domain touches credentials.

---

## 6. Risk Indicators

- **Field-type ceiling in the declarations mechanism**: `customer_config_declarations.py`'s `FieldDeclaration.type` only supports SWITCH (bool) and INPUT/TEXTAREA (str, size- and pattern-constrained). Speculative: an approved list of toolkit/tool identifiers is a structured, potentially large payload that likely does not fit that vocabulary, and `DynamicConfig.value` (the row it would land in) is capped at `max_length=10000` — the design will need to decide whether the flag alone lives in `customer_config_declarations.py` while the actual list lives in a separate store (mirroring `mcpCustomServersDisabled` + `MCPConfig`), or whether the declarations mechanism is extended with a new field type.
- **No existing compound toolkit+tool identity**: `codemie_tools/base/models.py`'s `Tool`/`ToolKit` and the registry in `toolkit_provider.py` identify a tool by bare `name` once detached from its toolkit; `ToolMetadataService._get_tool_and_toolkit_definitions` resolves the tool definition via the toolkit-agnostic `get_tool(tool_name)`. The story's explicit requirement ("two toolkits can expose a tool of the same name") means the policy's storage schema cannot reuse this existing lookup as-is; it is a fact about the current registry, not a gap in this story's scope, but a real constraint the schema design must reckon with.
- **No sibling implementation to copy wholesale**: MCP catalogue governance (`mcpCustomServersDisabled` + `MCPConfig`) is structurally analogous but the domains are explicitly independent per the story, so nothing here is reusable beyond the pattern.
- **RBAC naming inconsistency already in the codebase**: `admin_access_only` checks admin-or-maintainer despite its name; a new endpoint should be reviewed against `require_customer_config_write` too, to avoid picking a differently-scoped or differently-named guard by accident.
- **No test currently exercises a toolkit-governance concept**: this is greenfield; there is nothing to regress, but also nothing to extend from directly other than the customer-config and MCP-catalogue test suites named above.
- **Redeploy-free resolution is an established but non-trivial mechanism**: reproducing "the effective policy must resolve without a redeploy" correctly means either reusing `OverrideCache`/`component_resolution` as-is (if the policy stays inside customer-config) or building an equivalent publish/cache/invalidate discipline for a new store — a plain DB read with no caching would also satisfy "no redeploy" but at a different performance/consistency trade-off than the existing mechanism.

---

## 7. Summary for Complexity Assessment

This slice touches four layers: the configuration layer (one new `SettingDeclaration` in `customer_config_declarations.py` plus a YAML entry — small, mechanical, closely modeled on the existing `WEB_SEARCH`/`SCHEDULERS` declarations), the API layer (a new admin/maintainer-gated write endpoint, following the `customer_config.py`/`mcp_config.py`/`dynamic_config.py` router conventions with reusable RBAC dependencies already in `authentication.py`), the service layer (new validation/persistence/audit logic for the policy, shaped like either `customer_config_service.py` or `mcp_config_service.py`), and potentially the data layer (a new SQLModel table if the approved-list payload does not fit the existing `DynamicConfig` string-value constraint, following the `MCPConfig` table as precedent). No changes are needed to the built-in toolkit/tool registry (`codemie_tools/base/toolkit_provider.py`) itself, since this slice only defines and stores the contract — it does not enforce it against tool resolution or assistant saves.

Technical novelty is low-to-moderate: every individual piece (feature flag, RBAC-gated admin write, redeploy-free resolution via cache+DB) has a direct, working precedent in this codebase, but this is the first governance feature that needs to key a policy on toolkit+tool identity precisely enough to disambiguate a tool name across toolkits — and the current registry does not do that disambiguation anywhere today, so the storage schema is new ground rather than a copy of an existing one. The clearest complexity driver is the schema/storage decision itself (extend the declarations mechanism vs. add a dedicated table), which the codebase does not resolve for the requester — it offers two working but different precedents (`customer_config_declarations.py`'s simple-flag store vs. `MCPConfig`'s dedicated-table store) and the spec stage will need to pick one.

Test coverage posture is favorable: the exact RBAC guard test pattern (`test_customer_config_write_guard.py`) and the exact feature-flag test pattern (`test_toolkit_web_search_flag.py`, the various `test_customer_config_*` files) both exist and are directly reusable templates, so this is greenfield functionality built on well-tested existing scaffolding rather than an area with a documented testing gap.

---

## 8. External References

None named by the task. The task_context names two files by path/behavior as background facts (`customer_config_declarations.py`'s current four-flag contents, `features:tool_permissions`'s unrelated purpose) rather than as an external source of truth to read from outside this repository; both were verified directly against the current source in Section 2 rather than treated as authoritative claims to cite blindly (the file in fact currently declares `CHAT_DISCLAIMER`, `RELEASE_NOTES_RECENT_COUNT`, `WEB_SEARCH`, and `SCHEDULERS` — the task's claim that it "currently holds only features:webSearch and features:schedulersView" undercounts the file's two non-feature declarations but is accurate about the feature-flag count).
