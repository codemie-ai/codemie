# EPMCDME-16243: Datasource scheduler ownership follows datasource sharing

## Intent

A datasource's reindex scheduler is stored as a `Settings` row (`credential_type=SCHEDULER`, alias `Schedule_<name>`).
Today it is always created as a **user** integration (`SchedulerSettingsService._create_new_schedule` hardcodes
`SettingType.USER`). Every lookup is also scoped to the creating user's `user_id`. So when a datasource is shared with
its project:

- other project members don't see the schedule on the datasource page
- toggling sharing or moving the datasource to another project leaves the schedule with the wrong type or in the wrong
  project, where it is orphaned

The scheduler's ownership must be derived from the datasource, and kept in sync whenever the datasource's sharing or
project changes.

## Rules

Desired state for a datasource `ds` that has a schedule:

| `ds.project_space_visible` | `setting_type` | `project_name` |
|---|---|---|
| `True` (shared) | `PROJECT` | `ds.project_name` |
| `False` (private) | `USER` | `ds.project_name` |

`is_global` is always `False`. A datasource has **at most one** index-router schedule, meaning one with the `Schedule_`
alias prefix.

## Behaviour

1. **Create.** When a datasource is created with a cron expression, the processor path
   (`BaseDatasourceProcessor._create_or_update_scheduler` and the SharePoint override) creates the schedule with the
   type and project from the table above.
2. **Update with a cron in the request.** The router helper `_update_datasource_scheduler` and the processor path work
   like this:
   - If the existing schedule already matches the desired type and project, update it in place, as today.
   - If it doesn't, replace it: delete the old row and create a new one with the desired type and project.
   - An empty cron deletes **all** index-router schedules for the datasource, whatever their owner, type or project.
3. **Sharing toggle or project change, with or without a cron in the request.** After `IndexInfo.update_index` persists
   the datasource, it calls a new `SchedulerSettingsService.sync_datasource_schedule(index_info)`:
   - Find every index-router schedule for `index_info.id`, across all projects and users.
   - None found: no-op.
   - Exactly one found and it matches the desired state: no-op.
   - Otherwise, delete them all and create one schedule in the desired state. Carry over `schedule` (cron), `timezone`
     and `is_enabled` from the existing row. Use the row being replaced for this, or the most recently updated one when
     there are duplicates.
   - This covers scenarios 3–5 of the ticket: shared ↔ non-shared, and project change. It also covers both the
     edit-only and full-reindex router branches, because they all call `update_index` first.
4. **Datasource page visibility.** `get_scheduler_settings_for_datasources` looks schedules up by datasource id only,
   with no `user_id` filter. A caller can only reach a datasource's detail if they are already authorised to see it,
   so a project member viewing a shared datasource gets its cron and timezone.
5. **Deletion.** `delete_schedule(resource_id)` stops filtering by `user_id` and deletes every index-router schedule
   for the resource, not just the first match. Deleting a datasource keeps using `delete_integrations_by_resource`.

## Design decisions

- **Lookup key.** Schedules are looked up by `credential_type=SCHEDULER` plus a JSONB containment match on
  `resource_id` plus the `Schedule_` alias prefix, across projects. This is a new `Settings` classmethod, a sibling of
  `find_by_resource_id` without the project filter. Datasource ids are UUIDs, so the match is unique.
  - **My call:** the lookup is project-agnostic so that the sync can find schedules left behind in a datasource's old
    project.
- **Owner on replace.** **My call:**
  - A replaced schedule keeps the `user_id` of the row it replaces, so the original creator stays the run identity
    that the cron engine uses.
  - A brand-new schedule uses the acting user's id, as today.
- **Atomic swap.** **My call:** delete-then-create runs in one DB session and transaction, so a failure leaves the old
  schedule in place rather than none.
  - Delete comes before insert inside that transaction, so the new row cannot collide on alias. Project-type alias
    uniqueness is per project+alias, so it would clash with the old user-type row in the same project.
- **Error handling in the sync.** **My call:** if the sync fails, it logs at error level and raises. The datasource
  update request then fails visibly instead of silently leaving a wrong or orphaned schedule. The processor wrapper
  keeps its existing log-and-swallow behaviour.
- **Type derivation.** A single helper (e.g. `datasource_schedule_type(index_info) -> SettingType`) is used by every
  write site: the router helper, the base processor, the SharePoint override and the sync.
- **No schema change.** `Settings.setting_type` already supports `USER` and `PROJECT`.

## Non-goals

- **No backfill or migration** of existing wrong-type schedules. **My call:** such a schedule is corrected the next
  time its datasource is updated, because `sync_datasource_schedule` runs on every `update_index`.
- No change to the `/schedulers` list or filter endpoints. They already handle `owner_type` from EPMCDME-14805.
- No change to assistant or workflow schedulers, or to schedulers without the `Schedule_` alias prefix.
- No change to who may edit a datasource. Permission checks stay where they are.

## Anti-goals (failure even if it "works")

- Two index-router schedules for one datasource after any create, update, toggle or project change.
- A schedule left in a datasource's previous project.
- A cron or timezone silently reset, or a disabled schedule silently re-enabled, by a sharing toggle.
- A regression in cron execution. The engine loads all SCHEDULER settings regardless of type and runs them as
  `setting.user_id`, so `user_id` must always be set.

## Constraints

- Follow existing patterns: the static-method `SchedulerSettingsService`, the active-record `Settings`, and the
  service call from the model layer, as `update_index` already does for `GuardrailService` and `delete()` does for the
  scheduler service.
- Existing tests that assert `handle_schedule` or `_update_datasource_scheduler` kwargs must be updated. Behaviour they
  cover must not change for private datasources.

## Acceptance (from ticket)

- Shared datasource created with a cron produces a PROJECT schedule in that project. A private one produces a USER
  schedule in that project.
- Toggling sharing either way replaces the schedule with the correct type, keeping cron, timezone and enabled state.
- Changing the project replaces the schedule under the new project with the correct type, and none remains in the old
  project.
- Project members see the cron on a shared datasource's page.
- No duplicate or orphaned schedules remain. Reindex triggering via cron is unaffected.

## Left to the builder

- Exact method names and where the type helper lives (service module or `IndexInfo`).
- Confirming that every update path goes through `update_index`, including `code_repositories.py` and
  `_repository_support.py`, and wiring `sync_datasource_schedule` anywhere one doesn't.
- Test layout, following the `.ai-run/guides/testing/` patterns.
