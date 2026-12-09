# Verification scenarios — EPMCDME-18517

10 scenarios

| ID | Title | Priority | Layer | Covers |
|---|---|---|---|---|
| EPMCDME-18517_TC_001 | New service account in a budgeted project: assistant chat in that project is charged to the project | P1 | e2e_api | AC3 |
| EPMCDME-18517_TC_002 | New service account: CLI proxy call naming its budgeted project is charged to the project | P1 | e2e_api | AC3 |
| EPMCDME-18517_TC_003 | Blocked service account: project assistant in a project without a platform budget is rejected on web | P1 | e2e_api | AC1, AC7, Assumption: rendering of a web 403/503 raised in model construction (chat, workflows, indexing, STT) |
| EPMCDME-18517_TC_004 | Blocked service account: the same rejection in a streaming assistant chat | P2 | e2e_api | Assumption: rendering of a web 403/503 raised in model construction (chat, workflows, indexing, STT) |
| EPMCDME-18517_TC_005 | Blocked service account: CLI call naming an unbudgeted member project is rejected | P1 | e2e_api | AC2, AC7 |
| EPMCDME-18517_TC_006 | Blocked service account: CLI call without a project, default project unbudgeted, is rejected with the default-project wording | P1 | e2e_api | AC2, AC7 |
| EPMCDME-18517_TC_007 | Blocked service account without an allocation in the target project's platform budget is rejected with the no-allocation wording | P2 | e2e_api | AC1, AC7 |
| EPMCDME-18517_TC_008 | Existing service account in an unbudgeted and a budgeted project: CLI call naming the unbudgeted one, formerly a personal charge, is now rejected | P1 | e2e_api | AC2 |
| EPMCDME-18517_TC_009 | Service account with no budgeted project is still charged to its personal budget | P1 | e2e_api | AC4 |
| EPMCDME-18517_TC_010 | Regular user in an unbudgeted context is charged as before | P2 | e2e_api | AC4 |

### EPMCDME-18517_TC_001 — New service account in a budgeted project: assistant chat in that project is charged to the project

**Preconditions**

- budget enforcement on
- new service account whose token claims membership of a project with active platform, premium-models and CLI budgets
- a gpt-4.1-mini assistant without tools in that budgeted project

1. authenticate once as the new service account (first login) → user row created with user_type service_account, member of the budgeted project, allocations created in its budgets
2. chat with the project assistant (non-streaming, one-line prompt) → HTTP 200 with a model answer
3. read the LiteLLM spend log row of the call → end_user is the project member customer, not the account's personal customer

- Verification: HTTP status, users/user_projects/project_member_budget_assignments rows, LiteLLM_SpendLogs.end_user
- Disposition: automate — run by verification

### EPMCDME-18517_TC_002 — New service account: CLI proxy call naming its budgeted project is charged to the project

**Preconditions**

- TC_001 done: the service account exists and is a member of the budgeted project

1. POST /v1/chat/completions with CLI headers naming the budgeted project, gpt-4.1-mini, max_tokens 5 → HTTP 200
2. read the LiteLLM spend log row → end_user is a project customer, not the personal one

- Verification: HTTP status and LiteLLM_SpendLogs.end_user
- Disposition: automate — run by verification

### EPMCDME-18517_TC_003 — Blocked service account: project assistant in a project without a platform budget is rejected on web

**Preconditions**

- a dedicated test project with only a premium-models budget, the service account a member
- the service account's default project has no budget
- a regular gpt-4.1-mini assistant in the test project

1. chat with the assistant (non-streaming) → HTTP 403, message "Request blocked: project '<test project>' has no platform-models budget."
2. read LiteLLM spend logs for the account since the call → no spend row for the call

- Verification: spec Errors table; HTTP status and body message; LiteLLM_SpendLogs
- Disposition: automate — run by verification

### EPMCDME-18517_TC_004 — Blocked service account: the same rejection in a streaming assistant chat

**Preconditions**

- as TC_003

1. chat with the same assistant with stream true → the client receives the block message (as an HTTP 403 or an error event in the stream), not a generic error or a model answer
2. read LiteLLM spend logs → no spend row for the call

- Verification: spec 'Assumptions and risks' (rendering owned by Stage 7); response status and body
- Disposition: automate — run by verification

### EPMCDME-18517_TC_005 — Blocked service account: CLI call naming an unbudgeted member project is rejected

**Preconditions**

- the service account is a member of an unbudgeted project and of a budgeted one

1. POST /v1/chat/completions with CLI headers naming the unbudgeted project → HTTP 403, message "Request blocked: project '<unbudgeted project>' has no <label> budget."
2. read LiteLLM spend logs → no spend row for the call

- Verification: spec Errors table; HTTP status and body; LiteLLM_SpendLogs
- Disposition: automate — run by verification

### EPMCDME-18517_TC_006 — Blocked service account: CLI call without a project, default project unbudgeted, is rejected with the default-project wording

**Preconditions**

- the service account's default project (first by name) has no budget

1. POST /v1/chat/completions with CLI headers and no project header → HTTP 403, message "Request blocked: default project '<default project>' has no <label> budget."
2. read LiteLLM spend logs → no spend row for the call

- Verification: spec Errors table; HTTP status and body; LiteLLM_SpendLogs
- Disposition: automate — run by verification

### EPMCDME-18517_TC_007 — Blocked service account without an allocation in the target project's platform budget is rejected with the no-allocation wording

**Preconditions**

- a dedicated test project with an active platform budget, the service account a member whose allocation there is soft-deleted
- a gpt-4.1-mini assistant in that project; the account's default project unbudgeted

1. chat with the assistant (non-streaming) → HTTP 403, message "Request blocked: no allocation in the platform-models budget of project '<test project>'."
2. read LiteLLM spend logs → no spend row for the call

- Verification: spec Errors table; HTTP status and body; LiteLLM_SpendLogs
- Disposition: automate — run by verification

### EPMCDME-18517_TC_008 — Existing service account in an unbudgeted and a budgeted project: CLI call naming the unbudgeted one, formerly a personal charge, is now rejected

**Preconditions**

- existing service account, member of an unbudgeted project (its default) and of a budgeted one; baseline on the old code charged personal

1. POST /v1/chat/completions with CLI headers naming the unbudgeted project → HTTP 403 naming that project
2. read LiteLLM spend logs for the account's personal customer since the call → no new personal spend row

- Verification: HTTP status and body; LiteLLM_SpendLogs
- Disposition: automate — run by verification

### EPMCDME-18517_TC_009 — Service account with no budgeted project is still charged to its personal budget

**Preconditions**

- the existing service account removed from its only budgeted project, cache TTL elapsed, fresh token

1. POST /v1/chat/completions with CLI headers naming its unbudgeted project → HTTP 200
2. read the LiteLLM spend log row → end_user is the account's personal customer
3. restore the budgeted-project membership → membership back as before

- Verification: HTTP status; LiteLLM_SpendLogs.end_user; user_projects
- Disposition: automate — run by verification

### EPMCDME-18517_TC_010 — Regular user in an unbudgeted context is charged as before

**Preconditions**

- regular (non service account) admin test account with no budgeted project in play

1. POST /v1/chat/completions with CLI headers and no project header → HTTP 200
2. read the LiteLLM spend log row → end_user is the user's personal customer

- Verification: HTTP status; LiteLLM_SpendLogs.end_user
- Disposition: automate — run by verification

