# Verification scenarios — EPMCDME-19131

5 scenarios

| ID | Title | Priority | Layer | Covers |
|---|---|---|---|---|
| EPMCDME-19131_TC_001 | Project concurrency cap refuses activation | P1 | e2e_api | AC1 |
| EPMCDME-19131_TC_002 | Member concurrency cap leaves other members eligible | P1 | e2e_api | AC1 |
| EPMCDME-19131_TC_003 | Monthly compute accrues once per interval | P1 | e2e_db | AC2 |
| EPMCDME-19131_TC_004 | Warning at 80% once per scope and month | P2 | e2e_api | AC4 |
| EPMCDME-19131_TC_005 | Monthly cap stops running session with reason limit | P1 | e2e_api | AC6 |

### EPMCDME-19131_TC_001 — Project concurrency cap refuses activation

**Preconditions**

- app running with a local database

1. start an 11th sandbox in a project at 10 live → HTTP 429 naming project_concurrency, session state unchanged

- Verification: assert response and persisted state
- Disposition: automate — core limit behaviour

### EPMCDME-19131_TC_002 — Member concurrency cap leaves other members eligible

**Preconditions**

- app running with a local database

1. member with 3 live sandboxes starts a 4th; another member starts one → first refused with member_concurrency, second admitted

- Verification: assert response and persisted state
- Disposition: automate — core limit behaviour

### EPMCDME-19131_TC_003 — Monthly compute accrues once per interval

**Preconditions**

- app running with a local database

1. run a session, reconcile twice → usage seconds added once; cursor advanced

- Verification: assert response and persisted state
- Disposition: automate — core limit behaviour

### EPMCDME-19131_TC_004 — Warning at 80% once per scope and month

**Preconditions**

- app running with a local database

1. push usage over 80% and reconcile twice → one quota.warning event per recipient

- Verification: assert response and persisted state
- Disposition: automate — core limit behaviour

### EPMCDME-19131_TC_005 — Monthly cap stops running session with reason limit

**Preconditions**

- app running with a local database

1. exhaust member quota during a running session → session stopped with stop reason limit; pending question answers still accepted

- Verification: assert response and persisted state
- Disposition: automate — core limit behaviour

