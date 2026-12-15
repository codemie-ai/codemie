# EPMCDME-18912: Creator name for Cost Centers

## Intent

The Cost Center list, detail and linked-project responses carry only the stored `created_by` ID. The UI needs to show "Created by" as a name. This adds a read-only `created_by_name` next to the ID, resolved through the batched creator-name resolver that Budgets already uses (EPMCDME-15628), moved into one shared module instead of copied.

## Behaviour

- `created_by_name` is a read-only field on `CostCenterResponse` and `LinkedProjectResponse` (`rest_api/models/cost_center.py:58`, `:45`).
- List: one batched name lookup per page (`routers/cost_centers.py:144`). Detail: one lookup covers the cost center and every linked project's creator (`cost_centers.py:184`).
- Shared module `service/user/creator_names.py`: `resolve_creator_names(session, ids)` and `lookup_creator_names(ids)`. Budgets delegates to it (`service/budget/budget_service.py:348-354`).
- Name rule: lookup goes through `user_repository.aget_users_by_ids` (`user_repository.py:684`), which drops non-UUID values and soft-deleted users (`deleted_at IS NULL`). It does not filter `is_active`. The name is `user.name or user.username`; an empty result gives no name.
- The "not a user ID" rule applies to the raw `created_by` column only. A legacy row that stored an email instead of a user UUID gives no name. Once a valid user is resolved by UUID, `user.name or user.username` is returned, including an email-form username.
- Failure: `resolve_creator_names` does not catch errors. `lookup_creator_names` catches any exception, including failure to open its session, logs a `creator_names_lookup_failed` warning and returns `{}`. The list and detail then return 200 with null names.
- Both read handlers are async; sync DB work runs in `run_in_threadpool` (`cost_centers.py:132-143`, `:157-182`).
- Read access stays admin, maintainer or auditor (`service/cost_center_service.py:63`). No permission is added.
- Create and update responses carry no name (`created_by_name=None`). Stored creator capture is unchanged.
- Assumption, not verified for every path: linked projects store a user UUID in `created_by`. Only the personal-project paths were read (`personal_project_service.py:207`, `:313`).

## Acceptance criteria

1. Given a cost center created by a known user, when the list, the detail or the linked projects are requested, then the response carries that user's name besides the creator ID.
2. Given a list of up to 100 cost centers, when it is requested, then creator names are resolved in one batched lookup, not one per row.
3. Given a creator whose `created_by` is not a user UUID, is soft-deleted or is unknown, when the response is built, then the request succeeds and the name is empty. The raw value is never returned as a name.
4. Given a creator who is deactivated (`is_active=False`) or external and not soft-deleted, when an admin, maintainer or auditor reads the list or detail, then the response carries that user's name.
5. Given a resolved user with an empty display name, when the response is built, then `created_by_name` is the username, even when the username is an email address.
6. Given the name lookup fails, including failure to open its session, when the list or detail is requested, then the response is 200 with null names and a `creator_names_lookup_failed` warning is logged.
7. Given a name lookup fails on the Budgets request session, when the Budgets request runs, then the error propagates to the caller of `resolve_creator_names` and is not caught in the shared resolver.
8. Given the auditor, maintainer or administrator role, when the endpoints are called, then names are returned without extra permissions.
9. Given any cost center is created or edited, then the stored creator information is unchanged.

## Non-goals

- Frontend changes.
- The codemie-sdk model change (separate pass).
- Names on create or update responses.
- Changing how `created_by` is stored or captured.

## Decisions

- Shared resolver module over copying the Budgets lookup, as the ticket asks — user
- `resolve_creator_names` runs on the caller's session — user
- `lookup_creator_names` opens its own async session only when there are IDs — user
- `resolve_creator_names` propagates errors to its caller, so Budgets keeps its original failure behaviour (a failed statement leaves the request session unusable) — user
- `lookup_creator_names` degrades to `{}` on any failure, including session open, so cost center reads return 200 with null names — user
- Budgets delegates through a deferred import, to avoid a circular import via `service/user` — user
- List and detail handlers made async, with sync DB work in a threadpool — user
- Detail resolves the cost center and all linked projects' creators in one batch — user
- Deactivated (`is_active=False`) and external creators resolve a name for admin, maintainer and auditor readers while not soft-deleted, because audit visibility in Cost Centers needs to show who created a resource after deactivation, matching Budgets (EPMCDME-15628) — user, answers AR-1
- Name is `user.name`, else `user.username`, including an email-form username when the display name is empty, over leaving the name empty — user, answers AR-1
- The name rule lives in the shared resolver, so Budgets resolves names by the same rule — user, answers AR-1
- A raw `created_by` that is not a user UUID (a legacy email), a soft-deleted creator and an unknown ID give no name; the raw value is never returned as a name — user
- Create and update responses carry no name (`created_by_name=None`); stored creator capture unchanged — user
- SDK model change out of scope for this run — user

## Verification

- OpenAPI baseline: a fresh regeneration of `tests/codemie/rest_api/router_guards/baselines/openapi.json` produced zero drift from the committed file. The baseline's change against main is limited to the `created_by_name` additions.
- A PostgreSQL-backed test covers the soft-delete and non-UUID filters of `aget_users_by_ids`. Current tests mock the repository.
- Tests cover: deactivated and external creators resolve a name; an email-form username is returned when the display name is empty; a failed lookup degrades to null names with 200; a failed lookup on the Budgets session propagates.

## Open risks

- The import cycle that forces the deferred import at `budget_service.py:350-352` is not measured, and no import-order test guards it. Measure before merge.
- `lookup_creator_names` adds a second async-pool checkout per list and detail request, on a pool with `max_overflow=0`. Checkout wait is not measured.
- The name rule now also applies to Budgets through the shared resolver: deactivated and email-form creators get names there too. The pre-change Budgets rule was not diffed.
- Create and update responses carry no name; a UI that reads them shows nothing for "Created by".
- The codemie-sdk `CostCenterResponse` drops `created_by_name` silently; no owner or ticket is named for the SDK pass.
- The analytics resolver (`UserIdentityResolver`), `get_display_labels` and `User.full_name` keep their own name rules. This change does not alter them. Whether they enter scope is unanswered.
- The module docstring of `creator_names.py` (lines 17-19) still says names are left out for "an active user". It must say "not soft-deleted", to match the rule above. Source file, not edited by this spec pass.
- Linked-project creators stored as user UUIDs: unverified for all paths (see Behaviour).
- The three pre-existing budget-flag test failures were not reproduced here.
