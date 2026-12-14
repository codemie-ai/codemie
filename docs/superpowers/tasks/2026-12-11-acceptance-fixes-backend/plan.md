> 2026-12-14: AC5/git_hosts dropped by decision (E4 interceptor keeps gateway_host and llm_host; ssh is not supported).

# CodeMinions egress `clis` Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task.

**Goal:** `start_egress` sends `gh` and `glab` placeholder entries in `clis` instead of an empty list.

**Architecture:** One module constant for the CLI token, one tuple of CLI names, used when building the `egress` object. The vendored schema (`e4-settings.schema.json`) already allows `{name, token: "placeholder"}`; nothing is re-vendored.

**Tech Stack:** Python, pytest, vendored JSON schema validated through `contract_module`.

Commit per task using the repository's existing convention (subject prefixed `EPMCDME-18543:`, plus the required Co-Authored-By trailer). Do not push.

---

## Acceptance criteria

- `start_egress` / `egress_from_config` return `clis == [{"name": "gh", "token": "placeholder"}, {"name": "glab", "token": "placeholder"}]`, in that order.
- No `clis` entry has a `base` key.
- The payload validates against the vendored contract (`validate_settings` and `check_message` for `session.start`).
- The module docstring in `egress.py` no longer says "`clis` is empty".
- The PIN does not move and no vendored file changes: the backend does not vendor the runtime README. The final digest says "PIN not moved".

## Non-goals

- No re-vendoring of the runtime README and no PIN move (the README is outside the vendored set; `test_event_kinds_alignment.py:75` stays as is).
- No hand edit of the vendored schema or `contract.py`.
- No rewrite of historical records under `docs/superpowers/tasks/2026-12-11-transparent-egress-backend/`.
- No change to `interceptor.git_hosts` handling or to the runtime (`GITLAB_HOST` and glab telemetry are the runtime's job).
- No real credential in `clis`: the token is always the placeholder.

## Task 1: Send gh and glab in `clis`

**Files:**
- Modify: `src/codemie/service/codeminions/sessions/egress.py:19` (docstring), `:34` (constants), `:97` (`clis` value)
- Test: `tests/codemie/service/codeminions/sessions/test_egress.py` (Task 2 holds the assertions)

Test-first: yes — `egress_from_config()["clis"]` equals the gh-then-glab placeholder list; fails today because it is `[]`.

- [ ] **Step 1:** Do Task 2's test edits first and run `pytest tests/codemie/service/codeminions/sessions/test_egress.py -v`. Expected: the whole-dict and order tests FAIL on `clis`.
- [ ] **Step 2:** Next to `LLM_KEY_PLACEHOLDER` (line 34) add the constants below. Line 97 becomes `"clis": [{"name": name, "token": CLI_TOKEN_PLACEHOLDER} for name in CLI_NAMES]`.

```python
CLI_TOKEN_PLACEHOLDER = "placeholder"  # the contract's const for clis[].token: never a real token
CLI_NAMES = ("gh", "glab")  # the CLIs the runtime's session_host CLIS table knows; the gateway injects the credential
```

- [ ] **Step 3:** In the module docstring (line 19) replace "``clis`` is empty." with a sentence saying ``clis`` lists ``gh`` and ``glab`` with the contract's placeholder token (the gateway injects the real credential).
- [ ] **Step 4:** Run the test file again. Expected: PASS. Then run `make ruff` per `.ai-run/guides/quality-gates.md`.

## Task 2: Update the two tests that asserted `clis == []`

**Files:**
- Modify: `tests/codemie/service/codeminions/sessions/test_egress.py:36-46` and `:64-69`

Test-first: yes — the updated whole-dict test and the new order test fail until Task 1's production change lands.

- [ ] **Step 1:** In `test_egress_is_contract_valid_with_no_git_hosts_yet` (line 42) change `"clis": []` to `"clis": [{"name": "gh", "token": "placeholder"}, {"name": "glab", "token": "placeholder"}]`. Keep the existing `validate_settings` and `check_message` lines, which validate against the vendored schema.
- [ ] **Step 2:** In `test_egress_drops_git_mirrors_and_cli_base_from_the_shape` (line 69) keep the `base` check; it is now non-vacuous. Add `assert egress["clis"]` before it so it can never go vacuous again.
- [ ] **Step 3:** Add a new test after it, pinning order and token:

```python
def test_egress_clis_are_gh_then_glab_with_the_placeholder_token():
    egress = egress_from_config()

    assert [cli["name"] for cli in egress["clis"]] == ["gh", "glab"]
    assert {cli["token"] for cli in egress["clis"]} == {"placeholder"}
    contract_module.load(contract_module.current()).validate_settings(egress)
```

- [ ] **Step 4:** Run `pytest tests/codemie/service/codeminions -v` (the `sessions/service.py:474` caller passes through `host.check`) and `pytest tests/codemie/clients/codeminions_contract tests/codemie/service/codeminions/test_event_kinds_alignment.py -v` to confirm the PIN consistency tests stay green. Expected: PASS.
