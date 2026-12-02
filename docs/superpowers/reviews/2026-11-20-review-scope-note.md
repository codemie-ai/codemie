# Code review scope note — EPMCDME-17242_backend (2026-11-20)

Two final-round reviews exist for this branch. They cover different file sets, so neither verdict stands in for the other. Both folders are kept as produced; no verdict file was edited.

| Run | Scope (branch vs `main`, path-filtered) | Spec | Verdict |
|---|---|---|---|
| `2026-11-20-branch-review-3/` | MCP (`service/mcp/`), usage attribution (`service/usage_attribution/`), `rest_api/security/idp_sync_access.py`, `service/agent_workspace_service.py` — 7 files, 829 lines | `specs/2026-11-18-hosted-usage-insights-split-design.md` | request-changes, confidence low, 1 finding (CR-001) |
| `2026-11-20-branch-review-4/` | Hosted-usage files — 38 files, 4029 lines | `specs/2026-11-18-hosted-usage-insights-split-design.md` | approve, confidence medium, 0 findings |
| `2026-11-20-branch-review-5/` | Hosted-usage source paths after the rebase onto main and the migration re-chain — 18 files, 1872 lines | `specs/2026-11-18-hosted-usage-insights-split-design.md` | approve, confidence medium, 0 findings (full profile, 4/4 lenses and standards ran) |

## Why review-3 requested changes

CR-001 reports that the spec has 14 criteria unmet by the path-filtered diff ("wrong diff/spec pairing or missing work"). The spec describes the hosted-usage feature, but review-3 scoped files that implement other work (MCP artifact publishing, usage-attribution classification, IdP sync guard, workspace file access). Those files cannot satisfy hosted-usage criteria, so the finding is a spec/diff mismatch, not a code defect. The security, code-quality and commit-format standards checks passed in that run, and no code-level finding was raised.

This is the author's reading. The review itself did not state that the mismatch is the only cause, so a re-review of these files against a matching spec is still open.

## Not yet reviewed with a matching spec

The files in review-3 have not been reviewed against an acceptance document that describes them. Until that is done, they have no approve verdict.

## Other open item

review-4 notes the OpenAPI baseline row is pending (Stage 7).

## Review history for EPMCDME-17242 (all verdict files are kept unedited)

| Review | Decision | Confidence | Findings |
|---|---|---|---|
| `tasks/2026-11-16-implement-the-back-end-part-of-jira-epmcdme-17242/` | approve | low | 3 |
| `reviews/2026-11-18-hosted-usage-mr4880-notes/` (review-3) | request-changes | low | 1 (spec/diff mismatch, see above) |
| `reviews/2026-11-20-branch-review-4/` | approve | medium | 0 |
| `reviews/2026-11-20-branch-review-5/` | approve | medium | 0 |

The two most recent reviews of the hosted-usage code, review-4 and review-5, ran against the matching spec and both recommend approve. Review-5 ran after the rebase onto main and the migration re-chain, with the full profile and all four lenses and the standards audit. It also checked the "unbounded terms size" claim and found it refuted: `HostedUsageHandler.ranked` caps the size at `BUCKET_SELECTOR_FETCH_SIZE`.

The request-changes verdict in review-3 is left as written. The most recent verdict is review-5 (approve).
