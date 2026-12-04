# EPMCDME-16405: embedding_model on the remaining knowledge-base update requests

## Problem

PUT update requests for Jira, Xray, Azure DevOps Wiki, Azure DevOps Work Item, XWiki, Git FAQ and Google knowledge bases do not declare `embedding_model` (`rest_api/models/index.py:1584, 1623, 1722, 1736, 1749, 1763, 1777`).
FastAPI drops it, so an edited embedding model is never stored. Confluence was fixed by MR !4530 (EPMCDME-12558,
commit 8418d9b1, in HEAD): field accepted, forwarded to `update_index`, and a changed model rejected with 422 unless
the `full_reindex=true` query parameter is set. Reason for the rule: otherwise queries embed with the new model against
vectors built with the old one. File and SharePoint already carry the field and stay as they are. The seven types must
behave like Confluence.

## Behavior

`full_reindex` and `incremental_reindex` are query parameters of the PUT routes, not request-body fields
(`kb_atlassian.py:307-308`, `kb_google.py:173`). Only `embedding_model` goes in the body. `resume_indexing` exists only
on the Confluence route (`kb_atlassian.py:227`); none of the seven routes has it.

For each of the seven PUT routes, with `stored = kb_index.embeddings_model or llm_service.default_embedding_model`:

- `embedding_model` absent, `""` or `null`: nothing changes, the stored model is untouched.
- Equal to `stored` (a legacy null stored model counts as the default): accepted, no model change.
- Different from `stored` and a full reindex that actually runs: stored through `update_index(embeddings_model=...)`;
  the reindex that follows reads the stored model (`base_datasource_processor.py:706, 760`). On Jira, Xray, ADO Wiki
  and ADO Work Item the handlers check `incremental_reindex` first (`kb_atlassian.py:390, 470`,
  `kb_azure_devops.py:157, 267`), so there "actually runs" means `full_reindex=true` and `incremental_reindex` not set.
  On the other three types it means `full_reindex=true`.
- Different from `stored` and no such full reindex (no flag, `incremental_reindex` alone, or both `full_reindex` and
  `incremental_reindex`): HTTP 422 "Changing the embedding model requires a full reindex", same message/details/help
  shape as `kb_atlassian.py:199-218`. Nothing is written.
- Git FAQ `PUT /git_faq/reindex` shares the Git FAQ request model: it accepts the field and ignores it (it builds the
  processor from the stored model, `kb_git_faq.py:212-`). No guard there.

## Design

- Request models: add `embedding_model: Optional[str] = None` to the seven classes.
- One shared helper replaces the Confluence-private `_require_full_reindex_for_embedding_model`: it moves to
  `routers/index/_common.py` with a model-agnostic signature (datasource name, requested model, `kb_index`,
  `full_reindex`), and the Confluence handler calls it. Its rules are unchanged; the helper stays flag-agnostic and
  trusts the boolean it is given. The existing Confluence test that patches `kb_atlassian.llm_service` retargets to
  the module that now resolves `llm_service`.
- Each handler calls the helper right after the 404 check (and `_validate_project_change` where present), before any
  credential lookup, `check_jira_query`, project change or `update_index`, so a rejected request has no side effects.
  Jira, Xray, ADO Wiki and ADO Work Item pass `full_reindex and not incremental_reindex` (the query parameters) as the
  helper's `full_reindex`; XWiki, Git FAQ, Google and Confluence pass `full_reindex`.
- Forwarding: the five handlers that call `update_index` unconditionally (Jira, Xray, ADO Wiki, ADO Work Item, XWiki)
  add `embeddings_model=request.embedding_model` to the existing call and stay otherwise as they are. Git FAQ and
  Google add the field to their `update_params` dict only when truthy, so an empty-only request still makes no
  `update_index` call. In Git FAQ the field is not added to `_GIT_FAQ_SOURCE_FIELDS` (`kb_git_faq.py:90`).
- IaC export: Xray and Git FAQ already export the field and keep doing so. Jira, ADO Wiki, ADO Work Item, XWiki and
  Google do not export it (SDK/CDK schemas lack it, as for Confluence). Their not-exported entries come from one
  shared set of the five types, imported by both `test_export_roundtrip.py` (`DS_NOT_EXPORTED` family) and
  `test_datasource.py` (`not_exported=`), so removing them later touches one place. No exporter change.
- `tests/.../router_guards/baselines/openapi.json` regenerated with
  `python -m tests.codemie.rest_api.router_guards.regenerate_baselines`; the diff must show only the seven new
  properties (Git FAQ appears under both its PUT routes).
- Router tests: the behaviors that apply to all seven types (persist, changed-422, unchanged, omitted, empty,
  legacy-null) are one parametrized test per behavior across the seven types, with per-type setup and fixtures in the
  parameter table, because route flows differ but the assertions per behavior are the same. The incremental-flag cases
  (AC5) are one parametrized test over the four types and the two flag combinations. Cases that cannot be
  parametrized stay separate tests (see AC7).

## Acceptance criteria

1. Each of the seven PUT requests accepts `embedding_model`; a different non-empty value sent with `full_reindex=true` (and, on Jira, Xray, ADO Wiki, ADO Work Item, without `incremental_reindex`) reaches `update_index` as `embeddings_model` (ticket AC1).
2. Omitting the field leaves the stored model unchanged (ticket AC2).
3. An empty string never changes the stored model; on Git FAQ and Google it causes no `update_index` call; on the five unconditional handlers `update_index` is still called as today, with no usable model (ticket AC3, narrowed - see Decisions).
4. A different model without a full reindex that actually runs returns 422, with `update_index` not called, for each of the seven; an unchanged model and a legacy-null stored model equal to the default return 200.
5. On Jira, Xray, ADO Wiki and ADO Work Item, a different model with `incremental_reindex=true` and no `full_reindex`, and with both `full_reindex=true` and `incremental_reindex=true`, each return 422 with `update_index` not called; covered by one parametrized test over type and case.
6. A rejected Jira request performs no credential lookup / query check side effects before the 422.
7. Router-level tests cover persist, changed-422, unchanged, omitted, empty and legacy-null as a parameterized matrix: one parametrized test per behavior across the seven types (a Google PUT behaviour test is new), plus separate non-parametrized tests for: Jira no side effects before 422 (AC6); Git FAQ `update_params` gating (empty-only request makes no `update_index` call); Git FAQ `/reindex` ignoring the field (ticket AC4); Git FAQ processor built after the PUT receives the model that `update_index` stored; and the new Google PUT behaviour coverage.
8. Confluence, File and SharePoint behavior is unchanged; Confluence tests pass against the moved helper (ticket AC5).
9. The IaC round-trip and coverage guards and the OpenAPI baseline pass with the per-type not-exported entries and the regenerated baseline.

## Non-goals

- No change to Confluence rules or File (ticket AC5 requires File and SharePoint unchanged).
- SharePoint is out of scope. It accepts a changed embedding model with no full-reindex guard today (`kb_sharepoint.py:274`), the same inconsistency this ticket removes for the seven types. That is a real gap, not safe behavior; it is left untouched here only because ticket AC5 keeps SharePoint unchanged.
- No warning mechanism and no "save with warning" path.
- No IaC exporter change, no SDK/CDK/UI change; the field is not added to the five exporters lacking it.
- No change to `IndexInfo.update_index` or to reindex processors.
- No guard on Git FAQ `PUT /git_faq/reindex`.
- The five unconditional handlers are not made conditional on request fields.
- No change to the handlers' flag dispatch order (`incremental_reindex` is still checked before `full_reindex`).

## Decisions

- Changed model without a full reindex is rejected with 422, like Confluence, over saving with a warning — user
- Field stays out of IaC export for Jira, ADO Wiki, ADO Work Item, XWiki, Google; Xray and Git FAQ keep exporting it — user
- Shared helper in `_common.py` (Confluence moves onto it) over a per-module copy or a cross-router import of a private function.
- The guard is bypassed only by a full reindex that actually runs (`full_reindex and not incremental_reindex` on the four handlers that dispatch incremental first) over bypassing on the raw `full_reindex` flag, because with both flags set those handlers run an incremental pass that does not re-embed existing vectors.
- `incremental_reindex` alone never bypasses the guard over accepting it, because it does not re-embed existing vectors.
- The caller computes the effective full-reindex boolean and the helper stays flag-agnostic over teaching the helper about `incremental_reindex`, so Confluence (no incremental flag) is untouched.
- Guard runs before credential lookup and `check_jira_query` over after them, so a rejected request has no side effects.
- Unconditional handlers keep calling `update_index` on empty/omitted input over making them conditional; ticket AC3 holds literally only for Git FAQ and Google.
- Git FAQ `/reindex` accepts and ignores the field over guarding it, because it already uses the stored model.
- Git FAQ and Google add the field to `update_params` only when truthy over adding it unconditionally.
- Per-behavior router tests are a parametrized matrix over the seven types over repeated per-type tests; cases tied to one type's flow stay separate tests.

## Risks and assumptions

- Xray and Git FAQ IaC apply documents that carry a different `embedding_model` now get 422 without the `full_reindex` query parameter, where the value was silently dropped before.
- Assumed, not verified here: codemie-ui sends `embedding_model` on every edit (if so, a plain Save after changing the picker now gets 422); SDK/CDK lack the field; how IaC apply passes `full_reindex`.
- A legacy-null stored model is compared with the current default model; if the default changes later, a request carrying the new default reads as unchanged while the vectors are old (inherited from Confluence). When no default is configured, `default_embedding_model` raises `ValueError` (`llm_service.py:1059`), giving a 500 for such a datasource.
- Ticket AC3 is narrowed (see Decisions); the product owner has not yet seen this.
- Jira EPMCDME-12558 still shows Ready for Prod (fix version Prod 2.69.0) although merged; do not describe it as shipped.
