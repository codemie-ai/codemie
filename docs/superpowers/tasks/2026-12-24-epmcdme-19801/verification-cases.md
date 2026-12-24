# Verification scenarios — EPMCDME-19801

11 scenarios

| ID | Title | Priority | Layer | Covers |
|---|---|---|---|---|
| EPMCDME-19801_TC_001 | Reported steps: a rename with an assistant left in the project is refused and the assistant keeps its project | P1 | e2e_api | AC1 |
| EPMCDME-19801_TC_002 | Rename with the member spend limit flag set to true completes promptly | P1 | e2e_db | AC8, story-AC7 |
| EPMCDME-19801_TC_003 | Rename with the member spend limit flag set to false completes promptly | P1 | e2e_db | AC8, AC4, story-AC7 |
| EPMCDME-19801_TC_005 | Rename moves the stored spend limit setting unchanged and replaces a leftover | P1 | e2e_db | AC4 |
| EPMCDME-19801_TC_006 | Each remaining asset type blocks a rename | P1 | e2e_db | AC1, AC4, AC10 |
| EPMCDME-19801_TC_007 | A hosted application or guardrail blocks a delete | P1 | e2e_db | AC2, AC10 |
| EPMCDME-19801_TC_008 | Hosted application state decides whether it blocks | P1 | e2e_db | AC3 |
| EPMCDME-19801_TC_009 | Rename of an empty project moves its repository registrations | P1 | e2e_db | AC6 |
| EPMCDME-19801_TC_010 | Integrations do not block a delete and are removed | P2 | e2e_db | AC5 |
| EPMCDME-19801_TC_011 | Other field changes skip the asset check | P2 | e2e_api | AC9 |
| EPMCDME-19801_TC_012 | A personal integration does not block a rename and keeps the old name | P2 | e2e_db | AC11 |

### EPMCDME-19801_TC_001 — Reported steps: a rename with an assistant left in the project is refused and the assistant keeps its project

**Preconditions**

- logged in as the platform admin account
- a shared project created by creating one assistant in it

1. rename the project → 409 with assistants_count 1 in details
2. read the project and the assistant → both still carry the old name; no project exists under the new name

- Verification: HTTP status and details, then read the project and asset rows
- Disposition: automate — run by verification

### EPMCDME-19801_TC_002 — Rename with the member spend limit flag set to true completes promptly

**Preconditions**

- logged in as the platform admin account
- a shared project with no members and no assets

1. rename the project with enforce_member_spend_limits true, client limit 15 seconds → 200 within 10 seconds
2. read the setting and project rows → one setting row under the new name, none under the old; the project reads the flag as true; no project row under the old or any other name

- Verification: response time and status, flag through the API, read-only queries on settings and applications
- Disposition: automate — run by verification

### EPMCDME-19801_TC_003 — Rename with the member spend limit flag set to false completes promptly

**Preconditions**

- logged in as the platform admin account
- a shared project with no members and no assets
- the flag is stored as true

1. rename the project with enforce_member_spend_limits false, client limit 15 seconds → 200 within 10 seconds
2. read the setting and project rows → the single setting row is under the new name and reads false; no project row under another name

- Verification: response time and status, flag through the API, read-only queries
- Disposition: automate — run by verification

### EPMCDME-19801_TC_005 — Rename moves the stored spend limit setting unchanged and replaces a leftover

**Preconditions**

- logged in as the platform admin account
- a shared project with no members and no assets
- the flag is stored as true
- a leftover flag row exists under the new name

1. rename the project without the flag in the request → 200
2. read the setting rows → one row under the new name with the original row id and an identical encrypted value; none under the old name

- Verification: compare row id and a hash of the encrypted value before and after
- Disposition: automate — run by verification

### EPMCDME-19801_TC_006 — Each remaining asset type blocks a rename

**Preconditions**

- logged in as the platform admin account
- one project per asset type: workflow, skill, data source, project integration, budget, budget group, hosted application, guardrail

1. rename each project → 409 with exactly that type's count in details; the message names hosted applications and guardrails
2. read each project and asset → all still carry the old name

- Verification: status, details and message per type, then row checks
- Disposition: automate — run by verification

### EPMCDME-19801_TC_007 — A hosted application or guardrail blocks a delete

**Preconditions**

- logged in as the platform admin account
- one project with a hosted application, one with a guardrail

1. delete each project → 409 with the matching count; the message names hosted applications and guardrails
2. read the project and asset → both still exist

- Verification: status and details, then row checks
- Disposition: automate — run by verification

### EPMCDME-19801_TC_008 — Hosted application state decides whether it blocks

**Preconditions**

- logged in as the platform admin account
- projects with a purging and with a purged hosted application

1. rename and delete the project with the purging application → 409 for both
2. rename, then delete, the project with the purged application → both succeed

- Verification: status per state and action
- Disposition: automate — run by verification

### EPMCDME-19801_TC_009 — Rename of an empty project moves its repository registrations

**Preconditions**

- logged in as the platform admin account
- a shared project with no members and no assets
- one repository registration for the project

1. rename the project → 200
2. read the registration → it carries the new name

- Verification: status, then a read-only query
- Disposition: automate — run by verification

### EPMCDME-19801_TC_010 — Integrations do not block a delete and are removed

**Preconditions**

- logged in as the platform admin account
- a project whose only asset is a project integration

1. delete the project → the delete succeeds
2. read the settings rows → none left for the project

- Verification: status, then a read-only query
- Disposition: automate — run by verification

### EPMCDME-19801_TC_011 — Other field changes skip the asset check

**Preconditions**

- logged in as the platform admin account
- a project with one assistant

1. change the display name only → 200 and the new display name is stored
2. change the description and repeat the current name → 200 and the new description is stored

- Verification: status and fields read back
- Disposition: automate — run by verification

### EPMCDME-19801_TC_012 — A personal integration does not block a rename and keeps the old name

**Preconditions**

- logged in as the platform admin account
- a shared project with no members and no assets
- a user-type integration naming the project

1. rename the project → 200
2. read the integration → it still carries the old project name

- Verification: status, then a read-only query
- Disposition: automate — run by verification

