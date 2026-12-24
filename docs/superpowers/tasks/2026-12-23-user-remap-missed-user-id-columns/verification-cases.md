# Verification scenarios — EPMCDME-19808

15 scenarios

| ID | Title | Priority | Layer | Covers |
|---|---|---|---|---|
| EPMCDME-19808_TC_001 | Ticket flow: a by-name share stays available to the remapped user | P1 | e2e_api | AC1 |
| EPMCDME-19808_TC_002 | An older assistant with only the creator column keeps its owner | P1 | e2e_api | AC4 |
| EPMCDME-19808_TC_003 | Workflows, executions, conversations and background tasks move to the new id | P1 | e2e_db | AC6 |
| EPMCDME-19808_TC_004 | Skill, assistant and MCP option columns move to the new id | P1 | e2e_db | AC6 |
| EPMCDME-19808_TC_005 | No column outside the excluded list still holds the old id | P1 | e2e_db | AC6 |
| EPMCDME-19808_TC_006 | Application principal rows with the same text are not changed | P2 | e2e_db | AC2 |
| EPMCDME-19808_TC_007 | An existing share of the new id merges into one row with the higher level | P2 | e2e_db | AC3 |
| EPMCDME-19808_TC_008 | Share links give the new id as creator and revoker | P2 | e2e_db | AC5 |
| EPMCDME-19808_TC_009 | Hosted quota state, CodeMinions usage, notices, interactions and spend move and merge | P2 | e2e_db |  |
| EPMCDME-19808_TC_010 | A failing statement late in the remap leaves nothing changed | P2 | e2e_db | AC8 |
| EPMCDME-19808_TC_011 | A second remap with the same ids changes nothing | P2 | e2e_api | AC9 |
| EPMCDME-19808_TC_012 | Remap of a user to its own id changes nothing | P3 | e2e_api |  |
| EPMCDME-19808_TC_013 | Remap of a user without hosted rows creates none | P3 | e2e_db |  |
| EPMCDME-19808_TC_014 | Hosted application opens for its owner and by-name viewer after remap | P1 | e2e_api | AC4, AC1 |
| EPMCDME-19808_TC_015 | Hosted application owner and by-name grant rows move to the new id | P1 | e2e_db | AC4, AC1 |

### EPMCDME-19808_TC_001 — Ticket flow: a by-name share stays available to the remapped user

**Preconditions**

- test users A (sharer) and B (to be remapped), a platform admin test account

1. as A, create a non-shared assistant and share it with B by name → B reads it; B cannot read another non-shared assistant of A
2. as the admin, remap B to a new id → 200, user has the new id
3. log in as B and open the shared assistant; as A list who it is shared with → 200; B is listed under the new id with the same level and grant source; the reported symptom is gone

- Verification: HTTP status and body fields before and after the remap
- Disposition: automate — run by verification

### EPMCDME-19808_TC_002 — An older assistant with only the creator column keeps its owner

**Preconditions**

- an assistant of B with only the creator column set (seeded)

1. as B read and update the older assistant before the remap → 200
2. remap B, then as B read and update it again → 200; creator holds the new id

- Verification: HTTP status before and after, creator column read back
- Disposition: automate — run by verification

### EPMCDME-19808_TC_003 — Workflows, executions, conversations and background tasks move to the new id

**Preconditions**

- B owns a workflow and a conversation; an execution and a background task hold B's id (seeded)

1. remap B and read the rows → every user_id value of B in these rows is the new id; other JSON content is unchanged
2. as B list and open the workflow, its executions and the conversation → all are still available to B

- Verification: read-only SQL plus HTTP reads
- Disposition: automate — run by verification

### EPMCDME-19808_TC_004 — Skill, assistant and MCP option columns move to the new id

**Preconditions**

- skill, assistant and MCP server rows whose toolkit or option JSON holds B's user_id (seeded)

1. remap B and read the option columns → user_id is the new id; ordinary text containing the old id and other users' ids are unchanged
2. as B read the assistant and the skill → they still load

- Verification: read-only SQL plus HTTP reads
- Disposition: automate — run by verification

### EPMCDME-19808_TC_005 — No column outside the excluded list still holds the old id

**Preconditions**

- B's old id is present in the seeded and API-created rows

1. scan every column of the application database for the old id before the remap → the id is found in many columns
2. remap B and scan again → the id remains only in columns the code lists as excluded, or inside ordinary text
3. read activity_events rows that had entity_id equal to the old id, of the user, user budget assignment and other entity types → user and user_budget_assignment rows carry the new id; rows of other entity types keep the text

- Verification: read-only scan of all columns in codemie_main, before and after
- Disposition: automate — run by verification

### EPMCDME-19808_TC_006 — Application principal rows with the same text are not changed

**Preconditions**

- a permissions row of principal type application whose principal_id equals B's old id (seeded)

1. remap B and read the row → principal_id of the application row is still the old text

- Verification: read-only SQL
- Disposition: automate — run by verification

### EPMCDME-19808_TC_007 — An existing share of the new id merges into one row with the higher level

**Preconditions**

- permissions rows of the old and the new id on the same assets with different levels (seeded)

1. remap B → 200, no unique violation
2. read the rows → one row per asset for the new id with the higher level; a by-name grant wins over a link grant

- Verification: HTTP status and read-only SQL
- Disposition: automate — run by verification

### EPMCDME-19808_TC_008 — Share links give the new id as creator and revoker

**Preconditions**

- B created a share link for the hosted application and revoked it, then created a new one

1. remap B and read share_links → created_by and revoked_by name the new id
2. as B read the application share link → the live link is returned

- Verification: read-only SQL plus HTTP read
- Disposition: automate — run by verification

### EPMCDME-19808_TC_009 — Hosted quota state, CodeMinions usage, notices, interactions and spend move and merge

**Preconditions**

- rows for both the old and the new id in the quota, usage, notice and interaction tables, and spend rows of the old id (seeded)

1. remap B → 200
2. read the rows → seconds and bytes are added, the old row's byte limit wins, one notice and one interaction per key, spend rows carry the new id

- Verification: read-only SQL; plan.md assumptions 2 and 4
- Disposition: automate — run by verification

### EPMCDME-19808_TC_010 — A failing statement late in the remap leaves nothing changed

**Preconditions**

- own user whose hosted quota byte counters overflow when merged with the new id's row (seeded)

1. remap that user → the request fails
2. scan the database → the user, shares and all other rows still hold the old id, and no row moved

- Verification: HTTP status and database fingerprint before and after
- Disposition: automate — run by verification

### EPMCDME-19808_TC_011 — A second remap with the same ids changes nothing

**Preconditions**

- B already remapped

1. remap the same old and new id again → 200 with the user
2. compare the database → rows of both ids are unchanged

- Verification: HTTP status and database fingerprint before and after
- Disposition: automate — run by verification

### EPMCDME-19808_TC_012 — Remap of a user to its own id changes nothing

**Preconditions**

- an own test user with a by-name share

1. remap the user with identical old and new id → 200, share and user unchanged

- Verification: HTTP status and read-only SQL; plan.md review focus 2 and code diff
- Disposition: automate — run by verification

### EPMCDME-19808_TC_013 — Remap of a user without hosted rows creates none

**Preconditions**

- an own test user that never used hosted applications or CodeMinions

1. remap the user and read the quota tables → no state, usage or notice row exists for the new id

- Verification: read-only SQL; plan.md review focus 2
- Disposition: automate — run by verification

### EPMCDME-19808_TC_014 — Hosted application opens for its owner and by-name viewer after remap

**Preconditions**

- application hosting enabled in the stack

1. remap B, then as B open the hosted application B owns and the one A shared → 200; owner and view access as before

- Verification: HTTP status and body fields
- Disposition: automate — run by verification

### EPMCDME-19808_TC_015 — Hosted application owner and by-name grant rows move to the new id

**Preconditions**

- hosted applications of B and of A with a by-name grant to B with download allowed (seeded)

1. remap B and read hosted_applications and permissions → owner is the new id; the grant has the new id, the same level and download right

- Verification: read-only SQL
- Disposition: automate — run by verification

