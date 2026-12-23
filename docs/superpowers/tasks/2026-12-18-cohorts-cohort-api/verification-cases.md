# Verification scenarios — EPMCDME-19240

16 scenarios

| ID | Title | Priority | Layer | Covers |
|---|---|---|---|---|
| EPMCDME-19240_TC_001 | Admin pages and filters enrichment users with multi-value filters | P1 | e2e_api | AC1 |
| EPMCDME-19240_TC_002 | Page size outside 25/50/100 is rejected | P2 | e2e_api | AC1 |
| EPMCDME-19240_TC_003 | Distinct filter values are searchable; unsupported attribute rejected | P1 | e2e_api | AC1 |
| EPMCDME-19240_TC_004 | Custom cohort is accepted as Creating and becomes Ready with the resolved count | P1 | e2e_api | AC2, AC10, AC11 |
| EPMCDME-19240_TC_005 | Duplicate custom name ignoring case is rejected and nothing stored | P2 | e2e_api | AC3 |
| EPMCDME-19240_TC_006 | Name equal to a predefined value is rejected | P2 | e2e_api | AC3 |
| EPMCDME-19240_TC_007 | Empty, zero-resolving or unknown-id selections are rejected and nothing stored | P2 | e2e_api | AC3, AC15 |
| EPMCDME-19240_TC_008 | Cohort list returns live predefined cohorts and filters by type and attribute | P1 | e2e_api | AC4, AC13 |
| EPMCDME-19240_TC_009 | Members of custom and predefined cohorts are paged and searchable | P1 | e2e_api | AC5, AC14 |
| EPMCDME-19240_TC_010 | Models are saved, read back, empty list rejected and Clear removes them | P1 | e2e_api | AC6, AC17 |
| EPMCDME-19240_TC_011 | Predefined cohort models can be saved and cleared; delete is rejected | P1 | e2e_api | AC14, AC17 |
| EPMCDME-19240_TC_012 | Deleting a custom cohort removes it and its assignment | P1 | e2e_api | AC7 |
| EPMCDME-19240_TC_013 | Models on a Creating cohort are rejected and a Creating cohort can be deleted | P2 | e2e_api | AC12, AC11 |
| EPMCDME-19240_TC_014 | Non-admin is refused on every cohort and user-selection endpoint | P1 | e2e_api | AC8 |
| EPMCDME-19240_TC_015 | Migration creates the cohort tables and the member snapshot matches the count | P2 | e2e_db |  |
| EPMCDME-19240_TC_016 | No enrichment data gives empty results and no predefined cohorts | P2 | e2e_api | AC9 |

### EPMCDME-19240_TC_001 — Admin pages and filters enrichment users with multi-value filters

**Preconditions**

- logged in as the platform admin test account
- local enrichment table holds users in at least two countries

1. GET /v1/admin/enrichment-users?per_page=25&page=0 → 200; items has at most 25 entries; total >= number of items; per_page 25
2. GET /v1/admin/enrichment-users with per_page=50 and per_page=100 → 200 for each, with items capped at the page size
3. GET with country=<A>&country=<B> → 200; every item's country is A or B; total equals total(A) + total(B)
4. GET with country=<A>&primary_skill=<S> → every item has country A AND primary skill S; total <= total(A)
5. GET with q=<part of a known email> → every item's email or user id contains the text

- Verification: status codes, item fields and totals compared across calls (spec Design 1)
- Disposition: automate — run by verification

### EPMCDME-19240_TC_002 — Page size outside 25/50/100 is rejected

**Preconditions**

- logged in as the platform admin test account

1. GET /v1/admin/enrichment-users?per_page=30 → 422 validation error

- Verification: status code
- Disposition: automate — run by verification

### EPMCDME-19240_TC_003 — Distinct filter values are searchable; unsupported attribute rejected

**Preconditions**

- logged in as the platform admin test account

1. GET /v1/admin/enrichment-values?attribute=country → 200; values is a non-empty list of distinct strings
2. GET /v1/admin/enrichment-values?attribute=country&q=<first letters of a value> → 200; every value contains the text (case-insensitive)
3. GET /v1/admin/enrichment-values?attribute=email → 400 Unsupported attribute

- Verification: status and values list
- Disposition: automate — run by verification

### EPMCDME-19240_TC_004 — Custom cohort is accepted as Creating and becomes Ready with the resolved count

**Preconditions**

- logged in as the platform admin test account

1. POST /v1/admin/cohorts with name, filters {country:[A]}, one exception email from country A and one chosen id from another country → 202 at once; status Creating; no member list in the request or response
2. while Creating, GET /v1/admin/enrichment-users → 200 answered without waiting for creation
3. poll GET /v1/admin/cohorts/{id} → status Ready; member_count = total(A) - 1 + 1

- Verification: status codes, status transitions and member_count against enrichment totals (spec Design 4)
- Disposition: automate — run by verification

### EPMCDME-19240_TC_005 — Duplicate custom name ignoring case is rejected and nothing stored

**Preconditions**

- the cohort from TC_004 exists

1. POST /v1/admin/cohorts with the TC_004 name in upper case and a valid selection → 409 Cohort name already in use
2. GET /v1/admin/cohorts?type=custom → only one cohort with that name

- Verification: status code and list count
- Disposition: automate — run by verification

### EPMCDME-19240_TC_006 — Name equal to a predefined value is rejected

**Preconditions**

- logged in as the platform admin test account

1. POST /v1/admin/cohorts with name = a live country value in lower case and a valid selection → 409; no custom cohort with that name is listed

- Verification: status code and list
- Disposition: automate — run by verification

### EPMCDME-19240_TC_007 — Empty, zero-resolving or unknown-id selections are rejected and nothing stored

**Preconditions**

- logged in as the platform admin test account

1. POST /v1/admin/cohorts with a name and no filters and no chosen ids → 400
2. POST with filters {country:[<value no user holds>]} → 400
3. POST with chosen_ids [<id not in enrichment>] → 400
4. GET /v1/admin/cohorts?type=custom → none of those names listed

- Verification: status codes and list
- Disposition: automate — run by verification

### EPMCDME-19240_TC_008 — Cohort list returns live predefined cohorts and filters by type and attribute

**Preconditions**

- logged in as the platform admin test account

1. GET /v1/admin/cohorts?type=predefined&country=<A> → 200; a predefined cohort named A with member_count = total(A) from enrichment-users
2. GET /v1/admin/cohorts?type=predefined (all pages) → one predefined cohort per distinct value of each allow-listed attribute; no cohort for a value no user holds
3. GET /v1/admin/cohorts?type=custom → items carry id, name, type custom, attributes (common value or Mixed), member_count, models

- Verification: item fields and counts compared with enrichment-values and enrichment-users
- Disposition: automate — run by verification

### EPMCDME-19240_TC_009 — Members of custom and predefined cohorts are paged and searchable

**Preconditions**

- the Ready cohort from TC_004 exists

1. GET /v1/admin/cohorts/{custom id}/members?per_page=25 → 200; total = member_count; the exception email absent, the chosen id present
2. GET /v1/admin/cohorts/{predefined id for A}/members?q=<text> → 200; every member holds A and matches the text; total reported

- Verification: status, totals and membership checks
- Disposition: automate — run by verification

### EPMCDME-19240_TC_010 — Models are saved, read back, empty list rejected and Clear removes them

**Preconditions**

- the Ready cohort from TC_004 exists
- the catalog has at least one model

1. PUT /v1/admin/cohorts/{id}/models with one catalog model → 200; models echoed
2. GET /v1/admin/cohorts?type=custom and GET /v1/admin/cohorts/by-user?email=<a member> → the cohort lists that model
3. PUT with models [] → 400; previous models kept
4. PUT with a model not in the catalog → 400
5. DELETE /v1/admin/cohorts/{id}/models → 204; by-user shows models null for this cohort

- Verification: status codes and models read back (spec Design 3, 8)
- Disposition: automate — run by verification

### EPMCDME-19240_TC_011 — Predefined cohort models can be saved and cleared; delete is rejected

**Preconditions**

- logged in as the platform admin test account

1. PUT /v1/admin/cohorts/{predefined id}/models with one catalog model → 200; the list item for that predefined cohort shows the model
2. DELETE /v1/admin/cohorts/{predefined id} → rejected with a 4xx; cohort still listed
3. DELETE /v1/admin/cohorts/{predefined id}/models → 204; models empty or null again

- Verification: status codes and list read back
- Disposition: automate — run by verification

### EPMCDME-19240_TC_012 — Deleting a custom cohort removes it and its assignment

**Preconditions**

- a Ready custom cohort with models assigned

1. DELETE /v1/admin/cohorts/{id} → 204
2. GET /v1/admin/cohorts/{id} and /by-user for a former member → 404; cohort absent from by-user

- Verification: status codes and read back
- Disposition: automate — run by verification

### EPMCDME-19240_TC_013 — Models on a Creating cohort are rejected and a Creating cohort can be deleted

**Preconditions**

- logged in as the platform admin test account

1. POST a cohort over the largest country, then immediately PUT models while status is Creating → PUT rejected with a 4xx (asserted only when the cohort is still Creating at that moment)
2. DELETE the cohort → 204; it is not listed afterwards and does not reappear as Ready

- Verification: status codes; status read right before the PUT
- Disposition: automate — run by verification

### EPMCDME-19240_TC_014 — Non-admin is refused on every cohort and user-selection endpoint

**Preconditions**

- logged in as a non-admin user test account

1. call each of the 11 routes under /v1/admin/enrichment-* and /v1/admin/cohorts* → 403 on every route; nothing created

- Verification: status code per route
- Disposition: automate — run by verification

### EPMCDME-19240_TC_015 — Migration creates the cohort tables and the member snapshot matches the count

**Preconditions**

- local database migrated to head

1. apply alembic migrations to the local database and start the app → cohort, cohort_member and cohort_model_assignment tables exist
2. after TC_004, SELECT count(*) FROM cohort_member WHERE cohort_id = <id> → equals the cohort's member_count

- Verification: read-only SELECT against the local DB (spec Design 2)
- Disposition: automate — run by verification

### EPMCDME-19240_TC_016 — No enrichment data gives empty results and no predefined cohorts

**Preconditions**

- local enrichment table empty
- logged in as the platform admin test account

1. GET /v1/admin/enrichment-users → 200; total 0; no items
2. GET /v1/admin/enrichment-values?attribute=country → 200; empty values
3. GET /v1/admin/cohorts → 200; no predefined cohorts; no error

- Verification: status codes and empty lists (spec Design 11)
- Disposition: automate — run by verification

