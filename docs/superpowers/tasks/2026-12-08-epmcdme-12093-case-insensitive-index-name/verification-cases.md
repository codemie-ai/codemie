# Verification scenarios — EPMCDME-12093

6 scenarios

| ID | Title | Priority | Layer | Covers |
|---|---|---|---|---|
| EPMCDME-12093_TC_001 | A new datasource name is accepted (positive control) | P1 | e2e_api | AC3 |
| EPMCDME-12093_TC_002 | Same name differing only by case is rejected in the same project | P1 | e2e_api | AC1, AC2 |
| EPMCDME-12093_TC_003 | Exact same name is still rejected | P2 | e2e_api | AC1 |
| EPMCDME-12093_TC_004 | Same name in a different project is accepted | P2 | e2e_api | AC3 |
| EPMCDME-12093_TC_005 | Case variant is rejected in the other direction | P2 | e2e_api | AC1 |
| EPMCDME-12093_TC_006 | Moving a datasource into a project holding a case variant is rejected | P2 | e2e_api | AC4 |

### EPMCDME-12093_TC_001 — A new datasource name is accepted (positive control)

**Preconditions**

- backend running locally against its real database
- logged in as the local `admin` test account
- two disposable projects A and B created through the projects API

1. create file knowledge-base datasource `case-test-myrepo` in project A → 2xx, indexing started message
2. list datasources of project A → row `case-test-myrepo` present

- Verification: plan AC3: genuinely new name accepted; HTTP status plus read-back via datasource list
- Disposition: automate — run by verification

### EPMCDME-12093_TC_002 — Same name differing only by case is rejected in the same project

**Preconditions**

- backend running locally against its real database
- logged in as the local `admin` test account
- two disposable projects A and B created through the projects API
- `case-test-myrepo` exists in project A

1. create file knowledge-base datasource `case-test-MyRepo` in project A → 409
2. read the response details → exact text with the requested name `case-test-MyRepo` and project A
3. list datasources of project A → no `case-test-MyRepo` row was created

- Verification: plan AC1 and AC2: status 409 and exact details string; positive control from the previous scenario shows the check can see the row
- Disposition: automate — run by verification

### EPMCDME-12093_TC_003 — Exact same name is still rejected

**Preconditions**

- backend running locally against its real database
- logged in as the local `admin` test account
- two disposable projects A and B created through the projects API
- `case-test-myrepo` exists in project A

1. create `case-test-myrepo` again in project A → 409 with the same text, requested name echoed

- Verification: diff keeps exact duplicates rejected through the new case-insensitive lookup
- Disposition: automate — run by verification

### EPMCDME-12093_TC_004 — Same name in a different project is accepted

**Preconditions**

- backend running locally against its real database
- logged in as the local `admin` test account
- two disposable projects A and B created through the projects API
- `case-test-myrepo` exists in project A

1. create `case-test-MyRepo` in project B → 2xx
2. list datasources of project B → row `case-test-MyRepo` present

- Verification: plan AC3: uniqueness is per project; project_name is still compared exactly
- Disposition: automate — run by verification

### EPMCDME-12093_TC_005 — Case variant is rejected in the other direction

**Preconditions**

- backend running locally against its real database
- logged in as the local `admin` test account
- two disposable projects A and B created through the projects API
- `case-test-MyRepo` exists in project B

1. create `case-test-myrepo` in project B → 409 with exact text echoing `case-test-myrepo` and project B

- Verification: plan AC1: the same applies in the other direction
- Disposition: automate — run by verification

### EPMCDME-12093_TC_006 — Moving a datasource into a project holding a case variant is rejected

**Preconditions**

- backend running locally against its real database
- logged in as the local `admin` test account
- two disposable projects A and B created through the projects API
- `case-test-myrepo` exists in project A
- `case-test-MyRepo` exists in project B

1. update datasource `case-test-MyRepo` of project B with new project name A → 409 with exact text for the name and project A
2. list datasources of projects A and B → `case-test-MyRepo` still in project B, project A unchanged

- Verification: plan AC4, file datasource move check (FileDatasourceService.validate_project_change)
- Disposition: automate — run by verification

