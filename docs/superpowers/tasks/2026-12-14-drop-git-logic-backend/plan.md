# Drop git-specific logic from the E4 egress (backend) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox syntax.

**Goal:** Stop sending `interceptor.git_hosts`, delete the git-host feeder while keeping its start-time prefix-conflict 422, refuse ssh repository URLs with a readable message, and re-vendor the E4 contract.

**Architecture:** Re-vendor first (the new schema no longer requires `git_hosts` and has no `additionalProperties`, so old code still validates). Then a prefix-check helper replaces the feeder, then egress and `start()` drop the host list, then the shared validator gains the ssh rule.

**Tech Stack:** Python, pytest via `poetry run`, ruff via `scripts/check_ruff_changed.py`.

Commit per task using the repository's existing convention: subject prefixed `EPMCDME-18543:`, trailer `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>`. No push. Do not read `.env`. Postgres test failures are ignored.

## Acceptance criteria

- `start_egress` and `egress_from_config` take no git hosts; the E4 `interceptor` holds exactly `gateway_host` and `llm_host` and validates against the re-vendored schema.
- `session_git_hosts`, `_git_host`, `_GIT_PROBE`, `PHASES` and `sessions/git_integrations.py` are gone from `src` and `tests`.
- `ssh://` URLs (any user, port or none) and scp-style URLs (with or without user) are refused with `repository {i}: ssh is not supported; use the https address of the repository`, which does not contain the URL; same on the CodeMinion config path; strict mode still refuses all non-http(s).
- https URLs and other currently accepted non-strict URLs are still accepted.
- Two conflicting settings in one session still get the prefix-conflict 422 at start, before anything is built; the save-time check and the moved CR-001 tests pass.
- `PIN` line 1 is `commit <full sha of runtime HEAD d47393b>` with sync-script hashes; `test_contract_pin.py` and `test_event_kinds_alignment.py` pass.
- No `git_hosts` remains in `src`, `tests` or `integration-gateway`, except the dated re-pin entry in `integration-gateway/contract/README.md`.
- The 2026-12-11 backend task folders carry the dated 2026-12-14 note.
- The three test directories pass and `check_ruff_changed.py --base origin/main` is clean.

## Non-goals

- No ssh support or ssh-to-https rewriting.
- No change to the save-time prefix check, `gateway_refusal` or the HTTP error mapping.
- No rewrite of historical task folders beyond the dated note.
- No edit of the runtime repo; no hand edits to vendored files.
- No push.

Paths below are relative to the codemie worktree root. `RUNTIME=/Users/yanaasadchaya/orca/workspaces/epmcdme-18543-transparent-egress--the-agent-reaches-the-network-at-real-addresses/codeminions-runtime`.

## Task 1: Re-vendor the E4 contract and move the PIN

**Files:**
- Modify: `tests/codemie/service/codeminions/test_event_kinds_alignment.py:75`
- Regenerate (script only): `src/codemie/clients/codeminions_contract/PIN`, `.../schemas/v1/e4-settings.schema.json`

Test-first: yes — `test_the_pinned_runtime_defines_agent_state_and_it_is_named` fails once its literal is the new `commit <sha>` and PIN still holds `7c0188f...`.

- [ ] Get the full sha: `git -C $RUNTIME rev-parse HEAD` (must start with `d47393b`) and confirm `git -C $RUNTIME status --porcelain -- contract` is empty. If dirty or the sha differs, stop and report.
- [ ] Change the literal at `test_event_kinds_alignment.py:75` to `commit <full sha>`. Run that test; expect FAIL.
- [ ] Run `poetry run python scripts/codeminions_contract_sync.py $RUNTIME/contract src/codemie/clients/codeminions_contract`. Never hand-edit vendored files. Expected diff: PIN line 1 and the e4 schema hash plus the e4 schema only.
- [ ] Run `poetry run pytest tests/codemie/clients/codeminions_contract tests/codemie/service/codeminions/test_event_kinds_alignment.py`; expect PASS. Run `tests/codemie/service/codeminions` once more to confirm existing egress tests still pass against the new schema (extra `git_hosts` is allowed).
- [ ] Commit.

## Task 2: Prefix-check helper replacing the feeder's 422 (feeder still in place)

**Files:**
- Create: `src/codemie/service/codeminions/sessions/settings_prefixes.py`
- Create: `tests/codemie/service/codeminions/sessions/test_settings_prefixes.py`, `.../test_settings_prefixes_db.py`
- Create: `tests/codemie/service/codeminions/test_assistant_settings_gateway_prefixes.py` (CR-001 cases)

Test-first: yes — the new tests import `check_session_prefixes` from `settings_prefixes`, which does not exist yet.

- [ ] Copy from `test_session_git_hosts.py` and `test_session_git_hosts_db.py` into the new files: the conflict cases (two settings at one gateway address, one under an `allow` row host, refused settings skipped, each asserting the 422) rewritten against `check_session_prefixes(user_id, project, setting_ids) -> None`; drop all host-list assertions. Move the CR-001 `check_gateway_prefixes` save-check cases unchanged into `test_assistant_settings_gateway_prefixes.py`, carrying over any fixtures they use. The old files stay untouched this task, so every test run still passes. Run; expect the helper tests FAIL (import error).
- [ ] Create `settings_prefixes.py` with `check_session_prefixes`: port from `git_integrations.py:50-104` only the reading of setting rows and user, the ordered-id/phase logic (private constant, replacing exported `PHASES`), `IntegrationResolver` resolution, `gateway_refusal` skipping, and the final `check_resolved_prefixes(usable, ...)` call at `:104`. Omit `_git_host`, `_GIT_PROBE` and host collection. Module docstring cites EPMCDME-18543 and says it exists only for the start-time 422.
- [ ] Run the new tests; expect PASS (DB variant may need a SQL engine; Postgres failures ignored). Commit.

## Task 3: Stop sending git hosts; delete the feeder

**Files:**
- Modify: `src/codemie/service/codeminions/sessions/egress.py:90-109` (drop `git_hosts` parameter and key from `start_egress` and `egress_from_config`)
- Modify: `src/codemie/service/codeminions/sessions/service.py:93,326-340,460,465-466` (import and call `check_session_prefixes` via `asyncio.to_thread` at the same point before anything is built; drop `git_hosts` from `_start_payload`; fix docstrings)
- Modify: `src/codemie/service/codeminions/sessions/start_setup.py:19-21` (docstring no longer names `interceptor.git_hosts`)
- Delete: `src/codemie/service/codeminions/sessions/git_integrations.py`, `tests/.../sessions/test_session_git_hosts.py`, `tests/.../sessions/test_session_git_hosts_db.py`
- Test: `tests/codemie/service/codeminions/sessions/test_egress.py`, `.../test_service_start.py`

Test-first: yes — the interceptor is asserted to hold exactly `gateway_host` and `llm_host`, and a conflict test asserts the 422; both fail while `git_hosts` is still emitted and the old feeder is patched.

- [ ] `test_egress.py`: remove `"git_hosts": []` from the expected dict (`:43`, rename the test to drop "no_git_hosts_yet") and delete the deduped-sorted test (`:49-60`).
- [ ] `test_service_start.py`: replace the test at `:194-212` with one asserting `set(payload interceptor) == {"gateway_host", "llm_host"}`; add a test that a prefix conflict (helper patched via `...sessions.service.check_session_prefixes` to raise the 422) is raised before any builder runs, reusing the module's existing "nothing built" probes. Run; expect FAIL.
- [ ] Apply the source changes above, delete the feeder and its two test files, then `Grep` `src` and `tests` (`--include`/glob `*.py`) for `session_git_hosts|git_integrations|_git_host|_GIT_PROBE|git_hosts`; expect no hits in `src`, `tests`.
- [ ] Run `poetry run pytest tests/codemie/service/codeminions`; expect PASS. Commit.

## Task 4: Refuse ssh repository URLs readably

**Files:**
- Modify: `src/codemie/core/codeminion_repository_entry.py:15-23,50-82`
- Test: `tests/codemie/service/codeminions/sessions/test_start_setup.py:72,95-98`, `tests/codemie/rest_api/models/test_codeminion_config.py:154-191`

Test-first: yes — new REFUSED cases `ssh://h/r`, `ssh://h:22/r`, `ssh://git@h/r`, the moved `h:o/r` (was ACCEPTED), and the already-refused `git@h:o/r` and `u:tok@h:p` retargeted to the ssh message, fail against the current `url is not allowed` / acceptance.

- [ ] `test_start_setup.py`: add `ssh://h/r`, `ssh://h:22/r`, `ssh://git@h/r` as new REFUSED cases; move `url-scp-form-without-user` (`:72`, `h:o/r`) from ACCEPTED to REFUSED; retarget the existing `url-scp-form-intended` (`git@host:org/repo`) and `url-scp-form-token` (`u:tok@host:path`, already REFUSED) at `:95-98` to expect `repository 0: ssh is not supported; use the https address of the repository`; reword the stale INTENDED comment at `:95-96` (it cites git-integration auth) to "ssh is not supported". Assert the message does not contain the URL. The existing `url-backslash-userinfo` fixture `https:\\u:tok@h/r` is not ssh and keeps `repository 0: url is not allowed`. Keep https accepted cases.
- [ ] `test_codeminion_config.py:154-191`: update the assertions on the old text for ssh inputs (`:159` strict `host:org/r`, `:166-168` `git@host:org/r`, and the parametrized ones at `:178,186` only where the input is ssh); the `https:\\u:tok@h/r` case at `:177` keeps `url is not allowed`; strict mode still refuses non-http(s) such as `ftp://h/r` with `url is not allowed`. Run; expect FAIL.
- [ ] Add to `codeminion_repository_entry.py` and call it in `check_repository_entry` after the name check and before `_url_ok`, in both modes, so `git@h:o/r` and `u:tok@h:p` get the ssh message rather than the userinfo one. The scp rule mirrors the validator's own scp-like branch (`:60`, no `://`, judged on the part before the first `/`), but a prefix that looks like an http(s) scheme (`https:\\...`, `http:...`, case-insensitive) is not scp-style and falls through to `_url_ok`:

```python
_SSH_MESSAGE = "ssh is not supported; use the https address of the repository"


def _is_ssh(value: Any) -> bool:
    if not _text(value):
        return False
    if "://" in value:
        return value.lower().startswith("ssh://")
    head = value.split("/", 1)[0]
    if ":" not in head:
        return False
    return head.split(":", 1)[0].lower() not in ("http", "https")
```

  In `check_repository_entry`: `if _is_ssh(entry.get("url")): return f"repository {index}: {_SSH_MESSAGE}"`. Update the module docstring (`:21-23`): scp-like URLs are now refused. The message names the index only.
- [ ] Run `poetry run pytest tests/codemie/service/codeminions tests/codemie/rest_api/models/test_codeminion_config.py`; expect PASS. Commit.

## Task 5: README dated entry for the E4 re-pin

**Files:**
- Modify: `integration-gateway/contract/README.md` (change-log entry near `:70-71`)

Test-first: no — documentation only.

- [ ] Add a dated `2026-12-14` entry in the existing change-log style: the vendored E4 schema is re-pinned to runtime `d47393b` (contract identical to `ccc10d6`), `interceptor.git_hosts` is removed, ssh is unsupported and refused at session start. This is the only permitted `git_hosts` mention under `integration-gateway`. Commit.

## Task 6: Historical-notes in the 2026-12-11 task folders

**Files:**
- Modify (on disk, untracked, no commit): human-read files under `docs/superpowers/tasks/2026-12-11-transparent-egress-backend/` and `docs/superpowers/tasks/2026-12-11-acceptance-fixes-backend/` that name `git_hosts`

Test-first: no — documentation only.

- [ ] `Grep` each folder for `git_hosts` (files-with-matches). For each spec, plan, report, requirements and analysis markdown hit, insert at the top the line `> 2026-12-14: AC5/git_hosts dropped by decision (E4 interceptor keeps gateway_host and llm_host; ssh is not supported).` Skip logs, JSON, diffs, `evidence.local/`, and `dynamic-tests.local/` code. Change nothing else. No commit.

## Task 7: Final gates

**Files:** none

Test-first: no — verification only.

- [ ] `poetry run pytest tests/codemie/service/codeminions tests/codemie/clients/codeminions_contract tests/codemie/service/integration_gateway`; expect PASS apart from Postgres failures.
- [ ] `poetry run python scripts/check_ruff_changed.py --base origin/main`; expect clean. Fix findings and commit.
- [ ] `Grep` `git_hosts` in `src`, `tests`, `integration-gateway` using `--glob '*.{py,md,json}'`; only the Task 5 README entry may remain. Confirm `PIN` line 1 equals the runtime `git rev-parse HEAD`.

## Self-review notes

- negative-constraints: (1) ssh refusal uses no host list: Task 4 rule is pure string shape. (2) Message never echoes the URL: Task 4 asserts it. (3) No ssh support or rewriting: Task 4 only refuses. (4) No change to save-time check, `gateway_refusal`, HTTP mapping: Tasks 2 and 3 reuse them untouched. (5) No runtime-repo edit, no hand edits to vendored files: Task 1 uses the sync script only. (6) No push, no `.env`: header. (7) Historical folders get only a note: Task 6.
- Spec risk "scp rule aligned with validator": Task 4 `_is_ssh` mirrors the `"://"`/first-`/` split already in `_url_ok`, minus http(s)-looking prefixes.
