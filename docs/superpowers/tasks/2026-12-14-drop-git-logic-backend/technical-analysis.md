# Technical Research

**Task**: git_hosts egress feeder contract PIN scp ssh refusal
**Generated**: 2026-12-14
**Research path**: filesystem

---

## 1. Original Context

Source: `requirements.local.md` in the run_dir (verbatim):

```
# Requirements: backend side of dropping git-specific logic (decision of Yana, 2026-12-14)

ssh is not supported: AC5 dropped; ssh to any host stays refused readably.
1. Stop sending interceptor.git_hosts in the E4 egress object (src/codemie/service/codeminions/sessions/egress.py start_egress and callers); interceptor keeps only gateway_host and llm_host.
2. Remove the git integration feeder that existed only to produce git hosts (commit 1013831d33 "git host feeder": find the code deriving git hosts from the session's git integrations/repositories and passing them to start_egress/egress_from_config), if nothing else uses it. Check the start_setup scp/SSH URL refusal: KEEP refusing ssh URLs (scp-style git@host:path and ssh://) readably, but not through any host list; the message says ssh is not supported and the https address of the repository should be used.
3. Re-vendor the E4 contract in src/codemie/clients/codeminions_contract/ from the runtime repo (/Users/yanaasadchaya/orca/workspaces/epmcdme-18543-transparent-egress--the-agent-reaches-the-network-at-real-addresses/codeminions-runtime) at commit ccc10d6166446e56878c5606b1f5974268614703 with the repo's sync script (only contract.py, index.json, schemas/ are vendored); PIN file moves to that commit with matching sha256 lines; update the literal in tests/codemie/service/codeminions/test_event_kinds_alignment.py and keep test_contract_pin.py green; update integration-gateway/contract/README.md and docs/tests that mention git_hosts.
Tests: poetry run pytest tests/codemie/service/codeminions tests/codemie/clients/codeminions_contract tests/codemie/service/integration_gateway; scripts/check_ruff_changed.py --base origin/main; ignore Postgres failures. Commits prefixed "EPMCDME-18543:", trailer Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>. No push. Do not read .env; no recursive grep on '.' without --include globs.
```

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A: send the interceptor's git hosts to the runtime (E4 `interceptor.git_hosts`).**
- `src/codemie/service/codeminions/sessions/egress.py:90` `start_egress(gateway_base, llm_base, git_hosts=())`: builds the egress dict; `:104` emits `"git_hosts": sorted(set(git_hosts))` (dedupe and sort live here). `:109` `egress_from_config(git_hosts=())` passes it through. Outside tests, the only caller of `egress_from_config` is `sessions/service.py:474` (`_start_payload`); `start_egress` has no other caller.
- `sessions/service.py:93` imports `session_git_hosts`; `:337` `start()` runs `git_hosts = await asyncio.to_thread(session_git_hosts, user.id, request.project, request.setting_ids)` and `:338-340` passes it to `_start_payload(configuration, git_hosts, model, instructions, plugins)`. `:460` param `git_hosts: Sequence[str] = ()`; the docstrings at `:326-330` (start) and `:465-466` (_start_payload) name git hosts.
- The feeder: `sessions/git_integrations.py` (whole module, 105 lines; commit 1013831d33). `__all__ = ["PHASES", "session_git_hosts"]` (`:47`); helpers `_ordered_ids`, `_read`, `_git_host`, `session_git_hosts` (`:85`). `session_git_hosts` also runs `check_resolved_prefixes(usable, ...)` at `:104`, which raises the 422 `prefix_conflict_error` when two of the session's settings share a gateway address. So `start()` currently has a side effect beyond host listing: a prefix-conflict 422 at session start, "before anything is built" (docstring `service.py:326-328`).
- Consumers of the feeder, found by name: `service.py:93,337` only. `PHASES` is exported but nothing else imports it (searched `src`, `tests`). `check_resolved_prefixes` (`codemie/service/codeminions/assistant_settings.py:101`) and `gateway_refusal` (`gateway_served.py:36`) are shared: `assistant_settings.py:35,98` and `gateway_caller_kind.py:60,94` use them independently of the feeder.
- Tests of the feeder and the feed:
  - `tests/codemie/service/codeminions/sessions/test_session_git_hosts.py` (all of it, includes `check_gateway_prefixes` save-check tests restored by CR-001 per `docs/.../2026-12-11-transparent-egress-backend/code-review-brief.local.md:12`; those tests import from `assistant_settings`, so they test shared code, not only the feeder).
  - `tests/.../sessions/test_session_git_hosts_db.py` (feeder on a real SQL engine).
  - `tests/.../sessions/test_egress.py:36-60`: `test_egress_is_contract_valid_with_no_git_hosts_yet` (asserts whole dict with `"git_hosts": []` at `:43`) and `test_interceptor_carries_hostnames_only_deduped_and_sorted` (`:49-60`, passes `git_hosts=[...]`).
  - `tests/.../sessions/test_service_start.py:194-212`: `test_start_sends_the_session_git_hosts_in_the_interceptor_and_no_git_or_mirror_fields` monkeypatches `...sessions.service.session_git_hosts` and asserts `interceptor.git_hosts`. Other tests in that file call `egress_from_config()` with no args (`:135,163,188`) and `test_egress.py:65,74,88,103` likewise.
  - `tests/codemie/service/live_wake/*` hits for "feeder" are unrelated asyncio variable names.
- Vendored schema: `src/codemie/clients/codeminions_contract/schemas/v1/e4-settings.schema.json:36` `"required": ["gateway_host","llm_host","git_hosts"]`, `:40` `git_hosts` array; description at `:35` mentions "ssh insteadOf pairs". Validated at runtime of `_start_payload` through `host.check` (503 on failure) and in tests via `contract_module.load(...).validate_settings`.

**Purpose B: refuse ssh repository URLs readably at session start.**
- `sessions/start_setup.py:36-46` `validate_start_setup` loops `check_repository_entry(entry, index)` and raises `InvalidStartSetup(problem)`; module docstring `:20-21` says auth comes from the integration "(its host in E4 ``interceptor.git_hosts``)... scp/SSH URL with a user is refused by design". No host list is consulted in the refusal code.
- The real rule is `src/codemie/core/codeminion_repository_entry.py:50-61` `_url_ok` (non-strict) plus `:68-82` `check_repository_entry`. It refuses any userinfo (`has_userinfo`, `"@"` in authority, `"@"` before the first `/` for scp-like). Message is generic: `repository {i}: url is not allowed` (`:79`); it never says "ssh". Docstring `:21-22` states the session-start contract ("an scp-like URL without a user pass").
- Measured (poetry run, current code), non-strict / strict: `ssh://h/r` accepted / refused; `ssh://h:22/r` accepted / refused; `ssh://git@h/r` refused / refused; `git@h:o/r` refused / refused; `h:o/r` (scp without user) accepted / refused. Strict (CodeMinion config, `core/codeminion_config.py:81`) allows only http(s).
- Callers: `start_setup.py:41` (non-strict), `core/codeminion_config.py:81` (strict), re-export `service/codeminions/repository_entry.py:17`.
- Tests: `tests/.../sessions/test_start_setup.py:72` ACCEPTED `url-scp-form-without-user` (`host:org/repo`); `:95-98` REFUSED with the INTENDED comment ("repository auth comes from the session's git integration... refused by design") for `git@host:org/repo` and `u:tok@host:path`, expected `repository 0: url is not allowed`. `tests/codemie/rest_api/models/test_codeminion_config.py:154-191` tests `check_repository_entry` directly (`:159` strict `host:org/r` refused; `:166-168` non-strict keeps scp w/o user and refuses `git@host:org/r`; `:178,186` parametrized with message `url is not allowed`).

**Purpose C: vendor the E4 contract at a pinned runtime commit.**
- `scripts/codeminions_contract_sync.py <src> <dest>`: copies `contract.py`, `index.json`, `schemas/` from `<src>` and writes `PIN` (`commit <sha>` then sorted `<sha256>  <relpath>`). Commit comes from `<src>/PIN` if present (re-sync of a vendored folder), else `git -C <src> rev-parse HEAD`, refused if `git status --porcelain -- .` under `<src>` is dirty (`:55-61`). So `<src>` is the runtime repo's `contract/` directory (that dir holds `contract.py`, `index.json`, `schemas/`, plus `README.md`, `__init__.py`, `compat.py`, `requirements.txt` that are not vendored).
- `src/codemie/clients/codeminions_contract/PIN`: line 1 `commit 7c0188f235ea276adc0b84cb113a994725626380`, then 12 hash lines (contract.py, index.json, 10 schema files). `__init__.py` and `PIN` are unpinned.
- `tests/codemie/clients/codeminions_contract/test_contract_pin.py`: `test_vendored_files_match_pin`, `test_sync_reproduces_vendored_files` (runs the sync script with `src=PKG` and requires byte-identical PIN and files), resync-refusal tests, `test_sync_refuses_dirty_runtime_checkout`. None hardcodes a commit.
- `tests/codemie/service/codeminions/test_event_kinds_alignment.py:75`: `assert first == "commit 7c0188f235ea276adc0b84cb113a994725626380"` in `test_the_pinned_runtime_defines_agent_state_and_it_is_named`. The only other occurrence of the old SHA in `src`, `tests`, `integration-gateway`, `scripts` (searched `*.py,*.md,*.json`).
- Runtime repo `codeminions-runtime` (resolved): HEAD is `805097f`, `ccc10d6` exists. `git diff --stat 7c0188f..ccc10d6 -- contract`: only `contract/README.md` and `contract/schemas/v1/e4-settings.schema.json` changed (11 lines). So of the vendored files only the e4 schema differs. At `ccc10d6`, `interceptor` has `"required": ["gateway_host","llm_host"]` and no `git_hosts` property; its description reads "Hosts the egress interceptor routes: the gateway and LLM hosts the resolver and the CA constraint exclude. Hostnames only." Runtime commits in range include a5a0abd (no /etc/gitconfig), 3893a3e (no GITLAB_HOST), 38d9847 (port 22 refusal says ssh and other non-HTTP protocols are not available).

**Purpose D: docs naming git_hosts.**
- `integration-gateway/contract/README.md`: no `git_hosts`/`ssh`/`insteadOf` hit. Only E4 mention is `:70-71`: "The vendored E4 schema is re-pinned after the runtime's add-only description commit; it is not edited here." (S1-23a entry, dated 2026-11-26). README is a dated change log of re-pin entries; its "Pin recipe" `:15-30` concerns gateway contract files, not the E4 vendoring.
- `docs/`: `git_hosts` appears only in earlier task folders under `docs/superpowers/tasks/` (2026-12-11-acceptance-fixes-backend, 2026-12-11-transparent-egress-backend incl. `evidence.local/.../payload.json`, `dynamic-tests.local/test_verify.py:170-173` which calls `start_egress(..., git_hosts=...)`). Per the runtime repo, its own earlier task folders got a note (commit 0edef9e) that AC5/git_hosts were dropped by decision. No file under `docs/` outside `superpowers/tasks/` mentions it. `.ai-run/guides/` was not searched for git_hosts beyond the greps above (no match in `src tests integration-gateway docs`).

**Other touched code**: none beyond the files named above.

### Decisions Already in the Code

- Git hosts are fed per session from settings, not from repository URLs: `service.py:337`, docstring `git_integrations.py:15-25`. Alternative: derive from `configuration.repositories` URLs. Reason: "Repository auth comes from the session's git integration, not the URL" (`start_setup.py:19-21`). Stored settings → read direction at start.
- Dedupe and sort of hosts are done in `start_egress` (`egress.py:104`), not in the feeder (feeder test `test_session_git_hosts.py:247` expects duplicates returned).
- ssh refusal is an incidental result of a general userinfo rule (any `@` in authority or before the first `/`), not an ssh rule: `codeminion_repository_entry.py:55-61`. Message is deliberately generic and never echoes the value because a URL may hold a secret (`:17-19`, `start_setup.py:18`). That convention (message names index and field only) is the one the new ssh message must follow.
- Session-start contract differs from CodeMinion-config contract by `strict` (`:21-22`): non-strict keeps scp-without-user and any scheme; strict is http(s) only.
- Feeder performs the prefix-conflict 422 as a side effect (see above); recorded in `start()` docstring but not as a standalone decision.
- Vendoring convention: sync script run against the runtime `contract/` dir; PIN has no tests on the SHA other than `test_event_kinds_alignment.py:75`.

### Task Statements Checked Against the Code

- "Stop sending interceptor.git_hosts in `start_egress` and callers": holds; sole non-test caller is `service.py:474` via `_start_payload`.
- "Remove the git integration feeder ... if nothing else uses it": holds for `session_git_hosts` and `PHASES` (only `service.py:93,337`). It keeps in place one shared effect: `check_resolved_prefixes` call at `git_integrations.py:104` yields the start-time 422 for two settings at one gateway address / under an `allow` row host; `check_resolved_prefixes` itself is also used by `assistant_settings.py:98` (save-time check).
- "commit 1013831d33 'git host feeder'": consistent with `report.local.md:8` in the 2026-12-11 task folder. The commit object itself was not looked up (no git repo at this worktree root: `git` reports not a repository).
- "ssh to any host stays refused readably" / "KEEP refusing ssh URLs (scp-style git@host:path and ssh://)": partly contradicted. Currently refused: `git@host:path`, `ssh://user@host/...`. Not refused by non-strict session start: `ssh://h/r`, `ssh://h:22/r` and scp without user `h:o/r` (accepted; test `test_start_setup.py:72` asserts the last as ACCEPTED). The refusal is not readable: message is `url is not allowed`, no mention of ssh. "not through any host list": holds, refusal uses no host list (only docstring text names `interceptor.git_hosts`).
- "the message says ssh is not supported and the https address should be used": no such message exists; tests assert the exact string `repository 0: url is not allowed` at `test_start_setup.py:97-98` and `test_codeminion_config.py:168,186`.
- "only contract.py, index.json, schemas/ are vendored": holds (`codeminions_contract_sync.py` `TOP_LEVEL_FILES`, `SCHEMAS_DIR`).
- "PIN file moves to that commit with matching sha256 lines": at `ccc10d6` only the e4 schema (and README, unvendored) differs from the current pin, so only `commit` and the e4 hash line change.
- "update integration-gateway/contract/README.md ... that mention git_hosts": contradicted in the narrow sense, that file has no `git_hosts` mention (only the E4 re-pin sentence at `:70-71`).
- "docs/tests that mention git_hosts": tests listed in Existing Implementations; docs only in earlier task folders (historical records).
- Branch `main` ... "scripts/check_ruff_changed.py --base origin/main": script exists (`scripts/check_ruff_changed.py`); not run.

### Consumers of Changed Contracts

- E4 `interceptor.git_hosts` (vendored schema, `required`): producers `egress.py:104`; validators in `host.check` at `_start_payload`; tests `test_egress.py:43,59`, `test_service_start.py:212`, `docs/.../dynamic-tests.local/test_verify.py:170-173` (historical, calls `start_egress(git_hosts=...)`; not part of test run paths). After re-vendoring, a payload that still has `git_hosts` is not rejected by the schema unless `additionalProperties:false` applies; the new `interceptor` object text shows none, so unverified from the diff alone (check `ccc10d6` full file: not read past line 44).
- `start_egress` / `egress_from_config` signatures: callers `service.py:474`, tests above (`start_egress(gateway, llm)` at `test_egress.py:116` already two-argument).
- `_start_payload(configuration, git_hosts, model, instructions, plugins)`: positional call at `service.py:338-340`; other tests calling `_start_payload` were not found by name in `tests` (grep for `_start_payload` was not run separately; the `git_hosts` greps found none).
- `check_repository_entry` message string: asserted in `test_start_setup.py`, `test_codeminion_config.py`, and returned to clients via `InvalidStartSetup` (`errors.py:48`, mapped in `codeminions_chat/http_errors.py:34`); the CodeMinion config path (`codeminion_config.py:81`) shares the function, so a message change there reaches config validation too.
- PIN SHA literal: `test_event_kinds_alignment.py:75` only.

### Architecture and Layers Affected

Service layer (`codemie/service/codeminions/sessions`: `service.py`, `egress.py`, `git_integrations.py`, `start_setup.py`), core validator (`codemie/core/codeminion_repository_entry.py`), vendored client contract (`codemie/clients/codeminions_contract`), `scripts/`, tests, docs.

### Integration Points

Runtime contract via vendoring; `IntegrationResolver` and `gateway_served` (feeder only); `host.check` contract validation at session start; `InvalidStartSetup` to HTTP mapping.

### Patterns and Conventions

Messages name position and field only. Module docstrings carry ticket ids (EPMCDME-NNNNN). Commits: `EPMCDME-18543:` prefix.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/` exists (listed by `AGENTS.md`); none covers git_hosts (no match in greps). `AGENTS.md` says tests/git only on request; here the task requests both.

### Architectural Decisions
Earlier task folders (2026-12-11 transparent-egress-backend `spec.md:23` B1/B6) recorded git hosts as an intended input of B6. Superseded by the 2026-12-14 decision in `requirements.local.md`.

### Derived Conventions
Dated change-log entries in `integration-gateway/contract/README.md`.

---

## 4. Testing Landscape

### Existing Coverage
Listed under Purposes A to C. Framework pytest via poetry. Feeder DB test (`test_session_git_hosts_db.py`) needs a real SQL engine (Postgres failures are to be ignored per requirements).

### Testing Framework and Patterns
`monkeypatch` by dotted path to `...sessions.service.session_git_hosts`; `contract_module.load(current()).validate_settings`; parametrized ACCEPTED/REFUSED lists in `test_start_setup.py`; `tests/codemie/service/codeminions/conftest.py` supplies `GATEWAY_BASE`, `LLM_BASE`.

### Coverage Gaps
No test of `ssh://` (with or without user) at session start; no test of an ssh-specific message.

---

## 5. Configuration and Environment

### Environment Variables
`CODEMINIONS_GATEWAY_BASE_URL`, `CODEMINIONS_LLM_BASE_URL` (read by `egress_from_config`). No git-host config.

### Configuration Files
None relevant. `.env` not read.

### Feature Flags and Deployment Concerns
None found.

---

## 6. Risk Indicators

- Speculative: removing the feeder drops the start-time `check_resolved_prefixes` 422 (`git_integrations.py:104`); the save-time check in `assistant_settings.py:98` remains. See Task Statements.
- `test_session_git_hosts.py` also holds `check_gateway_prefixes`/prefix-conflict tests of shared code (CR-001); deleting the file wholesale would drop that coverage.
- Non-strict start accepts `ssh://h/r`, `ssh://h:22/r` and `h:o/r` today; "keep refusing ssh" is not the current behaviour for those (measured).
- Message change on `check_repository_entry` reaches the CodeMinion-config path and three test files asserting `url is not allowed`.
- Vendored e4 schema loses `git_hosts`; any leftover producer (`egress.py:104`) or test dict fails `validate_settings` only if `required`/`additionalProperties` forbid it (see Consumers).
- `test_sync_reproduces_vendored_files` re-syncs from the vendored folder itself, so it stays green only if PIN and files are produced together by the script from the runtime `contract/` dir.
- Historical task folders (incl. `dynamic-tests.local/test_verify.py`) still name `git_hosts`; the runtime repo marked its own with a note (commit 0edef9e).
- Worktree has no git repository (`Is a git repository: false`); commit 1013831d33 and `origin/main` diff could not be inspected here.

---

## 7. Summary for Complexity Assessment

The change touches the sessions service layer (`service.py`, `egress.py`, `git_integrations.py` deletion, `start_setup.py`), the shared repository-URL validator in `core`, the vendored contract (one schema file and PIN) and about six test files. The git-host path is small and isolated: one module, one call site in `start()`, one parameter in `_start_payload`, `egress_from_config` and `start_egress`. Re-vendoring is mechanical: only the E4 schema differs between `7c0188f` and `ccc10d6` among vendored files.

The only non-mechanical area is the ssh refusal. The current code refuses ssh incidentally through a userinfo check with a generic message; `ssh://` without a user and scp without a user are accepted at session start, and the message does not mention ssh. The validator is shared with the CodeMinion config path and its message is asserted in three test files.

Test coverage of the touched code is good (feeder, egress, start, start_setup, PIN); gaps are ssh:// cases and an ssh-specific message. One behaviour rides on the feeder: the start-time prefix-conflict 422.

---

## 8. External References

The task names the runtime repo `/Users/yanaasadchaya/orca/workspaces/epmcdme-18543-transparent-egress--the-agent-reaches-the-network-at-real-addresses/codeminions-runtime` at `ccc10d6166446e56878c5606b1f5974268614703`: resolved, commit present, working tree clean for `contract/` (`git status --short contract` empty). Facts: sources to vendor live in its `contract/` dir (`contract.py`, `index.json`, `schemas/v1/*`); vs `7c0188f` only `contract/schemas/v1/e4-settings.schema.json` (and `contract/README.md`, not vendored) changed; at `ccc10d6` `interceptor.required = ["gateway_host","llm_host"]` and the `git_hosts` property is gone. The runtime HEAD is `805097f`, later than `ccc10d6`; the sync script uses `git rev-parse HEAD`, so syncing from the current checkout would pin `805097f`, not `ccc10d6`, unless the checkout is moved to `ccc10d6` first (design question for spec/plan; the `contract/` content at HEAD vs `ccc10d6` was not diffed).
