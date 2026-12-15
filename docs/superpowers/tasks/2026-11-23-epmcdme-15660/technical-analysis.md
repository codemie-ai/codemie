# Technical Research

**Task**: sharepoint datasource read-only project-sharing (EPMCDME-15660)
**Generated**: 2026-11-23
**Research path**: filesystem

---

## 1. Original Context

Jira EPMCDME-15660, Story.

Summary: Enable creation and project sharing of SharePoint data sources with read-only access

Description: Users need to create a SharePoint data source that has read-only access to its configured SharePoint content and share this data source with a project. This enables project members to use SharePoint knowledge safely without being granted permissions to modify SharePoint files or lists.

Preconditions:
* A user has permissions to create a data source and manage its project availability.
* A SharePoint integration or connection is available.
* The target project exists and the user can configure project resources.

Scenarios of Use:
1. The user opens the data source creation flow.
2. The user selects SharePoint as the data source type and configures the SharePoint connection and content scope.
3. The user selects Read-only access for the data source.
4. The user selects a target project with which to share the data source.
5. The user creates the data source.
6. Project members can access and use the shared SharePoint data source for retrieval or other supported read operations.
7. Project members cannot modify the connected SharePoint content through this data source.

Affected Areas:
* SharePoint data source creation flow
* Data source access-permission configuration
* Project resource sharing and visibility
* Authorization enforcement for SharePoint operations

Acceptance Criteria:
1. Users can create a SharePoint data source with Read-only access selected.
2. A SharePoint data source configured as read-only can be shared with a selected project during creation or after creation.
3. The shared data source is visible and usable by authorized members of the selected project.
4. Read-only access prevents any operation that modifies SharePoint content through the data source.
5. The UI clearly displays the data source's read-only access mode and the project(s) with which it is shared.
6. Unauthorized users and users outside the selected project cannot access the shared data source.
7. Existing SharePoint data-source creation and project-sharing workflows remain unaffected.

Repository note: backend `codemie`; UI is in sibling repo `../codemie-ui` (impact noted only).

---

## 2. Codebase Findings

### Existing Implementations

Purpose A: create a SharePoint datasource (indexing).
- `src/codemie/rest_api/routers/index/kb_sharepoint.py:63` `POST /index/knowledge_base/sharepoint` builds `SharePointDatasourceProcessor` and schedules a background index. The same file has the update/reindex route (`UpdateKnowledgeBaseSharePointRequest`).
- Request models: `IndexKnowledgeBaseSharePointRequest` (`rest_api/models/index.py:1545`, extends `IndexKnowledgeBaseRequest:1456`) and `UpdateKnowledgeBaseSharePointRequest` (`:1790`).
- Persisted config: `SharePointIndexInfo` (`:186`), stored in the JSON column `IndexInfo.sharepoint` (`:331`). Fields: site_url, include_pages/documents/lists, max_file_size_mb, files_filter, auth_type (integration | oauth_codemie | oauth_custom), oauth ids, token fields. `_update_sharepoint_fields` (`:853`) copies updates into it.
- Processor: `datasource/sharepoint/sharepoint_datasource_processor.py` (`SharePointProcessorConfig`, `check_sharepoint_connection`), loader `datasource/loader/sharepoint_loader.py`. The datasource only reads from SharePoint and indexes into Elasticsearch; the loader is a Graph read path.
- Other consumers of the SharePoint datasource: `triggers/actors/datasource.py`, `triggers/bindings/*`, `service/iac_export/exporters/datasource/sharepoint.py:34` (`SharePointSpec`, type `knowledge_base_sharepoint`), `datasource/datasources_config.py`.
- "Read-only" or "access mode" field on datasource models: none found (grep `access_mode|read_only|readonly` in `rest_api/models/index.py`, `codemie_tools/sharepoint`, `rest_api/models/settings.py`).

Purpose B: share a datasource with a project.
- `IndexInfo.project_space_visible` (`index.py:312`), request field at `:1460` (default False), update field at `:1801`. `IndexInfo.is_shared_with` (`:1363`) = user in `project_name` and `project_space_visible`. Listing filters on it (`:1048`, `:1066`). `SearchFields.PROJECT_SPACE_VISIBLE` (`:59`).
- Project is `IndexInfo.project_name`; there is one project per datasource. Moving it uses `new_project_name` plus `_validate_project_change` (`routers/index/_common.py:165`, checks the target project exists). `is_managed_by` = project admin (`:1360`).
- Access abilities are evaluated in `core/ability.py` (`:103`, `:281`).
- Sharing already works at creation (`project_space_visible`) and after creation (update route). Whether a project admin or only the owner can change it is not checked here.

Purpose C: enforce no modification of SharePoint through a datasource.
- Datasource (indexer) path: read-only in behaviour. The only SharePoint write capability found is the separate agent tool:
  - `codemie_tools/sharepoint/tools.py:91` `SharePointTool` takes any Graph method; `execute` (`:252`) labels non-GET as "write". `is_safe` (`:102`) uses `_http_method_is_safe` (`codemie_tools/base/codemie_tool.py:108`), which is only an auto-approval hint, not enforcement.
  - `configs/config.py:558` `SHAREPOINT_OAUTH_SCOPES` defaults to `Sites.ReadWrite.All Files.ReadWrite.All`. The comment says ReadWrite is required for the agent tool.
  - Toolkit: `codemie_tools/sharepoint/toolkit.py`; credentials: `SharePointCredentials`/`SharePointConfig`, from Settings (integration).
- No link found between a SharePoint `IndexInfo` and `SharePointTool`. The tool is configured from an integration setting, not from a datasource id.

### Decisions Already in the Code
- Sharing is a boolean plus a single `project_name`, not a list of projects (`index.py:312`). AC5 says "project(s)".
- Datasource type options are stored per type in typed JSON columns on one `IndexInfo` table. The convention is a new Pydantic field plus an update in `_update_sharepoint_fields` and the exporter. Per-type request models are separate (`index.py:1545`).
- Credentials come from user or project integrations (`SettingsService.get_sharepoint_creds`, `kb_sharepoint.py:84`) or per-request OAuth tokens. Tokens are stored encrypted in the processor (`_encrypt_oauth_token`).
- Alembic migrations exist for each datasource type, e.g. `src/external/alembic/versions/c9b887e959ba_sharepoint_datasource.py`. A JSON-column field needs no schema change; the SharePoint info sits in a `PydanticType` column.
- Write tool audit logging: logger line at `tools.py:~270`, no per-request deny.

### Task Statements Checked Against the Code
- "SharePoint data source ... read-only access" - contradicted in part. The existing datasource has no access-mode concept and indexes read-only by construction; the write-capable component is the separate `SharePointTool` (see above).
- "Project members cannot modify ... through this data source" - unverified as to which operation: nothing found that maps a datasource to a write path. What would settle it: product intent on whether read-only should constrain the agent SharePoint tool or the indexing OAuth scopes.
- "Share with a project during creation or after creation" - holds (`project_space_visible` on create and update).
- "Existing creation and sharing workflows remain unaffected" - keeps in place the mechanisms in Purposes A and B with the consumers listed above.
- "Unauthorized users outside the project cannot access" - holds for the existing visibility check (`is_shared_with`, `index.py:1363`); the `ability.py` layer was not traced further.

### Consumers of Changed Contracts
- `SharePointIndexInfo` / `IndexInfo.sharepoint`: `kb_sharepoint.py`, `_update_sharepoint_fields`, `SharePointIndexInfo` use in `IndexListItem` (`index.py:236`), IaC exporter `exporters/datasource/sharepoint.py`, processor, triggers actors, stale-datasource service tests.
- `IndexKnowledgeBaseSharePointRequest` / `UpdateKnowledgeBaseSharePointRequest`: `kb_sharepoint.py`, `routers/index/__init__.py`, the public SDK and UI (sibling repos).
- `SHAREPOINT_OAUTH_SCOPES`: `service/sharepoint_pkce_service.py`, `routers/sharepoint_oauth.py`, `configs/customer_config.py`.

### Architecture and Layers Affected
- Router (`routers/index/kb_sharepoint.py`), models (`rest_api/models/index.py`), processor/loader (`datasource/sharepoint`), agent tool layer (`codemie_tools/sharepoint`), config (`configs/config.py`), IaC export, UI (sibling repo).

### Integration Points
- Microsoft Graph via `requests`; Settings integrations; Redis-backed PKCE OAuth (`sharepoint_pkce_service.py`); Elasticsearch indexing; triggers/cron.

### Patterns and Conventions
- Per-type router modules under `routers/index/`, shared helpers in `_common.py`; `BaseDatasourceProcessor` subclass per type; `CronExpressionValidatorMixin` on request models; typed errors via `ExtendedHTTPException`.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/` present. No SharePoint-specific guide (integration dir lists confluence, jira, xray, etc.). Relevant: `api/rest-api-patterns.md`, `data/database-patterns.md`, `development/security-patterns.md`.

### Architectural Decisions
- Comment at `configs/config.py:558` records why OAuth scopes are ReadWrite. No ADR found for datasource access modes.

### Derived Conventions
- See Patterns above.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/datasource/sharepoint/test_sharepoint_datasource_processor.py`, `test_sharepoint_loader.py`; `tests/codemie_tools/sharepoint/test_tools.py`, `test_models.py`; `tests/codemie/rest_api/routers/test_index.py` (sharepoint helper `_parse_jwt_exp` only); `tests/codemie/service/test_sharepoint_pkce_service.py`, `settings/test_sharepoint_auth_switch.py`; `triggers/actors/test_actor_datasource.py`.

### Testing Framework and Patterns
- pytest (`pytest.ini`), fixtures in `conftest.py` (e.g. `tests/codemie_tools/sharepoint/conftest.py`), unittest.mock patching.

### Coverage Gaps
- No router-level tests found for the SharePoint create/update endpoints; no tests for project visibility on SharePoint datasources specifically.

---

## 5. Configuration and Environment

### Environment Variables
- `SHAREPOINT_PKCE_ENABLED`, `SHAREPOINT_OAUTH_CLIENT_ID`, `SHAREPOINT_OAUTH_TENANT_ID`, `SHAREPOINT_OAUTH_SCOPES` (`configs/config.py:551-558`).

### Configuration Files
- `configs/customer_config.py` references SharePoint.

### Feature Flags and Deployment Concerns
- PKCE flag requires Redis; off by default.

---

## 6. Risk Indicators

- The task assumes an access-mode concept; none exists (`index.py`). Where "read-only" is enforced is an open product question: the indexer reads only, the agent `SharePointTool` can write, and the two are not linked by datasource.
- Speculative: enforcement for AC4 may live in the `SharePointTool` or in OAuth scopes rather than the datasource, which would widen the change surface to the tools and PKCE layers.
- Datasource sharing is one `project_name` plus a boolean, but AC5 says "project(s)" (see Decisions).
- `SHAREPOINT_OAUTH_SCOPES` default is ReadWrite and is shared by all SharePoint OAuth flows (keeps an existing mechanism in place; consumers in Consumers section).
- Shared `SharePointIndexInfo`/request models are consumed by IaC export, triggers, and the UI/SDK; any contract change affects them (AC7).
- No router tests for the SharePoint endpoints.
- UI impact (`../codemie-ui`): the creation form, access-mode display, and project selector; not analysed here.

---

## 7. Summary for Complexity Assessment

The SharePoint datasource lives in the index router (`kb_sharepoint.py`), the `IndexInfo`/`SharePointIndexInfo` models, and a processor/loader that only reads from SharePoint. Project sharing already exists as `project_space_visible` plus `project_name`, supported at creation and on update. No access-mode or read-only field exists anywhere in the datasource models.

The write-capable SharePoint component is the separate agent `SharePointTool` (any Graph HTTP method), with a ReadWrite OAuth scope default. It is not linked to a SharePoint datasource in the code found. So the gap is between the task's wording ("operations modifying SharePoint content through the data source") and what a datasource does today. That decides whether the change stays in router/model layers or reaches the tools and OAuth layers.

Test posture: processor, loader, tool and PKCE are covered; the router endpoints and visibility for SharePoint are not. Changes to shared request/response models touch IaC export, triggers, and the UI/SDK in sibling repos.

---

## 8. External References

None named by the task.
