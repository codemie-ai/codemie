# EPMCDME-15660 Read-only SharePoint data sources: Implementation Plan

**Goal:** `read_only` flag on SharePoint data sources, bound to the OAuth token scope on the server, read-only OAuth flows, and a guarded update route. Spec: `spec.md`. Backend only.

**Conventions:** Commit per task using the repository's existing convention. Tests under `tests/codemie/...` mirror `src`, pytest + `unittest.mock`. Do not touch `SharePointTool`, the global `SHAREPOINT_OAUTH_SCOPES` default, `update_index`, or the generic `IndexInfo` WRITE rule (Non-goals).

## Task 1 — `read_only` on the model, processor, triggers, exporter

Files: `src/codemie/rest_api/models/index.py`, `datasource/sharepoint/sharepoint_datasource_processor.py`, `triggers/actors/datasource.py`, `service/iac_export/exporters/datasource/sharepoint.py`.

- Add `read_only: bool = True` to `SharePointIndexInfo` (`index.py:186`); a stored row without it reads as read-only, no migration.
- Add `read_only: Optional[bool] = None` to the create request (`:1545`; default resolved to `True` at use) and update request (`:1790`).
- Handle `read_only` in `_update_sharepoint_fields` (`:853`): `None` leaves it unchanged.
- Add `read_only` to `SharePointProcessorConfig` and to the two `SharePointIndexInfo(...)` constructions and the update branch (`sharepoint_datasource_processor.py:218-262`).
- Pass the stored `read_only` where triggers build the config (`triggers/actors/datasource.py:701`, `:973`) so a scheduled reindex does not reset it.
- Add the field to `SharePointSpec` and its mapping (`exporters/datasource/sharepoint.py:43,65`).

Test-first: yes — a `SharePointIndexInfo` built without `read_only` reports `True`; `_update_sharepoint_fields(read_only=None)` keeps the stored value, `False` changes it; the exporter emits the field.

## Task 2 — Read-scope OAuth flows

Files: `src/codemie/configs/config.py`, `service/sharepoint_pkce_service.py`, `routers/sharepoint_oauth.py`.

- Add a small function next to `SHAREPOINT_OAUTH_SCOPES` (`config.py:561`) returning `Sites.Read.All Files.Read.All offline_access User.Read` for read-only, else the existing setting. The default itself is unchanged.
- `InitiatePKCERequest` and `InitiateDeviceCodeRequest` (`sharepoint_oauth.py:51,145`) take `read_only: bool = False` (existing callers unchanged). Pass it to `initiate` (`pkce:120`), store it in the Redis state payload (`:127`), and use the helper at the authorize scope (`:150`) and the code exchange (`:200`). Device flow uses it at `sharepoint_oauth.py:167` and the poll's token request if it sends a scope.
- Refresh keeps the scope granted at sign-in; do not widen it. Check whether a refresh path sets a scope and, if so, reuse the stored flag.

Test-first: yes — `initiate(read_only=True)` produces an authorize URL whose `scope` has no `ReadWrite`; `read_only=False` still sends `SHAREPOINT_OAUTH_SCOPES`; device initiate does the same.

## Task 3 — Token/flag reconciliation helper, wired into create

Files: `src/codemie/rest_api/routers/index/_common.py`, `kb_sharepoint.py:70-100`.

- New in `_common.py`:

```python
def validate_sharepoint_token_scope(access_token: str, read_only: bool) -> None:
    """422 when read_only and the token's scp claim holds a *.ReadWrite* scope."""
```

  Decode the `scp` claim the way `_parse_jwt_exp` does (`kb_sharepoint.py:56`; reuse its decoding). An undecodable token or a missing `scp` is not rejected (cannot be verified), only a visible write scope is. Raise `ExtendedHTTPException` 422 with `INCORRECT_DATASOURCE_SETUP_MESSAGE` naming the mismatch.
- Create route: resolve `read_only = request.read_only if not None else True`; for `oauth_codemie`/`oauth_custom` call the helper after the `access_token` check; pass `read_only` into `SharePointProcessorConfig`.
- Before writing the create route, trace its existing checks (`kb_sharepoint.py:70`) for `project_name` access and note the result in the commit; add none unless already the convention (no behavior change to create).

Test-first: yes — create with `read_only` omitted and a token whose `scp` has `Sites.ReadWrite.All` returns 422; with `read_only=false` it passes; `integration` auth skips the check.

## Task 4 — Update route authorization and reconciliation

Files: `routers/index/_common.py`, `kb_sharepoint.py:232-310`.

- In `update_knowledge_base_sharepoint`, after the index lookup (`:255`) call `Ability(user).can(Action.WRITE, kb_index)` and `raise_forbidden("update")` otherwise, as `code_repositories.py:251` does (imports `codemie.core.ability`).
- New helper in `_common.py`, next to `_validate_project_change`:

```python
def validate_sharing_fields_change(user: User, index_info, *, read_only, project_space_visible, new_project_name) -> None:
    """403 unless owner, project admin or platform admin when a sent value differs from the stored one."""
```

  Role set: `index_info.is_owned_by(user)`, `index_info.is_managed_by(user)`, `user.is_admin`. `None` means unchanged. A project move (`new_project_name` differs) is checked against the current project's roles; `_validate_project_change` still checks the target. Call it before `update_index`.
- When `read_only` is sent and differs from stored, or stored `read_only` is true and an OAuth token is sent, require a fresh `access_token` for oauth auth and run `validate_sharepoint_token_scope` with the effective `read_only` (also in `_get_sharepoint_creds_for_reindex`, `:146`). Pass `read_only` to `update_index` and `_create_sharepoint_processor_for_reindex` (stored fallback, `:176`).
- Trace whether IaC apply or the scheduler calls `update_index` for SharePoint; if they do, report it in the commit message and leave them (Non-goal: no change to `update_index`).

Test-first: yes — router tests with a mocked `Ability`: member resends unchanged values (200); member flips `project_space_visible` or moves project (403); owner, project admin and platform admin each flip it (200); outsider update (403); omitted `read_only` keeps the stored value; write-scope token with `read_only=true` (422); flipping `read_only` without a token on oauth auth (422).

## Task 5 — Expose `read_only` and `read_only_enforced`

Files: `src/codemie/rest_api/models/index.py` (`IndexListItem` at `:236` and the code that fills it).

- Response carries `read_only`, plus `read_only_enforced` = `auth_type in ("oauth_codemie", "oauth_custom")`. Compute it in the response model, not on `SharePointIndexInfo`, so it is not written to the JSON column. `project_name` and `project_space_visible` are already exposed.

Test-first: yes — a list item for an `integration` data source reports `read_only_enforced=false`; an `oauth_custom` one reports `true`; a row stored without `read_only` reports `read_only=true`.

## Task 6 — Member use of a shared data source (AC3)

Files: `tests/codemie/core/test_ability.py` (or the nearest existing ability test).

Test-first: yes — a project member with `project_space_visible=true` has READ on the SharePoint `IndexInfo`; a member of the same project with `project_space_visible=false` and an outsider do not.

## Negative-constraint pass

- No `SharePointTool` or global scope default change: Task 2 adds a helper and leaves the setting alone.
- No change to `update_index` or the generic WRITE rule: Task 4 guards in the route only.
- No multi-project, UI, data-model migration or integration-auth narrowing: none planned; Task 5 marks integration as declared.
- Existing flows unchanged: `read_only` optional everywhere, OAuth request flag defaults to read-write; the 403s in Task 4 are the stated exceptions.
