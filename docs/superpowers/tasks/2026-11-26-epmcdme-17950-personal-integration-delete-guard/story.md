# A Project Admin can delete another member's personal integration — Story

**Date**: 2026-11-26
**Status**: Approved
**Architecture review**: intent, 2026-11-26, 879a26d082da
**Ticket**: EPMCDME-17950

---

## Context

- The project-level integration delete endpoint (`DELETE /v1/settings/project/{id}`) authorizes only by the project of the stored row: platform admins, maintainers and the Project Admin of that project pass. It does not look at whether the row is a personal integration or who owns it.
- Personal integrations are stored under a project too, so a Project Admin of that project can delete a member's personal integration, with its credentials, if they know its id. Validated on the local stack on 2026-11-26: the call returned success and the integration vanished from the owner's list.
- The same Project Admin cannot see those rows (project list, combined list and the Integrations page all hide them), cannot update them (update returns access denied), and cannot delete personal rows under projects they do not administer.
- The update route already refuses non-owners on personal rows (added by EPMCDME-17686 for personal-to-project conversion). Delete is the remaining route without that rule.
- The user-level delete route is owner-only, so only the project-level route has the gap.
- After this repair the two project-level routes follow different rules on purpose: update is owner-only, while delete is owner, platform admin or maintainer (D1). A platform admin's delete of another user's personal integration is expected behavior, not a violation.

---

## Complexity

**Size**: S (14/36) · **Recommended flow**: sdlc-light

Small change surface (one route, one new check), but security-sensitive: the closest existing guard has no admin/maintainer bypass and must run before the destructive cleanup, and the delete route has no tests for these role and row-type variants yet.

---

## Story

**As a** member who keeps a personal integration in a shared project, **I want** only me (or a platform admin or maintainer) to be able to delete it **so that** a Project Admin of that project cannot destroy my credentials.

---

## Background

A personal integration belongs to one user, yet the project-level delete treats it like a project integration. Project Admins are meant to manage the project's shared integrations, not the private ones of its members, and the rest of the platform already enforces that (they cannot list or update them). This task closes the last route. It belongs to the pre-ACS repairs of EPMCDME-17676, so the access-control parity checks record the intended rule and not the defect.

---

## Acceptance Criteria

- [ ] AC1: Given a personal integration owned by user U under project A, when U deletes it through the project-level delete, then it is removed as today.
- [ ] AC2: Given a personal integration owned by user U under project A, when a platform admin or maintainer deletes it through the project-level delete, then it is removed as today.
- [ ] AC3: Given a project integration under project A, when the Project Admin of A deletes it, then it is removed as today.
- [ ] AC4: Given a personal integration owned by user U under project A, when a different user who is Project Admin of A (and not a platform admin or maintainer) deletes it through the project-level delete, then the request is refused with 403 "Access denied" (details naming the action "delete", same shape as the refusal of an update), the integration still exists, and none of its related data (linked entities, stored tokens) is removed.
- [ ] AC5: Given a personal integration with no recorded owner, or with no recorded type, under project A, when a Project Admin of A (not a platform admin or maintainer) who is not its recorded owner deletes it, then the request is refused and the integration still exists. A row with no recorded owner has no owner, so every such Project Admin is refused. A row with no recorded type is treated as personal, so its recorded owner may still delete it (AC1).
- [ ] AC6: Given an integration under project B, when a Project Admin of A (not an admin of B) deletes it, then the request is refused as today.
- [ ] AC7: Given the repaired behavior, when the exploit from the validation is repeated (Project Admin of A deletes a member's personal integration in A by id), then the integration is not deleted.
- [ ] AC8: Given the refused delete of a personal integration, when the refusal is returned, then the response has the same shape as the refusal of an update of a personal integration (403, message "Access denied", details naming the action "delete") and does not reveal the owner.
- [ ] AC9: Given the repair, then an automated regression test fails on the previous behavior (a Project Admin deleting another user's personal integration) and passes on the repaired code.

---

## Out of Scope

- NG1: The stale credentials cache when someone other than the owner deletes a personal LiteLLM integration. The cache is cleared under the caller's id, not the owner's. This exists on `main` today and is not an authorization gap; it is tracked separately.
- NG2: Any change to update, create, list or user-level delete behavior of integrations.
- NG3: Making personal integrations visible to Project Admins, or giving Project Admins a way to remove them.
- NG4: Any other defect of EPMCDME-17676 and any ACS code.

---

## Decisions

- D1: Should platform admins and maintainers still be able to delete another user's personal integration through the project-level delete? → Yes: owner, platform admins and maintainers may; Project Admins who are not also admins or maintainers may not — user
- D2: Should the stale credentials cache after a non-owner deletion be fixed in this task? → No; it already exists on `main` and is not an authorization gap, and this epic changes authorization gaps only — user
- D3: What does a refused delete return? → 403 "Access denied" with details naming the action "delete", the same shape as a refused update of a personal integration (the user-level delete returns 401, which a client may read as an expired session) — proposed by PO: architecture review (AR-2); update already refuses non-owners this way (EPMCDME-17686)
- D4: How is a personal integration with no recorded owner, or no recorded type, handled? → Treated as personal, same as the update route. With no recorded owner, nobody owns it, so only platform admins and maintainers may delete it. With no recorded type, the recorded owner may still delete it (as AC1 and the user-level delete allow); every other Project Admin is refused, and platform admins and maintainers may delete it — proposed by PO: architecture review (AR-1); a missing owner or type cannot be used to bypass the rule
- D5: Does the owner check apply before any related data is removed? → Yes; a refused delete changes nothing — proposed by PO: the update route checks before it changes anything, and a refused delete that still removed linked entities would be a partial deletion

---

## Open Questions

- None
