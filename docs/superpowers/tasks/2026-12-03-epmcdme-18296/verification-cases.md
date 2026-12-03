# Verification scenarios — EPMCDME-18296

6 scenarios

| ID | Title | Priority | Layer | Covers |
|---|---|---|---|---|
| EPMCDME-18296_TC_001 | Transform iteration head needing an absent field is rejected (ticket repro A) | P1 | e2e_api | AC-1, AC-2 |
| EPMCDME-18296_TC_002 | Same transform without iteration is rejected (control B) | P1 | e2e_api | AC-1 |
| EPMCDME-18296_TC_003 | Node after a transform head reading an item-only field stays UNVERIFIED | P1 | e2e_api | AC-4 |
| EPMCDME-18296_TC_004 | Agent iteration head reading an item field keeps UNVERIFIED | P2 | e2e_api | AC-5 |
| EPMCDME-18296_TC_005 | Transform head mapping a whitelist-filtered field still reports the removal | P2 | e2e_api | AC-3 |
| EPMCDME-18296_TC_006 | Nested transform inner head with an absent field stays UNVERIFIED | P2 | e2e_api |  |

### EPMCDME-18296_TC_001 — Transform iteration head needing an absent field is rejected (ticket repro A)

**Preconditions**

- workflow contract linking enabled (features:workflowContracts)
- authenticated project member

1. POST /v1/workflows/validate with seed(doc) -> iteration source (include_in_iterator_context: [doc]) -> transform head 'branch' requiring missing_field (mapping extracts doc) -> after → HTTP 400 contract_validation
2. read the error for state 'branch' → ERROR on input_schema.properties.missing_field: not guaranteed, no source on the path produces it; 'iteration_item' not in sources checked

- Verification: status code, error outcome, message and sources_checked of the branch finding
- Disposition: automate — deterministic dry-run API call

### EPMCDME-18296_TC_002 — Same transform without iteration is rejected (control B)

**Preconditions**

- workflow contract linking enabled (features:workflowContracts)
- authenticated project member

1. POST /v1/workflows/validate with seed -> source (no iteration) -> transform 'branch' requiring missing_field -> after → HTTP 400 with ERROR on branch input_schema.properties.missing_field, same message as scenario 1

- Verification: status code and branch finding equal to scenario 1
- Disposition: automate — deterministic dry-run API call

### EPMCDME-18296_TC_003 — Node after a transform head reading an item-only field stays UNVERIFIED

**Preconditions**

- workflow contract linking enabled (features:workflowContracts)
- authenticated project member

1. POST /v1/workflows/validate: iteration -> transform head 'branch' -> agent 'second' requiring title -> after → HTTP 200, UNVERIFIED warning on second input_schema.properties.title with 'iteration_item' in sources checked, no ERROR

- Verification: status code, warning outcome and sources checked for 'second'
- Disposition: automate — deterministic dry-run API call

### EPMCDME-18296_TC_004 — Agent iteration head reading an item field keeps UNVERIFIED

**Preconditions**

- workflow contract linking enabled (features:workflowContracts)
- authenticated project member

1. POST /v1/workflows/validate: iteration -> agent head 'branch' requiring doc and title → HTTP 200, title UNVERIFIED with 'iteration_item' among sources checked; doc not flagged

- Verification: status code and branch warnings
- Disposition: automate — deterministic dry-run API call

### EPMCDME-18296_TC_005 — Transform head mapping a whitelist-filtered field still reports the removal

**Preconditions**

- workflow contract linking enabled (features:workflowContracts)
- authenticated project member

1. POST /v1/workflows/validate: seed(doc, extra) -> iteration source keeping only doc -> transform head extracting extra → finding on branch config.mappings.0.source_path: removed by 'source' through include_in_iterator_context, producer 'seed' listed

- Verification: finding reason, producers and removed-by on the mapping
- Disposition: automate — deterministic dry-run API call

### EPMCDME-18296_TC_006 — Nested transform inner head with an absent field stays UNVERIFIED

**Preconditions**

- workflow contract linking enabled (features:workflowContracts)
- authenticated project member

1. POST /v1/workflows/validate: outer iteration -> agent 'branch' iterating rows -> transform inner head 'inner' requiring missing_field → HTTP 200, UNVERIFIED on inner input_schema.properties.missing_field (outer item still an unknown source), no ERROR

- Verification: status code and inner finding outcome
- Disposition: automate — deterministic dry-run API call

