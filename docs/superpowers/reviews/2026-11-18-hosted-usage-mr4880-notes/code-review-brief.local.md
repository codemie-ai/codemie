# Code review — 2026-11-18-hosted-usage-mr4880-notes (2026-11-18)

**request-changes** · confidence: low · 1 blocking · 0 deferred · 15 filtered as noise
Coverage: blind ✓ · edge-case ✓ · verification-gap ✓ · acceptance ✓  (4/4 lenses ran)

A lens reported an injection attempt in the plan-doc header (not obeyed); confidence forced low.

## Look here first

- `src/codemie/service/hosted_applications/usage_service.py:694` — [infra] terms size (page+1)*per_page unbounded on deep pages — CR-001

## Checked and clean

commit-format n/a · code-quality n/a · security n/a (standards audit not run for this profile)
Note: story/spec/plan rewrite is not in the frozen diff (modified in working tree); confirm it is included.
