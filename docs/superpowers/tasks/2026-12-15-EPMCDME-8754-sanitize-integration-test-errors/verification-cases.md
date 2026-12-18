# Verification scenarios — EPMCDME-8754

10 scenarios

| ID | Title | Priority | Layer | Covers |
|---|---|---|---|---|
| EPMCDME-8754_TC_001 | Report Portal with URL, API key and project empty names all three fields, with no internal error text | P1 | e2e_api | AC5 |
| EPMCDME-8754_TC_002 | Report Portal with only the API key empty names only that field | P2 | e2e_api | AC3 |
| EPMCDME-8754_TC_003 | Invalid value of the wrong type is named by its field label only | P1 | e2e_api | AC1, AC3 |
| EPMCDME-8754_TC_004 | SQL configuration with empty host and port names Host and Port | P1 | e2e_api | AC1, AC3 |
| EPMCDME-8754_TC_005 | SQL configuration with an invalid dialect names the label only | P2 | e2e_api | AC3 |
| EPMCDME-8754_TC_006 | Valid Report Portal configuration is not rejected by the validation path | P1 | e2e_api | AC4 |
| EPMCDME-8754_TC_007 | Unexpected failure returns the fixed sentence without raw exception text | P2 | e2e_api | AC1 |
| EPMCDME-8754_TC_008 | Validation failure carries the neutral help text, not the alias help | P2 | e2e_api |  |
| EPMCDME-8754_TC_009 | Stored setting test with a secret does not echo the secret in details | P2 | e2e_api |  |
| EPMCDME-8754_TC_010 | Required-field check and labels are unchanged for an MS Exchange configuration | P3 | e2e_api |  |

### EPMCDME-8754_TC_001 — Report Portal with URL, API key and project empty names all three fields, with no internal error text

**Preconditions**

- an authenticated admin test account (role `admin`)

1. POST /v1/settings/test/ with credential type for Report Portal and URL, API key and project empty → HTTP 422, message 'Cannot test specified setting'
2. read details of the response → details start with 'Required fields missing: ' and name the labels of the empty URL, API key and project fields
3. search the whole response body → no 'AttributeError', no 'NoneType', no 'input_value', no 'errors.pydantic.dev'

- Verification: assert status 422, the details prefix, the three labels, and the absence of the forbidden strings (spec AC5, Test plan)
- Disposition: automate — reported symptom on the changed code path

### EPMCDME-8754_TC_002 — Report Portal with only the API key empty names only that field

**Preconditions**

- an authenticated admin test account (role `admin`)

1. POST /v1/settings/test/ with Report Portal URL and project set, API key empty → HTTP 422
2. read details of the response → details name the API key label only, and no other field label

- Verification: assert details equal 'Required fields missing: <API key label>' (spec AC3: only failed fields are named)
- Disposition: automate — run by verification

### EPMCDME-8754_TC_003 — Invalid value of the wrong type is named by its field label only

**Preconditions**

- an authenticated admin test account (role `admin`)

1. POST /v1/settings/test/ with one integration field given a value of the wrong type → HTTP 422
2. read details of the response → details start with 'Invalid value for ' and name the label of that field
3. search the whole response body → no 'input_value', no 'type=', no 'input_type', no 'errors.pydantic.dev', and the submitted value is absent

- Verification: assert the 'Invalid value for <label>' prefix and the absence of the pydantic markers and of the submitted value (spec AC1, AC3, D5, D6)
- Disposition: automate — run by verification

### EPMCDME-8754_TC_004 — SQL configuration with empty host and port names Host and Port

**Preconditions**

- an authenticated admin test account (role `admin`)

1. POST /v1/settings/test/ with the SQL credential type and host and port empty → HTTP 422
2. read details of the response → details name 'Host' and 'Port' as 'Required fields missing: Host, Port'
3. search the whole response body → no pydantic text and no 'errors.pydantic.dev'

- Verification: assert status 422 and the exact named labels; the default-less constructor path is the one covered (spec Approach, shape 1)
- Disposition: automate — run by verification

### EPMCDME-8754_TC_005 — SQL configuration with an invalid dialect names the label only

**Preconditions**

- an authenticated admin test account (role `admin`)

1. POST /v1/settings/test/ with the SQL credential type, all other fields valid and an unsupported dialect value → HTTP 422
2. read details of the response → details read 'Invalid value for Dialect' (label only) and the dialect value is absent from the response

- Verification: confirms SQLConfig.validate_dialect is active and that the validator message is not echoed (spec Test plan, D13)
- Disposition: automate — run by verification

### EPMCDME-8754_TC_006 — Valid Report Portal configuration is not rejected by the validation path

**Preconditions**

- an authenticated admin test account (role `admin`)
- a Report Portal URL, API key and project that the test can reach

1. POST /v1/settings/test/ with a fully valid Report Portal configuration → the response is not a 422 validation failure: no 'Required fields missing' and no 'Invalid value for' in details

- Verification: valid configs keep their current results (spec AC4); the success or healthcheck outcome is read as it is today
- Disposition: automate — run by verification

### EPMCDME-8754_TC_007 — Unexpected failure returns the fixed sentence without raw exception text

**Preconditions**

- an authenticated admin test account (role `admin`)
- a way to make the healthcheck raise an unexpected exception on the local backend

1. POST /v1/settings/test/ with a configuration that makes the healthcheck raise an unexpected exception → details equal 'An unexpected error occurred while testing this integration. Try again; if the problem persists, contact support.'
2. search the whole response body → no exception class name and no exception message text

- Verification: assert the fixed sentence (spec D7) and the absence of the raised text; the server log holds the type only (not checked here)
- Disposition: automate — run by verification

### EPMCDME-8754_TC_008 — Validation failure carries the neutral help text, not the alias help

**Preconditions**

- an authenticated admin test account (role `admin`)

1. POST /v1/settings/test/ with Report Portal URL, API key and project empty → HTTP 422, message 'Cannot test specified setting'
2. read help of the response → help is 'Fill in the fields named above, then test again. If the problem persists, contact support.' and does not name the alias field

- Verification: assert the D8 neutral help text (spec D8, AR-5); no criterion id, the decision backs the expected result
- Disposition: automate — run by verification

### EPMCDME-8754_TC_009 — Stored setting test with a secret does not echo the secret in details

**Preconditions**

- an authenticated admin test account (role `admin`) that owns a stored integration setting with an invalid field
- the stored setting's secret value is known to the tester by env-var name only

1. POST /v1/settings/test/ with setting_id of the stored setting and its matching credential type → HTTP 422 with labels-only details
2. search the whole response body → the stored secret value does not appear in the response

- Verification: secret absent from details (spec Test plan, AR-7); the caplog check is not run at this layer
- Disposition: automate — run by verification

### EPMCDME-8754_TC_010 — Required-field check and labels are unchanged for an MS Exchange configuration

**Preconditions**

- an authenticated admin test account (role `admin`)

1. POST /v1/settings/test/ with the MS Exchange credential type and empty fields → the response keeps the fixed MS Exchange sentence, not the 'Required fields missing' wording

- Verification: MS Exchange keeps its fixed sentence (spec NG2); the decision backs the expected result
- Disposition: automate — run by verification

