# Verification scenarios — EPMCDME-16938

4 scenarios

| ID | Title | Priority | Layer | Covers |
|---|---|---|---|---|
| EPMCDME-16938_TC_001 | Large mostly-ASCII text attachment is prepared fast for an assistant with several subagents | P1 | e2e_api | AC2, AC3, AC5 |
| EPMCDME-16938_TC_002 | A CSV attachment is decoded once for several subagents and the CSV tool reads it | P2 | e2e_api |  |
| EPMCDME-16938_TC_003 | Benchmark script runs on the project Python and reports every section | P2 | e2e_cli | AC8 |
| EPMCDME-16938_TC_004 | Harness sanity run passes against the local backend at HEAD | P2 | e2e_api |  |

### EPMCDME-16938_TC_001 — Large mostly-ASCII text attachment is prepared fast for an assistant with several subagents

**Preconditions**

- local backend serves this checkout at HEAD
- test account with a role that can create assistants
- assistant with at least two subagents
- plain-text fixture of tens of MB, ASCII for the first MiB, then Windows-1251

1. upload the fixture through the files API and send one chat request to the assistant that names the file → request returns 200 and the answer quotes a Cyrillic line from the end of the file unchanged
2. read the backend log for the request → no multi-second encoding detection gap; the converter runs once for the file in this request

- Verification: spec AC2, AC3, AC5; ticket steps to reproduce. Assert the HTTP status, the quoted line and the log lines for conversion count
- Disposition: automate — run by verification

### EPMCDME-16938_TC_002 — A CSV attachment is decoded once for several subagents and the CSV tool reads it

**Preconditions**

- local backend serves this checkout at HEAD
- assistant with at least two subagents and the file analysis toolkit
- CSV fixture in Windows-1251

1. upload the CSV and ask the assistant to count its rows → request returns 200 and the row count equals the fixture row count

- Verification: plan section on shared decoded CSV; assert status and row count in the answer
- Disposition: automate — run by verification

### EPMCDME-16938_TC_003 — Benchmark script runs on the project Python and reports every section

**Preconditions**

- poetry environment on Python 3.12

1. run poetry run python scripts/benchmark_encoding_detection.py --quick from a temp working dir → exit code 0
2. read the Markdown report on stdout → sections for detection, the ASCII offset scan, setup time of children (converted files and CSV apart) and peak memory are present, and the Python version line reads 3.12

- Verification: spec AC8; assert exit code and section headings in stdout
- Disposition: automate — run by verification

### EPMCDME-16938_TC_004 — Harness sanity run passes against the local backend at HEAD

**Preconditions**

- local backend serves this checkout at HEAD
- harness config names the local API domain

1. check that GET /v1/info on the local backend answers 200 → status 200 with a version field

- Verification: guide local-verification.md order: backend must run the code under test before the harness; assert the status
- Disposition: automate — run by verification

