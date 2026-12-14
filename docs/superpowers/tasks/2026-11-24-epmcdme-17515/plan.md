# Standalone image config (EPMCDME-17515) Implementation Plan

**Goal:** Stop the standalone entrypoint writing two removed UI flags, and make the standalone example env disable email verification.

**Architecture:** Deployment files only: `standalone/docker/entrypoint.sh` and `standalone/.env.standalone.example`. Contract tests extend the existing pytest file. Commit per task using the repository's existing convention. No push, no MR, no commit of unrelated files: leave `.ai-run/sdlc-factory/doctor.json` untouched and stage only the three intended files by explicit path.

## Acceptance criteria

- AC1: `config.js` generator no longer lists `VITE_ENABLE_USER_MANAGEMENT` or `VITE_IDP_PROVIDER`.
- AC2: On the standalone image with no mail server configured, Sign Up followed by Sign In works. Needs the runtime check in "Verification"; the example env file alone does not satisfy it.
- AC3: `.env.standalone.example` contains `EMAIL_VERIFICATION_ENABLED=false` with a comment.
- AC4: All other entrypoint keys, values and the unprefixed-fallback logic are unchanged.

## Task 1 — Entrypoint drops the two removed keys

**Files:** modify `standalone/docker/entrypoint.sh:70,72`; test `tests/codemie/standalone/test_standalone_compose_contract.py`.

Test-first: yes — a test parses the `defaults = {...}` dict from the heredoc (lines 60-74) with a regex/`ast.literal_eval`, and asserts the two keys are absent; it fails now because both are present.

- [ ] Add to the contract test file (reusing `STANDALONE_DIR`) a test that extracts the dict and asserts the two keys are absent. Add a second test that asserts the remaining 11 keys equal this mapping exactly: `VITE_API_URL=/api`, `VITE_ENV=local`, `VITE_APP_VERSION=""`, `VITE_BANNER_MESSAGE=""`, `VITE_BANNER_LINK_LABEL=""`, `VITE_BANNER_LINK_ROUTE=""`, `VITE_CAN_SWITCH_DESIGN=""`, `VITE_SHOW_ALL_PROJECTS=false`, `VITE_IS_EXTERNAL_LOGIN=false`, `VITE_ENABLE_BUDGET_MANAGEMENT=false`, `VITE_MCP_AUTH_ORIGIN=http://localhost:8080`. Also assert the `fallback = key[len("VITE_"):]` line is still present. Run it and confirm the removal test fails.
- [ ] Delete the `VITE_ENABLE_USER_MANAGEMENT` and `VITE_IDP_PROVIDER` lines from the dict in `entrypoint.sh`. Leave everything else byte-identical, including column alignment.
- [ ] Run the new tests (pass) and `bash -n standalone/docker/entrypoint.sh`. Also `ast.parse` the extracted heredoc body inside the test.

## Task 2 — Example env disables email verification

**Files:** modify `standalone/.env.standalone.example` (near `ENABLE_USER_MANAGEMENT`, line 11); test same contract file.

Test-first: yes — a test reads the example and asserts a line `EMAIL_VERIFICATION_ENABLED=false` exists, uncommented and exactly once; it fails now because the key is absent.

- [ ] Add the test. Also assert `ENABLE_USER_MANAGEMENT=true` is still present. The existing scans for removed-analytics tokens and standalone keys must still pass.
- [ ] Insert directly after the `ENABLE_USER_MANAGEMENT=true` line a comment and the setting, matching the file's comment-per-setting convention:

```
# No mail server by default: sign-up logs in immediately, without email verification
EMAIL_VERIFICATION_ENABLED=false
```

- [ ] Run `poetry run pytest tests/codemie/standalone/test_standalone_compose_contract.py` and confirm every test passes. Confirm with `git diff --stat` that only the three intended files changed.

## Verification

Two separate checks. Report each on its own line; never merge them into one "verified".

### A. File-level check (always run; covers AC1, AC3, AC4)

Evidence: the contract tests pass; `standalone/.env.standalone.example` contains `EMAIL_VERIFICATION_ENABLED=false`; `entrypoint.sh` no longer lists `VITE_ENABLE_USER_MANAGEMENT` or `VITE_IDP_PROVIDER`. This proves the files are right. It proves nothing about runtime behaviour, so it must not be used to mark AC2 passed.

### B. Runtime check (AC2; opt-in, report the result, never assume it)

Goal: Sign Up then Sign In on the standalone image with no mail server configured. Run only after the user opts in. Mark AC2 `PASSED` only on observed success; otherwise `UNVERIFIED` with the explicit blocker (not run / opt-in not given / conflict / image unavailable / sign-in failed).

`standalone/docker-compose.standalone.yml` pins `container_name: codemie` and `postgres`, and publishes host ports 8080 and 5432, so a project name alone is not isolation. Required safeguards:

1. **Conflict preflight (read-only)**: `docker ps -a --format '{{.Names}} {{.Ports}}'`, `docker volume ls`, and a host listener check for the ports in step 2. Record what exists. Do not modify anything.
2. **Isolated copy outside the repo**: copy the compose file and an env file derived from `.env.standalone.example` into a fresh temp directory. In the copy, remove both `container_name:` lines, remap host ports to free, non-conflicting ones (for example 18080 and 15432), and keep volumes project-scoped. Run with `docker compose -p codemie-verify-17515 -f <copy> --env-file <copy-env> up -d`. Leave `MAIL`/SMTP settings unset and the example's `EMAIL_VERIFICATION_ENABLED=false` as is. `ENABLE_USER_MANAGEMENT=true` stays.
3. **Hard stop**: if a container name, port, volume or project name conflict cannot be avoided, or the image cannot be pulled or built without touching existing resources, do not proceed. Report AC2 `UNVERIFIED — blocker: <conflict>`.
4. **Exercise**: open the remapped UI, Sign Up with a throwaway user, confirm no verification email is required, Sign In with it. Capture the observed outcome.
5. **Cleanup scoped to this project only**: `docker compose -p codemie-verify-17515 -f <copy> down -v`. Never run `stop`, `restart`, `rm`, `down`, `prune` or `volume rm` against anything outside that project, and never run compose in the repo's `standalone/` directory under the default project name `codemie-standalone`.

The check changes no repository files: temp files live outside the repo, and nothing is committed, pushed or opened as an MR.

## Negative-constraint pass

- Preserve every other key and value, and the fallback logic: Task 1 asserts the exact 11 remaining entries and the fallback line.
- Out of scope (backend defaults, other entrypoint keys, other repos, mail server): no task touches them.
- Do not mark AC2 passed from the example env file: Verification A is file-level only; AC2 depends on B or is reported UNVERIFIED with a blocker.
- Do not disrupt the existing stack: Verification B uses an isolated project name, remapped ports, a temp-dir copy, a read-only preflight, a hard stop on conflict, and cleanup scoped to its own project.
- Runtime check is opt-in and its result is reported, not assumed: stated in B.
- No push, no MR, no unrelated files (`.ai-run/sdlc-factory/doctor.json`): stated in the header.
- negative-constraints: honored, none violated.
