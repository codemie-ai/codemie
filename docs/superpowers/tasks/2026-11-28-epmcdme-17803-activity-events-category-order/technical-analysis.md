# Technical Research

**Task**: activity-events metadata categories project
**Generated**: 2026-11-28
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-17803 (Bug, Minor): Activity-events metadata returns category options out of alphabetical order.

`GET /v1/projects/<id>/activity-events/metadata` returns `categories` as Budget, Members, Settings, Account. The set is correct, the order is not alphabetical. The History modal's Category filter displays the API order. Expected: Account, Budget, Members, Settings.

Affected areas: metadata endpoint (backend); History modal Category filter (EPMCDME-14326); UI test `test_totals_sort_order_and_category_options_come_from_the_api` (currently expected failure); new API test for alphabetical order (currently expected failure).

Acceptance criteria:
1. Endpoint returns `categories` sorted alphabetically: Account, Budget, Members, Settings.
2. History modal Category filter lists options in that order, same set as before.
3. UI test asserts alphabetical order, xfail marker removed, passes.
4. New API test asserts alphabetical order and passes after the fix.

---

## 2. Codebase Findings

### Existing Implementations
Purpose: the metadata endpoint returns category options alphabetically.
- `codemie/src/codemie/service/activity/activity_taxonomy.py:24` - `CATEGORIES = ("Budget", "Members", "Settings", "Account")`, a hard-coded tuple in declaration order. Single source of the list. `FALLBACK_CATEGORY = "Other"` (line 25) is not in the tuple.
- `codemie/src/codemie/service/activity/activity_event_service.py:137-162` - `get_project_event_metadata` builds `categories=list(activity_taxonomy.CATEGORIES)` in two places: the `ACTIVITY_EVENTS_ENABLED=False` early return (line 140) and the normal return (line 161). Neither sorts. Categories are not derived from the project's events, so every project gets the full set.
- `codemie/src/codemie/rest_api/routers/project_activity_events_router.py:42-58` - `GET /metadata`, `response_model=ActivityEventProjectMetadata`. It passes the service result through and does no ordering.
- `codemie/src/codemie/rest_api/models/activity_event.py:116-119` - `ActivityEventProjectMetadata.categories: list[str]`. No validator or ordering.
- Sibling `codemie/src/codemie/rest_api/models/activity_event.py:62` - the category validator error message already uses `sorted(CATEGORY_EVENT_TYPES)`, so alphabetical presentation exists there.
- `activity_taxonomy.py:95-97` - `CATEGORY_EVENT_TYPES` dict is built from `EVENT_TAXONOMY` in insertion order. It is used by `activity_repository.py:38,477-480` and the model validator for filter validation. Order is irrelevant there.

Purpose: the History modal Category filter shows the options.
- `codemie-ui/src/pages/settings/administration/projectsManagement/components/ProjectActivityHistoryModal.tsx:257-259` - `categoryOptions = metadata.categories.map(value => ({label: value, value}))`. No sorting, so it shows the API order. Used by the multiselect at lines 373-377.
- `codemie-ui/src/store/projectActivityEvents.ts` - fetches the metadata. `codemie-ui/src/types/entity/projectActivityEvent.ts:27` - `categories: string[]`.
- Admin (non-project) filter `codemie-ui/src/pages/settings/administration/components/activityEventsFilters.ts` and `ActivityEventsPage.tsx` use a different endpoint (`ActivityEventFilterOptions`, DB-distinct values). They do not use `CATEGORIES`.

Purpose: SDK consumer.
- `codemie-sdk/sdk/codemie-python/src/codemie_sdk/models/activity_event.py:71-77` - `categories: List[str]` model. `.../services/activity_event.py` has the metadata call. Tests in `codemie-sdk/sdk/codemie-python/tests/test_activity_event_project_trail.py` (parses the response, uses "Settings" only).

### Decisions Already in the Code
- Categories are a static taxonomy constant, not queried from the DB (`activity_event_service.py:161`). The reason is none found.
- The UI trusts the API order with no client sort (`ProjectActivityHistoryModal.tsx:258`). This is the premise of the ticket ("options come from the API").
- Convention: the taxonomy lives in `activity_taxonomy.py` and the service imports it as a module.

### Task Statements Checked Against the Code
- "Endpoint returns Budget, Members, Settings, Account": holds (`activity_taxonomy.py:24`, passed through at `activity_event_service.py:140,161`).
- "History modal displays the API order": holds (`ProjectActivityHistoryModal.tsx:258`).
- "Same set of options as before": holds today. Both return paths use the one constant.
- "UI test `test_totals_sort_order_and_category_options_come_from_the_api` exists, xfail": unverified. Not found in codemie, codemie-ui, codemie-sdk, codemie-onboarding, codemie-mcp-connect-service, codemie-code or `/docs` (searched `*.py/*.ts/*.tsx/*.md` for `category_options_come`, `totals_sort_order`). The `test_` prefix and "expected failure" suggest a pytest/xfail suite in a repo outside the workspace (a UI test-harness). Confirming it needs that repo.
- "New API test, xfail": unverified. No such test found. There is no xfail on activity tests in `codemie/tests` (the xfail hits are in unrelated files).

### Consumers of Changed Contracts
Contract: the `categories` list in `ActivityEventProjectMetadata`, and the `CATEGORIES` tuple.
- `activity_event_service.py:140,161` - both build from `CATEGORIES`.
- `codemie/tests/codemie/service/activity/test_activity_event_service.py:356,382,402` - assert `metadata.categories == list(activity_taxonomy.CATEGORIES)`. This stays true if the source tuple is reordered. It would fail if only the service sorted and the tuple did not.
- `codemie/tests/codemie/service/activity/test_activity_taxonomy.py:27,74,80` - membership checks only (`in CATEGORIES`), order-insensitive.
- `codemie/tests/codemie/rest_api/routers/test_project_activity_events_router.py:225-229` - mocks the service with `["Budget","Members","Settings","Account"]`. The router passes it through and the test does not assert order.
- `codemie-ui/src/store/__tests__/projectActivityEvents.test.ts:76` - mock fixture with the old order, a store test with no ordering assertion.
- `ProjectActivityHistoryModal.tsx:258` - UI consumer; takes the order as given.
- `codemie-sdk .../activity_event.py:77` - passthrough model, no ordering.
- No other reader of `CATEGORIES` in `src`.

### Architecture and Layers Affected
Service (`service/activity`) and taxonomy constant; the router and model are pass-through. UI: modal component, no change needed if the API is fixed.

### Integration Points
Router -> `activity_event_service` -> `activity_taxonomy`. UI store -> `GET /v1/projects/{id}/activity-events/metadata`. SDK mirrors the endpoint.

### Patterns and Conventions
Router -> service -> repository. Tests under `codemie/tests/codemie/{service/activity,rest_api/routers}`, using `unittest.mock.patch` on `PostgresClient`/`config`.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/` exists per CLAUDE.md. It was not read for this narrow bug.

### Architectural Decisions
None found about category ordering (searched taxonomy and service).

### Derived Conventions
The CLAUDE.md rule says write or run tests only when asked. The ticket explicitly asks for the new API test and the UI test change.

---

## 4. Testing Landscape

### Existing Coverage
- `test_activity_event_service.py` (lines ~340-402): metadata mapping, disabled path, and empty path. All compare to the `CATEGORIES` constant, not to a literal order.
- `test_project_activity_events_router.py:225`: metadata passthrough.
- `test_activity_taxonomy.py`: taxonomy integrity.

### Testing Framework and Patterns
pytest (`pytest.ini` defaults to `-n 3`), MagicMock/patch.

### Coverage Gaps
No test asserts a literal category order. The named UI test and the xfail API test were not found in any workspace repo.

---

## 5. Configuration and Environment

### Environment Variables
`config.ACTIVITY_EVENTS_ENABLED` is read in `activity_event_service.py:138`. It selects between the two return paths that both build `categories`.

### Configuration Files
None relevant.

### Feature Flags and Deployment Concerns
`ACTIVITY_EVENTS_ENABLED` as above. No migrations are involved.

---

## 6. Risk Indicators

- The two return paths (`activity_event_service.py:140` and `:161`) are separate sites for the same list.
- Speculative: the ordering could live in the taxonomy constant, the service, or the UI. The facts that bear on this are in Consumers: the service tests compare against `CATEGORIES`, and the UI and SDK pass the order through.
- The named UI test and the xfail API test are not in the workspace, so acceptance criteria 3 and 4 cannot be located from here (see Section 2, statements).
- "Other" (`FALLBACK_CATEGORY`) is returned for unknown event types in event rows but is not in `categories`. This affects the "same set" criterion only if the set were changed.

---

## 7. Summary for Complexity Assessment

The `categories` list comes from one hard-coded tuple, `CATEGORIES`, in `activity_taxonomy.py`. It is copied into the response at two sites in `ActivityEventService.get_project_event_metadata`. The router, response model, SDK model and UI modal pass the list through without ordering. The backend footprint is one small module and one method. The UI footprint is the modal's `categoryOptions` memo, if it is touched at all.

Backend tests that read the list compare to the constant, not to a literal order, and nothing asserts a literal order today. The UI test named in the ticket and the xfail API test do not exist in any workspace repo, so they likely live in a separate test-harness repo that is unavailable here. No new technology, config or migration is involved.

Main risks are locating the external tests and keeping the two return sites consistent. Overall this is a very small, low-novelty change.

---

## 8. External References

None named by the task as paths. The named test `test_totals_sort_order_and_category_options_come_from_the_api` was searched for across the codemie, codemie-ui, codemie-sdk, codemie-onboarding, codemie-mcp-connect-service and codemie-code repos and `/docs`, and was not found. Unresolved.
