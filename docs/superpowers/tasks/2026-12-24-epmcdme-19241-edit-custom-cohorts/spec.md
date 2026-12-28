# Edit custom cohorts - Spec

Repositories: `codemie` (backend) and `codemie-ui`. Status: approved (the answers are at the end).

## Goal

A platform admin can change the name and the members of a custom cohort. There are two entry points:

- **Edit Cohort** in the three-dots menu of a cohort on the cohorts list;
- an **Edit Cohort** button at the top right of the cohort's page.

Both open the form used to create a cohort, in edit mode.

The earlier stories (EPMCDME-19240 and 19242) listed editing and renaming as non-goals. This spec replaces that decision for custom cohorts only.

## How it works today

- A custom cohort stores its name, status, member count and a fixed list of member emails. The filters and exceptions used to create it are **not** stored.
- The create form sends a rule, never a user list: filters, minus exceptions, plus hand-picked emails. The members are resolved in the background while the cohort is `Creating`.
- Only a `Ready` cohort limits anyone. While a cohort is `Creating` or `Failed`, its members have no limit from it.
- Who is limited is read from the database once per request or job and is not cached beyond that (`model_access_context.py`). The limit read never sees uncommitted changes.
- The user list of the form shows active, internal platform users only. A stored member who was deactivated or removed since is not in that list.

## Main design choice: what an edit is

| | A. Changes on top of the current members | B. Remember the filters and run them again | C. Load all members, send the full list |
|---|---|---|---|
| Form shows | Current members ticked, filters empty | The original filters | Current members ticked |
| Effect of saving | Only what the admin ticked or unticked changes | People who changed country or job since creation silently join or leave | The list the browser had replaces the stored one |
| Existing cohorts | Work | Have no stored filters, so they need a second way | Work |
| Large cohorts | Request holds only the changes | Small request | Up to 10,000 emails, loaded over 100 requests |
| Two admins | Both changes are kept | The last save wins | The last save wins and undoes the other |
| Database migration | No | Yes | No |

**Chosen: A.** It never changes a person the admin did not touch, and works for every existing cohort. The cost is that the form cannot show which filters were used originally.

## Second choice: how the change is written

**Chosen: one database transaction inside the save request.** The cohort stays `Ready` the whole time. Until the commit everybody sees the old members, after it the new ones. If anything fails, nothing has changed and the form shows the error.

The alternative is a background job like the one for creation. It would need a new "Updating" state, a place for the pending members and handling of interrupted jobs. Reusing `Creating` is not an option, because the limit would lapse during the edit. The write is at most 10,000 short rows. Replacing 10,000 members took 0.7 to 1.1 seconds on a local PostgreSQL 17.

## Backend behaviour

### Save: `PATCH /v1/admin/cohorts/{id}`

The body has the same fields as create, and all of them are optional: `name`, `filters`, `exceptions`, `chosen_ids`.

New members = ((current members + users matching `filters`) - `exceptions`) + `chosen_ids`

- Unticking a current member sends that email in `exceptions`.
- An exception that is no longer a member, or no longer a platform user, is ignored. An unknown `chosen_ids` email is refused, as in create.
- `name` is sent only when it changed. An unchanged name is not checked again, so a member edit cannot fail because a predefined cohort with the same name appeared later.
- A new name follows the create rules: 1 to 200 characters, unique ignoring case against custom cohorts and predefined values. The cohort's own name does not count, so "team" can become "Team".
- The limit is `COHORT_MAX_SELECTION`, as in create, for the size of the request and of the result. A cohort already over a lowered limit can still be renamed or reduced.
- A result without members is refused.
- Models and the default model are not touched.
- The response is the same as create's: id, name, status and new member count, with code 200.

| Case | Answer |
|---|---|
| Not an admin | 403 |
| Cohorts feature off | 501, as for the other writes |
| Unknown id | 404 |
| Predefined, `Creating` or `Failed` cohort; empty result; over the limit; unknown user | 400 with the reason |
| Name taken | 409 |

### Two admins at the same time

The save locks the cohort row, then reads the current members. Two saves run one after the other and both sets of changes are kept. If they touch the same person or both rename, the later save wins. Delete takes the same lock first, so a save and a delete cannot block each other; a save after a delete answers 404.

### User list for the form: `GET /v1/admin/enrichment-users?cohort_id={id}`

With the new optional `cohort_id`:

- each user has `in_cohort`, and the response has `in_cohort_total`: how many of the matching users are members;
- members come first, then everybody else, each group by email;
- **every** stored member is listed, including inactive people and emails without a platform user. Otherwise the admin could neither see nor remove them.

Without `cohort_id` the users, their order and the total stay as they are.

## API contract (fixed; the UI is built against it)

Both calls need a platform admin (admin or maintainer). Emails are compared ignoring case.

### `PATCH /v1/admin/cohorts/{id}`

Request body, JSON. Every field is optional; any other field is refused with 422.

| Field | Type | Left out means |
|---|---|---|
| `name` | string, 1 to 200 characters, or null | the name stays |
| `filters` | object: `country`, `job_title`, `primary_skill`, `job_title_group`, each a list of strings | nobody is added by a filter |
| `exceptions` | list of emails (at most 10,000) | nobody is removed |
| `chosen_ids` | list of emails (at most 10,000) | nobody is added by hand |

Example: rename, remove two members, add everybody in Poland except one person, add one person by hand.

```json
{
  "name": "Core team",
  "filters": {"country": ["Poland"]},
  "exceptions": ["left.member@example.com", "other.member@example.com", "not.this.one@example.com"],
  "chosen_ids": ["new.person@example.com"]
}
```

Response 200. `status` is always `Ready`; `member_count` is the count after the edit. An edit that changes nothing also answers 200.

```json
{
  "id": "0b6f6c1e-6a0e-4a55-9a0e-2f3f3f6b1c11",
  "name": "Core team",
  "status": "Ready",
  "failure_reason": null,
  "member_count": 1211,
  "model_enforcement_enabled": true,
  "model_enforcement_notice": null
}
```

Errors have the usual shape. `message` is a fixed title and **the reason is in `details`**, so the form has to show `details`:

```json
{"error": {"message": "Invalid cohort request", "details": "The selection resolves to no users", "help": null}}
```

| Code | `message` | `details` |
|---|---|---|
| 400 | `Invalid cohort request` | `Predefined cohorts cannot be edited` |
| 400 | `Invalid cohort request` | `Cohort is Creating; only a Ready cohort can be edited` (or `Failed`) |
| 400 | `Invalid cohort request` | `The selection resolves to no users` |
| 400 | `Invalid cohort request` | `The selection has 10001 users; the maximum is 10000` |
| 400 | `Invalid cohort request` | `The selection rule has too many entries; the maximum is 10000` |
| 400 | `Invalid cohort request` | `Unknown users: a@example.com, b@example.com` (at most five; `chosen_ids` only) |
| 400 | `Invalid cohort request` | `Name must be 1-200 characters` (a name of spaces only) |
| 400 | `Invalid cohort request` | `Unsupported cohort attribute: city` |
| 403 | the usual admin refusal | |
| 404 | `Cohort not found` | `Cohort '<id>' not found`, or `Cohort not found` when it was deleted meanwhile |
| 409 | `Cohort name already in use` | `A cohort with this name already exists` |
| 422 | the field and its problem | list of the field errors |
| 501 | `Cohorts are switched off on this deployment` | `Cohort model enforcement is disabled on this deployment` |

### `GET /v1/admin/enrichment-users` with `cohort_id`

`cohort_id` is a new optional query parameter (string). The others stay: `q`, `country`, `job_title`, `primary_skill`, `job_title_group` (repeatable), `page` (from 0), `per_page` (1 to 100, default 20).

Example: `GET /v1/admin/enrichment-users?cohort_id=0b6f6c1e-6a0e-4a55-9a0e-2f3f3f6b1c11&country=Poland&page=0&per_page=20`

```json
{
  "items": [
    {
      "email": "ann.lee@example.com",
      "name": "Ann Lee",
      "first_name": "Ann",
      "last_name": "Lee",
      "country": "Poland",
      "job_title": "Developer",
      "primary_skill": "Java",
      "job_title_group": "Engineering",
      "in_cohort": true
    }
  ],
  "total": 40,
  "in_cohort_total": 12,
  "page": 0,
  "per_page": 20
}
```

- `in_cohort` (boolean): the user is a stored member of that cohort now.
- `in_cohort_total` (integer): how many of the `total` matching users are members. "Select all" therefore adds `total - in_cohort_total` people.
- Order: members first, then the others, each group by email. A member without a platform user has only `email`; the other fields are null.
- Without `cohort_id`, `in_cohort` is false and `in_cohort_total` is 0. An unknown or predefined cohort id marks nobody and is not an error; the edit page checks the cohort with `GET /v1/admin/cohorts/{id}`.
- With the Cohorts feature off the list is empty, as today.

## UI behaviour

1. **Entry points.** Both are named "Edit Cohort". For custom cohorts only, disabled while `Creating` and not shown when `Failed`, as "Assign models" is. The page button is on all three tabs.
2. **Address.** `/settings/administration/cohorts/{id}/edit`, with the same feature flag and admin guard as create. Opening it for a predefined, `Creating`, `Failed` or missing cohort shows a message instead of the form.
3. **Form.** The create form itself, titled "Edit cohort", with the name filled in and a Save button. Members are ticked on every page, because each row says whether it is a member; the browser never loads the full list.
4. **Counter.** "N selected" starts at the member count. After a change it also shows how much changed, for example "1,204 selected (12 added, 3 removed)".
5. **Select all N users.** Offered as in create: a filter is set, there is no search and the page is fully ticked. It **adds** everybody matching the filter to the current members. It is hidden when it would change nothing. If the filter then changes, the added group is dropped, as in create; the current members and the admin's unticks stay.
6. **Removing.** Untick a person, or untick the header checkbox for the whole page (up to 100). An untick stays when the page, search or filter changes.
7. **Save** is enabled when something changed, the name is not empty and at least one person is selected. On success a toast confirms it and the admin returns to the page they came from, with fresh data. On failure the form stays with its changes and shows the reason.
8. **Leaving with changes** shows the same "Unsaved changes" popup as create.

## Acceptance criteria

- **AC1** "Edit Cohort" is in the row menu and on the cohort's page for custom cohorts, disabled for `Creating`, absent for `Failed` and predefined ones.
- **AC2** The form opens with the current name and every current member ticked on every page, including inactive and removed people.
- **AC3** Unticking one member and ticking one other person changes exactly those two; all other members stay.
- **AC4** "Select all N users" adds the matching people, and the count shown equals the stored member count after Save if nobody else changed the data meanwhile.
- **AC5** No request contains the full member list. Each contains only the filters, the unticked people and the hand-picked people.
- **AC6** Renaming works, including a change of letter case only. A taken name gives 409, is shown on the form, and nothing is saved, member changes included.
- **AC7** Models and the default model are the same before and after any edit.
- **AC8** Until the save is committed, a current member is still limited by the cohort. At no point is the cohort other than `Ready`.
- **AC9** An error in the middle of the save leaves the name, members and count as they were.
- **AC10** A person added or removed is limited or freed from their next request.
- **AC11** Two overlapping saves with different changes are both kept, and the stored count equals the number of members. A save overlapping a delete ends without a deadlock and leaves no members behind.
- **AC12** The refusals in the table above give the listed codes and change nothing.
- **AC13** Creating a cohort works as before; its existing page tests pass unchanged.
- **AC14** After Save, the list, the cohort's page and its Members tab show the new data.

## Defaults chosen

- A cohort stays a fixed list after an edit; it does not start following filters.
- An inactive or removed member stays until an admin unticks them. Dropping them silently would lift their limit if they come back.
- Two admins editing: both changes are kept, without a "someone else changed this" refusal.
- Failed cohorts can't be edited: they have no members or filters to start from. Delete and create again, as today.
- Members are listed first in the form, with no extra "members only" filter.
- Job title group stays off the form, as in create.

## Side effect to know about

For a person limited by several cohorts, the cohorts' default models are tried in order of cohort **name**. Renaming a cohort can therefore change which default such a person gets. This already follows from the current rules and is not changed here.

## Non-goals

- Editing predefined cohorts, or `Creating` and `Failed` ones.
- Storing the filters of a cohort, or cohorts that update themselves.
- Editing models in this form; that stays on the Models tab.
- A history of who changed a cohort. Creating and deleting have none either.
- Following a person whose email address changes.
- A database migration.

## Answers from the user

1. Edit shows the current members ticked and the filters empty (A).
2. Removing people page by page is enough. There is no "Unselect all N users".
3. The button and the menu item are both named "Edit Cohort".
4. Two admins: both sets of changes are kept.
