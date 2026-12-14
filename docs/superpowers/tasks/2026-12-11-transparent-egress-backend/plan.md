# EPMCDME-18543 backend transparent egress Implementation Plan

## Acceptance criteria

- [ ] A valid session caller requesting an unknown host gets 403 (`no_integration`) whose text names the normalised host, why (no integration and not a public host for this session) and what to ask (add an integration or public host to the session or CodeMinion configuration).
- [ ] A public host outside the session's groups gets the same three-part text (`public_host_not_allowed`).
- [ ] Only those two denies change text; ambiguous match and "no public host at this address" keep theirs. Host text is bounded and sanitised (newline host and very long host tested in JSON and git text-line form). Reason values and the `<reason>: <message>` shape are unchanged.
- [ ] Both denies produce one audit `deny` row and a chat `gateway.decision` (`deny`, `parent_id` = valid `X-Tool-Call-Id`). Integration lane stays best-effort (decision: not strict).
- [ ] An interceptor-shaped request (`/i/<host>/<path>`, egress JWT, `X-Tool-Call-Id`) is decided identically to the explicit request for: integration allow, public allow (GET/HEAD), public write denied, approval required, unknown host, bad caller. Pinned via mapping, decide, hook and audit as one flow. A missing, repeated, over-long or malformed step id never changes allow/deny.
- [ ] `PACKAGE_MANAGER_HOSTS`, the package mirror lookup, git rewrites and the gateway hints are gone from the backend. After the runtime's new contract is vendored (schema and PIN), the start payload no longer carries `git.rewrites`, `mirrors` or any old-addressing-only field, carries the new gateway host, LLM host and git hosts fields (B6), and validates against that contract.
- [ ] `registry.npmjs.org`, `pypi.org`, `files.pythonhosted.org` are decided as public hosts through configuration alone (GET/HEAD allowed, other methods write-denied); no registry name in `src`.
- [ ] Egress policy and the three `CODEMINIONS_*` settings are unchanged; explicit `/i/<host>/` served as now; tests of removed behavior are deleted, not skipped.

---

> **For agentic workers:** use superpowers:subagent-driven-development or superpowers:executing-plans. Steps use `- [ ]`.

**Status:** Tasks 1-4, 6 and 8 are being implemented now and stay as written. Task 5 is DONE (answer recorded in it). Task 7 is next. Task 9 is blocked-on-runtime until the PIN message arrives; report it as blocked, not failed.

**Goal:** Refuse unknown hosts clearly, pin interceptor-shaped decisions, then strip explicit gateway addressing from the session egress payload.

**Architecture:** Slice A touches the gateway decision core only (message text, no new reason or path). Slice B deletes dead addressing code now, then replaces the vendored E4 contract and the payload shape once the runtime sends the new PIN. The contract is not versioned: the runtime edits it in place.

**Tech Stack:** Python, pytest, FastAPI service layer, vendored JSON-schema contract.

**Conventions:** Commit per task using the repository's existing convention, subject prefixed `EPMCDME-18543:`. Never push. Quality gates per `.ai-run/guides/quality-gates.md`: after each task `make ruff` and the task's tests; before finishing `make test`, `make license-check`, `make gitleaks` (Docker; report if skipped). `make test-harness` is MR-only. Delete tests of removed behavior. Before editing any test that pins message text, grep it (`grep -rn "<message fragment>" tests/codemie/service/integration_gateway`).

Line refs come from the technical analysis; re-check them when opening the file.

---

## Slice A: refusal text and interceptor-shaped flow tests

## Task 1: A1 — Refusal message builder

**Files:** Modify `src/codemie/service/integration_gateway/` (new helper next to the Deny sites, e.g. `refusal.py`); Test `tests/codemie/service/integration_gateway/test_refusal.py`.

Test-first: yes — a builder test fails because the module does not exist: newline host and 10 KB host come out single-line, bounded, with a fixed placeholder for non-hostname characters.

- [ ] Find which tests in `test_decide.py` and `test_render.py` pin the texts at `candidates.py:108`, `decide.py:772` (see also :622, :117 which must NOT change).
- [ ] Write the failing tests, including the render check in JSON and git text-line form (`render.py:33`).
- [ ] Implement one function: `unknown_host_refusal(kind, host) -> str`, where kind is `no_integration` or `outside_groups`. It strips non-hostname characters to a placeholder (`?`), bounds length (e.g. 253), and emits host, why, and what to ask. Show the full function in this step as it is a new symbol.
- [ ] Run `pytest tests/codemie/service/integration_gateway/test_refusal.py -v`; commit.

## Task 2: A2 — Use the builder at the two deny sites, pin chat and audit

**Files:** Modify `candidates.py:~108` (no match, integration lane) and `decide.py:~772` (public host not in session groups); Test `test_decide.py`, `tests/codemie/service/codeminions/test_gateway_approvals.py`.

Test-first: yes — a decision test asserts the 403 message names the host and remedy, the audit has one `deny` row, and the hook writes `gateway.decision` with `parent_id` = tool call id; fails on today's fixed phrases.

- [ ] Write failing tests for both denies (A1/A3), including reason values unchanged and ambiguous-match/"no public host" texts unchanged.
- [ ] Replace the two messages with the builder, passing the normalised host the decision used. Keep integration-lane audit and note best-effort (no strictness change).
- [ ] Update only the existing assertions that pin these two texts; run `pytest tests/codemie/service/integration_gateway tests/codemie/service/codeminions/test_gateway_approvals.py`; commit.

## Task 3: A3 — Interceptor-shaped flow tests

**Files:** Test `tests/codemie/service/integration_gateway/test_interceptor_flow.py` (new), reusing the `Setup` harness from `test_decide.py` and mapping helpers from `adapters/agentgateway/test_mapping.py`.

Test-first: yes — each case sends an agentgateway-shaped request (`/i/<host>/<path>`, egress JWT, `X-Tool-Call-Id`) through mapping, decide, hook and audit and asserts the same decision, audit row and chat `parent_id` as the explicit request.

- [ ] Parametrise over: integration allow, public GET allow, public POST write-denied, approval required (read under ASK_FOR_APPROVAL, see `test_decide.py:2420-2461`), unknown host, bad caller (audit row, no chat event).
- [ ] Add A5 cases: missing, repeated, 129-char and malformed `X-Tool-Call-Id` leave the decision unchanged and the step id empty.
- [ ] Expected: pass on current code for the decision parts; any mismatch is a real defect to fix in the mapping only. Commit.

## Task 4: A4 — Measure deny slot hold (plan note)

Test-first: no — measurement, record the number in the commit body.

- [ ] Time an unknown-host deny (decision plus non-strict audit write) while timing a credentialed call from another session at N denies/s against `INTEGRATION_GATEWAY_MAX_IN_FLIGHT` (default 8). If a deny holds a slot more than a few ms, add a per-session bound or a slotless deny path as a follow-up finding and report it; do not tune otherwise.

---

## Slice B: egress payload cleanup

## Task 5: B1 — Confirm E4 fields with the runtime worker (DONE)

Test-first: no — coordination step; no code. Done by the orchestrator, nothing left to do.

- [x] Runtime answered: it ignores `git.rewrites`, `mirrors` and `clis[].base`; it keeps `ca`, `llm` and `gateway_base` only as non-addressing data plus the gh/glab placeholder; it requires NEW optional fields: gateway host, LLM host (separate field, port 8081 of the gateway host) and the list of git hosts. Field names come from the runtime with the new PIN (Task 9).

## Task 6: B2 — npm and PyPI as public hosts via configuration

**Files:** Test `tests/codemie/service/integration_gateway/test_decide.py` (near `PUBLIC_GROUPS`, ~2319-2461).

Test-first: yes — a test configures groups holding `registry.npmjs.org`, `pypi.org`, `files.pythonhosted.org` and asserts GET/HEAD allow and POST/PUT `write_denied`, using configuration only.

- [ ] Write and run the test (expected to pass on current decision code; if not, the failure is the finding). Commit.
- [ ] Measure fast-lane p95 and 503 rate for K parallel `npm ci` / `pip install` runs (64 slots, 3 DB workers, 200 ms wait, strict audit); report, do not tune.

## Task 7: B3 — Delete PACKAGE_MANAGER_HOSTS, the mirror lookup, git rewrites and gateway hints

**Files:** Modify `sessions/egress.py` (remove `PACKAGE_MANAGER_HOSTS` :49, `package_mirrors` :161, the mirror lookup in `egress_from_config` :177, `git_rewrites` :115, `integration_target`, `_gateway_url`, `GIT_EXTRA_HEADER`, `INTEGRATION_ROUTE`, `_PHASES` when nothing else uses them, and unused imports); `sessions/service.py:462-520` (docstring mentions of rewrites/mirrors). Keep `GitIntegration` and `sessions/git_integrations.py` with its feeder call (`service.py:339`): the git hosts of B6 come from it in Task 9. Keep `EgressRule`, `EgressPolicy`, `egress_policy*` untouched (B4). Tests: delete the mirror tests, `test_the_package_manager_map_is_npm_only` and the rewrite-rendering tests in `test_egress.py` and `test_git_rewrites.py`; keep the tests of `session_git_integrations` (`test_git_rewrites_db.py` and its non-rewrite cases); check `grep -rn egress tests/codemie/service/codeminions` for start tests asserting the removed fields.

Test-first: yes — first change the `test_egress.py` payload test to assert that no package-manager map, mirror lookup or rewrite builder exists (the payload is built without them, and for a session with npm groups and git integrations nothing addressing-related is derived from them) and that it still passes the `FakeRouter` check against the currently pinned contract; it fails on today's code.

- [ ] Rewrite the assertions, run to see them fail. Then delete the code and the tests of removed behavior; no skips. The currently pinned schema still requires the `git` and `mirrors` keys, so `start_egress` keeps writing those two keys without any content until Task 9 replaces the contract; no new logic for them.
- [ ] Confirm `make lint-imports`/`make ruff`, `pytest tests/codemie/service/codeminions`, and `grep -rn "PACKAGE_MANAGER_HOSTS\|package_mirrors\|git_rewrites\|integration_target" src tests` is empty.
- [ ] Confirm no registry host name remains in code: `grep -rn "registry.npmjs.org\|pypi.org\|pythonhosted.org" src` is empty (this check can only pass after the map is deleted here). Commit.

## Task 8: B4 — Registry config-presence runbook step

Test-first: no — documentation only.

- [ ] Add a runbook step in the existing deployment/config docs for `public_host_groups` (find with `grep -rln public_host_groups docs .ai-run`): the three registry hosts must be in the customer groups and referenced by the CodeMinion setup/work groups before slice B is enabled, else npm/PyPI in new sessions get 403. Keep `test_readme.py` assertions green. Commit.

## Task 9: B5 — Adopt the new E4 contract and populate the new fields (blocked-on-runtime)

Starts only when the runtime's PIN message arrives. Until then report this task as blocked-on-runtime, not failed. The contract is not versioned; the runtime edits it in place and sends the new PIN.

Test-first: yes — with the new schema vendored, a payload test asserts that `git.rewrites`, `mirrors` and every old-addressing-only field named by the new contract are absent, that the gateway host, LLM host and git hosts fields (names from the runtime) are populated, and that `host.check` accepts the payload; it fails while `start_egress` still builds the old shape.

- [ ] Update the vendored contract (schema files and `src/codemie/clients/codeminions_contract/PIN`) per the repo's vendoring procedure from the runtime's new contract; do not hand-edit the schema. Run the contract tests.
- [ ] Drop `git.rewrites`, `mirrors` and the old-addressing-only fields from `start_egress` and its callers; keep what the new contract keeps (`ca`, `llm`, `gateway_base`, `clis` as the contract says). Populate the gateway host, the LLM host (port 8081 of the gateway host, as a separate field) and the git hosts of the session's git integrations from the `session_git_integrations` feeder kept in Task 7 (B6).
- [ ] Delete the tests of removed behavior, no skips; validate the payload against the new contract. Keep `CODEMINIONS_*` settings (still read by `egress_policy_from_config`). Run `make test`, `make license-check`; commit.
