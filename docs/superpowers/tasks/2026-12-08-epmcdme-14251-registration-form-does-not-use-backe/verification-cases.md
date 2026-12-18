# Verification scenarios — EPMCDME-14251

4 scenarios

| ID | Title | Priority | Layer | Covers |
|---|---|---|---|---|
| EPMCDME-14251_TC_001 | Unauthenticated config has passwordMinLength component | P1 | e2e_api | AC1 |
| EPMCDME-14251_TC_002 | Component value equals configured PASSWORD_MIN_LENGTH | P1 | e2e_api | AC1, AC3 |
| EPMCDME-14251_TC_003 | Existing components remain and response is a JSON list | P2 | e2e_api | AC4 |
| EPMCDME-14251_TC_004 | Setting changed 12 to 14 and restart shows 14 | P2 | e2e_api | AC2 |

### EPMCDME-14251_TC_001 — Unauthenticated config has passwordMinLength component

**Preconditions**

- backend running locally

1. GET /v1/config without auth header → 200 and a passwordMinLength component with enabled true and integer value

- Verification: curl and JSON assertion
- Disposition: automate — run by verification

### EPMCDME-14251_TC_002 — Component value equals configured PASSWORD_MIN_LENGTH

**Preconditions**

- backend running locally

1. compare component value with the configured setting → values are equal

- Verification: curl and JSON assertion
- Disposition: automate — run by verification

### EPMCDME-14251_TC_003 — Existing components remain and response is a JSON list

**Preconditions**

- backend running locally

1. GET /v1/config → JSON list still containing idpProvider

- Verification: curl and JSON assertion
- Disposition: automate — run by verification

### EPMCDME-14251_TC_004 — Setting changed 12 to 14 and restart shows 14

**Preconditions**

- backend running locally

1. change setting and restart backend → component value is 14

- Verification: curl and JSON assertion
- Disposition: automate — run by verification

