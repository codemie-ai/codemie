# Verification scenarios — EPMCDME-18546

14 scenarios

| ID | Title | Priority | Layer | Covers |
|---|---|---|---|---|
| EPMCDME-18546_TC_001 | Hosted marketplace list for a category has as many apps as the marketplace hosted count | P1 | e2e_api | AC1 |
| EPMCDME-18546_TC_002 | Hosted project list with is_global=false for a category has as many apps as the project hosted count | P1 | e2e_api | AC2 |
| EPMCDME-18546_TC_003 | Deleted hosted apps appear in no hosted list and no count | P1 | e2e_api | AC3 |
| EPMCDME-18546_TC_004 | Workflow marketplace list filtered by a category has as many items as the marketplace workflow count | P1 | e2e_api | AC5 |
| EPMCDME-18546_TC_005 | Workflow project list matches the project count except a legacy autonomous workflow, which is counted and not listed | P1 | e2e_api | AC5 |
| EPMCDME-18546_TC_006 | Categories page flow: every count link opens a list as long as its count | P1 | e2e_api | AC1, AC2, AC5 |
| EPMCDME-18546_TC_007 | Without is_global, scope=project still returns published apps | P1 | e2e_api | AC4 |
| EPMCDME-18546_TC_008 | is_global=false is honoured, is_global=true narrows, in scope=project and scope=marketplace | P2 | e2e_api | AC10 |
| EPMCDME-18546_TC_009 | A hosted-list cursor is bound to is_global | P2 | e2e_api | AC10 |
| EPMCDME-18546_TC_010 | A non-boolean is_global is rejected | P2 | e2e_api |  |
| EPMCDME-18546_TC_011 | Unknown category id: hosted list 422 INVALID_FILTER, workflow list empty 200 | P2 | e2e_api | AC7 |
| EPMCDME-18546_TC_012 | Deleting a category in use is refused; deleting an unused one works and its hosted filter then gives 422 | P2 | e2e_api | AC7 |
| EPMCDME-18546_TC_013 | workflows.is_global and hosted_applications.is_global cannot be NULL | P2 | e2e_db | AC6 |
| EPMCDME-18546_TC_014 | OpenAPI documents is_global on the hosted list | P3 | e2e_api |  |

### EPMCDME-18546_TC_001 — Hosted marketplace list for a category has as many apps as the marketplace hosted count

**Preconditions**

- platform admin test account (users.is_admin)
- one category with several active marketplace apps, active private apps and one deleted marketplace app

1. read the category from the categories admin endpoint → marketplace_hosted_app_count is above 0
2. GET /v1/hosted-applications?scope=marketplace&category=<id>&limit=2&sort=created_desc and follow next_cursor to the end → every page is 200; the ids are distinct and their number equals marketplace_hosted_app_count; the deleted app is not among them

- Verification: spec behaviour 1 and AC1: compare the followed list length with the admin count
- Disposition: automate — run by verification

### EPMCDME-18546_TC_002 — Hosted project list with is_global=false for a category has as many apps as the project hosted count

**Preconditions**

- platform admin test account
- same data as TC_001, including a published app and a shared app

1. read the category from the categories admin endpoint → project_hosted_app_count is above 0
2. GET /v1/hosted-applications?scope=project&is_global=false&category=<id>&limit=2&sort=created_desc and follow next_cursor to the end → ids are distinct, their number equals project_hosted_app_count, no published app and no deleted app is among them

- Verification: spec behaviour 1 and AC2
- Disposition: automate — run by verification

### EPMCDME-18546_TC_003 — Deleted hosted apps appear in no hosted list and no count

**Preconditions**

- platform admin test account
- a category carried by purging and purged apps (published and not published) next to active apps

1. confirm the deleted rows exist and carry the category (positive control, read-only query) → at least one purging and one purged row hold the category id
2. read the category counts, then list scope=marketplace, scope=project&is_global=false and scope=project for the category → the counts equal the active apps only; no deleted app id is in any list

- Verification: AC3 with a positive control so the absence check can see the rows
- Disposition: automate — run by verification

### EPMCDME-18546_TC_004 — Workflow marketplace list filtered by a category has as many items as the marketplace workflow count

**Preconditions**

- platform admin test account
- sequential workflows with the category, some with is_global true and some false

1. read the category from the categories admin endpoint → marketplace_workflow_count is above 0
2. GET /v1/workflows?scope=marketplace with the JSON filters param {categories:[<id>]} and page through with page and per_page=2 → total of items equals marketplace_workflow_count

- Verification: AC5 marketplace half
- Disposition: automate — run by verification

### EPMCDME-18546_TC_005 — Workflow project list matches the project count except a legacy autonomous workflow, which is counted and not listed

**Preconditions**

- platform admin test account
- one legacy autonomous workflow carrying the category next to sequential ones

1. read the category counts → project_workflow_count includes the autonomous workflow
2. GET /v1/workflows with the category filter and no scope, paged → list length equals project_workflow_count minus the autonomous workflows (the documented gap)

- Verification: AC5 project half and the documented difference (spec behaviour 2)
- Disposition: automate — run by verification

### EPMCDME-18546_TC_006 — Categories page flow: every count link opens a list as long as its count

**Preconditions**

- platform admin test account
- a second category with a different mix of hosted apps and workflows, no autonomous workflow

1. read the category with its four counts, as the admin page does → four counts returned
2. open the four lists the page links to (hosted scope=marketplace, hosted scope=project&is_global=false, workflows marketplace, workflows project) and count their items → each list holds as many items as its count, so the reported mismatch between count and list no longer happens

- Verification: bug steps from the ticket: click a count, compare the list with the number
- Disposition: automate — run by verification

### EPMCDME-18546_TC_007 — Without is_global, scope=project still returns published apps

**Preconditions**

- platform admin test account
- data as in TC_001 and TC_002

1. GET /v1/hosted-applications?scope=project&category=<id> followed to the end → the list holds project apps and published apps, so its length equals project_hosted_app_count + marketplace_hosted_app_count (CORE-18 unchanged)
2. compare the response shape with a call that names is_global → same keys in items and in the page envelope

- Verification: AC4 pins today's wide behaviour
- Disposition: automate — run by verification

### EPMCDME-18546_TC_008 — is_global=false is honoured, is_global=true narrows, in scope=project and scope=marketplace

**Preconditions**

- platform admin test account
- data as in TC_001

1. scope=project&is_global=false for the category → no published app in the result
2. scope=project&is_global=true for the category → only published apps, as many as the marketplace count
3. scope=marketplace&is_global=false for the category → empty list

- Verification: false is not treated as unset
- Disposition: automate — run by verification

### EPMCDME-18546_TC_009 — A hosted-list cursor is bound to is_global

**Preconditions**

- platform admin test account
- more apps than one page

1. mint a cursor with scope=project&is_global=false&limit=1&sort=created_desc and replay it with the same parameters → 200 and the next page
2. replay it without is_global, then with is_global=true → both refused with error code INVALID_CURSOR
3. mint a cursor without is_global and replay it without → 200 (cursors minted before the parameter still validate)

- Verification: spec behaviour 1 cursor scope
- Disposition: automate — run by verification

### EPMCDME-18546_TC_010 — A non-boolean is_global is rejected

**Preconditions**

- platform admin test account

1. GET /v1/hosted-applications?scope=project&is_global=maybe → 422 validation error, no list

- Verification: bool query parameter validation in the router diff
- Disposition: automate — run by verification

### EPMCDME-18546_TC_011 — Unknown category id: hosted list 422 INVALID_FILTER, workflow list empty 200

**Preconditions**

- platform admin test account

1. GET /v1/hosted-applications?scope=marketplace&category=no_such_category → 422 with code INVALID_FILTER
2. GET /v1/workflows with the JSON filters param naming categories [no_such_category] → 200 with zero items

- Verification: spec findings: unknown id behaviour
- Disposition: automate — run by verification

### EPMCDME-18546_TC_012 — Deleting a category in use is refused; deleting an unused one works and its hosted filter then gives 422

**Preconditions**

- platform admin test account
- one category used by an app and a workflow, one unused category

1. DELETE the used category → refused with a 4xx and the category still readable with unchanged counts
2. DELETE the unused category, then list hosted apps with category=<its id> → delete succeeds; the list answers 422 INVALID_FILTER

- Verification: delete guard counts use via count_category_usage
- Disposition: automate — run by verification

### EPMCDME-18546_TC_013 — workflows.is_global and hosted_applications.is_global cannot be NULL

**Preconditions**

- database migrated by the app on start

1. read information_schema.columns for is_global on workflows and hosted_applications → is_nullable is NO for both

- Verification: read-only query on the migrated throwaway database
- Disposition: automate — run by verification

### EPMCDME-18546_TC_014 — OpenAPI documents is_global on the hosted list

**Preconditions**

- app running

1. GET /openapi.json and read the parameters of GET /v1/hosted-applications → an optional boolean query parameter is_global with the description: with scope=project, false excludes published apps

- Verification: spec behaviour 4 on the running app's generated schema
- Disposition: automate — run by verification

