# QA Gate Report — scheduler-integration-ownership

**Branch**: EPMCDME-16243_scheduler-integration-ownership
**Runner**: poetry (gates from `.ai-run/guides/quality-gates.md`)
**HEAD**: 9a2645201
**Status**: PASSED

## Gates

| Gate | Status | Command | Notes |
|------|--------|---------|-------|
| lint | PASS | `make ruff` | format: 2929 files unchanged; ruff check clean; no files modified |
| build | PASS | `make build` | codemie-0.8.0 sdist + wheel built |
| license | PASS | `make license-check` | 2631 files checked, 0 missing headers |
| secret scan | PASS | `make gitleaks` | First run: 1 leak in untracked `.kube/docker-desktop-config.yaml:18` (not in `origin/main...HEAD`). Re-run with `.kube/` moved aside (user-approved, restored afterwards): no leaks found |
| affected tests | PASS | `pytest` over 15 test files referencing the scheduler service, `update_index`, `_update_datasource_scheduler` | 539 passed, 0 failed |
| full tests (`make test`) | SKIPPED | n/a | AGENTS.md: run tests only on explicit request; only the affected set was run |
| test harness / sonar / coverage | SKIPPED | n/a | not requested; harness is an MR-time gate needing the docker stack |
| ui | SKIPPED | n/a | no UI surface changed (backend only) |

## Initial secret-scan failure (resolved)

```
Finding:     -----BEGIN OPENSSH/RSA PRIVATE KEY----- (redacted)
File:        /workspace/.kube/docker-desktop-config.yaml
Line:        18
Fingerprint: /workspace/.kube/docker-desktop-config.yaml:private-key:18
WRN leaks found: 1
```

`make gitleaks` scans the whole working tree, so it picked up the untracked `.kube/` directory that predates this task. Nothing under `.kube/` is committed on this branch. Re-run without it was clean. Keep `.kube/` out of any commit (do not `git add .`).

## Drift signal

no
