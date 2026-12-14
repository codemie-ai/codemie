# EPMCDME-17515 — verification results

Date: 2026-11-24 (targeted harness run: 2026-11-25). Branch: `EPMCDME-17515_restore-standalone-config`.
No passwords or tokens are recorded here.

> **SUPERSEDED (2026-12-08).** Every result below was measured on the pre-rebase head `612568ff5` (base
> `197188ab3`), before `main` removed `ENABLE_USER_MANAGEMENT` (EPMCDME-18034, EPMCDME-18192) and the UI flag
> was removed (EPMCDME-18035). The branch was then rebased onto `origin/main` `9d622f3419`, which rewrote its
> commits, so `612568ff5` is no longer part of the branch history. **None of these results is a result for the
> current head.** They are kept as a record of what was run, not as verification of this change.
> Results for the current head `8d560aa8d9` are in the last section, "Re-verification on the rebased head".

All results below are for the **rebased head `612568ff5`**, whose base is `origin/main` at `197188ab3`. Docs-only
commits added after it (this file) do not change code. `origin/main` has since moved by one commit
(`8eded1422`, no overlap with this change); the branch was deliberately **not** rebased again, so the results
describe base `197188ab3`. Earlier runs on the pre-rebase head gave the same outcomes and are superseded by this file.

## Setup of the runtime check (superseded: pre-rebase head)

- Image: `localhost/codemie:verify-612568ff5` (ID `ef2b67037278`), built with `podman build` from this branch's
  `standalone/Dockerfile` at head `612568ff5` (clean tree), frontend from a clean clone of `codemie-ui` `main`
  at `f1e5951`. The existing `localhost/codemie:local` image was not touched.
- Stack: Compose project `codemie-verify-17515` (reviewed `standalone/docker-compose.standalone.yml` plus a
  temporary override: no `container_name`, `codemie` published on `127.0.0.1:18080`, `postgres` unpublished,
  own volumes and network). Env: the branch's `.env.standalone.example` with `FRONTEND_URL`, dummy LLM
  values and a random superadmin password. `external-config/` was empty, so the bundled customer config was used
  (confirmed in the container log).
- Reachability: the Windows host could not reach `127.0.0.1:18080` (the Podman machine forwarder does not relay
  `127.0.0.1`-bound ports). All requests were curl calls from inside the Podman machine against `127.0.0.1:18080`.
- No mail server: `EMAIL_SMTP_HOST` unset; `EMAIL_VERIFICATION_ENABLED=false` in the container.
- Both containers (`codemie`, `postgres`) reported healthy. The existing `codemie-dev_*` containers were not touched.

## Results (superseded: pre-rebase head)

| AC | Result | Evidence |
|---|---|---|
| AC1 | PASSED (runtime) | Generated `/usr/share/nginx/html/config.js`, also served by nginx (HTTP 200, 508 bytes), has no `VITE_ENABLE_USER_MANAGEMENT` and no `VITE_IDP_PROVIDER`. |
| AC3 | PASSED (runtime, values checked against the entrypoint defaults in the diff) | All 11 remaining keys are written (13 before, minus the two removed): `VITE_API_URL=/api`, `VITE_APP_VERSION`, `VITE_BANNER_MESSAGE`, `VITE_BANNER_LINK_LABEL`, `VITE_BANNER_LINK_ROUTE`, `VITE_CAN_SWITCH_DESIGN`, `VITE_SHOW_ALL_PROJECTS=false`, `VITE_IS_EXTERNAL_LOGIN=false`, `VITE_ENABLE_BUDGET_MANAGEMENT=false`, `VITE_MCP_AUTH_ORIGIN=http://localhost:8080`. `VITE_ENV` is `development` (the entrypoint falls back to the container's `ENV`; this ticket does not touch that logic). No pre-change image was run, so the before/after comparison rests on the diff, not on a second runtime capture. |
| AC2 | **PASSED at API level only** (no SMTP) | `POST /v1/local-auth/register` HTTP 200: `access_token` and `user` returned, `email_verified: true`, no verification message. `POST /v1/local-auth/login` HTTP 200 with `access_token`. `GET /v1/user` with that token HTTP 200, email matched. Fresh throwaway account (address not recorded). **Browser UI verification was NOT run.** |

Other checks: `GET /api/v1/config` and `GET /v1/config` both HTTP 200 (35 entries, 6075 bytes;
`features:userManagement` enabled, `idpProvider` = `local`).

## QA gate run (superseded: pre-rebase head)

`make` and `poetry` are not installed on the Windows host, so the gates were run with Podman in throwaway
containers from the repo's own builder image (`codemie-base-python:3.12.12-debian-builder`: Python 3.12.12,
Poetry 2.3.3). The repo was mounted read-only and worked on as a copy (`.env`, `.env.local` and `.venv`
excluded; `.env.example` used), at head `612568ff5`. No ports were published and no existing container,
network or volume was used. The secret scan ran the `make gitleaks` command with `podman run` in place of
`docker run`.

| Gate | Result |
|---|---|
| `poetry install` | PASSED (exit 0) |
| `tests/codemie/standalone/test_standalone_compose_contract.py` | PASSED, 11 of 11 (existing tests plus the 3 added by this ticket) |
| `make license-check` | PASSED, 3668 files checked, 0 missing headers |
| `make ruff` | PASSED, `ruff check` clean; no files modified in the copy |
| `make build` | PASSED, built sdist and wheel for `codemie-0.8.0` |
| `poetry check --lock` | PASSED (exit 0, deprecation warnings only) |
| Secret scan (gitleaks v8.30.1, `make gitleaks` command) | PASSED, 86.30 MB scanned, no leaks found |
| **`make test` (`pytest tests/`)** | **FAILED**: 40,220 passed, 951 skipped, 5 xfailed, **57 failed, 1 error** (12 min 4 s) |

### Full-suite failures

- All 58 failing or erroring IDs are in `tests/enterprise/mcp_auth/*` (53 failed plus 1 collection error) and in
  `tests/codemie/datasource/loader/test_git_loader.py` (3) and `test_svn_loader.py` (1). None is in a standalone test.
- The full suite was also run on the unmodified base `197188ab3` (a pure checkout of that commit, verified
  before the run): 40,217 passed, 951 skipped, 5 xfailed, **57 failed, 1 error**. The set of failing IDs is
  **identical** on both sides (58 and 58); the 3-test difference in passes is this ticket's 3 new contract
  tests. (A first baseline attempt that did not actually check out the base was discarded.)
- **Root cause: unconfirmed.** The log shows `ImportError: cannot import name
  'AuthorizationServerMetadataDiscoveryResult' from 'codemie_enterprise.mcp_auth'` for the collection error, and, in
  the SVN loader test, `_is_unsupported_mime_type('archive.rar')` returning `None` where `True` was expected.
  These are observations from the log, not a diagnosis: whether the failures come from the container
  environment or from the repository was not investigated.
- The full suite is therefore **not green** on this branch or on its base. This evidence does not show that the
  ticket's changes are free of regressions beyond what the identical-failure comparison covers.

### About `gate-run.json` (not part of this MR)

The SDLC Factory's earlier `qa-gates` run wrote a `gate-run.json` with a top-level `"status": "PASSED"`
while every real gate in it was `SKIPPED` (`make`, `poetry`, pytest and ruff were not installed on the host and
docker was unavailable). That status means only that no gate failed, not that any gate ran, so the file is
excluded from this MR to avoid being read as a pass. The gate results for this ticket are the table in this
section, from the later Podman run.

## Test harness: targeted sanity-api subset (2026-11-25; superseded: pre-rebase head)

**Result: targeted sanity-api subset FAIL: 52 passed, 3 failed, 3 skipped; 58 items from 44 selected IDs;
exit code 1 (402.29 s).** This is a subset. **The full sanity-api suite was NOT RUN**, and `make test-harness`
itself was NOT RUN. `make test` is a separate result (FAIL, 57 failed, 1 error; see above).

- **What ran:** `uvx codemie-test-harness run sanity-api -n 2 --reruns 2 --results-dir /out -- <44 test IDs>`,
  inside a disposable container (`docker.io/codemie/codemie-base-python:3.12.12-debian-builder`, `uv` installed
  with `pip` inside that container only). Marker expression `api and sanity`, `--reruns 2`, 7 reruns used (6 for the failures below; `test_get_all_assistants` was rerun once and then passed).
- **Target:** the isolated stack from `localhost/codemie:verify-612568ff5` (project `codemie-verify-17515`),
  reached at `http://127.0.0.1:8080` by running the container in the `codemie` container's network namespace
  (`--network container:...`). That form is needed because the harness selects local-auth login by host name:
  `localhost`, `127.0.0.1`, `192.168.x.x` and a few named lab hosts, not an arbitrary name like `codemie`. Credentials came from an env file (a generated
  superadmin password, not recorded here); the run log was checked and contains no password.
- **Before the tests started:** the container's network address matched the isolated `codemie` container;
  `GET /v1/config` returned 200 (6075 bytes, 35 entries); `/config.js` returned 200 (508 bytes, 11 keys, neither
  removed key present); a local-auth login returned 200; and the harness resolved the environment as
  `LOCALHOST` with local auth. The `codemie-dev` containers were not running and were not touched.
- **How the 44 IDs were chosen:** a static read of the harness's `api and sanity` tests for those that do not
  appear to chat with an assistant or execute a workflow. It is an estimate, and it was wrong for three of them
  (below). `pytest --collect-only` confirmed all 44 IDs exist (58 items; two search tests are parametrized).
- **Earlier attempts that started no tests:** exit 127 (`uvx` not in the image) and exit 2 (`http://codemie:8080`
  was treated as a Keycloak host, so login was never attempted). Both are NOT RUN, not part of this result.

### Failures (3)

These three workflow tests ran and FAILED. They were not verified with a working LLM, and not compared against a
baseline run on the base commit.

| Test | Error (from `junit.xml`) |
|---|---|
| `tests/conversations/test_conversations_sharing.py::test_share_workflow_conversation` | `TimeoutError: Workflow was not executed within the timeout period.` |
| `tests/workflow/chat_mode/test_workflow_chat_mode.py::test_workflow_with_assistant_chat_mode` | same |
| `tests/workflow/chat_mode/test_workflow_chat_mode.py::test_workflow_with_virtual_assistant_chat_mode` | same |

Each failed on every rerun (2 reruns each), with the harness's 60 s wait for the workflow execution to finish.

### Skipped (3)

`tests/search/test_search_assistant.py::test_search_assistant_by_filters` parameters `created_by_and_search_full`,
`created_by_only` and `created_by_and_search_partial`: "Excluded from smoke/sanity suite".

### Backend log evidence (container log during the run; counts are approximate)

- 70 `ERROR` entries "Exception occurred in node: Graph node execution failed" from
  `codemie/workflows/nodes/base_node.py`, 9 of them with the text "Connection error."
- 12 entries "Agent error [agent_network_error]: A network error occurred during agent execution."
- 4 entries "TaskException: Graph node execution failed" from `codemie/workflows/workflow.py`.
- 16 entries "Failed to draw workflow diagram ... Mermaid rendering is not configured" (unrelated to the failures).

### Interpretation (root cause unconfirmed)

The three failing tests execute workflows whose states are assistants, and this stack's LLM provider is a dummy
(`MODELS_ENV=azure` with a placeholder URL and key). A dummy LLM is a **plausible explanation, not a confirmed
cause**: the timeouts and the "Connection error." entries in the backend log are consistent with workflow steps
being unable to reach a model, but the log lines were not traced to the failing executions one by one, and no run
with a working LLM was made. **A regression is not ruled out.** Nothing was compared: the same three tests were
not run against an image built from the base commit `197188ab3`, so it is unknown whether they also fail there.
The result stays a FAIL until that comparison or a run with a working LLM exists.

None of the 58 items checks sign-up, `config.js` or the example env. The other 52 items passed on the image built
from `612568ff5` (local-auth login worked; items covered assistants, conversations, skills, search and user info).

Raw results (`junit.xml`, `results.json`), a redacted copy of the run log, the run metadata and the list of
selected IDs are kept outside the repository on the machine that ran this, in
`%USERPROFILE%\evidence\EPMCDME-17515\2026-11-25-harness-subset\` (no passwords or tokens).

## Not run (as of the pre-rebase head; see the status below)

Only checks that were genuinely not executed:

- **Browser UI verification** of the Sign Up and Sign In pages. AC2 is verified through the HTTP API only.
- **`make test-harness`: NOT RUN** (the Makefile target, which runs the full `--sanity-api` suite). **The full
  sanity-api suite: NOT RUN.** Only the targeted subset above was run, and it failed.
- **The 3 failing workflow tests with a working LLM, and against the base commit:** not run. They ran once on this
  stack (dummy LLM) and failed; neither a working-LLM run nor a baseline comparison exists.
- **Git-hook gates**: `scripts/git-hooks/pre_commit.sh` (which the guide says runs `make sonar-local`) and
  `scripts/git-hooks/pre_push.sh`.
- **`make sonar-local`, `make coverage`.**
- **`make ruff-changed` and `make check-alembic`.** Both compare against `origin/main`, which was not available
  in the copy.
- **`/sanity` regression run**: NOT RUN by Claude; the author runs it manually. This MR also touches
  `standalone/Dockerfile` (an image-level `ENV EMAIL_VERIFICATION_ENABLED=false`, added after the runs above), so the
  MR description asks a reviewer to post `/sanity`.
- **Rebase onto the newest `origin/main`:** done on 2026-12-08. The checks were re-run on the rebased head; see the
  last section.
- **Root-cause analysis of the 58 `make test` failures.** Not investigated; unconfirmed.

Scope notes: the LLM provider was a dummy, so chat and other LLM-dependent paths were not verified with a working
LLM. Three workflow tests did run and failed (see the harness section). Registration is
rate-limited (3/hour); one attempt was used on this head.

## Re-verification on the rebased head (2026-12-08)

Everything above this heading describes the pre-rebase head `612568ff5` and is superseded. This section is measured on
head `8d560aa8d9`, which is `origin/main` `9d622f3419` plus this change.

### Rebase and follow-ups

- **Rebase:** the branch was rebased onto `origin/main` `9d622f3419`. `git range-diff` against the backup of the previous
  tip shows the eight earlier commits preserved: the two code commits differ only in the context lines that `main`
  itself changed, the six docs commits are identical.
- **Scope after `main` moved:** `main` already removed `ENABLE_USER_MANAGEMENT` and `VITE_ENABLE_USER_MANAGEMENT`
  (EPMCDME-18034, EPMCDME-18192). What remains of this change: remove `VITE_IDP_PROVIDER` from the generated `config.js`
  defaults, and set `EMAIL_VERIFICATION_ENABLED=false`. A contract-test assertion that still expected
  `ENABLE_USER_MANAGEMENT=true` in the example env was removed (`24c356ed02`).
- **Review follow-ups (`3e699720e1`, `d97ba1b744`):** the image sets `ENV EMAIL_VERIFICATION_ENABLED=false` next to
  `STANDALONE=true`, with the example-env line kept as an explicit override; a contract test checks the image default
  and that the Compose file does not pass the variable; `standalone/README.md` has an upgrade note; a comment above
  `EXPECTED_CONFIG_JS_DEFAULTS` says an entrypoint default change requires updating it.
- **Precedence, checked with a throwaway image:** a value in `env_file` overrides the image `ENV`; an absent key leaves
  the image default; an empty value overrides it with an empty string, which the backend rejects at startup (pydantic
  boolean parsing error). The rendered Compose config shows `EMAIL_VERIFICATION_ENABLED: "false"` for the example env
  and nothing when the key is absent.

### Runtime and API checks (two isolated projects)

Image `localhost/codemie:verify-8d560aa8d9` (ID `ba7562f08592`), built with `standalone/build-image.sh` from a
`git archive` of backend `8d560aa8d9` and a `git archive` of `codemie-ui` `82f8be5d07`. Two Compose projects, each with
its own volumes and network, `postgres` unpublished, dummy LLM values and a random superadmin password:
`codemie-verify-17515-ex` (the example env, host port 18081) and `codemie-verify-17515-nokey` (the same env with the
`EMAIL_VERIFICATION_ENABLED` line removed, host port 18082). Requests were made with `curl` inside the `codemie`
container.

| Check | `ex` | `nokey` |
|---|---|---|
| `printenv EMAIL_VERIFICATION_ENABLED` | `false` | `false` (the image default) |
| `/config.js` | HTTP 200, 508 bytes, 11 keys | same |
| `VITE_IDP_PROVIDER`, `VITE_ENABLE_USER_MANAGEMENT` in `config.js` | absent, absent | absent, absent |
| `GET /api/v1/config` | 200 | 200 |
| `POST /api/v1/local-auth/register` | **200**, `access_token` present, no `message`, `email_verified: true` | same |
| `POST /api/v1/local-auth/login` | 200, token returned | same |
| `GET /api/v1/user` | 200, email matches | same |

The 11 keys are `VITE_API_URL`, `VITE_APP_VERSION`, `VITE_BANNER_LINK_LABEL`, `VITE_BANNER_LINK_ROUTE`,
`VITE_BANNER_MESSAGE`, `VITE_CAN_SWITCH_DESIGN`, `VITE_ENABLE_BUDGET_MANAGEMENT`, `VITE_ENV`, `VITE_IS_EXTERNAL_LOGIN`,
`VITE_MCP_AUTH_ORIGIN` and `VITE_SHOW_ALL_PROJECTS`. This is API-level evidence. No control image built from `origin/main`
was run, so the "without the image default, registration asks for verification" side is not shown by a run here.

### Browser check (user-reported)

Reported by the author, not run by Claude: on the `nokey` stack at `http://172.27.48.228:18082`, sign-up with a new
account signed in immediately with no verification message, and sign-out followed by sign-in with the same account
worked; the URL stayed on `172.27.48.228` with no redirect to `localhost`. The `ex` stack was not checked in a
browser. The Windows host had no port forward for the two ports, so the Podman machine address was used; no host
network setting was changed.

### QA gates on `8d560aa8d9`

Run in a throwaway `codemie-base-python:3.12.12-debian-builder` container on a clean `git archive` tree with `git`
installed (the license check needs it, and GitPython-based tests errored without it).

| Gate | Result |
|---|---|
| `lint-imports` | PASSED, 1 contract kept, 0 broken |
| `ruff format --check`, `ruff check` | PASSED (4383 files formatted) |
| `make license-check` | PASSED, 4034 files checked, 0 missing headers |
| `tests/codemie/standalone` (this ticket's tests) | PASSED, 12 of 12 |
| **`pytest tests/` (`make test`)** | **FAILED**: 61 failed, 3 errors, 45096 passed, 1465 skipped, 5 xfailed (8 min 45 s) |
| `pytest tests/` on `origin/main` `9d622f3419`, same procedure | FAILED: 61 failed, 3 errors, 45092 passed, 1465 skipped, 5 xfailed |

The set of failing IDs is **identical** on both sides (64 and 64, none unique to either). The head has 4 more passes,
which are this ticket's 4 added contract tests. The failures are in `tests/enterprise/mcp_auth` (54), the git and svn
loader tests (4), `test_cost_centers_router.py` (3), `test_agents_utils.py` (1) and `tests/enterprise/langfuse` (2
errors). **Root cause: not investigated.** `make test` is therefore **not green** on this branch or on `main`; the
comparison shows the same failing IDs on both sides. Two earlier full-suite attempts (793 failed with 2362 errors,
then one with `Bad git executable` errors) came from my container setup and are discarded.
`make build`, `poetry check --lock` and gitleaks were not re-run on this head.

### UI side (`codemie-ui`)

The frontend baked into the image is `codemie-ui` `82f8be5d07`, where neither `VITE_ENABLE_USER_MANAGEMENT` nor
`VITE_IDP_PROVIDER` appears under `src`. EPMCDME-12746 (`fdcc93f5e`, 2026-07-21) removed the last reads of both: the
`VITE_IDP_PROVIDER` read in `getIdpProvider()` in `src/utils/utils.ts`, and the `VITE_ENABLE_USER_MANAGEMENT` reads in
`AnalyticsFilters.tsx`, `ProjectsManagementPage.tsx`, `ProjectsManagementFull.tsx` and `tabs.tsx`. EPMCDME-18035
(`5967048a4`, 2026-12-01) removed the user-management feature flag itself and touched neither key.

### Test harness on this head

**`sanity-api` on `8d560aa8d9`: FAIL, 1 failure (author-run, not run by Claude; cause inferred, not verified against
`main`).** The author ran it manually against an isolated stack started from `localhost/codemie:verify-8d560aa8d9`
(Compose project `codemie-verify-17515-harness`, host port 18080, the author's Azure OpenAI settings): **182 passed, 1
failed, 9 skipped, 5 reruns, 19 min 57 s.** The invocation is not recorded here. The stack was started and torn down by
Claude; no harness command was run by Claude.

- **The failure:** `tests/assistant/test_assistants.py::test_get_assistant_context` with "No assistants context found.". It
  also failed when run on its own (8 s, 2 reruns).
- **Inferred cause (from the test source, not verified against a `main` image):** the test creates no data and asserts a
  non-empty, pre-existing assistant context for the project; a fresh standalone stack has none, and the image has no
  Elasticsearch. It has not been run against an image built from `main`, so a regression is not ruled out by a run.
- **Skips:** 9, all "missing capability 'retrieval'".
- **Session cleanup:** logged 404 on `/v1/index` and 403 on the cost-centers endpoint; the author describes these as
  cleanup-only errors, and they are not test failures.
- **`sanity-ui` and `/sanity`: NOT RUN by Claude; to be run by the author.** `make test-harness` was not run by Claude.
- **Other harness evidence, superseded or unverified:** the subset run on the old head above, and a user-reported local
  run (`junit.xml`, suite timestamp 2026-11-26, 190 tests, 0 failed, 3 skipped) whose backend commit or image and LLM
  are unknown. Neither is a result for this head.

### Not run on this head

Browser check of the `ex` scenario; a control image from `origin/main` (including a run of
`test_get_assistant_context` against it); `sanity-ui` and `/sanity` (the author runs them); `make build`,
`poetry check --lock`, gitleaks, `make sonar-local`, `make coverage`; root-cause analysis of the 64 failing tests.

Raw logs and a manifest for the runs made by Claude are kept outside the repository in
`%USERPROFILE%\evidence\EPMCDME-17515\2026-12-08-reverify\` (no passwords, tokens or account emails). The author's
`sanity-api` result above is recorded from the author's report; no `junit.xml` for it is stored there.
