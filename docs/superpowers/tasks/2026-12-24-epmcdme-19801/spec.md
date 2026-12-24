# EPMCDME-19801: block a project rename while assets remain

## Why

Assets link to a project by its name, stored as text. A rename does not change the assets, so they stay under a name that no longer exists, and a later project with that name exposes them. The asset check used on delete also misses hosted applications and guardrails. Separately, a rename that contains `enforce_member_spend_limits` hangs: the setting is saved through a second database session that waits for the uncommitted rename.

The fix must be on `main` before the new access control system starts its synchronization.

Paths: **PS** = `src/codemie/service/project/project_service.py`, **AR** = `src/codemie/repository/application_repository.py`, **SS** = `src/codemie/service/settings/settings.py`.

**Integration** in this document means a `settings` row with `setting_type = PROJECT`. Personal (user-type) integrations are not included.

## Behaviour

**Asset check.** Rename and delete share the existing check (PS:763-787) and count query (AR:685-800). The query also counts:
- hosted applications in every lifecycle state except `purged`;
- guardrails, by `Guardrail.project_name`.

Every counted type blocks both actions, except integrations. They never block a delete. They block a rename, apart from the member spend limit setting (alias `project_member_budget_tracking_enabled`), which is left out of the rename's count.

**Rename.** The check runs only when the name really changes. The order is: existing permission, name and member checks, project row lock, asset check, then the writes. A refusal is a 409 in the current error format, with the non-zero counts in `details`.

**What follows the new name**, all in the rename transaction:
- repository registrations, as today;
- the member spend limit setting: the existing row is moved, with its encrypted value untouched. If a leftover row for this setting already exists under the new name, the moved row replaces it.

**What does not follow the new name**, as on `main` today. This change does not alter it:
- the CodeMinions enablement row, keyed by project name (`src/codemie/rest_api/models/codeminions.py:488-496`), stays under the old name. A project without a row is not enabled;
- a leftover member spend limit row under the new name, when the renamed project has no row of its own, is not removed. The project then reads that value, unless the request sets another one;
- personal integrations, and other records that hold the project name without a foreign key: CodeMinions sessions and quotas, workflow executions, conversations, usage and activity rows.

**Saving the flag.** When a request contains `enforce_member_spend_limits`, the value is saved in the same session and transaction as the project update. This save opens no second session and does not call `ensure_application_exists`. The Budget Management gate (PS:363) and the member resync after the commit (PS:424) stay as they are.

**No migration.** Five foreign keys to `applications.id` have no update action: `budgets`, `project_budget_groups`, `project_budget_assignments`, `project_member_budget_assignments` and `project_enrichment`. A project with leftover rows in these tables, such as a removed budget, passes the asset check, but the database refuses its rename. This is the behaviour of `main`, and this change does not alter it.

## Acceptance criteria

1. A rename of a project with at least one assistant, workflow, skill, data source, integration, budget, budget group, hosted application or guardrail returns 409 with the counts of the remaining assets, and nothing changes.
2. A delete of a project with at least one hosted application or guardrail returns 409 with the counts, and nothing changes.
3. A purged hosted application blocks neither action. An `active` or `purging` one blocks both.
4. The member spend limit setting does not block a rename. It moves to the new name with the same value, unless the request sets another one, and no copy stays under the old name. Every other integration blocks a rename.
5. Integrations do not block a delete; the delete removes them, as today.
6. A rename of a project with no members and no assets succeeds, and its repository registrations move to the new name.
7. Withdrawn: a rename with removed-budget history or an enrichment row is out of scope (see Decisions).
8. A rename that contains `enforce_member_spend_limits` completes, and the value is stored for the new name. No project row is left under another name.
9. A change of the display name or other fields is not affected by the new check, also when the request repeats the current name.
10. The error message for a rename and for a delete lists hosted applications and guardrails among the assets to remove.
11. A personal integration does not block a rename and keeps the old project name.
12. Automated tests cover each case above, within the limits given under Verification.

## Verification

- Root tests are mocked, in the existing files for project update and delete, entity counts and settings. They cover the check and its exceptions, the order of steps, the moved setting, and that the flag is saved through the caller's session.
- Mocks do not reproduce the lock wait. Criterion 8 is therefore also proven on a local stack with PostgreSQL, with the flag in the request.

## Non-goals

- Moving assets to the new name on a rename.
- Repairing assets that earlier renames or deletes left behind.
- Moving personal integrations, or blocking on them.
- Changing how a delete removes integrations or detaches soft-deleted budgets.
- Showing the new counts in the project list. `ProjectCounters` and the OpenAPI baseline stay unchanged.
- Preventing the creation of an asset at the same moment as a rename.
- Renaming a project that has removed-budget history or an enrichment row.

## Decisions

Answers marked "relayed" came through the caller.

- No change to the foreign keys over adding `ON UPDATE CASCADE` with a migration: the ticket does not ask for it, and the failed rename exists on `main` — user, replaces the earlier relayed answer to Q1.
- A personal integration does not block and keeps the old name over blocking or moving it (Q2, relayed).
- One shared check with an integration rule per action over a separate rename check.
- `purging` hosted applications block over ignoring them: the ticket exempts only purged ones.
- Check after the project row lock on a rename over checking before it, as delete does.
- Moving the existing spend limit row over deleting and recreating it.
- The moved row replaces a leftover one under the new name over keeping two rows.
- A repeated, unchanged name skips the asset check over checking whenever `name` is sent.
- The flag is saved in the update's transaction for every update over doing so only on a rename.
- Project-type settings with an `__internal__` alias get no exemption over ignoring them: they count as "every other integration" and block a rename. The IDE code that writes this prefix creates only user-type rows under its own project name (SS:1472-1477), so no real project is expected to have one.
- A rename onto a name that already has leftover assets stays allowed, as on `main` today, over refusing it with a 409: what happens when the new name has assets of an earlier project — user, answers AR-1
- Behaviour of `main` that the ticket does not name and this change does not make worse is kept and only stated, over extending the ticket's scope — user
- The CodeMinions enablement row stays under the old name over moving it: it falls under the scope rule above.
- A leftover spend limit row stays when the renamed project has no row of its own over deleting it: it falls under the scope rule above.

## Known limitations and risks

- After a rename, a personal integration still names the old project. Its owner must reassign it.
- A rename of a project that once had a budget, or has an enrichment row, fails with a server error and changes nothing, as on `main`.
- An asset created between the check and the commit is not blocked, because asset creation does not take the project row lock.
- Assets already orphaned under the new name become part of the renamed project. Listing orphaned assets before the access control synchronization starts is a separate follow-up; no ticket for it is known.
- After a rename, CodeMinions is off for the project until it is enabled again, and a later project with the old name gets the old enablement value. A project with no spend limit row can take over a leftover value under its new name.
- Project LiteLLM keys (alias `codemie:project:…`) are integrations, and the list hides them from project admins (`src/codemie/service/settings/settings_index_service.py:125-131`). If one outlives its budget, a project admin gets a 409 for a row that only an admin or maintainer can see. Whether budget removal always deletes the key is an unchecked assumption.
