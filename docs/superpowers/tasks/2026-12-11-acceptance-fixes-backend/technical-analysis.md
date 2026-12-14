> 2026-12-14: AC5/git_hosts dropped by decision (E4 interceptor keeps gateway_host and llm_host; ssh is not supported).

# Technical Research

**Task**: codeminions egress clis contract
**Generated**: 2026-12-11
**Research path**: filesystem

## 1. Original Context

See `requirements.local.md` in this directory (start_egress sends `clis: []`; must send gh and glab with the placeholder token; update docstring, tests, docs; re-vendor README and move PIN only if the backend vendors the README byte-equal; commits prefixed `EPMCDME-18543:`; no push).

## 2. Codebase Findings

### Existing Implementations
- Producer: `src/codemie/service/codeminions/sessions/egress.py:97` `start_egress` returns `"clis": []`. The module docstring at line 19 says "``clis`` is empty." The constant `LLM_KEY_PLACEHOLDER = "placeholder"` (line 27) is commented "the contract's const". There is no CLI constant.
- Only caller: `sessions/service.py:474` (`egress_from_config(git_hosts)`), whose payload goes through `host.check` (contract validation, 503 on failure).
- Vendored schema `src/codemie/clients/codeminions_contract/schemas/v1/e4-settings.schema.json`: `clis` is required. Items require `name` (string, minLength 1) and `token` (`const: "placeholder"`). No `base`. `contract.py` exposes no CLI or token constant, so the "contract's constant" is the schema const only.
- Runtime consumer, `codeminions-runtime/session_host/egress.py:56`: `CLIS = {"gh": _env_gh, "glab": _env_glab}`. An unknown CLI name is rejected at line 92. Runtime README lines 403 and 414 say `glab` in `clis` always gets telemetry off, and `GITLAB_HOST` comes from the first non-github entry of `interceptor.git_hosts`.

### Tests and docs asserting `clis == []` (all of them)
- `tests/codemie/service/codeminions/sessions/test_egress.py:42`: `test_egress_is_contract_valid_with_no_git_hosts_yet` asserts the whole dict with `"clis": []`. It also validates with `validate_settings` and `check_message`.
- Line 69 (`test_egress_drops_git_mirrors_and_cli_base_from_the_shape`): `all("base" not in cli for cli in egress["clis"])`. It is vacuously true on an empty list, and gets real once clis has entries.
- Docstring at `egress.py:19` (above).
- Under `docs/superpowers/tasks/2026-12-11-transparent-egress-backend/`: `technical-analysis.md:25`, `task-9-report.md`, `implementation-notes.local.md:20` (open item) and `report.local.md:38` (the question this task answers). These are historical task records, not live docs.
- `.ai-run/guides/` and the other `docs/*.md` files: no mention of `clis` found. Nothing there to update.

### Vendoring and PIN
- Vendored location: `src/codemie/clients/codeminions_contract/`, holding `contract.py`, `index.json`, `schemas/v1/*.json`, `PIN` and `__init__.py`.
- `PIN`: line 1 is `commit 7c0188f235ea276adc0b84cb113a994725626380`, then sorted `<sha256>  <relpath>` lines for 13 files. The README is not vendored and not in PIN.
- Sync script `scripts/codeminions_contract_sync.py <src> <dest>` copies only `TOP_LEVEL_FILES = (contract.py, index.json)` and `schemas/`. It takes the commit from `<src>/PIN` when present, otherwise from `git rev-parse HEAD` of the runtime checkout. It refuses a dirty checkout.
- Consistency tests:
  - `tests/codemie/clients/codeminions_contract/test_contract_pin.py` has `test_vendored_files_match_pin`, `test_sync_reproduces_vendored_files` and the re-sync refusal tests. It also has a format check on PIN's first line (`commit [0-9a-f]{40}`) and the e3 digest check.
  - `tests/codemie/service/codeminions/test_event_kinds_alignment.py:75` hardcodes `first == "commit 7c0188f235ea276adc0b84cb113a994725626380"`. This is the one literal that fails if PIN moves.
- Runtime state: `git log -1 -- contract` is `8236524`, not `b3ba465`. HEAD is `b3ba465`, which did not touch `contract/`. `git diff 7c0188f HEAD -- contract` shows only `contract/README.md` (+14/-4). The contract files vendored here (contract.py, index.json, schemas) have no diff between 7c0188f and HEAD.

## 2b. Decisions Already in the Code
- Backend vendors by PIN. The schema is never hand-edited; it is re-vendored by the sync script. Source: `plan.md` of the earlier task and the sync script docstring.
- The runtime README is deliberately not vendored. The sync script copies a fixed file list that excludes it, and the test's `_vendored` compares the dir to PIN entries.
- The LLM key placeholder is a module constant in `egress.py`, not read from the schema. The same style would apply to the CLI token.

## 2c. Task Statements Checked Against the Code
- "start_egress sends clis: []": holds (`egress.py:97`).
- "gh/glab are what the runtime expects": holds (`CLIS` in the runtime `session_host/egress.py:56`).
- "token const is placeholder in the vendored schema": holds.
- "existing tests validate against the vendored contract": holds (`validate_settings` and `check_message` in `test_egress.py`).
- "If the backend vendors the README byte-equal": contradicted. The backend does not vendor the README (no README in the vendored dir, none in PIN, and the sync script never copies it).
- "move PIN to the runtime commit that last touched contract/": that commit is `8236524` (not `b3ba465`). It only changed the README, so it does not change any vendored byte.
- "`integration-gateway/contract/README.md`" is a different, unrelated file.

## 2d. Consumers of Changed Contracts
- `start_egress` / `egress_from_config` output: `sessions/service.py:474` only, plus the tests above. Other test files that call `egress_from_config` through the service (for example fake-host session start tests) go through `host.check`. A schema-valid `clis` keeps them passing.
- No other code reads `egress["clis"]` in the backend.

## 6. Risk Indicators
- The README is not vendored, so the PIN does not need to move. Speculative: moving PIN to `8236524` without vendoring any changed file would make PIN name a commit whose vendored bytes are identical to 7c0188f. It would still pass `test_contract_pin.py`, but `test_event_kinds_alignment.py:75` would fail unless edited. The final digest should say "PIN not moved".
- Speculative: the `base`-absence test (line 69) only becomes meaningful once `clis` is non-empty.
- Speculative: the order of `clis` entries (gh, glab) is not constrained by the schema. A new test should pin it explicitly.
- Historical docs under `docs/superpowers/tasks/2026-12-11-transparent-egress-backend/` still say `clis: []`. They are records and probably should not be rewritten.
- Runtime commit 7c0188f is local-only in the runtime repo (per `report.local.md:39`). I did not check whether it is pushed.

## 7. Summary for Complexity Assessment
One production file (`egress.py`: a constant or two, the `clis` value, the docstring) and one test file (`test_egress.py`, two tests) change. The contract is already vendored and allows the shape, so no schema change and no re-vendor is needed. No config or migration is involved.

The PIN consistency machinery (`test_contract_pin.py`) is solid and unaffected. The README is outside the vendored set, so the PIN's move is unnecessary. The only hardcoded PIN commit literal is `test_event_kinds_alignment.py:75`.

## 8. External References
`/Users/yanaasadchaya/orca/workspaces/epmcdme-18543-transparent-egress--the-agent-reaches-the-network-at-real-addresses/codeminions-runtime/contract` resolved. The e4 schema shape (`clis[]` requires `name`, `token` const "placeholder") matches the vendored copy. Runtime README lines 400-416 confirm gh/glab semantics. The runtime `session_host/egress.py` was read for `CLIS`.
