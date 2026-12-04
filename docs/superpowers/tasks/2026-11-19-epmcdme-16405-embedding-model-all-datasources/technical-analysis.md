# Technical Research

**Task**: knowledge-base update embedding_model datasource
**Generated**: 2026-11-19
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-16405 (Bug, In Progress) — "Add embedding_model to remaining knowledge-base update requests (parity with Confluence/SharePoint)".
Description: Knowledge-base update (PUT) requests for seven datasource types — Jira, Xray, Azure DevOps Wiki, XWiki, Azure DevOps Work Item, Git FAQ, Google — do not accept `embedding_model`, so an edited embedding-model selection is not persisted (FastAPI strips it; picker resets to default). Models in src/codemie/rest_api/models/index.py: UpdateKnowledgeBaseJiraRequest, ...XrayRequest, ...AzureDevOpsWikiRequest, ...XWikiRequest, ...AzureDevOpsWorkItemRequest, ...GitFaqRequest, ...GoogleRequest. Add optional string `embedding_model` (default null) and forward non-empty values as `embeddings_model=request.embedding_model` to `update_index()`, following the Confluence approach. File and SharePoint already have the field and need no change.
Original ACs: (1) each of the seven accepts embedding_model and persists a non-empty selection via update_index; (2) omitting it leaves stored model unchanged; (3) empty string does not trigger an update_index call; (4) API/router-level regression tests cover persistence and omission for each type or a representative sample; (5) File and SharePoint behavior unchanged.

UPDATED FACTS (override anything older in the ticket/story):
- MR !4530 (EPMCDME-12558, squash commit 8418d9b1) is MERGED into main (2026-11-17) and is in the current HEAD (HEAD == origin/main). It fixed the Confluence edit path only: added embedding_model to the Confluence update request, forwards it to update_index(), adds a full-reindex guard: a CHANGED model is rejected with HTTP 422 unless full_reindex=true (reason: queries would embed with the new model against vectors built with the old one; users must use Reindex, not plain Save, to apply a changed model). Tests cover changed, unchanged, omitted, empty and legacy-null model. It deliberately keeps the field OUT of Confluence IaC export because SDK/CDK schemas don't support it yet.
- DECISION (user, 2026-11-19): the seven types must MATCH Confluence: changed model without full_reindex=true -> 422; unchanged/omitted/empty/legacy-null pass. This replaces the earlier story decision D5/AC11/AC12 (save with a warning). No warning mechanism.
- Jira comment (Viktor Voloshyn, 2026-11-18) and an attached story at /mnt/c/Users/DmytroMelnyk4/Downloads/EPMCDME-16405/sdlc-story-story.md (plus an older sdlc-analysis-technical-analysis.md in the same dir) were written BEFORE the merge and wrongly say Confluence is unfixed on main / the 12558 branch is unmerged. Treat them as hints only, verify everything against the current code. Useful from them: the three update_index forwarding styles (Jira, Xray, ADO Wiki, ADO Work Item, XWiki, SharePoint always call update_index; Confluence/Git FAQ/Google call it only when a field is provided); Git FAQ and Google build a params dict so embedding_model must be added there and must NOT join _GIT_FAQ_SOURCE_FIELDS; Git FAQ /reindex route reuses the Git FAQ update model; shared guards: IaC export round-trip check (test_export_roundtrip.py) and API contract baseline (router_guards/baselines/openapi.json); frontend (codemie-ui) already sends embedding_model on every edit; no SDK/CDK change in scope (field to be listed as not-exported for types whose exporters lack it).
- Study the merged MR !4530 implementation (git show 8418d9b1) as the reference pattern: how the guard compares against the stored model, legacy-null handling, where it lives (reusable helper vs inline), and which tests it added; assess whether the seven types can share one helper.

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A — a user's edited embedding model is accepted and stored on KB update (reference: Confluence, MR !4530 / 8418d9b1)**
- `models/index.py:1709-1719` `UpdateKnowledgeBaseConfluenceRequest.embedding_model: Optional[str] = None` (line 1716).
- `routers/index/kb_atlassian.py:199-218` `_require_full_reindex_for_embedding_model(request, kb_index, full_reindex)` — module-private helper, typed to the Confluence request. Rules: returns if `not request.embedding_model` (None and "" pass) or `full_reindex` true; compares `request.embedding_model == (kb_index.embeddings_model or llm_service.default_embedding_model)` so a legacy-null stored model is treated as the current default; otherwise raises `ExtendedHTTPException(422, "Changing the embedding model requires a full reindex", details names `request.name`, help "Re-send ... full_reindex=true")`. Only `full_reindex` bypasses it (`resume_indexing` does not).
- `kb_atlassian.py:249` helper called after the 404 check and `_validate_project_change`, before `update_index` (so a rejected request writes nothing). `kb_atlassian.py:252-270` `update_index` called only if any of description / project_space_visible / cql / setting_id / `request.embedding_model` (truthiness) / new_project_name is set; forwards `embeddings_model=request.embedding_model`.
- `kb_atlassian.py:36` is the only router module that imports `llm_service` (`codemie.service.llm_service.llm_service`).
- `models/index.py:894-926` `IndexInfo.update_index(..., embeddings_model=None, **kwargs)`: `if embeddings_model: self.embeddings_model = embeddings_model` — falsy values never overwrite; always runs `self.update()`, sets `last_reindex_date`, and `sync_guardrail_assignments_for_entity` on every call.
- SharePoint (`kb_sharepoint.py:232-290`, model `models/index.py:1790-1802`): field present, forwarded unconditionally as `embeddings_model=request.embedding_model` (line 274); NO full-reindex guard. File (`models/index.py:1660`, `kb_files.py:42`) has the field; not read further (out of scope).

**Purpose B — the seven update routes today (none has the field; `embedding_model` is absent from all seven request models, openapi baseline confirms `False` for each)**

| Type | Request model (`models/index.py`) | Route / flags | update_index style | file:line |
|---|---|---|---|---|
| Jira | 1722 | `PUT /index/knowledge_base/jira`, `full_reindex`, `incremental_reindex` | unconditional | `kb_atlassian.py:302-390` (call ~350) |
| Xray | 1736 | `.../xray`, `full_reindex`, `incremental_reindex` | unconditional | `kb_atlassian.py:400-` |
| ADO Wiki | 1749 | `.../azure_devops_wiki`, both flags | unconditional | `kb_azure_devops.py:86-` (call ~113) |
| ADO Work Item | 1777 | `.../azure_devops_work_item`, both flags | unconditional | `kb_azure_devops.py:198-` |
| XWiki | 1763 | `.../xwiki`, `full_reindex` only | unconditional | `kb_xwiki.py:92-` (call ~134) |
| Git FAQ | 1584 | `.../git_faq`, `full_reindex` | conditional on `update_params` dict | `kb_git_faq.py:116-137` builds dict via `_git_faq_update_params`; call at ~179 |
| Google | 1623 | `.../google`, `full_reindex` | conditional on inline `update_params` dict | `kb_google.py:168-` (dict ~196-206) |

- Unconditional handlers: `description` is `str = Field(default="")` on Jira/Xray/ADO/XWiki models, so these always call `update_index` (and `.update()`, guardrail sync) even for an empty request. Today's call is not gated on any field.
- Jira handler (`kb_atlassian.py`) resolves creds and, if `custom_fields`, runs `check_jira_query` (can raise 422) between the 404 check and `update_index`.
- Git FAQ: `_GIT_FAQ_SOURCE_FIELDS = ("link","branch","files_filter","setting_id")` at `kb_git_faq.py:90`; a provided source field without `full_reindex` gives 422 "FAQ source fields require a full reindex" (the same pattern as the Confluence guard, different code). `_git_faq_update_params` is a module function taking untyped `request`.
- Google: `kb_google.py:196-206` builds `update_params` only from description / project_space_visible / new_project_name / guardrail_assignments.
- Reindex paths reuse the stored index: processors are built with `index=`/`index_info=` of the already-updated row. `_init_index` on an existing index does not reset `embeddings_model` (`confluence_datasource_processor.py:~335`); `BaseDatasourceProcessor` reads `self.index.embeddings_model` (`base_datasource_processor.py:706, 760`); Git FAQ builder passes `embedding_model=index_info.embeddings_model` (`kb_git_faq.py:109`). So a model stored by `update_index` before the reindex is the model used by `reprocess`. Google `/google/reindex` uses `ReIndexKnowledgeBaseRequest` (`models/index.py:1616`), no model field.
- Git FAQ `PUT /git_faq/reindex` (`kb_git_faq.py:212-`) takes `UpdateKnowledgeBaseGitFaqRequest` but builds the processor from stored `index_info.embeddings_model`; it never reads request fields besides name/project_name.
- Incremental flows: Jira, Xray, ADO Wiki, ADO Work Item expose `incremental_reindex`; the Confluence guard is keyed on `full_reindex` only.

**Purpose C — IaC export of datasource specs (shared guard)**
- Already export `embedding_model`: Xray (`service/iac_export/exporters/datasource/xray.py:30,38`), Git FAQ (`git_faq.py:32,42`), SharePoint (`sharepoint.py:44,66`), code (`code.py`). 
- Not exporting it (no `embedding` hit): `jira.py`, `azure_devops_wiki.py`, `azure_devops_work_item.py`, `xwiki.py`, `google.py`; Confluence deliberately excluded (`confluence.py`; comment at `test_datasource.py:163`).
- Guards that enumerate update-request fields: `tests/.../routers/test_export_roundtrip.py:1131-1175` (`_ds_requests`, `DS_KB_CASES`, `DS_NOT_EXPORTED = {new_project_name, guardrail_assignments, access_token}`, `DS_CONFLUENCE_NOT_EXPORTED = DS_NOT_EXPORTED | {"embedding_model"}` at line ~1182; selected per case at ~1304) and `tests/.../exporters/datasource/test_datasource.py` (`NOT_EXPORTED` line 57, `_assert_covers(spec, model, not_exported=...)` line 69, per-type tests at 175-230; Confluence passes `not_exported={"embedding_model"}` and asserts `"embedding_model" not in spec`, line 165-166).

**Other touched code**
- `tests/codemie/rest_api/router_guards/baselines/openapi.json` — exact-text baseline; MR !4530 added the Confluence `embedding_model` property (anyOf string/null, title "Embedding Model"); regeneration command `python -m tests.codemie.rest_api.router_guards.regenerate_baselines` (per `router_guards` helper docstring). Seven request schemas lack the property today. The Git FAQ update schema is shared by `PUT /git_faq` and `PUT /git_faq/reindex`, so both routes' request bodies change.
- `tests/codemie/rest_api/routers/test_contract_baseline.py:130-147` — PUT smoke cases for google, git_faq, confluence, jira, xray, ADO wiki, xwiki, ADO work item, sharepoint (status/keys; not the schema text).
- `routers/index/_common.py` — shared route helpers (`_validate_project_change`, `_update_datasource_scheduler`, message constants `INDEX_NOT_FOUND_*`, `EDIT_SUCCESSFUL`); imports `ExtendedHTTPException`, `status`, `User`; does NOT import `llm_service`.

### Decisions Already in the Code
- Convention for "changed vector-affecting setting needs full reindex": 422 `ExtendedHTTPException` with message/details/help, raised before any write (`kb_atlassian.py:199-218`; `kb_git_faq.py:165-176`). Reason recorded in the helper docstring and MR !4530 (query/vector model mismatch).
- Legacy-null stored model is compared as `llm_service.default_embedding_model` (property read at request time) — `kb_atlassian.py:208`; test `test_update_confluence_null_stored_model_is_compared_as_default`.
- Empty string is "absent": guard and `update_index` condition both use truthiness (`kb_atlassian.py:205, 257`), `update_index` ignores falsy (`models/index.py:925`).
- SharePoint and File: field accepted, no guard (not changed by !4530 or this task; AC5).
- Field kept out of Confluence IaC export, listed per-type in guard tests (`DS_CONFLUENCE_NOT_EXPORTED`); reason: SDK/CDK schemas lack it (comment `test_export_roundtrip.py:~1179`).
- Handler style differs per module (unconditional vs `update_params`-gated); none found documenting why.
- Guard-helper location: inline in the router module that owns the Confluence route (`kb_atlassian.py`), typed to the Confluence request, not in `_common.py`. Alternative (shared in `_common.py`) not taken in !4530; no recorded reason.

### Task Statements Checked Against the Code
- "Seven models lack `embedding_model`" — holds (`models/index.py:1584, 1623, 1722, 1736, 1749, 1763, 1777`; baseline lacks the property).
- "File and SharePoint already have the field" — holds (`models/index.py:1660, 1802`); SharePoint has no 422 guard, File not guarded in `kb_files.py`.
- "Follow the Confluence approach: forward non-empty as `embeddings_model=request.embedding_model`" — holds for the call shape (`kb_atlassian.py:269`); `update_index` itself skips falsy.
- AC3 "empty string does not trigger an update_index call" — holds for Confluence/Git FAQ/Google styles (gated); contradicted for Jira, Xray, ADO Wiki, ADO Work Item, XWiki, which call `update_index` unconditionally today (an omitted-field request already calls it). Making those handlers conditional would change their present behaviour; leaving them is what SharePoint does. Existing Confluence tests assert `update_index.assert_not_called()` for omit/empty (`test_index.py` MR !4530 block).
- "Changed model without full_reindex=true -> 422; unchanged/omitted/empty/legacy-null pass" — matches `_require_full_reindex_for_embedding_model`; for the unconditional handlers the guard must sit before their `update_index` call to prevent a write on a rejected request. Only `full_reindex` bypasses; Jira/Xray/ADO also have `incremental_reindex`, and the Confluence helper has no knowledge of it (Confluence has `resume_indexing`, also not a bypass).
- "MR !4530 merged, in HEAD" — holds (`git show 8418d9b1` from HEAD bf8733e8a5 lineage; guard present at `kb_atlassian.py:199`). Story claim "Confluence unfixed on main / 12558 unmerged" — contradicted.
- "Git FAQ and Google build a params dict; field must not join `_GIT_FAQ_SOURCE_FIELDS`" — holds (`kb_git_faq.py:90, 116-137`; `kb_google.py:196-206`).
- "Git FAQ /reindex reuses the Git FAQ update model" — holds (`kb_git_faq.py:213-216`); it ignores the field (builds from stored model).
- "Frontend already sends `embedding_model` on every edit" — unverified (codemie-ui not in this repository; a sibling checkout would settle it). The story cites `useCreateIndex.ts:67-81`, `useEditPopupForm.ts:247`.
- "Xray and Git FAQ exporters export the field; the other five do not" — holds (see Purpose C).
- "SDK/CDK schemas lack the field" — unverified (outside repo; codemie-sdk-python / codemie-cdk specs would settle it). Repo-side evidence: comment in `test_datasource.py:163`.

### Consumers of Changed Contracts
- Seven `UpdateKnowledgeBase*Request` models (new field): constructed in `tests/codemie/rest_api/test_xwiki_index_endpoints.py:44,49,117`, `routers/test_index_git_faq.py:69,158,198,226,255,281`, `models/test_index_models.py`, `test_export_roundtrip.py:1151-1158`, `test_datasource.py:36-41,175-230`; `UpdateKnowledgeBaseGitFaqRequest` also consumed by `reindex_knowledge_base_faq` (`kb_git_faq.py:214`) — field accepted and ignored there. Old callers omit the field; default None keeps them valid.
- `PUT /v1/index/knowledge_base/{jira,xray,azure_devops_wiki,azure_devops_work_item,xwiki,git_faq,git_faq/reindex,google}` request schema → `openapi.json` baseline (exact text; will differ until regenerated).
- IaC export document → apply path: Xray and Git FAQ already put `embedding_model` into the exported spec, and `_ds_body` (`test_export_roundtrip.py:1121`) turns the spec into the PUT body filtered to accepted request fields. Once accepted, the stored value (or None) is sent back: unchanged/None passes a Confluence-style guard; a document edited to a different model without `full_reindex` would now get 422 instead of being silently dropped. Round-trip git_faq uses `full_reindex=true` (`DS_KB_CASES`, line ~1177), the other cases use none. Factories `_ds_xray`/`_ds_git_faq` set no `embeddings_model` (None).
- Existing handler tests that patch `filter_by_project_and_repo` with bare `MagicMock()` indices (`test_index.py:~129-160, 1090-1160`) — guard reads `kb_index.embeddings_model` only when `request.embedding_model` is truthy, so unaffected by omission.
- Existing Confluence test patches `codemie.rest_api.routers.index.kb_atlassian.llm_service` (`test_index.py` `..._null_stored_model_is_compared_as_default`); a helper that moves out of `kb_atlassian.py` would resolve `llm_service` in its new module, so that patch target would no longer intercept it.
- Other readers of the stored `embeddings_model`: `base_datasource_processor.py:706,760`, `datasource_monitoring_callback.py:161,220`, `base_platform_processor.py:397`. None change; they see the value `update_index` stores.

### Architecture and Layers Affected
- API models (`rest_api/models/index.py`) → routers (`rest_api/routers/index/kb_atlassian.py`, `kb_azure_devops.py`, `kb_xwiki.py`, `kb_git_faq.py`, `kb_google.py`) → persistence method `IndexInfo.update_index` (unchanged). Test layer: router tests, IaC round-trip/coverage guards, OpenAPI baseline.

### Integration Points
- `llm_service.default_embedding_model` (`service/llm_service/llm_service.py`) for legacy-null comparison; `ExtendedHTTPException` for 422; `GuardrailService` sync inside `update_index`; IaC exporters under `service/iac_export/exporters/datasource/`. No external service call on this path.

### Patterns and Conventions
- Routers: `kb_index[0]`/`kb_index = results[0]`, 404 `ExtendedHTTPException` with `INDEX_NOT_FOUND_*`, `cron_expression_provided = 'cron_expression' in request.model_fields_set`.
- Optional request fields are `Optional[str] = None`, sometimes placed after `setting_id`.
- Tests patch `codemie.rest_api.routers.index.<module>.KnowledgeBaseIndexInfo.filter_by_project_and_repo`.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/` present; none covers embedding-model editing (grep: only incidental "embeddings" in `faq-git-integration.md:19,56,68`). Relevant: `api/rest-api-patterns.md`, `api/endpoint-conventions.md`, `development/error-handling.md`, `testing/testing-api-patterns.md`, `integration/faq-git-integration.md`.
- MR !4530 shipped `docs/superpowers/tasks/2026-10-14-worktree/{technical-analysis.md,plan.md,...}` (12558 task artifacts, in the commit).

### Architectural Decisions
- None recorded as ADR. The Confluence rule rationale lives in the helper docstring (`kb_atlassian.py:203-205`) and in the user decision of 2026-11-19 (task context).

### Derived Conventions
- Rejections that need `full_reindex` are 422 with message/details/help, raised before writes.
- The IaC guard lists non-exported fields explicitly with a comment naming the missing SDK/CDK support.

---

## 4. Testing Landscape

### Existing Coverage
- Confluence embedding_model (MR !4530), `tests/codemie/rest_api/routers/test_index.py` (~930-1050): persist with `full_reindex=true` (asserts `update_index.call_args.kwargs["embeddings_model"]`), changed w/o reindex → 422 and `update_index.assert_not_called()`, unchanged → 200, legacy-null compared as default (patches `kb_atlassian.llm_service`), omitted → no `update_index`, empty → no `update_index`.
- Jira/Xray/ADO Wiki/ADO Work Item PUT: `test_index.py` ~129-160 (Jira edit + full reindex), ~889, ~1064-1160 (stored setting_id on full reindex), `_ADO_WORK_ITEM_PUT_URL` at 1171. No test asserts `embedding_model` on any of them.
- Git FAQ: `tests/codemie/rest_api/routers/test_index_git_faq.py` (update metadata-only, source fields need full reindex, setting_id clear, `/reindex` route). XWiki: `tests/codemie/rest_api/test_xwiki_index_endpoints.py` (direct handler calls, not TestClient for 84-128).
- Google PUT: only `test_contract_baseline.py:130` smoke; no dedicated update test found (searched `tests` for `knowledge_base/google`).
- Guards: `test_export_roundtrip.py` (parametrized `DS_KB_CASES`), `test_datasource.py`, OpenAPI baseline.

### Testing Framework and Patterns
- pytest (+ pytest-asyncio `@pytest.mark.asyncio`), `fastapi.testclient.TestClient(app)`, `auth_headers` fixture overriding `authenticate`, `unittest.mock.patch` of `KnowledgeBaseIndexInfo.filter_by_project_and_repo` returning `MagicMock` index; assertions via `index.update_index.call_args.kwargs`. Fixtures `auth_headers`/`authenticated_user` are duplicated per test module (`test_index.py`, `test_index_git_faq.py`).

### Coverage Gaps
- No embedding_model test for any of the seven; no Google PUT behaviour test; no test covering `incremental_reindex` combined with a model value; no test for `/git_faq/reindex` ignoring the field.

---

## 5. Configuration and Environment

### Environment Variables
- None found specific to this path (searched `routers/index/` and the update flow). Default model comes from LLM service configuration (`llm_service.default_embedding_model`).

### Configuration Files
- LLM/embedding model configuration is read through `llm_service` (YAML or LiteLLM source per `llm_service.py:~880`); not edited by this task.

### Feature Flags and Deployment Concerns
- None found. Contract baseline regeneration command: `python -m tests.codemie.rest_api.router_guards.regenerate_baselines`. Quality gates per `.ai-run/guides/quality-gates.md`.

---

## 6. Risk Indicators

- Existing mechanism kept in place: the Confluence-typed, module-private helper `_require_full_reindex_for_embedding_model` (`kb_atlassian.py:199`) and its test patch target `kb_atlassian.llm_service`; seven new callers span five router modules (see Consumers).
- AC3 wording ("empty string triggers no update_index call") conflicts with the five unconditional handlers; the "omit/empty → update_index not called" Confluence tests cannot be copied verbatim to them (see Statements).
- Guard placement in unconditional handlers: Jira performs creds lookup and `check_jira_query` before `update_index`; the guard's position relative to those decides whether a rejected request has side effects.
- `incremental_reindex` (Jira, Xray, ADO Wiki, ADO Work Item) is not `full_reindex`; with the Confluence rule, a changed model sent with `incremental_reindex=true` only gets 422.
- Speculative: IaC apply for Xray/Git FAQ documents carrying a different `embedding_model` will start failing with 422 without `full_reindex` where it was silently ignored before.
- Speculative: five exporters (Jira, ADO Wiki, ADO Work Item, XWiki, Google) lack the field, so the two IaC guards need per-type not-exported entries (today the sets are global except Confluence); Xray, Git FAQ stay exported.
- Speculative: Git FAQ `/reindex` request schema changes through the shared model (baseline diff); the route ignores the value.
- OpenAPI baseline is exact-text: any unrelated drift in `openapi.json` surfaces as failure when regenerating.
- codemie-ui behaviour (sends the field on every edit) and SDK/CDK support are unverified from this repository.
- Google has no PUT behavioural test; the XWiki update tests call handlers directly rather than via TestClient.

---

## 7. Summary for Complexity Assessment

The change sits in one repository and three layers: the request models (`rest_api/models/index.py`, seven classes), five router modules (`kb_atlassian.py`, `kb_azure_devops.py`, `kb_xwiki.py`, `kb_git_faq.py`, `kb_google.py`; eight handlers counting Jira/Xray in one file and ADO Wiki/Work Item in another), and tests (router tests, two IaC export guards, the exact-text OpenAPI baseline). `update_index` already persists a non-empty model and ignores falsy ones, so storage is untouched. The reference implementation (MR !4530) is a ~20-line module-private helper plus one conditional and one kwarg in the Confluence handler; the seven handlers split into two styles (five unconditional `update_index` callers; Git FAQ and Google gated on a params dict), and the helper currently lives in `kb_atlassian.py` typed to the Confluence request, while the router `_common.py` hosts other shared route helpers.

Technical novelty is low: the pattern exists, merged, with tests for changed/unchanged/omitted/empty/legacy-null. Test posture is uneven: Confluence has the template tests; the seven have none for embedding_model, Google has no PUT behavioural test, and the shared guards (`test_export_roundtrip.py`, `test_datasource.py`, `openapi.json`) will fail until updated, with Xray and Git FAQ already exporting the field and the other five not.

Key risk factors: AC3 versus the unconditional-handler style, guard placement before side effects in Jira, `incremental_reindex` handling not covered by the reference, the helper's location and test patch target, and IaC apply behaviour for the two types that already export the field. No config, migration, or cross-repo change appears in this repository.

---

## 8. External References

- `/mnt/c/Users/DmytroMelnyk4/Downloads/EPMCDME-16405/sdlc-story-story.md` — resolved, read. Pre-merge story (2026-11-18), used as hints only. Verified against code: handler styles (holds), `_GIT_FAQ_SOURCE_FIELDS` plan note (holds), Git FAQ `/reindex` ignores the field (holds), exporters (Xray and Git FAQ export; Jira, Google, XWiki, ADO Wiki, ADO Work Item do not — holds), "Confluence unfixed / 12558 unmerged" (contradicted), D5/AC11/AC12 warning (superseded by user decision 2026-11-19), model line numbers (stale; current lines in Section 2). Frontend claims (`useCreateIndex.ts:67-81`, `useEditPopupForm.ts:247`) unverified here.
- `/mnt/c/Users/DmytroMelnyk4/Downloads/EPMCDME-16405/sdlc-analysis-technical-analysis.md` — exists, not read (older pre-merge analysis, same hints; superseded).
- `/home/dmytromelnyk4/.claude/plugins/cache/sdlc-factory/sdlc-factory/0.9.25/references/architecture/facts.md` — read; format reference for Section 2.
- Git: `git show 8418d9b1` read in full for `src/` and the touched test files.
