# Verification scenarios — EPMCDME-18031

8 scenarios

| ID | Title | Priority | Layer | Covers |
|---|---|---|---|---|
| EPMCDME-18031_TC_001 | make test-acs migrates and runs the ACS suite on the dev PostgreSQL 17 and leaves no acs_t_ database | P1 | e2e_cli | AC1, AC2, AC6 |
| EPMCDME-18031_TC_002 | ACS_PG=container starts postgres-test through the standalone docker-compose and runs the suite | P1 | e2e_cli | AC7 |
| EPMCDME-18031_TC_003 | dev_server.py accepts the dev PostgreSQL 17 and does not leak the password on stderr | P1 | e2e_cli | AC6 |
| EPMCDME-18031_TC_004 | dev_server.py refuses a PostgreSQL that uses IAM authentication | P2 | e2e_cli | AC6 |
| EPMCDME-18031_TC_005 | dev_server.py refuses an unreachable server | P2 | e2e_cli |  |
| EPMCDME-18031_TC_006 | An unreachable server fails the run in CI | P1 | e2e_cli | AC5 |
| EPMCDME-18031_TC_007 | An unreachable server skips the tests locally and the run still exits non-zero | P1 | e2e_cli | AC4, AC5 |
| EPMCDME-18031_TC_008 | make test does not collect tests/codemie_acs | P1 | e2e_cli | AC8 |

### EPMCDME-18031_TC_001 — make test-acs migrates and runs the ACS suite on the dev PostgreSQL 17 and leaves no acs_t_ database

**Preconditions**

- dev PostgreSQL 17 reachable with the configured role
- ACS_TEST_PG_URL and ACS_PG unset

1. run make test-acs from a scratch checkout → exit code 0 and the suite passes without tests/conftest.py
2. read the output → one line names the dev PostgreSQL as the chosen server
3. list databases named acs_t_% on the server → none remain

- Verification: exit code, output line, read-only catalog query
- Disposition: automate — run by verification

### EPMCDME-18031_TC_002 — ACS_PG=container starts postgres-test through the standalone docker-compose and runs the suite

**Preconditions**

- only the standalone docker-compose binary is installed

1. run make test-acs with ACS_PG=container → postgres-test starts, the suite passes, exit code 0
2. stop postgres-test with make test-acs-db-stop → the container stops

- Verification: exit code, output, compose ps
- Disposition: automate — run by verification

### EPMCDME-18031_TC_003 — dev_server.py accepts the dev PostgreSQL 17 and does not leak the password on stderr

**Preconditions**

- dev PostgreSQL 17 reachable

1. run tests/codemie_acs/dev_server.py through poetry → exit code 0 and stdout holds one connection URL
2. read stderr → one line names host, port and database and no password

- Verification: exit code, stderr text check
- Disposition: automate — run by verification

### EPMCDME-18031_TC_004 — dev_server.py refuses a PostgreSQL that uses IAM authentication

**Preconditions**

- PG_IAM_AUTH_PROVIDER set to aws for the command

1. run dev_server.py → exit code 1, empty stdout, stderr says it falls back to starting postgres-test

- Verification: exit code, stdout empty, stderr text
- Disposition: automate — run by verification

### EPMCDME-18031_TC_005 — dev_server.py refuses an unreachable server

**Preconditions**

- PG_URL points at a closed local port

1. run dev_server.py → exit code 1, empty stdout, stderr says the server is not reachable and postgres-test starts

- Verification: exit code, stdout empty, stderr text
- Disposition: automate — run by verification

### EPMCDME-18031_TC_006 — An unreachable server fails the run in CI

**Preconditions**

- ACS_TEST_PG_URL points at a closed local port
- CI=true

1. run make test-acs → exit code non-zero and no test reports passed

- Verification: exit code, output
- Disposition: automate — run by verification

### EPMCDME-18031_TC_007 — An unreachable server skips the tests locally and the run still exits non-zero

**Preconditions**

- ACS_TEST_PG_URL points at a closed local port
- CI unset

1. run make test-acs → tests are reported skipped and the exit code is non-zero

- Verification: exit code, skip summary
- Disposition: automate — run by verification

### EPMCDME-18031_TC_008 — make test does not collect tests/codemie_acs

**Preconditions**

- ACS_TEST_PG_URL set

1. collect tests/ only, as make test does → no collected item belongs to tests/codemie_acs

- Verification: collect-only output filtered by path
- Disposition: automate — run by verification

