# Backend: workflow export keeps engine settings — Story

**Date**: 2026-10-26
**Status**: Approved (re-approved 2026-11-20 after the scope change)
**Ticket**: EPMCDME-16402 (Sub-task of EPMCDME-15799) — https://jiraeu.epam.com/browse/EPMCDME-16402

---

## Context

- Exporting a workflow to an infrastructure-as-code document converts the stored workflow configuration into a fixed set of fields.
- Only four top-level settings are kept (summarization switch, the two summarization limits, the iteration output limit); the converter keeps a fixed field list for states and next states.
- Maximum concurrency, the workflow-wide retry policy, the recursion limit, verbose, type, pool configuration and the nesting limit are dropped silently, as are keep history and override task on next states.
- Applying such an export back to the platform therefore resets those settings to defaults, without any warning.
- The export document is validated by the IaC tool, which rejects fields it does not know.
- The export's shape check came from a vendored copy of the `codemie-cdk` envelope schema. That copy is a second source of truth beside the platform, and it can drift from the entity models the platform stores.

---

## Complexity

**Size**: S (12/36) · **Recommended flow**: sdlc-light

Extends the existing export field lists (close precedent). Care points: unset values must stay omitted, editor layout data must stay excluded, and the SDK envelope rejects unknown fields, so release ordering with the SDK matters.

---

## Story

**As a** platform engineer who exports workflows to documents and applies them again, **I want** the export to keep every authored workflow setting and to be checked against the platform's own export models, **so that** an export followed by an apply gives back the same workflow, and the export has no dependency on `codemie-cdk`.

---

## Background

A workflow with a concurrency limit of 20 exports without it, and the next apply runs it at the default. The loss is silent, so nobody notices until the behavior differs. Export must be a faithful copy of everything an author can set.

---

## Acceptance Criteria

- [ ] Given a stored workflow with maximum concurrency, a workflow-wide retry policy, a recursion limit, verbose, type, pool configuration or a nesting limit set, when it is exported, then the document carries each set value.
- [ ] Given a stored workflow whose next states set keep history or override task, when it is exported, then the document carries them.
- [ ] Given an exported document, when it is rendered back to the stored form, then the result equals the original settings (round trip).
- [ ] Given a stored workflow that sets none of these settings, when it is exported, then the document is unchanged from today's.
- [ ] Given an export spec with an unknown field, when it is validated, then validation fails (the repo's own spec models forbid extra fields).
- [ ] Given the repository, when its tests run, then no test or code path imports the `codemie-cdk` envelope schema.
- [ ] _(negative)_ Given editor layout data in the stored workflow (meta states, orphaned states, meta iterator ids), when it is exported, then it is still left out.

---

## Out of Scope

- The SDK and IaC changes that read these fields (separate sub-tasks; the cdk-side work is EPMCDME-16404).
- Platform-managed fields (Bedrock data, schema URL, meta configuration).
- Export of any other kind of entity.

---

## Decisions

- D1: The IaC tool rejects unknown fields, so an export with the new fields cannot be read by an IaC version that predates the SDK change. Should the export include them only after the SDK sub-task ships, or is a coordinated release enough? → The export includes the fields before and independently of the SDK sub-task. — user

---

## Open Questions

- None
