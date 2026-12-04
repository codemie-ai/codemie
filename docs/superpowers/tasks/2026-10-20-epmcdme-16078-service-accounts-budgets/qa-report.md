# QA Gate Report — epmcdme-16078-service-accounts-budgets

**Branch**: EPMCDME-16078_service-accounts-budgets
**Runner**: poetry (gates from `.ai-run/guides/quality-gates.md`)
**Merge base**: a3b3e5cac
**Status**: BLOCKED (2 gates red; neither is caused by this change)

## Gates

| Gate | Status | Duration | Command | Notes |
|------|--------|----------|---------|-------|
| lint | PASS | 2s | `make ruff` | All checks passed |
| license | PASS | 2s | `make license-check` | 2599 files, 0 missing headers |
| build | PASS | 4s | `make build` | sdist and wheel built |
| secret scan | FAIL | 79s | `make gitleaks` | 1 `private-key` hit in untracked `.kube/docker-desktop-config.yaml:18` (local kubeconfig, not part of the diff). Scan of the branch commits only (`gitleaks git --log-opts a3b3e5cac..HEAD`, same image and `.gitleaks.toml`): no leaks |
| tests | FAIL | 216s | `make test` | 64 failed, 1 error, 20781 passed, 198 skipped. None in user-management code. The same 64 failures reproduce on base commit a3b3e5cac (files: `tests/enterprise/mcp_auth/*`, `cli_analytics/postgres/test_reader_live_dispatches.py`, `service/oauth/adapters/test_provider_adapters.py`, `service/mcp/test_toolkit_service_auth_resolver.py`, `service/test_workspace_script_bridge.py`, `service/security/test_logout_token_cleanup_mock_tms.py`, `rest_api/router_guards/test_openapi_snapshot.py`) |
| ui | SKIPPED | — | n/a | no UI surface changed |

## Change-scoped tests (all green)

`tests/codemie/service/user`, `tests/codemie/rest_api/routers/test_user_management_router_authorization.py`, `..._auditor.py`: all pass except `test_authentication_service.py::TestLoadUserForAuth::test_load_user_for_auth_found`, which also fails on the clean tree (it passed in the full run, so it is order/environment dependent).

## Failure detail

- gitleaks: finding is in a local, untracked file outside the change. Remove or ignore `.kube/` to get a green working-tree scan.
- tests: pre-existing failures on `main`-derived base; not introduced here. `make test-harness` was not run (needs docker stack and fixtures; required only for the MR description).

## Drift signal

no
