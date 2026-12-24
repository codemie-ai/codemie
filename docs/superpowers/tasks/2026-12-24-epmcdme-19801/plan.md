# Block Project Rename While Assets Remain: Implementation Plan

> **For agentic workers:** use superpowers:subagent-driven-development or superpowers:executing-plans, task by task.

**Goal:** Refuse a project rename while assets remain, count hosted applications and guardrails for rename and delete, and save the member spend limit in the rename transaction.
**Architecture:** One shared asset check with an explicit integration rule. The spend limit row is moved and saved through the caller's session.
**Tech Stack:** Python, SQLModel, PostgreSQL, pytest.
**Spec:** `docs/superpowers/tasks/2026-12-24-epmcdme-19801/spec.md`

**PS** = `src/codemie/service/project/project_service.py`, **AR** = `src/codemie/repository/application_repository.py`, **SS** = `src/codemie/service/settings/settings.py`.

## Global Constraints

- No explanatory code comments. No ticket, spec or criterion numbers in code, test or constant names.
- Root tests are mocked, no real database. No tests for constants or copies of the same path. Fix ruff findings, no `noqa`. No docs pages.
- `ProjectCounters`, the OpenAPI baseline and the meaning of `integrations_count` stay unchanged.
- Commit per task using the repository's existing convention: `EPMCDME-19801: Capital sentence`, with the trailers `Generated with AI`, blank line, `Co-Authored-By: codemie-ai <codemie.ai@gmail.com>`.
- Run tests with `poetry run pytest <file>`: new tests fail before the change, the whole file passes after it.
- The lock wait needs PostgreSQL. The flow's verification stage proves it as the spec's Verification section says; mocks cannot.

## Review Focus

- An integration with no alias must block a rename (Task 2: count by subtraction, no negated SQL filter).
- An integration of another type with the spend limit alias must block and must not move (Task 2).
- A leftover spend limit row under the new name stays when the project has no row of its own (Task 2).
- A repeated, unchanged name on a project with assets must still save (Task 3).
- A refused rename must write nothing (Task 3).

---

### Task 1: Count hosted applications and guardrails

**Files:**
- Modify: `src/codemie/repository/application_repository.py:685-800`
- Modify: `src/codemie/service/project/project_service.py:138-141`
- Test: `tests/codemie/repository/test_application_repository_entity_counts.py`
- Test: `tests/codemie/service/project/test_project_service_delete_update.py`

**Test-first: yes** — the zero-count result has the two new keys, and a delete with them returns 409.

**Produces:** count keys `hosted_applications_count` and `guardrails_count`.

- [ ] Tests, repository: add both keys to the exact dict at :73. `test_query_excludes_only_purged_hosted_applications`: compiled SQL contains `hosted_applications.lifecycle_state != 'purged'`. `test_query_counts_guardrails_by_project_name`: SQL contains `guardrails.project_name in` (use the model's real table name).
- [ ] Test, delete: add both keys to `_zero_counts` and `_counts_with`. `test_project_with_hosted_applications_and_guardrails_raises_409`: counts 2 and 1; `details == str({"hosted_applications_count": 2, "guardrails_count": 1})`; the message contains `hosted applications` and `guardrails`; `delete_by_name` not called.
- [ ] AR: add two blocks to the UNION ALL in the existing style, with imports inside the function: `HostedApplications.project` with `lifecycle_state != "purged"`, and `Guardrail.project_name`. Add the zero keys and update the docstring.
- [ ] PS `HAS_RESOURCES`: the second sentence becomes "Remove all assistants, workflows, skills, datasources, integrations, budgets, hosted applications, and guardrails first." Delete needs no other change: every key except integrations already blocks.

### Task 2: Spend limit setting in the caller's session

**Files:**
- Modify: `src/codemie/service/settings/settings.py:1263-1274`
- Modify: `src/codemie/service/project/project_service.py:403-407`
- Test: `tests/codemie/service/settings/test_settings_service.py`
- Test: `tests/codemie/service/project/test_project_service_delete_update.py:800,827,1060,1117`

**Test-first: yes** — saving the flag uses only the given session and never calls `ensure_application_exists`.

**Produces** (class methods on `SettingsService`; none commits):

```python
def count_member_spend_limit_settings(cls, session: Session, project_name: str) -> int
def rename_member_spend_limit_setting(cls, session: Session, old_name: str, new_name: str) -> None
def set_enforce_member_spend_limits(cls, session: Session, project_name: str, enabled: bool) -> None
```

- [ ] Tests, with a `MagicMock` session and statements compiled for PostgreSQL:
  - `test_member_spend_limit_count_matches_alias_project_type_and_scope`: the SQL filters by all four fields listed below.
  - `test_rename_replaces_leftover_member_spend_limit`: with count 1, `session.execute` gets a DELETE for the new name, then an UPDATE from the old name that sets only `project_name`; both use the four fields.
  - `test_rename_without_member_spend_limit_keeps_leftover`: with count 0, `session.execute` is not called.
  - `test_set_member_spend_limit_creates_row_in_given_session` and `..._updates_existing_row_in_given_session`: the row reaches `session.add` with the encrypted value (`base64_encryption` fixture). `session.commit`, `Settings.get_by_fields`, `Settings.save`, `Settings.update` and `ensure_application_exists` are not called.
- [ ] Put the four-field match in one private helper used by all three methods: alias `ENFORCE_MEMBER_SPEND_LIMITS_ALIAS`, `project_name`, `CredentialTypes.ENVIRONMENT_VARS`, `SettingType.PROJECT`.
- [ ] `rename_member_spend_limit_setting`: return if the old name has no row; otherwise delete under the new name, then update the old rows.
- [ ] `set_enforce_member_spend_limits`: change it in place, no second writer. Select the row through `session`. Encrypt `CredentialValues(key=ENABLED, value=str(enabled).lower())` with `_encrypt_fields(..., force_all=True)`. On an existing row assign a new `credential_values` list and `update_date`. Otherwise add `Settings` with a uuid4 string id, `user_id="system"`, `is_global=False`, and `date` and `update_date` set, as `save()` does today. Keep the early return for an empty name. Leave `upsert_project_setting` for the LiteLLM caller.
- [ ] PS:404: pass `session` first. Keep the call after `application_repository.update_project`, whose flush locks the project row, so concurrent saves cannot create two rows. Update the four existing assertions to `(mock_session, "my-project", <value>)`; name the session mock where a test has none.

### Task 3: Check assets and move the setting on a rename

**Files:**
- Modify: `src/codemie/service/project/project_service.py:387-390,762-787`
- Test: `tests/codemie/service/project/test_project_service_delete_update.py`
- Test: `tests/codemie/service/project/test_project_registration_lifecycle.py:169-203`

**Test-first: yes** — a rename of a project with assets returns 409 and writes nothing.

**Consumes:** `count_member_spend_limit_settings` and `rename_member_spend_limit_setting` from Task 2; the count keys from Task 1.
**Produces:** `_check_has_no_resources(cls, session, project_name, action, *, integrations_block: bool = False) -> dict`

- [ ] Tests in `TestProjectServiceUpdateProject`. Patch `SettingsService`; duplicate lookup returns `None`, members `[]`:
  - `test_rename_with_assets_raises_409_and_writes_nothing`: assistants 1, hosted applications 2, integrations 2, spend limit rows 1. `details` holds `integrations_count: 1` and the other two counts; the message contains `renamed`. Registration rename, setting rename, `update_project` and `session.commit` are not called.
  - `test_rename_with_only_member_spend_limit_setting_succeeds`: integrations 1, spend limit rows 1; `rename_member_spend_limit_setting(mock_session, "my-project", "new-project")` is called.
  - `test_rename_locks_checks_then_writes`: with the flag sent, the call order is lock, counts, registration rename, setting rename, `update_project`, `set_enforce_member_spend_limits(session, "new-project", True)`, commit.
  - `test_unchanged_name_skips_asset_check`: `name="my-project"` with a new display name; counts are not read and the update succeeds.
- [ ] In the lifecycle `_rename` helper patch `SettingsService` and return `{}` from `get_project_entity_counts_bulk`. The existing registration tests must pass.
- [ ] `_check_has_no_resources`: with `integrations_block=True`, and only when `integrations_count > 0`, the blocking integration count is `integrations_count` minus `count_member_spend_limit_settings`. The rule never depends on `action`. The returned dict keeps the original counts, and delete keeps its call. Update the docstring.
- [ ] `update_project`, inside the existing name-change branch: after `_lock_project_or_404` call the check with `"renamed", integrations_block=True`. After the registration move call `rename_member_spend_limit_setting(session, project.name, validated_name)`. The Budget Management gate and the resync stay as they are.

### Task 4: withdrawn

The foreign key migration was dropped at the user's request. See Decisions in the spec.

## Negative constraints checked

- Assets, personal integrations and the CodeMinions row do not move; old orphans are not repaired: no task touches them.
- Delete keeps removing integrations and detaching budgets: Task 3 leaves its call as it is.
- No second session and no `ensure_application_exists` on the flag save: Task 2.
- No check on an unchanged name, and no refusal because of assets under the new name: Task 3 checks only the old name.
- New counts are not shown in the project list: Task 1. The foreign keys to `applications.id` are unchanged.
