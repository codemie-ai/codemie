# Verification scenarios — EPMCDME-18179

6 scenarios

| ID | Title | Priority | Layer | Covers |
|---|---|---|---|---|
| EPMCDME-18179_TC_001 | Export carries all six workflow and state contract keys with unchanged values | P1 | e2e_api | AC-1, AC-2 |
| EPMCDME-18179_TC_002 | Workflow without contract keys exports none of them and none of the not-exported fields | P1 | e2e_api | AC-3 |
| EPMCDME-18179_TC_003 | Explicit null contract keys are not exported | P2 | e2e_api |  |
| EPMCDME-18179_TC_004 | State input_schema holding a literal under a credential-named property is refused | P2 | e2e_api |  |
| EPMCDME-18179_TC_005 | Benign dependentRequired list under a credential-named property still exports | P2 | e2e_api |  |
| EPMCDME-18179_TC_006 | State input_schema with a repeated object key is refused | P2 | e2e_api |  |

### EPMCDME-18179_TC_001 — Export carries all six workflow and state contract keys with unchanged values

**Preconditions**

- the backend serves this checkout
- an admin test account is logged in
- an existing assistant is available

1. create a workflow whose yaml_config sets save_validation, runtime_validation and require_input_contracts at workflow level and input_schema, save_validation and runtime_validation on one state → the create call succeeds and returns the workflow id
2. GET /v1/export/workflow/{id} → 200 with a canonical document
3. read spec.workflow and its first state → all six keys are present and each value equals the one stored

- Verification: compare the six exported values with the stored yaml_config values (spec Approach, AC-1; the exported keys are what the apply side needs for AC-2)
- Disposition: automate — run by verification

### EPMCDME-18179_TC_002 — Workflow without contract keys exports none of them and none of the not-exported fields

**Preconditions**

- the backend serves this checkout
- an admin test account is logged in
- an existing assistant is available

1. create a workflow with no contract keys but with max_concurrency and recursion_limit at workflow level → the create call succeeds
2. GET /v1/export/workflow/{id} → 200
3. read spec.workflow → none of the six contract keys appears, and neither max_concurrency nor recursion_limit

- Verification: absence of keys in the exported definition, with the same document carrying its normal keys as positive control (spec AC-3, NOT_EXPORTED_FIELDS)
- Disposition: automate — run by verification

### EPMCDME-18179_TC_003 — Explicit null contract keys are not exported

**Preconditions**

- the backend serves this checkout
- an admin test account is logged in
- an existing assistant is available

1. create a workflow whose yaml_config sets the three workflow keys and the three state keys to null → the create call succeeds, or is refused for a reason unrelated to export
2. GET /v1/export/workflow/{id} → 200 and none of the six keys is in the exported definition

- Verification: spec Decisions: null-dropping follows the existing convention
- Disposition: automate — run by verification

### EPMCDME-18179_TC_004 — State input_schema holding a literal under a credential-named property is refused

**Preconditions**

- the backend serves this checkout
- an admin test account is logged in
- an existing assistant is available

1. create a workflow whose state input_schema declares a password property with a literal default → the create call succeeds
2. GET /v1/export/workflow/{id} → a 4xx refusal naming the workflow, and the response body does not contain the literal

- Verification: spec Non-goals, redaction scope: state input_schema is checked by the key-name scanner
- Disposition: automate — run by verification

### EPMCDME-18179_TC_005 — Benign dependentRequired list under a credential-named property still exports

**Preconditions**

- the backend serves this checkout
- an admin test account is logged in
- an existing assistant is available

1. create a workflow whose state input_schema has a password property and dependentRequired {password: [confirm_password]} → the create call succeeds
2. GET /v1/export/workflow/{id} → 200 and the state input_schema is carried unchanged

- Verification: the last commit accepts benign dependencies; compare exported input_schema with the stored text
- Disposition: automate — run by verification

### EPMCDME-18179_TC_006 — State input_schema with a repeated object key is refused

**Preconditions**

- the backend serves this checkout
- an admin test account is logged in
- an existing assistant is available

1. create a workflow whose state input_schema text repeats an object key → the create call succeeds, or is refused for a reason unrelated to export
2. GET /v1/export/workflow/{id} → a 4xx refusal and the response body does not contain the hidden literal

- Verification: spec Open risks: JSON text with a repeated object key is refused
- Disposition: automate — run by verification

