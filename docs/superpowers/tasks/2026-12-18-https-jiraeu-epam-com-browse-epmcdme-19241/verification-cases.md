# Verification scenarios — EPMCDME-19241

14 scenarios

| ID | Title | Priority | Layer | Covers |
|---|---|---|---|---|
| EPMCDME-19241_TC_001 | No enrichment data and no cohort list: model picker unchanged with the flag on | P1 | e2e_api | AC6, AC8 |
| EPMCDME-19241_TC_002 | Flag on: cohort admin API reports enforcement enabled | P2 | e2e_api |  |
| EPMCDME-19241_TC_003 | Custom cohort member whose login differs from email and who has no enrichment row sees only the cohort's models | P1 | e2e_api | AC2, AC15 |
| EPMCDME-19241_TC_004 | User in no limited cohort keeps the full picker while others are limited | P1 | e2e_api | AC6 |
| EPMCDME-19241_TC_005 | Switchyard router offered only when both its models are allowed | P2 | e2e_api | AC2 |
| EPMCDME-19241_TC_006 | Member of two limited predefined cohorts gets the intersection | P1 | e2e_api | AC3 |
| EPMCDME-19241_TC_007 | Clearing a predefined cohort's list lifts its limit; a cohort with no models places no limit | P2 | e2e_api | AC4, AC7 |
| EPMCDME-19241_TC_008 | Predefined cohort follows the current enrichment value | P2 | e2e_db | AC10 |
| EPMCDME-19241_TC_009 | A Failed cohort limits no one | P2 | e2e_db | AC9a |
| EPMCDME-19241_TC_010 | Saving an assistant with a model outside the cohort list is refused | P1 | e2e_api | AC1 |
| EPMCDME-19241_TC_011 | Platform, cohort and project steps intersect; no common model is refused naming both lists | P1 | e2e_api | AC5 |
| EPMCDME-19241_TC_012 | Deleting a custom cohort stops limiting its members on the next request | P2 | e2e_api | AC7 |
| EPMCDME-19241_TC_013 | Flag off: no limit applies and admin responses say enforcement is disabled | P1 | e2e_api | AC13, AC6 |
| EPMCDME-19241_TC_014 | Chat with a disallowed model is served by an allowed model | P1 | e2e_api | AC1, AC11 |

### EPMCDME-19241_TC_001 — No enrichment data and no cohort list: model picker unchanged with the flag on

**Preconditions**

- features:cohortModelAccess on in the local run
- no user_enrichment rows and no cohort model assignment in the local DB
- a test user in no cohort

1. GET /v1/llm_models as the no-cohort test user → 200; the list equals the platform chat catalog returned with the flag off

- Verification: compare base_name sets of the flag-on and flag-off responses
- Disposition: automate — run by verification

### EPMCDME-19241_TC_002 — Flag on: cohort admin API reports enforcement enabled

**Preconditions**

- features:cohortModelAccess on
- admin test account

1. GET /v1/admin/cohorts as admin → 200; model_enforcement_enabled true and model_enforcement_notice null

- Verification: spec Switch section; response fields from the cohorts router
- Disposition: automate — run by verification

### EPMCDME-19241_TC_003 — Custom cohort member whose login differs from email and who has no enrichment row sees only the cohort's models

**Preconditions**

- flag on
- user U1 in the users table with a login name different from its email
- custom cohort created through POST /v1/admin/cohorts with U1 chosen, Ready, models claude-4-5-haiku and claude-4-5-sonnet
- U1's enrichment row deleted after the cohort is Ready

1. GET /v1/llm_models as U1 → 200; the chat models listed are exactly claude-4-5-haiku and claude-4-5-sonnet

- Verification: base_name set of the response
- Disposition: automate — run by verification

### EPMCDME-19241_TC_004 — User in no limited cohort keeps the full picker while others are limited

**Preconditions**

- flag on
- a limited cohort exists for another user
- test user U3 in no cohort

1. GET /v1/llm_models as U3 → 200; the list equals the flag-off catalog

- Verification: base_name set compared with the baseline
- Disposition: automate — run by verification

### EPMCDME-19241_TC_005 — Switchyard router offered only when both its models are allowed

**Preconditions**

- flag on
- U1 limited by a custom cohort

1. set U1's cohort models to claude-sonnet-4-6 and claude-4-5-haiku; GET /v1/llm_models?include_all=true as U1 and as U3 → every switchyard router U3 sees whose two models are sonnet-4-6 and haiku is also in U1's list
2. set U1's cohort models to claude-sonnet-4-6 only; GET /v1/llm_models?include_all=true as U1 → no switchyard router is listed

- Verification: spec Rule step 2 (router passes when both its models pass)
- Disposition: automate — run by verification

### EPMCDME-19241_TC_006 — Member of two limited predefined cohorts gets the intersection

**Preconditions**

- flag on
- user U2 with an enrichment row: country and job_title set to unique test values
- country cohort models: haiku, sonnet-4-5, gpt-4.1; job_title cohort models: haiku, gpt-4.1

1. GET /v1/llm_models as U2 → the chat models listed are exactly claude-4-5-haiku and gpt-4.1

- Verification: base_name set
- Disposition: automate — run by verification

### EPMCDME-19241_TC_007 — Clearing a predefined cohort's list lifts its limit; a cohort with no models places no limit

**Preconditions**

- state of TC_006

1. DELETE /v1/admin/cohorts/<job_title cohort>/models; GET /v1/llm_models as U2 → the list is exactly haiku, sonnet-4-5 and gpt-4.1 (the country list only)

- Verification: base_name set
- Disposition: automate — run by verification

### EPMCDME-19241_TC_008 — Predefined cohort follows the current enrichment value

**Preconditions**

- state of TC_007

1. update U2's enrichment country to a different unique value with no list (as a sync would); GET /v1/llm_models as U2 → U2 sees the full catalog
2. assign models gpt-4.1 to the new country value's predefined cohort; GET /v1/llm_models as U2 → U2 sees only gpt-4.1

- Verification: base_name set after each change, read back of user_enrichment row
- Disposition: automate — run by verification

### EPMCDME-19241_TC_009 — A Failed cohort limits no one

**Preconditions**

- U1 limited by a Ready custom cohort with a model list

1. set the cohort's status to Failed in the local DB; GET /v1/llm_models as U1 → U1 sees the full catalog
2. set it back to Ready; GET /v1/llm_models as U1 → U1 is limited again

- Verification: base_name set; read back the cohort status
- Disposition: automate — run by verification

### EPMCDME-19241_TC_010 — Saving an assistant with a model outside the cohort list is refused

**Preconditions**

- U1 limited to haiku and sonnet-4-5

1. POST /v1/assistants as U1 with llm_model_type gpt-4.1 → 4xx refusal whose message names the allowed models; no assistant created
2. POST /v1/assistants as U1 with llm_model_type claude-4-5-haiku → 200 (positive control); the assistant is deleted afterwards

- Verification: spec Behaviour: Saving an assistant is refused, including the cohort step
- Disposition: automate — run by verification

### EPMCDME-19241_TC_011 — Platform, cohort and project steps intersect; no common model is refused naming both lists

**Preconditions**

- features:projectModelOverride on in the local run
- a local test project
- U1 limited to haiku and sonnet-4-5

1. PATCH the project's allowed models to gpt-4.1 and claude-4-5-haiku; GET /v1/llm_models?project_id=<project> as U1 → only claude-4-5-haiku is listed
2. PATCH the project's allowed models to gpt-4.1 only; POST /v1/assistants in that project as U1 with gpt-4.1 → 4xx refusal saying the cohort list and the project list have no model in common, naming both

- Verification: base_name set; refusal status and message
- Disposition: automate — run by verification

### EPMCDME-19241_TC_012 — Deleting a custom cohort stops limiting its members on the next request

**Preconditions**

- U1 limited by a custom cohort

1. DELETE /v1/admin/cohorts/<id>; GET /v1/llm_models as U1 → 204, then U1 sees the full catalog

- Verification: base_name set
- Disposition: automate — run by verification

### EPMCDME-19241_TC_013 — Flag off: no limit applies and admin responses say enforcement is disabled

**Preconditions**

- app restarted with features:cohortModelAccess off (default config)
- a Ready custom cohort with models assigned and U1 as member

1. GET /v1/admin/cohorts and PUT /v1/admin/cohorts/<id>/models as admin → model_enforcement_enabled false and a notice that cohort model enforcement is disabled
2. GET /v1/llm_models as U1 → U1 sees the full catalog

- Verification: response fields and base_name set
- Disposition: automate — run by verification

### EPMCDME-19241_TC_014 — Chat with a disallowed model is served by an allowed model

**Preconditions**

- U1 limited to haiku and sonnet-4-5
- an assistant configured with gpt-4.1

1. POST a chat to the assistant as U1 → the answer is produced by an allowed model; the switch is logged

- Verification: backend log line of the swap and the model in the response metadata
- Disposition: automate — run by verification

