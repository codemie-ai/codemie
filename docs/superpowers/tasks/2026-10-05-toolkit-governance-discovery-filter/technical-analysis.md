# Technical Research

**Task**: toolkit governance assistants tools discovery
**Generated**: 2026-10-05T00:00:00Z
**Research path**: filesystem

---

## 1. Original Context

Story: As a platform/governance administrator, I want GET /assistants/tools and GET /assistants/hedgeable_tools to only list toolkits and tools approved by toolkit governance policy, so that what users can discover and select when configuring an assistant matches what will actually be allowed to run, instead of disagreeing with runtime enforcement.

Background: Toolkit governance enforcement already blocks unapproved toolkits/tools at runtime (tool invocation, workflow steps, hedging fast path), but the two discovery endpoints that list available toolkits/tools for assistant configuration were not updated and still return everything, approved or not.

Acceptance Criteria:
- Given toolkit governance is enabled and a policy exists, when a client calls GET /assistants/tools, then the response includes only toolkits and tools approved by the resolved governance policy.
- Given toolkit governance is enabled and a policy exists, when a client calls GET /assistants/hedgeable_tools, then the response includes only toolkits and tools approved by the resolved governance policy.
- Given a toolkit is approved but only some of its tools are approved, when either endpoint is called, then the toolkit remains in the response with its tools list pruned to only the approved tools.
- Given toolkit governance is disabled (feature flag off), when either endpoint is called, then the response is identical to current unfiltered behavior.
- Given another internal caller depends on the same underlying service methods (e.g. settings-config enrichment, governance's own validation/fallback lookups), when governance filtering is added to the two endpoints, then those other callers continue to receive the unfiltered catalog unchanged.

Out of Scope: Defining/storing the approved list and the feature flag (toolkit-policy story). Save-time rejection. Run-time blocking of already-stored selections (already implemented per recent commits). Deployment-template validation at startup. Any user-facing screen.

Context: Recent commits on this branch (EPMCDME-15095_toolkit-governance-policy) already implemented toolkit governance runtime enforcement (tool invocation, workflow steps, hedging fast path via HedgingToolService). This task needs to find: (1) the GET /assistants/tools and GET /assistants/hedgeable_tools route handlers and the service methods they call, (2) the existing toolkit governance policy resolution/enforcement code (feature flag check, policy lookup, approval check for toolkit+tool) added by the recent commits, (3) all other callers of the underlying service/service methods that list tools (e.g. settings-config enrichment, governance's own validation/fallback lookups) that must NOT be filtered, (4) existing tests for these two endpoints and for the governance enforcement code.

---

## 2. Codebase Findings

### Existing Implementations

**Route handlers** (`src/codemie/rest_api/routers/assistant.py`):
- `get_tools` (lines 504-515): `@router.get("/assistants/tools", response_model=list[ToolKit], response_model_by_alias=True)`. Body: `tools_info = ToolsInfoService.get_tools_info(show_for_ui=True, user=user); return tools_info`.
- `get_hedgeable_tools` (lines 518-526): `@router.get("/assistants/hedgeable_tools", response_model=list[ToolKit], response_model_by_alias=True)`. Body: `return ToolsInfoService.get_hedgeable_tools_info(user=user)`.
- `assistant.py` already imports `enforce_toolkit_policy` (line 107) and `ToolKit` (line 24, from `codemie_tools.base.models`), and already imports `ToolsInfoService` for other uses (e.g. line 302).

**Catalog-assembly service** (`src/codemie/service/tools/tools_info_service.py`):
- `ToolsInfoService.get_tools_info(show_for_ui=False, user=None, exclude_toolkits=None) -> List[Dict[str, str]]` (line 35): assembles the full built-in + plugin + provider + KB + Platform + Code toolkit catalog. **Returns plain `dict` entries, not pydantic model instances** — built from `.model_dump()` calls: `toolkit_provider.get_available_toolkits_info()` (itself `List[dict]`, each toolkit converted via `model_dump()` — confirmed in `src/codemie_tools/base/toolkit_provider.py:321`), plus `GitToolkit.get_tools_ui_info()` → `GitToolkitUI().model_dump()` (confirmed in `src/codemie_tools/git/toolkit.py:80-81`), and similarly for the other standard toolkits.
- `ToolsInfoService.get_hedgeable_tools_info(user) -> list[ToolKit]` (line 92): returns `list(toolkit_provider.get_hedgeable_toolkits())` — **live `codemie_tools.base.models.ToolKit` pydantic instances**, explicitly documented in `toolkit_provider.get_hedgeable_toolkits()` (line 262-277) as "returns live ToolKit objects (not dicts) ... unlike get_available_toolkits_info()".

**Governance service** (`src/codemie/service/toolkit_governance_service.py`, added by recent commits on this branch):
- `resolve_toolkit_policy(user=None) -> ToolkitGovernancePolicy | None` (line 55): the single feature-flag + DB read. Checks `customer_config.is_feature_enabled("toolkitGovernance")` first (zero DB reads when off); returns `None` when off or no stored row (both mean "everything available"); returns the stored policy otherwise, including an explicit empty `approved_toolkits=[]` (distinguishable from `None` but carrying the same "no restriction" meaning).
- `_check_entry(toolkit, tool, approved: dict[str, list[str] | None])` (line 81): raises `ValidationException` if the toolkit is absent from `approved`, or if `tool` is given and not in a non-empty `approved[toolkit]` list.
- `enforce_toolkit_policy(toolkits: list[ToolKitDetails], user)` (line 96) and `enforce_toolkit_policy_for_tools(tool_names: list[str], user)` (line 130): raising, save-time guards wired into ten call sites (assistant create/update/rollback, skill create/update/attach/bulk-attach, workflow create/update, marketplace sub-assistant publish) — all out of scope for this task per the ticket (save-time rejection already done).
- `is_tool_approved_by_policy(tool_name, user) -> bool` (line 166): non-raising wrapper around `enforce_toolkit_policy_for_tools`, used by the hedging fast path (`HedgingToolService.get_tool_definition`, `src/codemie/service/tools/hedging_tool_service.py` line ~51).
- **`filter_toolkits_by_policy(toolkits: list[ToolKitDetails], user) -> FilteredToolkits` (line 188)** — the one existing *non-raising, filter-shaped* primitive, returning a `NamedTuple(approved: list[ToolKitDetails], blocked: list[dict])`. For each input item: drops the whole toolkit (recording a `blocked` entry with `reason`) if its name is absent from the approved map; otherwise, if the toolkit has a tool-level restriction, prunes `item.tools` to only approved names via `item.model_copy(update={"tools": keep_tools})` and records a `blocked` entry per dropped tool; keeps the item unchanged if the toolkit entry has no tool restriction (`tools=None` or `[]`). Never raises; early-returns `(approved=list(toolkits), blocked=[])` when `resolve_toolkit_policy` is `None` or has an empty `approved_toolkits` list.
- `get_policy()` (line 316) and `save_policy()` (line 303): the governance admin GET/POST, unrelated to this task's two endpoints but sharing the module.

**Existing consumer of `filter_toolkits_by_policy`** (`src/codemie/service/tools/toolkit_service.py`, `ToolkitService.get_tools`, lines 538-544): the only current call site. Calls `filter_toolkits_by_policy(selected_toolkits, user)` where `selected_toolkits` is `assistant.toolkits` (`list[ToolKitDetails]`, i.e. a *saved assistant's selected* toolkits — pydantic `ToolKitDetails`/`ToolDetails` instances, not the full discovery catalog). Reassigns `selected_toolkits = filtered.approved`, then for each `blocked_entry` calls `record_toolkit_governance_warning(blocked_entry)` (ContextVar-backed, `src/codemie/service/toolkit_governance_warnings.py`), then `cls._forward_toolkit_governance_warnings_to_request(request)` copies the recorded warnings into `request.metadata["toolkit_governance_warnings"]` for the chat response.

### Architecture and Layers Affected

- **API/router layer**: `src/codemie/rest_api/routers/assistant.py` — the two `get_tools` / `get_hedgeable_tools` handlers (lines 504-526) are the only code this task must change to satisfy the four in-scope ACs, by composing the existing catalog call with the existing governance filter.
- **Service layer — catalog assembly**: `src/codemie/service/tools/tools_info_service.py` (`ToolsInfoService.get_tools_info`, `get_hedgeable_tools_info`) — read-only; not itself a governance concern, must stay unfiltered per AC5 (its signature/behavior is depended on by ~10 other call sites, enumerated below).
- **Service layer — governance**: `src/codemie/service/toolkit_governance_service.py` (`resolve_toolkit_policy`, `filter_toolkits_by_policy`) — the reusable, non-raising filtering primitive already exists; the open question is whether it is reusable as-is against the two discovery catalogs' actual shapes (see Patterns/Risk below) or needs a sibling/adapter.
- **Model layer**: `src/codemie_tools/base/models.py` (`ToolKit`, `Tool` — the router's declared `response_model`), `src/codemie/rest_api/models/assistant.py` (`ToolKitDetails(ToolKit)`, `ToolDetails` — what `filter_toolkits_by_policy` is typed against and tested against), `src/codemie/rest_api/models/toolkit_governance_policy.py` (`ToolkitGovernancePolicy`, `ToolkitPolicyEntry`, `ToolkitGovernancePolicyRecord` — SQLModel-backed single-row store).
- **Registry/provider layer**: `src/codemie_tools/base/toolkit_provider.py` (`get_available_toolkits_info()` → `List[dict]`; `get_hedgeable_toolkits()` → `List[ToolKit]` live objects) — the two underlying registries behind the two `ToolsInfoService` methods.

### Integration Points

Other call sites of the same two `ToolsInfoService` methods that must keep receiving the unfiltered catalog (AC5):

- `get_tools_info`:
  - `src/codemie/rest_api/routers/assistant.py:302` — `_build_assistant_detail_response` → `tools_info = ToolsInfoService.get_tools_info(user=user)`, then `_enrich_toolkit_settings_config(assistant.toolkits, tools_info)` (and again for nested assistants) — this is the "settings-config enrichment" caller the ticket names explicitly.
  - `src/codemie/service/toolkit_governance_service.py:247` — `_validate()`'s own catalog-of-known-toolkits/tools lookup for admin policy-save validation (must see every real toolkit/tool, approved or not, to validate what an admin is allowed to list in the policy itself).
  - `src/codemie/service/toolkit_governance_service.py:124` — `_resolve_hedge_only_toolkit_for_tool()` iterates `ToolsInfoService.get_hedgeable_tools_info(user=user)` as a fallback lookup when resolving which toolkit owns a hedge-only tool name during save-time enforcement — this is the ticket's "governance's own validation/fallback lookups".
  - `src/codemie/rest_api/routers/tool.py:37` — legacy `GET /v1/tools` (`response_model=List[str]`), flattens to tool names only; not named in the ACs.
  - `src/codemie/service/tools/tool_service.py:245` — `ToolsService._get_available_toolkits(user)`.
  - `src/codemie/workflows/validation/resources.py:769` — workflow validation error-message enrichment (best-effort, wrapped in `try/except`).
  - `src/codemie/service/assistant_generator_service.py:837`, `src/codemie/service/workflow_generator_service.py:63,174`, `src/codemie/service/skill_generator_service.py:119` — AI-generator services building available-tool context for LLM prompts.
  - `src/codemie/service/tools/toolkit_lookup_service.py:69` — Elasticsearch indexing of toolkit metadata for search/lookup.
  - `src/codemie/service/assistant_service.py:117-118` — `AssistantService.get_tools_info()` thin pass-through wrapper.
  - `src/external/alembic/versions/1935354d6b50_migrate_autonomous_wf_to_subassistants.py:266` — one-time data migration script.
- `get_hedgeable_tools_info`:
  - `src/codemie/service/toolkit_governance_service.py:124` (same fallback lookup as above, listed under both methods since it is the hedge-only resolution path).
  - `src/codemie/service/tools/hedging_tool_service.py` — the file imports `is_tool_approved_by_policy` and already applies governance per-tool during hedging instantiation, but does so by calling `toolkit_provider.get_hedgeable_toolkits()` directly (not through `ToolsInfoService.get_hedgeable_tools_info`), so it is a separate call path from the discovery endpoint.

None of the above call sites import or invoke the two route handlers (`get_tools`/`get_hedgeable_tools`) directly — they all call the underlying `ToolsInfoService` methods, which is the layer AC5 requires to stay untouched. Filtering therefore belongs at the router layer (or a thin wrapper used only by the router), not inside `ToolsInfoService`.

### Patterns and Conventions

- **Non-raising filter pattern already established**: `filter_toolkits_by_policy` returns a `NamedTuple(approved, blocked)` and never raises, mirroring the raising `enforce_toolkit_policy*` functions' same policy-resolution/approval logic. This is the natural fit for a discovery endpoint (no error should surface to a client just browsing available tools).
- **Resolution contract**: every governance function funnels through the single `resolve_toolkit_policy(user)` read; `policy is None or not policy.approved_toolkits` is the canonical "treat as unrestricted" check repeated in `enforce_toolkit_policy`, `enforce_toolkit_policy_for_tools`, and `filter_toolkits_by_policy` — any new code should reuse this exact check rather than re-deriving it.
- **Shape mismatch between the existing filter and the two discovery catalogs**: `filter_toolkits_by_policy` is written and tested (`tests/codemie/service/test_toolkit_governance_service.py` lines 655-713) exclusively against `ToolKitDetails`/`ToolDetails` pydantic instances — it accesses `item.toolkit`, iterates `item.tools` for `t.name`, and calls `item.model_copy(update={"tools": keep_tools})`.
  - `GET /assistants/hedgeable_tools`'s catalog (`get_hedgeable_tools_info()` → `list[ToolKit]`, live `codemie_tools.base.models.ToolKit`/`Tool` instances) satisfies the same attribute/`model_copy` shape by duck typing (`ToolKitDetails` is itself a `ToolKit` subclass), so `filter_toolkits_by_policy` is plausibly reusable there without modification — but this is unverified by any existing test, since all existing tests use `ToolKitDetails` specifically.
  - `GET /assistants/tools`'s catalog (`get_tools_info(show_for_ui=True)` → `List[dict]`, confirmed above) is **plain dicts**, not pydantic model instances. Dicts have no `.toolkit` attribute access and no `.model_copy()` method, so passing this catalog directly into `filter_toolkits_by_policy` as written would raise `AttributeError`. This is the key implementation obstacle for AC1/AC3 on `GET /assistants/tools` specifically.
  - `tests/codemie/service/test_toolkit_governance_service.py` itself contains a `_toolkit_info(name, tool_names)` helper (line 81-83) that builds `{"toolkit": name, "tools": [{"name": n} for n in tool_names]}` dicts "to mimic one ToolKit dict as returned by `ToolsInfoService.get_tools_info()`" — confirming the project's own test suite already treats this catalog's shape as dict-based, separately from `ToolKitDetails`.
- **Warning/metadata forwarding pattern** (`ToolkitService.get_tools` + `toolkit_governance_warnings.py`) is specific to the chat-request flow (`request.metadata`); the two discovery endpoints return a bare `list[ToolKit]` with no analogous metadata channel, so if blocked-entry visibility is wanted here it cannot reuse that exact mechanism as-is.
- **Feature flag declaration**: `src/codemie/service/customer_config_declarations.py:171-182` declares `TOOLKIT_GOVERNANCE = SettingDeclaration(component_id="features:toolkitGovernance", ...)` with a single `enabled` switch field — this is the admin-facing flag `resolve_toolkit_policy` reads via `customer_config.is_feature_enabled("toolkitGovernance")`.

---

## 3. Documentation Findings

### Guides and Architecture Docs

No `.ai-run/guides/` file mentions `toolkitGovernance` or `toolkit_governance` (checked via grep across the whole `.ai-run/guides/` tree — no matches). The applicable P0 guides per `AGENTS.md`'s task classifier for this request are `api/rest-api-patterns.md` (FastAPI router patterns) and `api/endpoint-conventions.md` (route/response conventions); neither has governance-specific content, so conventions below are derived from the existing route handlers and the sibling governance commits' own code/comments.

### Architectural Decisions

Recorded decisions live as inline docstrings in `toolkit_governance_service.py` (added by the recent commits), not in `.ai-run/guides/`:
- `resolve_toolkit_policy` docstring (lines 56-71): flag-off and no-row both mean "everything available"; an explicit empty `approved_toolkits=[]` is distinguishable from the no-row case but carries the same "no restriction" meaning; a non-empty stored list is the only case that restricts, with no implicit "unlisted = approved" fallback.
- `_check_entry` docstring (lines 82-87): an approved entry's `tools=[]` carries the identical "every tool approved" meaning as `tools=None`.
- `filter_toolkits_by_policy` docstring (line 189): "Drop unapproved toolkits/tools; keep the rest. Never raises." — the explicit design intent that discovery-style filtering should degrade silently rather than error.
- Prior-task planning docs for the preceding commits on this branch live under `docs/superpowers/tasks/2026-09-21-toolkit-governance-policy/`, `docs/superpowers/tasks/2026-09-23-toolkit-governance-save-enforcement/`, and `docs/superpowers/tasks/2026-09-25-toolkit-governance-runtime-enforcement/` (spec.md, plan.md, task-N-report.md, code-review-final.json per task). None of these three prior tasks' spec/plan documents mention `GET /assistants/tools`, `hedgeable_tools`, or "discovery" (checked via grep) — confirming the two endpoints were genuinely left untouched by all three prior rounds, consistent with the ticket's background.

### Derived Conventions

- Route handlers in `assistant.py` are thin: they call a service method and return its result almost verbatim, relying on `response_model` for serialization (seen in both `get_tools` and `get_hedgeable_tools`, and in neighboring `get_plugin_tools`). Any added filtering is expected to stay a short, composed call in the handler body, not new business logic inlined in the router.
- Service-layer governance functions are imported directly into the router module by name (`enforce_toolkit_policy`, `filter_toolkits_by_policy` is imported inside `toolkit_service.py` instead, via a local `from codemie.service.toolkit_governance_service import filter_toolkits_by_policy` inside the method body) — both module-level and local-import styles exist in the codebase already, so either is consistent with current practice.

---

## 4. Testing Landscape

### Existing Coverage

- `tests/codemie/service/test_toolkit_governance_service.py` — unit tests for `resolve_toolkit_policy` (flag-off/no-row/empty-row/stale-list cases), `_check_entry`/`enforce_toolkit_policy`/`enforce_toolkit_policy_for_tools`, `is_tool_approved_by_policy`, `save_policy`/`_validate` (using a `_toolkit_info()` dict-mimicking helper), and `filter_toolkits_by_policy` (lines 650-713: no-policy no-op, whole-toolkit-dropped, partial-tool-trim, `tools=None`-means-all-approved, `tools=[]`-means-all-approved) — all five `filter_toolkits_by_policy` tests use `ToolKitDetails`/`ToolDetails` instances exclusively, never a dict or a plain `codemie_tools.base.models.ToolKit`.
- `tests/codemie/service/test_toolkit_governance_runtime_enforcement_crosspath.py` — "flag off = true no-op" regression tests across four runtime routes (`ToolkitService.get_tools`, `ToolNode._execute_regular_tool`, `ToolExecutionService.invoke`, `HedgingToolService.instantiate`), asserting zero governance warnings and unchanged tool lists when `resolve_toolkit_policy` returns `None`.
- `tests/codemie/service/test_toolkit_governance_enforcement_crosspath.py` — "flag on = rejects before persistence" regression tests across the ten save-time wiring points (assistant create/update/rollback, skill create/update/attach/bulk-attach, workflow create/update, sub-assistant publish), each patching that site's own imported `enforce_toolkit_policy`/`enforce_toolkit_policy_for_tools` name and asserting `ValidationException` plus no persistence call; a final "bonus" class exercises the real, unmocked `enforce_toolkit_policy`/`_check_entry` for sanity.
- `tests/codemie/rest_api/routers/test_toolkit_governance_router.py` and `tests/codemie/rest_api/models/test_toolkit_governance_policy.py` — cover the governance admin GET/POST policy endpoints and the `ToolkitGovernancePolicy`/`ToolkitPolicyEntry`/`ToolkitGovernancePolicyRecord` models, not discovery.
- `tests/codemie/service/tools/test_toolkit_service.py` — covers `ToolkitService.get_tools`'s governance integration (its use of `filter_toolkits_by_policy` and `_forward_toolkit_governance_warnings_to_request`, around lines 1254-1431), the closest existing precedent for "a tools-listing call site filtered by governance."

### Testing Framework and Patterns

pytest 8.3.1 (`pyproject.toml` dev deps: `pytest`, `pytest-asyncio`, `pytest-cov`, `pytest-env`, `pytest-mock`, `pytest-httpx`, `pytest-xdist`). Governance tests consistently `@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")` (or `customer_config`/`_load_record` directly) rather than hitting a real DB, and `@patch` the specific name imported into the production module under test (per-call-site patch targets, not a shared global patch) — the cross-path tests' module docstrings call this out explicitly as deliberate, so a regression in one call site's wiring only fails that call site's test.

### Coverage Gaps

- No test file was found exercising `GET /assistants/tools` or `GET /assistants/hedgeable_tools` as HTTP routes at all (grepped `tests/codemie/rest_api/routers/test_assistant.py` for `assistants/tools`, `hedgeable_tools`, `get_tools(`, `get_hedgeable_tools(` — zero matches; the only `get_tools(` hits in that file are unrelated `ToolkitService.get_tools(...)` call-site mentions). Both endpoints currently have **zero dedicated tests**, flag-on or flag-off — this task will be adding the first coverage for them, not just governance-specific coverage.
- No existing test exercises `filter_toolkits_by_policy` (or any governance function) against a plain-dict catalog item or a bare `codemie_tools.base.models.ToolKit` instance — only against `ToolKitDetails`/`ToolDetails`. Whatever filtering approach this task takes for `GET /assistants/tools` has no precedent test to extend; it will need new coverage proving the dict-shaped catalog is handled correctly (not just assumed compatible by duck typing, as it already is for `ToolKitDetails`).
- No cross-path "flag-off no-op" or "flag-on filters" test currently includes either discovery endpoint among its enumerated routes, so none of the existing regression tests will catch an endpoint being filtered incorrectly or forgotten.

---

## 5. Configuration and Environment

### Environment Variables

No governance-specific environment variables were found. The feature flag is a `customer_config` runtime setting (DB/service-backed), not an env var.

### Configuration Files

- `src/codemie/service/customer_config_declarations.py` (lines 171-182): declares the `features:toolkitGovernance` setting (`TOOLKIT_GOVERNANCE` `SettingDeclaration`, single `enabled` switch field) that `customer_config.is_feature_enabled("toolkitGovernance")` reads.
- `src/external/alembic/versions/22f1d8cff3dc_add_toolkit_governance_policy.py`: the migration creating the `toolkit_governance_policy` table backing `ToolkitGovernancePolicyRecord`.

### Feature Flags and Deployment Concerns

- Flag: `toolkitGovernance` (via `customer_config.is_feature_enabled`), already fully wired for save/runtime enforcement; AC4 requires the two discovery endpoints to respect the same flag with zero behavior change when it is off — `resolve_toolkit_policy` already encodes "off → None → unrestricted," so reusing it rather than re-checking the flag directly is the existing convention.
- No Dockerfile, CI, or deploy-template reference to `toolkitGovernance` or `toolkit_governance` was found — this is a pure application-level, DB-backed flag with no deployment-manifest footprint.

---

## 6. Risk Indicators

- **Speculative**: `filter_toolkits_by_policy` as currently written cannot be called directly against `GET /assistants/tools`'s catalog (`ToolsInfoService.get_tools_info(show_for_ui=True)`, which returns `List[dict]`) without either (a) converting each dict to a model instance supporting `.toolkit`/`.tools[].name`/`.model_copy()` before filtering, (b) writing a dict-shaped filtering path, or (c) generalizing `filter_toolkits_by_policy` itself to accept both shapes. Any of these is an implementation decision for spec/plan, not something already resolved in the codebase.
- **Speculative**: `GET /assistants/hedgeable_tools`'s catalog (`list[ToolKit]` live instances) is structurally compatible with `filter_toolkits_by_policy`'s existing duck-typed attribute access, but this compatibility is untested anywhere in the current suite — a plan should not assume it works without adding a test that proves it, since `ToolKit` (not `ToolKitDetails`) has never been passed through this function before.
- Both discovery endpoints currently have zero dedicated tests (flag-on or flag-off), so this task is simultaneously adding governance filtering and first-time endpoint coverage — there is no existing "current unfiltered behavior" test to diff against for AC4; a new baseline will need to be established as part of this work.
- Five other production call sites of `get_tools_info`/`get_hedgeable_tools_info` beyond the two in-scope endpoints exist across routers, services, and generators (enumerated in Section 2); AC5 requires each to remain unfiltered, so any change must be scoped to the two route handlers (or a wrapper used only by them) rather than touching `ToolsInfoService` itself — a change inside `ToolsInfoService` would silently filter all nine-plus other callers too, including governance's own `_validate()` policy-save check, which would become unable to see the full catalog it needs to validate against.
- No `.ai-run/guides/` content exists for toolkit governance; all conventions are derived from the three prior same-feature task directories' code and inline docstrings, which is a thinner-than-usual documentation base for a complexity assessor to lean on.

---

## 7. Summary for Complexity Assessment

This task touches exactly two FastAPI route handlers in `src/codemie/rest_api/routers/assistant.py` (`get_tools`, `get_hedgeable_tools`, lines 504-526) and composes them with an already-implemented, non-raising governance primitive (`filter_toolkits_by_policy` in `src/codemie/service/toolkit_governance_service.py`) that is already proven in production via one existing consumer (`ToolkitService.get_tools`). No new feature flag, policy model, migration, or raising-enforcement logic is needed — all of that shipped in the three prior tasks on this branch (2026-09-21 policy, 2026-09-23 save-enforcement, 2026-09-25 runtime-enforcement). The primary novelty is a type/shape mismatch: the existing filter function is written and tested only against `ToolKitDetails`/`ToolDetails` pydantic instances (an assistant's *saved selections*), while `GET /assistants/tools`'s catalog is plain `dict` entries and `GET /assistants/hedgeable_tools`'s catalog is live `codemie_tools.base.models.ToolKit` instances — neither of which has ever been passed through this function before, so the correct extension point (adapt the catalog, generalize the filter, or write a sibling) is a real design decision rather than a known pattern to copy.

Test coverage posture is a secondary complexity driver: both endpoints currently have zero dedicated tests of any kind (not even "returns everything today"), so this task must establish baseline coverage simultaneously with governance coverage, and none of the three existing cross-path regression suites (flag-off no-op, flag-on rejects, warnings-forwarding) currently enumerate either endpoint — meaning new regression tests, not just extensions of existing parametrized cases, are needed to prevent a future refactor from silently un-filtering either route. AC5's "other callers must stay unfiltered" requirement is well-supported by evidence (nine-plus call sites of the same two `ToolsInfoService` methods were found and enumerated, including governance's own `_validate()` and hedge-only fallback lookup, which structurally cannot be filtered without breaking policy-save validation itself) and is naturally satisfied by scoping the change to the two router functions rather than the shared service — this is a design constraint confirmed by existing code, not a risk needing further investigation. Overall: narrow blast radius (two files touched for behavior, test files for coverage), low novelty in the governance mechanism itself, moderate novelty in reconciling two different catalog shapes with one filter contract, and a real but bounded testing gap.

---

## 8. External References

None named by the task.
