# EPMCDME-15660: Read-only SharePoint data sources, shared with a project

Scope: backend `codemie` only, by the requester's decision. The UI is a required follow-up in `../codemie-ui` (ticket id not yet given). **AC5 (the UI shows read-only mode and the shared project) is not met by this backend change alone.** It is met only when that follow-up ships. This spec supplies the contract it consumes.

## Problem

A SharePoint data source has no access mode. The indexer only reads from SharePoint (`datasource/sharepoint`, `loader/sharepoint_loader.py`), but its OAuth sign-in asks for `Sites.ReadWrite.All Files.ReadWrite.All` (`configs/config.py:558`). That default exists for the agent `SharePointTool` and is shared by all SharePoint OAuth flows. Users need a data source whose credential cannot modify SharePoint, shared with a project.

## Behavior

- `IndexKnowledgeBaseSharePointRequest` and `UpdateKnowledgeBaseSharePointRequest` (`rest_api/models/index.py:1545`, `:1790`) gain an optional `read_only: bool`. Create default is `false` (full access, as before the flag existed); Read-only applies only when requested. On update, omitted or `None` means unchanged.
- `SharePointIndexInfo` (`:186`, JSON column, no migration) stores `read_only`. A stored row with no value reads as full access (`read_only=false`), exactly as before the flag existed; every create path stores an explicit value. `_update_sharepoint_fields` (`:853`), the response/list models and the IaC exporter carry the field.
- OAuth flows (`service/sharepoint_pkce_service.py`: authorize, refresh; the device flow; `routers/sharepoint_oauth.py`) take a read-only flag and then request only `Sites.Read.All Files.Read.All`. Read-write keeps `SHAREPOINT_OAUTH_SCOPES`. The global default is unchanged, so the agent tool and existing flows are unaffected.
- **Flag and token are reconciled on the server (AR-1).** For `oauth_codemie` and `oauth_custom`, create and update decode the supplied access token's `scp` claim. If `read_only` is true (sent, or stored and unchanged) and the token carries any write scope (`*.ReadWrite*`), the request is rejected with a 422 that names the mismatch. Flipping `read_only` on update requires a fresh token in the same request, and the same check applies to it. Refresh keeps the scope granted at sign-in and never widens it. Tokens are cleared after indexing (`kb_sharepoint.py:285-288`), so reconciliation happens at the moment a token is supplied.
- For `integration` auth the data source cannot inspect or narrow the user's credential. `read_only` there is declared, not enforced, and the response marks it so (`read_only_enforced: false`). The indexer has no write path, so no write occurs.
- Sharing is unchanged: one project (`project_name`) plus `project_space_visible`, set at creation and on update. "Shared with" is that single project.
- Responses expose `read_only`, `read_only_enforced`, `project_name` and `project_space_visible`.

## Authorization (traced in `core/ability.py`)

- READ on `IndexInfo`: shared-with, owner, project admin, admin (`ability.py:159`). `is_shared_with` needs project membership and `project_space_visible` (`index.py:1363`). Outsiders and non-shared members are denied reads.
- WRITE on `IndexInfo` includes shared-with members (`ability.py:160`).
- `PUT /index/knowledge_base/sharepoint` (`kb_sharepoint.py:232-277`) makes no `Ability` call and has no `application_access_check`. `update_index` (`index.py:894`) checks nothing. Today any signed-in user who knows project and name can edit a shared data source, including site, auth type and reindex.
- **Decision (AR-2):** the route requires `Ability(user).can(Action.WRITE, index_info)`, as other index routers do (`code_repositories.py:251`). This covers the whole update, closes the outsider hole, and keeps non-owner project members able to update other fields. On top of it, changing `read_only`, `project_space_visible` or the project requires owner, project admin or platform admin. One helper in `routers/index/_common.py` holds that rule, with one role set everywhere. It fires only when the sent value differs from the stored one (`None` is unchanged), and a project move is checked against the current project and the target.
- **AC7 trade-off:** an outsider's update that succeeds today now returns 403, and a member who flips a sharing field now returns 403. Both are intended. A member sending the form unchanged still succeeds. Other datasource types keep their current behavior.
- Not verified: create route checks (`kb_sharepoint.py:63`), whether IaC apply or the scheduler call `update_index` for SharePoint, whether assistants and workflows check READ at use time.

## Acceptance criteria

1. Create accepts `read_only` (default true) and stores it.
2. A read-only data source can be shared with a project at creation and on update through `project_space_visible`.
3. Project members can read a shared data source and attach it to an assistant or query it. Non-shared, they cannot.
4. A read-only data source cannot be saved with a token that has write scope, and its own OAuth flow requests only read scopes. Integration auth is declared, not enforced.
5. Responses expose `read_only`, `read_only_enforced` and the shared project. The UI display is the codemie-ui follow-up and this backend change alone does not meet it.
6. Outsiders cannot read or update it. Only the owner, project admin or platform admin can change `read_only`, sharing or the project.
7. Requests that omit `read_only`, and existing OAuth flows, behave as before, except for the intended 403s above.

## Decisions

- Read-only enforced at the indexing credential, with a flag, over flag-only or enforcement in the agent tool — user
- Read-only data sources get read scopes in their own OAuth flow, and the global ReadWrite default stays — user
- One project plus the existing boolean over multi-project sharing — user
- Optional `read_only` defaulting to false (full access) on create, revised after the reviewer's AC7 finding; a stored row with no value reads as full access (revised after review: AC7 and the sub-task say existing sources behave exactly as before) — user
- `read_only` can be changed back to read-write on update, by owner or project admin only — user
- Backend contract only, UI follow-up required for AC5, over including UI requirements — user
- Server compares the token's scope with `read_only` and rejects a mismatch, and a flip needs a fresh token, over a declared-only flag
- Whole update route requires WRITE ability, plus an owner/project-admin/platform-admin rule on the three fields, over guarding only the three fields
- Role set for the three fields is owner, project admin, platform admin everywhere, over two different sets

## Non-goals

- No change to `SharePointTool` or the global `SHAREPOINT_OAUTH_SCOPES` default.
- No multi-project sharing and no data model change.
- No UI changes in this repo.
- No change to the generic `IndexInfo` WRITE rule or to other datasource types' routes.
- No scope narrowing for `integration` auth, and no re-consent of existing rows.
- No change to `update_index` itself.

## Risks

- Unchecked: whether the tenant can grant less than requested and whether `oauth_custom` apps accept read scopes. Verify before the plan.
- Whether a refresh token is stored is unverified.
- No router tests exist for SharePoint endpoints. Needed: member same-value update (200), member flips visibility or moves project (403), the three allowed roles, outsider update (403), omitted `read_only` keeps the stored value, write-scope token with `read_only=true` rejected.
