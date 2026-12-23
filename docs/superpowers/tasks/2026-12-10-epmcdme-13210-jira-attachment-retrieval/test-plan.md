# EPMCDME-13210 — Verification and Test Plan

Source: Jira EPMCDME-13210, PO artifacts (`sdlc-story-story.md`, technical analysis, complexity assessment) dated 2026-12-08.
Procedure follows `.ai-run/guides/testing/local-verification.md`. AC numbering is the story's (AC1..AC13).

## Layers

1. Unit and seam tests (pytest, mocked `jira.request`), under `tests/codemie_tools/core/project_management/jira/`. Template: `tests/codemie_tools/sharepoint/`. Seam tests assert what reaches the boundary (bytes handed to the workspace writer), not only helper behavior.
2. Service tests: workspace write and read-back, `ToolkitService` binding, access refusal.
3. Harness sanity: `uvx codemie-test-harness run sanity-api -n 2 --reruns 2` (not the 8-worker `make test-harness` shortcut on a local backend). `make test-harness` output is still required in the MR `## Test harness` section.
4. Live API calls against a local backend started from the branch, with a real Jira. REST first, then the assistant scenario.

## AC map

| AC | Check | Layer |
|---|---|---|
| AC1 | Explicit single-attachment call uses the tool's Jira credentials, sends no cookies. Live: real `.xlsx` stored. | Unit + live |
| AC1a | Plain issue GET or search with attachments makes no download call and stores nothing. Tool description documents the new parameter. | Unit |
| AC1b | `is_safe` is False and `written_refs` contains the stored path for a retrieval. | Unit |
| AC2, AC2a | Result holds only name and path, no bytes. `ReadWorkspaceFileTool` on the file returns no base64. | Unit + service |
| AC3, AC4, AC5 | Same-turn File Analysis and Code Executor reads; full analyze-an-xlsx chat. | Live assistant |
| AC6, AC6a | Parametrized over pptx, docx, xlsx, xlsb, pdf, csv; File Analysis reads each; Code Executor reads or reports it cannot parse. | Unit + live |
| AC6b, AC12 | Existing `test_image_attachments.py`, `test_attachment_mixin.py`, `test_tools.py`, `test_written_refs.py` pass unchanged. | Regression |
| AC7 | 401 gives an authentication-failed message; nothing stored. | Unit + live |
| AC8 | 403 gives an access-denied message; nothing stored or exposed. Mocked 403 only: no second Jira account exists, so no live check. | Unit |
| AC9 | `.xls`, `.md`, `.exe` give unsupported (live, on the scratch ticket); over-limit gives too large (unit only, Jira rejects oversized uploads); nothing stored. | Unit + live |
| AC10 | 404/5xx, stream cut mid-download and size mismatch leave no partial file. | Unit + service |
| AC11 | Other user or other conversation using the reference is refused. | Service |
| AC13 | Lookalike host (`jira.example.com.evil.net`) refused, nothing fetched. Cloud OAuth gateway form accepted: unit test with a synthetic URL only, no real Cloud fixture (accepted gap). | Unit |

## Live scenarios

Record request, response and backend log lines for each.

1. Happy path: real xlsx on a jiraeu ticket; REST call, read stored path back, then chat flow.
2. One attachment per supported format (six).
3. Failure paths: deliberately invalid token (AC7, revoke it only after all other live runs); unsupported types `.xls`, `.exe`, `.md` (AC9); conversation-less run such as a workflow or trigger (D5). AC8 is unit-only (no second account).
4. Positive control for every "nothing stored" claim: show the file present after a success, absent after a failure.

## Prerequisites

Status as of 2026-12-10. Done = set up and checked.

Environment:
- Done: local stack in the parent `codemie-dev/` compose (Postgres, Elasticsearch, backend, UI). The backend mounts `./codemie/src` with `--reload`, so it serves the branch checkout. Start compose from WSL, not Git Bash (Git Bash produces `C:\` volume paths the daemon rejects).
- Done: Code Executor sandbox. `codemie-dev/docker-compose.k3s.yaml` (outside the repo) adds a `k3s` container with the `codemie-code-executor` namespace and the deny-all NetworkPolicy (README rollout gate 1). The backend runs with `CODE_EXECUTOR_ENABLED=true`, `CODE_EXECUTOR_KUBECONFIG_PATH=/kube/kubeconfig-internal.yaml` and `CODE_EXECUTOR_RUNTIME_CLASS_NAME=none` (local only). Start both files together: `docker compose -f docker-compose.yaml -f docker-compose.k3s.yaml up -d`. No host port: Rancher Desktop owns 6443; inspect with `docker exec k3s kubectl ...`.
- Done: sandbox image `codemie/codemie-code-executor:2.58.0` pre-pulled into k3s. The repo manifest pre-pulls the stale `codemie-python:2.52.0`.
- Done: `dynamicCodeInterpreter` customer feature is enabled in `config/customer/customer-config.yaml`.
- Not yet checked: that the sandbox image parses xlsx/pptx/docx/pdf (first live run), egress block from a real run (gate 1 smoke check), `workspaceScriptRunner` feature and jobs mode (only if the AC3/AC4 route uses `execute_workspace_script`).
- Not yet checked: harness prerequisites (superadmin fixtures, ENV=local Bearer-hijack patch from the setup guide). `~/.codemie/test-harness.json` exists.

Jira access:
- Done: Jira integration created in the UI with a personal access token; the integration test is green and the backend reaches jiraeu.
- Done: scratch ticket https://jiraeu.epam.com/browse/EPMCDMETST-78137 ("EPMCDME-13210-TEST-TICKET").
- Not available: second Jira account (AC8 is unit-only); Jira Cloud site (AC13 Cloud is unit-only with a synthetic URL).
- Open: invalid-token run for AC7. The token can be revoked by the owner; do it last, then check what jiraeu answers (401 or a 302/200 login page).

Test data on EPMCDMETST-78137 (checked 2026-12-10):
- Supported formats, one each: `Untitled presentation.pptx`, `test.docx`, `test-table-new.xlsx`, `test-table-new_..._converted.xlsb`, `test.pdf`, `test-table - Sheet1.csv`.
- Unsupported types: `test-table-old.xls`, `aspnetcore-runtime-6.0.36-win-x64.exe` (9 MB, under the size limit), `TESTFILETESTFILETESTMD.md`.
- Image for the AC6b regression: `Screenshot 2026-11-18 131832.png`.
- Not possible: an oversized file (Jira rejects the upload). The size limit is covered by a unit test.
- Oddities to account for: `test-table-old.xls` and `test-table-new.xlsx` are both 5254 bytes, so the `.xls` may be a renamed xlsx (extension and content disagree). The xlsb reports MIME `application/vnd.ms-excel.sheet.binary.macroenabled.12`, so type detection for it must work by extension or this MIME, not a plain xlsb MIME.

## Known weak spots

- AC3/AC4 depend on a design not yet chosen: File Analysis and `CodeExecutorTool` only see request-time files today. Settle the route in the spec first.
- AC7 vs AC8 on SSO Jira: an expired credential may return a 302/200 HTML login page instead of 401. Needs the live invalid-token run; code should detect a login page.
- AC13 on Cloud: gateway host differs from attachment link host. No Cloud site is available, so this stays an accepted gap covered by a synthetic-URL unit test; say so in the MR.
- AC8 has no live check (single Jira account); the mocked 403 is the only evidence. Say so in the MR.
- Type detection by content versus extension: the `.xls` here may be a renamed xlsx, and the xlsb MIME is the macro-enabled one. Decide in the spec whether the allow-list uses extension, MIME or both, and test both of these files.
- LLM-driven checks (AC5) vary between runs: rerun several times on `main` and on the branch before calling a result flaky.

## Reporting

MR description: `## Test harness` section (terminal summary of `make test-harness`), the extra harness run (exact expression, worker and rerun counts, failures grouped by cause), and each live scenario (done, expected, happened). The MR touches security-relevant code, so ask a reviewer to post `/sanity`.
