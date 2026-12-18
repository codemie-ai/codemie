# Verification scenarios — EPMCDME-12619

2 scenarios

| ID | Title | Priority | Layer | Covers |
|---|---|---|---|---|
| EPMCDME-12619_TC_001 | Iterated state resolves context placeholders when the item contains {{TI: In Progress}} | P1 | e2e_api | AC1 |
| EPMCDME-12619_TC_002 | Item text with Jira wiki markup reaches the prompt verbatim | P1 | e2e_api | AC2 |

### EPMCDME-12619_TC_001 — Iterated state resolves context placeholders when the item contains {{TI: In Progress}}

**Preconditions**

- app running at HEAD
- throwaway workflow with an emitter state iterating items into verify_bug (resolve_dynamic_values_in_prompt: true)

1. create the workflow, execute it, read the verify_bug state input → JIRA Ticket Key, App Name and Target URL lines hold the emitted values, no literal {{...}} placeholders from the template

- Verification: read the execution state input via the API and assert resolved values
- Disposition: automate — reported bug steps

### EPMCDME-12619_TC_002 — Item text with Jira wiki markup reaches the prompt verbatim

**Preconditions**

- same execution as TC_001

1. inspect the Bug Description in the verify_bug input → contains {{Applied}}, {{Interested}} and {{TI: In Progress}} unchanged

- Verification: substring assertions on the state input
- Disposition: automate — core acceptance criterion

