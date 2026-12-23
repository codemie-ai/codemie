# Verification scenarios — EPMCDME-19131

6 scenarios

| ID | Title | Priority | Layer | Covers |
|---|---|---|---|---|
| EPMCDME-19131_TC_001 | Start is refused at the per-user ceiling with a 422 and leaves no chat | P1 | e2e_api | AC2, AC11 |
| EPMCDME-19131_TC_002 | Wake, continue and restore-from-suspended are refused at the ceiling across projects | P1 | e2e_api | AC1 |
| EPMCDME-19131_TC_003 | Stopped session with an open binding is admitted at the max; recovery is never refused | P1 | e2e_api | AC4 |
| EPMCDME-19131_TC_004 | Project-less session is subject to the ceiling only | P2 | e2e_api | AC3 |
| EPMCDME-19131_TC_005 | Accrual writes raw seconds under the session size, one row per size | P2 | e2e_db | AC5, AC10 |
| EPMCDME-19131_TC_006 | Refusal reasons and statuses follow the contract; the limit stop state carries answer_saved | P2 | e2e_api | AC11, AC13, AC14 |

### EPMCDME-19131_TC_001 — Start is refused at the per-user ceiling with a 422 and leaves no chat

**Preconditions**

- user holds CODEMINIONS_USER_LIVE_MAX weight of slots

1. start a CodeMinion session through the chat start → HTTP 422 with details.reason user_session_ceiling
2. list the user's chats → no chat was left behind

- Verification: assert status, details.reason and chat list
- Disposition: automate — runtime behaviour of the changed admission gate

### EPMCDME-19131_TC_002 — Wake, continue and restore-from-suspended are refused at the ceiling across projects

**Preconditions**

- user holds max weight in project A

1. wake a suspended session in project B → refused with user_session_ceiling
2. continue a stopped session without binding → refused with user_session_ceiling

- Verification: assert 422 and reason per path
- Disposition: automate — runtime behaviour of the changed admission gate

### EPMCDME-19131_TC_003 — Stopped session with an open binding is admitted at the max; recovery is never refused

**Preconditions**

- user at the max

1. continue a stopped session with an open binding → admitted
2. recover a session → admitted

- Verification: assert 2xx on both
- Disposition: automate — runtime behaviour of the changed admission gate

### EPMCDME-19131_TC_004 — Project-less session is subject to the ceiling only

**Preconditions**

- user at the max

1. start a session with no project → refused with user_session_ceiling
2. start one below the max → admitted without project or member checks

- Verification: assert outcomes
- Disposition: automate — runtime behaviour of the changed admission gate

### EPMCDME-19131_TC_005 — Accrual writes raw seconds under the session size, one row per size

**Preconditions**

- migration d4f1a8c6b329 applied

1. accrue a run for a standard session → usage row has size standard with unmultiplied seconds
2. read the sessions and usage columns → size is NOT NULL with no default

- Verification: read-only query after acting through the API
- Disposition: automate — runtime behaviour of the changed admission gate

### EPMCDME-19131_TC_006 — Refusal reasons and statuses follow the contract; the limit stop state carries answer_saved

**Preconditions**

- sessions stopped for limit, with and without a stored answer

1. trigger each of the five refusals → 422 with the exact reason names, no too_many_sessions or 429
2. read conversation_state of a limit-stopped session → answer_saved true with a stored answer, false without, absent for other stop reasons

- Verification: assert response fields
- Disposition: automate — runtime behaviour of the changed admission gate

