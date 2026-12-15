# MCP config delete: one 409 shape when a concurrent change refuses the delete — Story

**Date**: 2026-12-07
**Status**: Approved
**Architecture review**: intent, 2026-12-07, 65e5a1ea9e80
**Ticket**: EPMCDME-18261

---

## Context

- Deleting an MCP configuration (admin only) first checks how many assistants, skills and workflows use it. When any do, the refusal is a 409 whose `details` holds the three per-type counts, and the admin UI turns them into "Cannot delete: used by N assistants, N skills, N workflows".
- A second refusal exists: the database rejects the delete because a row that references the configuration appeared after the check. That 409 carries `details` as a plain sentence and no counts, so the UI cannot show them and falls back to the `message` text.
- The delete runs in one transaction and locks the configuration row, which stops new links being added meanwhile. It does not stop an existing, disabled link row from being switched to enabled; that is the realistic way to reach the second refusal.
- By the time the second refusal is raised, the transaction has rolled back and the original counts are gone. Any count has to be read again afterwards.
- The admin UI shows counts only when `details` carries numeric counts; otherwise it shows `message` and ignores `help`. Existing backend tests already reach the second refusal with stubbed counters, but only assert the status code and that nothing was deleted.

---

## Complexity

**Size**: S (12/36) · **Recommended flow**: sdlc-light

One branch of one service method, reusing the existing count registry and recount helper; the only real risk is the recount after rollback and its interplay with the stubbed counters in existing tests.

---

## Story

**As an** administrator deleting an MCP configuration, **I want** every refused delete to come back in the same shape, with the real counts when they are known and a clear retry message when another change got in the way, **so that** the screen never shows a vague or misleading error for a delete that only needs to be retried.

---

## Background

A refused delete should always tell the administrator why. Today one rare path (a concurrent change slips in between the usage check and the delete) answers in a different shape and the usage counts are lost. The administrator sees a generic message and cannot tell whether the configuration is really in use or whether the delete just needs a retry. The case was found in code review and is not reproducible on demand, so the priority is Minor.

---

## Acceptance Criteria

- [ ] AC1: Given a configuration the usage check finds in use, when the administrator deletes it, then the 409 is unchanged: counts per assistants, skills and workflows, and the existing "in use" message.
- [ ] AC2: Given the usage check finds nothing but a concurrent change makes the database refuse the delete, when the counts read afterwards show at least one asset using the configuration, then the 409 carries the same three per-type counts and the same "in use" message as AC1, and nothing is deleted.
- [ ] AC3: Given the same refusal, when the counts read afterwards are all zero, or any one type cannot be read, then the 409 still carries the three count fields, all present and all `null` (never zero, never a mix of numbers and `null`), and a message saying the configuration was modified by another request, nothing was deleted and the delete should be retried; the help text repeats the retry advice.
- [ ] AC4: Given the case in AC3, when the administrator sees the result in the MCP administration screen, then the toast shows that retry message, not "used by 0 assistants, 0 skills, 0 workflows"; no zero count is ever shown from this path, including when only some types could be read.
- [ ] AC5: Given the refusal in AC2 or AC3, when it is returned, then the configuration and every link to it are unchanged, and a repeated delete after the concurrent change settles behaves as a normal delete or a normal "in use" refusal.
- [ ] AC6: Given automated tests, when they run, then the shape of the refusal in AC2 and AC3 is asserted, including its fields and message, not only its status code.

---

## Out of Scope

- NG1: Changes to the admin UI; its existing handling already shows the retry message for empty counts.
- NG2: Reproducing the race against a live environment.
- NG3: Changing the shape of any other error of this endpoint (not found, permissions).
- NG4: Closing the race itself (making delete wait for writers that enable an existing link row). Described as a possible follow-up in a Jira comment.

---

## Decisions

- D1: Should the refusal after a concurrent change always use the count shape? → Yes, always the same shape — user
- D2: How are counts obtained when the original ones are lost? → Read again after the failed delete; if that read gives all zero or fails, the counts are empty — user
- D3: What does the administrator see when no count is available? → A message about concurrent modification and a retry request, in `message` because the UI ignores `help` when a message exists — user (wording proposed by PO, to be confirmed)
- D4: Status code of that refusal → stays 409, a conflict where nothing was deleted — proposed by PO: it is still a conflict with a concurrent change, and clients already handle 409 on this endpoint (source: current endpoint behaviour)
- D6: Should this story also close the race by locking the link rows? → No. The story stays on the 409 shape and message; the race stays rare and ends in a clean retry. The possible lock fix is described as a follow-up in a Jira comment — user
- D5: What if the recount is only partly readable? → If every type was read and any count is non-zero, AC2 applies; otherwise (any type unreadable, or all zero) all three fields are `null` with the retry message, because the screen shows every numeric field it gets and would otherwise print a misleading "0" — proposed by PO: architecture review (AR-1)

---

## Open Questions

- None
