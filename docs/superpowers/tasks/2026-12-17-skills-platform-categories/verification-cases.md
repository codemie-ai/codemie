# Verification scenarios — EPMCDME-19224

10 scenarios

| ID | Title | Priority | Layer | Covers |
|---|---|---|---|---|
| EPMCDME-19224_TC_001 | Skill create, update and publish accept platform category ids | P1 | e2e_api | AC-19 |
| EPMCDME-19224_TC_002 | An old enum value is rejected with 422 naming it on create, update and publish | P1 | e2e_api | AC-19 |
| EPMCDME-19224_TC_003 | A skill sent the same category twice stores it once, in the order sent | P1 | e2e_api | AC-19 |
| EPMCDME-19224_TC_004 | GET /v1/skills/categories returns the platform list in the value/label shape | P1 | e2e_api | Contract: skills categories endpoint returns the same ids as the assistants one |
| EPMCDME-19224_TC_005 | The Skills list filters by platform category id in project and marketplace scope | P1 | e2e_api | AC-24, AC-25 |
| EPMCDME-19224_TC_006 | Category usage counts include skills (public to marketplace, private and project to project) | P1 | e2e_api | AC-21 |
| EPMCDME-19224_TC_007 | Deleting a category used only by a private skill returns 409 naming the skill; an unused one is deleted | P1 | e2e_api | AC-23 |
| EPMCDME-19224_TC_008 | The migration maps old skill categories and the stand-alone re-run SQL changes nothing | P1 | e2e_db | AC-20 |
| EPMCDME-19224_TC_009 | An assistant sent the same category twice stores it once on create and update | P1 | e2e_api | EPMCDME-19178: assistant sent [c, c] stores [c] in the order sent (create), EPMCDME-19178: assistant update stores the category once |
| EPMCDME-19224_TC_010 | More than three categories on a skill are still rejected | P3 | e2e_api |  |

### EPMCDME-19224_TC_001 — Skill create, update and publish accept platform category ids

**Preconditions**

- app running on a migrated throwaway database
- platform categories engineering, quality-assurance and security exist

1. POST /v1/skills with categories [engineering] and visibility private → 201, response categories [engineering], stored row holds [engineering]
2. PUT /v1/skills/{id} with categories [quality-assurance, engineering] → 200, stored categories [quality-assurance, engineering]
3. POST /v1/skills/{id}/marketplace/publish with categories [quality-assurance] → 200, stored categories [quality-assurance], visibility public

- Verification: spec item 1; API responses plus a read-only query of skills.categories
- Disposition: automate — run by verification

### EPMCDME-19224_TC_002 — An old enum value is rejected with 422 naming it on create, update and publish

**Preconditions**

- app running
- one existing private skill with categories [engineering]

1. POST /v1/skills with categories [development] → 422 whose message names development; no skill row created
2. PUT /v1/skills/{id} with categories [engineering, development] → 422 naming development; stored categories unchanged
3. POST /v1/skills/{id}/marketplace/publish with categories [development] → 422 naming development; skill stays private with categories unchanged

- Verification: spec item 1 and AC-19; status, message and a read-only query
- Disposition: automate — run by verification

### EPMCDME-19224_TC_003 — A skill sent the same category twice stores it once, in the order sent

**Preconditions**

- app running

1. POST /v1/skills with categories [engineering, engineering] → 201, stored categories [engineering]
2. PUT the skill with categories [devops, engineering, devops] → 200, stored categories [devops, engineering]
3. Publish the skill with categories [security, security] → 200, stored categories [security]

- Verification: spec item 1 (deduplicated, order kept); API response and stored row
- Disposition: automate — run by verification

### EPMCDME-19224_TC_004 — GET /v1/skills/categories returns the platform list in the value/label shape

**Preconditions**

- app running

1. GET /v1/assistants/categories and GET /v1/skills/categories → both 200; skills value list equals the assistants id list in the same order; label equals the platform name; items carry only value and label
2. Create a category through POST /v1/assistants/categories and read both lists again → the new id appears in both

- Verification: spec item 3; compare the two responses
- Disposition: automate — run by verification

### EPMCDME-19224_TC_005 — The Skills list filters by platform category id in project and marketplace scope

**Preconditions**

- app running
- a non-public skill and a public skill carry a dedicated category
- a third skill carries another category

1. GET /v1/skills with filters scope project and categories [dedicated] → only the non-public skill with that category is returned
2. GET /v1/skills with filters scope marketplace and categories [dedicated] → only the public skill with that category is returned
3. GET /v1/skills with filters categories [dedicated, other-id] → skills with either id are returned (OR)
4. GET /v1/skills with filters categories [no-such-category] → 200 with an empty list, not an error

- Verification: spec item 4; response skill ids
- Disposition: automate — run by verification

### EPMCDME-19224_TC_006 — Category usage counts include skills (public to marketplace, private and project to project)

**Preconditions**

- app running
- a fresh category with no users

1. Create a category, then a public skill, a project skill and a private skill with it → skills created
2. GET /v1/assistants/categories/list and GET /v1/assistants/categories/{id} → marketplaceSkillCount 1, projectSkillCount 2, totalUsageCount 3, other counts 0
3. Update the category through PUT → the response carries the two skill count fields with the same values

- Verification: spec item 5; counts in list, get and update responses
- Disposition: automate — run by verification

### EPMCDME-19224_TC_007 — Deleting a category used only by a private skill returns 409 naming the skill; an unused one is deleted

**Preconditions**

- app running
- two fresh categories: one used by a private skill only, one unused

1. DELETE /v1/assistants/categories/{used} → 409 whose body names the private skill; category still exists
2. DELETE /v1/assistants/categories/{unused} → 204; the category is gone from the list
3. Delete the private skill, then DELETE the used category → 204 (positive control: the guard lifts once the skill is gone)

- Verification: spec item 6; status codes and body text
- Disposition: automate — run by verification

### EPMCDME-19224_TC_008 — The migration maps old skill categories and the stand-alone re-run SQL changes nothing

**Preconditions**

- fresh throwaway database
- alembic upgraded to the revision before d3f6b8a2c150
- skills seeded with old values (development, testing and code_review, interview, an unknown value, empty, NULL, a scalar)

1. alembic upgrade head on the seeded database → exit 0, one head, d3f6b8a2c150 applied
2. Read skills.categories → every array holds platform ids only; testing and code_review give quality-assurance once; the unknown value goes to other; non-array rows untouched
3. Run mr-rerun.sql on that database → the UPDATE reports 0 rows and the check query returns 0

- Verification: spec item 7 and AC-20; alembic exit code, read-only queries, psql command tags
- Disposition: automate — run by verification

### EPMCDME-19224_TC_009 — An assistant sent the same category twice stores it once on create and update

**Preconditions**

- app running

1. POST /v1/assistants with categories [c, c] → 200, stored categories [c]
2. PUT /v1/assistants/{id} with categories [d, c, d] → 200, stored categories [d, c]
3. POST /v1/assistants with categories [c, no-such-id] → rejected, nothing stored

- Verification: bug EPMCDME-19178; API result and a read-only query of assistants.categories
- Disposition: automate — run by verification

### EPMCDME-19224_TC_010 — More than three categories on a skill are still rejected

**Preconditions**

- app running

1. POST /v1/skills with four distinct platform ids → 422, no skill created
2. POST /v1/skills with three distinct platform ids → 201, three ids stored

- Verification: spec item 1 (limit stays 3); status codes
- Disposition: automate — run by verification

