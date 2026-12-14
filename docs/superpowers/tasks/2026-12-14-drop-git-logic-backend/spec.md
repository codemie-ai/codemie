# Spec: drop git-specific logic from the E4 egress (backend)

Source: `requirements.local.md` (decision 2026-12-14: ssh is not supported, E4 AC5 dropped), `technical-analysis.md`. Size L, EPMCDME-18543.

## Problem

The backend still sends `interceptor.git_hosts` to the runtime, derived by `sessions/git_integrations.py` (commit 1013831d33). The runtime no longer takes git hosts (E4 interceptor keeps `gateway_host` and `llm_host`). ssh repository URLs must stay refused, but today the refusal is incidental (a userinfo rule) and unreadable (`url is not allowed`), and `ssh://h/r` and scp without a user pass at session start. The same module also raises the start-time prefix-conflict 422 as a side effect; that behaviour stays.

## Design

1. **Egress**: `start_egress` and `egress_from_config` (`sessions/egress.py:90,104,109`) lose the `git_hosts` parameter and key. `_start_payload` (`sessions/service.py:460`) loses its `git_hosts` parameter. Docstrings at `service.py:326-330,465-466` and `start_setup.py:19-21` stop naming git hosts.
2. **Feeder reduced to a prefix check**: delete the git-host derivation: `session_git_hosts`, `_git_host`, `_GIT_PROBE` and the exported `PHASES` (consumer only `service.py:93,337`). Keep what produces the 422: reading the session's setting rows and user, resolving each id with `IntegrationResolver`, dropping refused ones with `gateway_refusal`, then `check_resolved_prefixes` (`assistant_settings.py:101`). Move it into a small helper module in `sessions/` (e.g. `settings_prefixes.py`, `check_session_prefixes(user_id, project, setting_ids) -> None`, blocking) and delete `git_integrations.py`. `start()` (`service.py:337`) calls it via `asyncio.to_thread` at the same point, before anything is built, and no longer passes a host list on. The phase order constant becomes private to the helper.
3. **ssh refusal**: `check_repository_entry` (`core/codeminion_repository_entry.py:68-82`) refuses any `ssh://` URL and any scp-style URL (no scheme, a `:` before the first `/`), with or without a user, in strict and non-strict mode. Message: `repository {i}: ssh is not supported; use the https address of the repository`. It names the index only and never echoes the value (the URL may hold a secret; convention at `:17-19`). No host list is consulted. Other refusals keep `repository {i}: url is not allowed`. Other non-strict behaviour is unchanged.
4. **Contract**: run `scripts/codeminions_contract_sync.py` against the runtime checkout's `contract/` directory at HEAD (`d47393b`, contract files byte-identical to `ccc10d6`), from a clean checkout. `PIN` line 1 must be `commit d47393b...` with the full sha from `git rev-parse HEAD` in the runtime checkout; only the e4 schema hash changes. Update the literal at `tests/codemie/service/codeminions/test_event_kinds_alignment.py:75`.
5. **Docs**: add a dated entry to `integration-gateway/contract/README.md` (change-log style, near `:70-71`) recording the E4 re-pin that removes `git_hosts` and that ssh is unsupported. Add a short note "2026-12-14: AC5/git_hosts dropped by decision" at the top of each file in `docs/superpowers/tasks/2026-12-11-transparent-egress-backend/` and `.../2026-12-11-acceptance-fixes-backend/` that names `git_hosts` and is a human-read record (spec, plan, reports, requirements, analysis; not logs, JSON, diffs or evidence). These folders are untracked, so the note is applied on disk without a commit.

## Tests

- `test_session_git_hosts_db.py` and `test_session_git_hosts.py` become tests of the prefix helper: host assertions go, the conflict cases (two settings at one gateway address, one under an `allow` row host, refused settings skipped) stay and assert the 422. CR-001 `check_gateway_prefixes` save-check cases (they test `assistant_settings`) move to an `assistant_settings` test file unchanged.
- `test_egress.py`: drop `git_hosts` from the expected dict (`:43`); delete the deduped-sorted test (`:49-60`).
- `test_service_start.py`: replace `test_start_sends_the_session_git_hosts...` (`:194-212`) with an assertion that the interceptor holds exactly `gateway_host` and `llm_host`, and add a test that a prefix conflict at start returns the 422 before anything is built; patches target the new helper.
- `test_start_setup.py`: move `url-scp-form-without-user` (`:72`) to REFUSED; REFUSED cases expect the new message; add `ssh://h/r`, `ssh://h:22/r`, `ssh://git@h/r`, `git@h:o/r`, `h:o/r`.
- `test_codeminion_config.py:154-191`: update the three assertions on the old text for ssh inputs; strict mode still refuses non-http(s) and gives the ssh message for ssh inputs.
- Run `poetry run pytest tests/codemie/service/codeminions tests/codemie/clients/codeminions_contract tests/codemie/service/integration_gateway` (Postgres failures ignored) and `scripts/check_ruff_changed.py --base origin/main`.

## Decisions

- Refuse ssh in the shared `check_repository_entry` over a start-only check: one rule, one message.
- Refuse scp-style URLs without a user too over keeping them accepted: ssh is unsupported for any host.
- ssh message names the index only over echoing the URL: the URL may carry a secret.
- Keep the start-time prefix-conflict 422 through a small helper over dropping it with the feeder: conflicting settings keep failing before anything is built.
- Move the CR-001 save-check cases to an `assistant_settings` test over leaving them in the feeder's test file: they cover shared code.
- Pin the runtime HEAD `d47393b` over `ccc10d6`: contract files are byte-identical and the sync script pins HEAD — user.
- Note the dropped AC5 on disk in the 2026-12-11 task folders over rewriting them or leaving them silent: matches runtime commit 0edef9e.

## Acceptance criteria

1. `start_egress` and `egress_from_config` take no git hosts; the E4 `interceptor` has exactly `gateway_host` and `llm_host` and validates against the re-vendored schema.
2. `session_git_hosts`, `_git_host`, `PHASES`, `_GIT_PROBE` and `git_integrations.py` are gone; no reference remains in `src` or `tests`.
3. `ssh://` URLs (any user, port or none) and scp-style URLs (with or without user) are refused at session start with the readable ssh message, which does not contain the URL.
4. The same refusal applies on the CodeMinion config path; strict mode still refuses all non-http(s) URLs.
5. https URLs and other currently accepted non-strict URLs are still accepted.
6. Two conflicting settings in one session still get the prefix-conflict 422 at start, before anything is built; the save-time check still works and the moved CR-001 tests pass.
7. `PIN` line 1 is `commit d47393b...` (full sha from `git rev-parse HEAD` in the runtime checkout) with sync-script hashes; `test_contract_pin.py` and `test_event_kinds_alignment.py` pass.
8. No `git_hosts` remains in `src`, `tests` or `integration-gateway`, except the dated re-pin entry in `integration-gateway/contract/README.md`.
9. The 2026-12-11 backend task folders carry the dated 2026-12-14 note in the files named in Design 5.
10. The three test directories pass (Postgres excepted) and `check_ruff_changed.py --base origin/main` is clean.

## Non-goals

- No ssh support or ssh-to-https rewriting.
- No change to the save-time prefix check, `gateway_refusal` or the HTTP error mapping.
- No rewrite of the historical task folders beyond the dated note.
- No edit of the runtime repo; no hand edits to vendored files.
- No push.

## Risks

- The sync script refuses a dirty runtime `contract/`; the checkout must be clean at `d47393b`.
- The scp-style detection rule is stated in prose; the plan must align it with the validator's current scp-like detection.
