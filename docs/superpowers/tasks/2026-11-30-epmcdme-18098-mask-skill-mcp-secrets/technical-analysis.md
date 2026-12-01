# Technical Research

**Task**: skills mcp secrets masking (EPMCDME-18098)
**Generated**: 2026-11-30
**Research path**: filesystem

---

## 1. Original Context

Implement backend part for https://jiraeu.epam.com/browse/EPMCDME-18098

Ticket body (fetched from Jira, EPMCDME-18098, Bug, "[G0] Skill responses return inline MCP server secrets (headers, env, auth token) unmasked"):

Problem: A skill can list the MCP servers it needs (Skill.mcp_servers, rest_api/models/skill.py, a list of MCPServerDetails). An inline server holds secrets in config.headers values, config.env values and config.auth_token. These are plain values in MCPServerConfig (service/mcp/models.py). GET /v1/skills/<skill_id> returns SkillDetailResponse. Skill.to_detail_response copies mcp_servers into it with no masking. So every user who can open a skill can read the inline MCP secrets of its author. Same defect as EPMCDME-18036, which repairs it for assistants (skills left out because they have their own endpoints and write paths).

Expected: Apply the rules of EPMCDME-18036 to skills:
* Mask every non-empty config.headers value, config.env value and config.auth_token with SENSITIVE_VALUE_MASK in every skill response. Keys stay visible.
* On update, a masked value keeps the stored value of the same server name and key, only when config.url, config.command, config.args and mcp_connect_url are unchanged. Otherwise the request fails with 400.
* A create or import that holds a masked value fails with 400 and names the server and field. The mask is never stored.
* Use the masking and mask-back helpers that EPMCDME-18036 adds (already on the current branch history: see commits EPMCDME-18036 and docs/stories/2026-11-30-mask-assistant-mcp-secrets/story.md, docs/superpowers/tasks/2026-11-30-epmcdme-18036-mask-assistant-mcp-secrets/spec.md).

To check during implementation: the full list of skill endpoints that return mcp_servers (detail, list, versions or export, if they exist) and skill write paths (create, update, import, publish). How the UI edits MCP servers of a skill.

Acceptance criteria:
* Each skill response with an inline MCP server returns masked values for the author and for every other reader. Keys unchanged.
* Update with the mask and an unchanged destination keeps the stored values. With a changed destination it fails with 400.
* Create or import with a masked value fails with 400, and the mask is never stored.
* Automated tests cover these cases, including a reader who is not the author.
Depends on EPMCDME-18036.

Additional finding from our UI review (agreed scope for the backend part): the UI skill form reuses the assistant MCP editor, whose Test (POST /v1/assistants/mcp/test, body field assistant_id) and Select Tools (POST /v1/assistants/mcp_tools?assistant_id=...) calls got an optional assistant_id in 18036 so masked values are filled from the stored assistant. A saved skill has no equivalent, so once skill responses are masked, Test / Select Tools on a saved skill would send masked values and get 400. Research whether those endpoints need an optional skill_id (WRITE check on the skill, same fill rule as the assistant_id path) and how the 18036 implementation of assistant_id is built so it can be reused.

Notes: Python backend repo (FastAPI/SQLModel). Do not write or run tests in research. The tree has two unrelated dirty files (.ai-run/sdlc-factory/doctor.json, .codemie/codemie-cli.config.json) - ignore them.

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A: a skill response never shows inline MCP secrets**
- Nothing masks skill MCP config today. Skill responses that carry `mcp_servers` (OpenAPI baseline `tests/codemie/rest_api/router_guards/baselines/openapi.json`, walked for `MCPServerDetails` in 2xx responses) are exactly four, all returning `SkillDetailResponse`:
  - `GET /v1/skills/{skill_id}` `routers/skill.py:377` -> `SkillService.get_skill_by_id` `service/skill_service.py:415`
  - `POST /v1/skills` `routers/skill.py:427` -> `create_skill` `skill_service.py:529` (returns at :601)
  - `PUT /v1/skills/{skill_id}` `routers/skill.py:446` -> `update_skill` `skill_service.py:689` (returns at :753)
  - `POST /v1/skills/import` `routers/skill.py:488` -> `import_skill` `skill_service.py:860` -> `create_skill`
- All four build the response through the single method `Skill.to_detail_response` `rest_api/models/skill.py:720` (`mcp_servers=self.mcp_servers or []` at :744). `SkillDetailResponse.mcp_servers: list[MCPServerDetails]` at `models/skill.py:547`.
- Responses that do NOT carry `mcp_servers` (checked): list `GET /v1/skills` (`SkillListResponse`, `models/skill.py:509`, `to_list_response` :696), `GET /v1/assistants/{id}/skills` and assistant detail `skills` (`SkillBasicInfo`: id, name, description), user reactions (`routers/user.py:390`, `SkillReactionResponse`), export `GET /v1/skills/{id}/export` (frontmatter name and description plus content only, `skill_service.py:927`), bundle preview (`SkillBundlePreviewResponse`, no MCP), companion-files endpoints, publish/unpublish (`BaseResponse`, `skill_service.py:1323`), generate/refine endpoints. Skills have no versions endpoint and no version table.
- IaC export `service/iac_export/exporters/skill.py:41` calls `SkillService.get_skill_by_id` but `SkillSpec` has no MCP field; unaffected by masking.
- Reaction routes (`routers/skill.py:694,709`) call `get_skill_by_id` only for the access check.

**Purpose B: the real secrets keep working for the runtime** (consumers of the stored values, must not receive masked data)
- `ToolkitService._merge_skill_mcp_servers` `service/tools/toolkit_service.py:456` merges `skill.mcp_servers` into the assistant's servers at chat time, deduped by name.
- `SkillContributionsResolver` `service/skills/skill_contributions.py:140-152` reads `skill.mcp_servers` from `SkillRepository.get_by_ids`.
- Both read ORM `Skill` rows, not `SkillDetailResponse`.

**Purpose C: a masked value sent back on update keeps the stored one; create/import with a mask fails 400.** Helpers already on the branch (`service/assistant/mcp_secrets.py`, 378 lines, pure functions over `MCPServerDetails`; module name and signature are assistant-neutral):
- `mask_mcp_servers(servers) -> list[MCPServerDetails] | None` :160, deep copy, never mutates the input. Also `mask_mcp_server_payloads(dicts)` :124 (used by catalog on serialized dicts).
- `restore_masked_secrets(request_servers, stored_servers) -> list[MCPServerDetails]` :350, matches by name, then visible fields, then destination; raises `ExtendedHTTPException` 400 via `masked_secrets_error`.
- `find_masked_fields(servers) -> list[(name, field)]` :313 and `masked_secrets_error(offenders)` :297 (400, message "MCP server secrets are masked and cannot be used. Enter these values again. <server>: <fields>").
- Rules it applies: masks non-empty `config.headers`/`config.env` values, `config.auth_token`, credential-named keys under `config.auth_config` (D12), and `credential_values` of `settings` and `mcp_connect_auth_token`; mask is `SENSITIVE_VALUE_MASK` and the ten-star legacy mask also counts as masked on write (`is_masked` :54). Destination is wider than the ticket's four fields: also top-level `command`/`arguments`, `use_custom_config`, `mcp_config_id`, `integration_alias`, ids of the two integration sections, non-secret `auth_config` values, clear-text `env` changes, and any other unknown field (fail closed) (`_destination` :214, `_NON_DESTINATION_FIELDS` :34). Id-referenced integrations are exempt from the 400 (`_checked_slots` :181).
- Distance from the purpose: the helpers have no assistant dependency except type imports; `_rebuild_server` :140 uses `MCPServerDetails` from `models/assistant.py`, the same class `Skill.mcp_servers` uses.

**Purpose D: test / tools-list on a saved entity gets masked values filled from the stored one** (how 18036 built `assistant_id`)
- `MCPServerCheckRequest` `models/assistant.py:472`: `mcp_server: MCPServerDetails`, `assistant_id: str | None = None` (field added by 18036).
- `resolve_mcp_server_for_call(mcp_server, assistant_id, user)` `routers/utils.py:130`, the single shared piece: without `assistant_id` -> `find_masked_fields` and `masked_secrets_error` (400) before any call; with it -> `get_assistant_by_id_or_raise` (404) -> `check_user_can_access_assistant(user, assistant, "update", Action.WRITE)` (:121; 403) -> `restore_masked_secrets([mcp_server], assistant.mcp_servers)[0]`. Result is a copy for the call only, nothing persisted.
- Callers: `POST /v1/assistants/mcp/test` `routers/assistant/generation.py:201-208` (body `assistant_id`, calls `MCPServerTester(request.model_copy(update={"mcp_server": resolved}), user)`); `POST /v1/assistants/mcp_tools` `routers/assistant/toolkits.py:132-176` (body is a bare `MCPServerDetails`, so `assistant_id` is a `Query(default=None)` param).
- Other constructor of `MCPServerCheckRequest`: `service/mcp_config_service.py:552` (catalog test, no assistant); `MCPServerTester` `service/mcp/mcp_tester.py:94` does not read `assistant_id`.
- Skill equivalents: none. A skill lookup/WRITE check exists as `SkillService._get_skill_or_raise` `skill_service.py:155` (404) and `_raise_if_no_access(user, skill, Action.WRITE)` :143 (403); `Ability` grants `Skill` WRITE to OWNED_BY, MANAGED_BY, ADMIN (`core/ability.py:198-202`). `routers/utils.py` does not import `SkillService` today.
- UI (sibling repo `/Users/bohdan_maliar/Projects/codemie-dev/codemie-ui`, branch `main`, no 18036 UI changes yet): `src/store/assistants.ts:528` `getMcpTools(mcpServer)` posts the bare server to `v1/assistants/mcp_tools` with no query; `:969` `testMCP` posts `{ mcp_server }` with no `assistant_id`. Skill form `src/pages/skills/components/SkillForm.tsx:106,150,371-374` reuses the assistant MCP editor (`showMcpServers`), keeps `mcp_servers` in react-hook-form from `initialData.mcp_servers` (`hooks/useSkillForm.tsx:72`) and sends the whole `mcp_servers` array on both create (:179) and update (:198). So a masked GET round-trips through the form into PUT unchanged. New-skill form and `CreateSkillPopup.tsx` send `mcp_servers: []`. Skill detail page renders servers via `getToolkitFromMcpServers(skill.mcp_servers, true)` (`SkillDetails.tsx:60`), names/tools only.

**Other touched code**
- `MCPAccessControlService.sanitize_for_save` `service/mcp/access_control.py:327`: validates (restricted mode) and returns `list(servers)`; skill create calls it at `skill_service.py:577`, update at :737-738 (after `_build_skill_updates` :664-686 has put request servers in `updates`). In `update_assistant` 18036 placed restore directly after `sanitize_for_save` (`management.py` ~:523).
- `SkillRepository.update` `repository/skill_repository.py:397` does `setattr` for every key in `updates`; `Skill.mcp_servers` column is `PydanticListType(MCPServerDetails)` (`models/skill.py:599`, `models/base.py:300`), so loaded stored values are `MCPServerDetails` instances.
- `SkillService.update_skill` loads the stored skill with `SkillRepository.get_by_id` (:700) before the WRITE check (:708).

### Decisions Already in the Code

- Convention (18036): mask on a copy at response build, never on the loaded entity (spec D17; `catalog.py` `_mask_response_secrets` on `jsonable_encoder(assistant)`). For skills the equivalent seam is the one method `to_detail_response`, which already builds a new `SkillDetailResponse` from the entity.
- Convention (18036): write side = restore after `sanitize_for_save`, before persist; create/clone = `find_masked_fields` then `masked_secrets_error`, before any save (`management.py` create ~:317; `execution.py` virtual assistant).
- Convention (18036): shared helper lives under `service/assistant/` and `routers/utils.py` holds the route-level resolver; callers elsewhere (workflows, skills) are explicitly out of scope in the 18036 spec (NG1) and `_OUT_OF_SCOPE_PREFIXES = ("/v1/workflows", "/v1/skills")` in `tests/codemie/rest_api/routers/test_assistant_mcp_secrets_wiring.py` (registry test over OpenAPI routes reaching `MCPServerDetails`).
- Decision D4/D19 (18036 spec): destination is wider than the ticket text lists (see Purpose C). The ticket says "config.url, config.command, config.args and mcp_connect_url"; the helper compares more. "Use the helpers" therefore takes the wider rule.
- Skill model has no version history and no re-review flow (assistant update's `requires_re_review` / version creation have no skill counterpart); skill update is a direct column write.
- Skill import (`.md`) has no MCP data: `_parse_frontmatter` extracts only name and description, `import_skill` builds `SkillCreateRequest` without `mcp_servers` (`skill_service.py:914`). Skill bundle import preview carries none either.
- Data direction: stored skill servers are in `Skill.mcp_servers` (entity), the request carries `SkillCreateRequest.mcp_servers` (`models/skill.py:249`) / `SkillUpdateRequest.mcp_servers` (`:316`, `None` = untouched). The assistant helper already takes request and stored lists in that shape.

### Task Statements Checked Against the Code

- "GET /v1/skills/<id> returns SkillDetailResponse; to_detail_response copies mcp_servers with no masking": holds (`routers/skill.py:377-392`, `models/skill.py:744`).
- "Every user who can open a skill can read the author's secrets": holds; READ is granted to SHARED_WITH (PUBLIC, or PROJECT members) in `models/skill.py:643` and `core/ability.py:198`.
- "Skill list / versions / export, if they exist": list exists and has no `mcp_servers`; no versions endpoint; export has no MCP; see Purpose A.
- "Skill write paths (create, update, import, publish)": create, update carry `mcp_servers`; import creates a skill with an empty `mcp_servers` (cannot hold a mask today); publish changes only visibility/categories (`skill_service.py:1346-1352`). Create/import with a masked value: import path reaches `create_skill`, so a check in `create_skill` covers both.
- "On update, a masked value keeps the stored value only when url/command/args/mcp_connect_url are unchanged": holds in spirit, but the 18036 helper's destination rule is wider (keeps a mechanism of purpose C in place: `restore_masked_secrets` and its consumers: assistant update, publish of sub-assistants, `resolve_mcp_server_for_call`). A skill reusing it gets the wider rule.
- "Use the masking and mask-back helpers that 18036 adds (already on the branch)": holds; `service/assistant/mcp_secrets.py` is committed on branch EPMCDME-18098 (git diff to `main` shows it). `Depends on EPMCDME-18036` is met only by this branch carrying those commits (the branch contains 18036 commits up to `5d7eba101a`).
- "The UI skill form reuses the assistant MCP editor, whose Test and Select Tools got an optional assistant_id": backend side holds (generation.py:208, toolkits.py:139-142); the UI in `codemie-ui` main does not send it yet (store/assistants.ts:528, :969).
- "A saved skill has no equivalent, so Test / Select Tools on a saved skill would send masked values and get 400": holds. With `assistant_id` absent, `resolve_mcp_server_for_call` calls `find_masked_fields` and returns 400 (`routers/utils.py:133-137`); the skill id is not accepted by any field today. Note a skill's UI test sends the form's `MCPServerDetails`, and `MCPServerCheckRequest` has no `skill_id`.
- "Does the 18036 `assistant_id` fill rule extend": `restore_masked_secrets` is entity-agnostic; only the lookup (`get_assistant_by_id_or_raise`) and permission (`check_user_can_access_assistant(... Action.WRITE)`) are assistant-specific.

### Consumers of Changed Contracts

- `Skill.to_detail_response` `models/skill.py:720`: callers `skill_service.py:426` (detail), :601 (create), :753 (update); tests `tests/codemie/service/test_skill_service.py:2196-2224` (toolkits only, no MCP asserts). No other caller in `src`.
- `SkillDetailResponse` consumers: routers `skill.py:380,430,449,491`; `iac_export/exporters/skill.py:41` (no MCP); `SkillService.get_skill_by_id` also used by react routes (`routers/skill.py:694,709`) and IaC export.
- `SkillService.create_skill` (:529) callers: router, `import_skill` (:914), tests `test_skill_service.py:908-966` (`TestSkillMcpGovernance`, uses `sample_skill`, patches `SkillRepository`).
- `SkillService._build_skill_updates` tested at `test_skill_service.py:2113` with `request.mcp_servers = [mcp_server]` and a mocked skill.
- `MCPServerCheckRequest` (constructed at `mcp_config_service.py:552` and `generation.py:204`; a new optional field is backward compatible there) and `resolve_mcp_server_for_call` (callers `generation.py:208`, `toolkits.py:174`); tests `tests/codemie/rest_api/routers/test_assistant_mcp_check.py`, `test_assistant_mcp_tools.py`.
- OpenAPI snapshot `tests/codemie/rest_api/router_guards/baselines/openapi.json`, test marked `@pytest.mark.enterprise` (`test_openapi_snapshot.py`); 18036 refreshed it in `42c4a7242d` for `assistant_id`. Any new request field changes it.
- Registry test `test_assistant_mcp_secrets_wiring.py:541-631`: `_OUT_OF_SCOPE_PREFIXES` includes `/v1/skills`, so the four skill routes are exempt from the "reaches MCPServerDetails => must be in `_MASKED_ROUTES`" check today.
- Runtime readers of `Skill.mcp_servers` that must keep real values: `toolkit_service.py:456-480`, `skill_contributions.py:140-152`.

### Architecture and Layers Affected

Router (`routers/skill.py`, `routers/assistant/generation.py`, `routers/assistant/toolkits.py`, `routers/utils.py`), service (`service/skill_service.py`, `service/assistant/mcp_secrets.py`), model/DTO (`models/skill.py`, `models/assistant.py`), repository untouched (`SkillRepository.update` is generic).

### Integration Points

- `skill_service` -> `service/assistant/mcp_secrets` (new dependency direction; the helper is imported by assistant routers today, `TYPE_CHECKING` imports of `models.assistant` inside it).
- `routers/utils.py` imports `service.assistant.mcp_secrets` and `models.assistant`; it would need a skill lookup (`SkillService` or `Skill.find_by_id`) to resolve a skill id.
- No external services involved; MCP contact happens in `MCPServerTester` / `MCPToolsInfoService` after resolution.

### Patterns and Conventions

- Function-local imports and pure functions in the helper; tests mock-based in the style of neighbours (`test_skill_service.py` uses `MagicMock(spec=SkillRepository)`, patches `SkillRepository.*`, a non-admin user fixture with `config.ENV="dev"` autouse; route wiring tests in `test_assistant_mcp_secrets_wiring.py` call handlers directly with faked collaborators).
- No code comments, no feature docs in repo (user memory rules).

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/` exists. Skill-relevant: `api/rest-api-patterns.md`, `api/endpoint-conventions.md`, `development/security-patterns.md`, `development/error-handling.md`, `testing/testing-patterns.md` (P0 per AGENTS.md task classifier: API, Security, Testing). No guide covers MCP secret masking; the 18036 story/spec are the record.

### Architectural Decisions
`docs/stories/2026-11-30-mask-assistant-mcp-secrets/story.md` and `docs/superpowers/tasks/2026-11-30-epmcdme-18036-mask-assistant-mcp-secrets/spec.md`: D1-D24 (masking scope, D4 destination guard, D5 create 400, D6/D18 test and tools with `assistant_id` plus WRITE check, D7 skills and workflows out of scope for 18036, D12 credential-key rule, D17 mask on a copy). Spec "Open risks" notes the UI must send `assistant_id`.

### Derived Conventions
See Section 2, Patterns and Conventions.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/service/test_skill_service.py` (create/update/get; MCP only in `TestSkillMcpGovernance` :908-966 and `_build_skill_updates` :2113).
- `tests/codemie/rest_api/routers/test_skill_router.py` (parsing helpers only, no MCP).
- `tests/codemie/rest_api/models/test_skill_response_format.py` (no MCP).
- 18036 reference suites: `tests/codemie/service/assistant/test_mcp_secrets.py` (881 lines, helper), `tests/codemie/rest_api/routers/test_assistant_mcp_secrets_wiring.py` (631 lines, non-owner reader, update/create seams, route registry), `test_assistant_mcp_check.py`, `test_assistant_mcp_tools.py`.

### Testing Framework and Patterns
pytest with unittest.mock; handler-level calls with faked repositories; `MASK = "********"` constants and a `_server(name, token, header, env)` builder in the wiring test; `load_guarded_app_dump()` for OpenAPI-driven registry checks.

### Coverage Gaps
No test asserts skill responses are masked, nor skill create/update restore behavior, nor a non-owner reader of a skill, nor a skill-keyed test/tools call. Per user memory, SDLC runs write tests; this research did not write or run any.

---

## 5. Configuration and Environment

### Environment Variables
None found for this feature (grep of `mcp_secrets`, `SENSITIVE_VALUE_MASK`, skill service). `config.ENV` affects admin semantics in tests only.

### Configuration Files
`SENSITIVE_VALUE_MASK` in `core/constants.py:75`. Restricted MCP mode via `customer_config` in `MCPAccessControlService` (`access_control.py`) affects `sanitize_for_save` on skill create/update.

### Feature Flags and Deployment Concerns
No flag in 18036 for masking. No migration or stored-data change in the existing code path (mask is applied on read; stored values stay real).

---

## 6. Risk Indicators

- Existing mechanism kept in place: `restore_masked_secrets` destination rule (wider than the ticket's four fields) and its consumers: assistant update, sub-assistant publish, `resolve_mcp_server_for_call` (Section 2, Purpose C).
- The registry test `_OUT_OF_SCOPE_PREFIXES` in `test_assistant_mcp_secrets_wiring.py` exempts `/v1/skills`; the four skill routes are in the OpenAPI "reaching MCPServerDetails" set, so the exemption and `_MASKED_ROUTES` interact with this change.
- Skill update persists whatever `_build_skill_updates` returns, and `SkillRepository.update` does `setattr` for the column on every send; a no-op re-send of a masked list produces the same column write as today (audit-persistence memory: compare per-request SQL).
- Update order: restore must see the stored skill loaded at `skill_service.py:700` before `sanitize_for_save` output is saved; `update_skill` runs `_raise_if_no_access` WRITE at :708 first.
- `import_skill` never carries `mcp_servers` today, so ticket wording "create or import with a masked value" is only reachable through `POST /v1/skills` (and the import route if a request model gains MCP data).
- Dependency on 18036 being merged: helpers are present on this branch only via 18036 commits; `docs/.../18036` spec lists skills as a non-goal.
- `routers/utils.py` has no skill lookup; both `assistant_id` and a skill identifier on one call is an unspecified case in the code today (Speculative: the request model would need a rule for both set).
- Speculative: `openapi.json` baseline (enterprise-marked test) needs regeneration if a request field or query parameter is added.
- UI dependency: until `codemie-ui` sends the new identifier (and `assistant_id` too, today absent), Test / Select Tools on a saved entity return 400 for masked values.
- Speculative: masked values are not cleared when a skill's MCP server is deleted and re-added by name with changed destination (400 by D4), same as assistants.

---

## 7. Summary for Complexity Assessment

The change touches the skill router/service/DTO layers and optionally two assistant-route files plus the shared resolver. Read side: all four skill responses that carry `mcp_servers` are built by the single `Skill.to_detail_response`. Write side: two service methods (`create_skill`, `update_skill`) already call `sanitize_for_save`; `import_skill` goes through `create_skill` and carries no MCP data. The 18036 helpers (`mask_mcp_servers`, `restore_masked_secrets`, `find_masked_fields`, `masked_secrets_error`) are entity-agnostic and already operate on the same `MCPServerDetails` type that `Skill.mcp_servers` stores. The test/tools-list reuse point is `resolve_mcp_server_for_call` plus an optional field on `MCPServerCheckRequest` and a query param on `mcp_tools`; only the lookup and permission check are assistant-specific. Skill WRITE is a known pattern (`SkillService._raise_if_no_access`, `Ability` Skill rules). No new schema, migration, or env var is evident in existing code.

Technical novelty is low: a repeat of the 18036 pattern in a smaller surface (no versions, no re-review, no nested entities, list endpoint has no MCP). The risk is concentrated in the shared `routers/utils.py` resolver, the route registry test exemption, the OpenAPI snapshot, and the wider-than-ticket destination rule of the reused helper.

Test posture: no existing test covers skill MCP masking or a non-owner skill reader; the neighbouring suites are mock-based and give a clear style to follow (18036 wiring and helper suites). The test/tools-list endpoints have assistant coverage that a skill variant can mirror.

---

## 8. External References

Task named: the Jira ticket (EPMCDME-18098, body inlined in task_context; not fetched from the URL), `docs/stories/2026-11-30-mask-assistant-mcp-secrets/story.md` (resolved, read the first 80 lines), `docs/superpowers/tasks/2026-11-30-epmcdme-18036-mask-assistant-mcp-secrets/spec.md` (resolved, read in full). Facts used:
- Spec definitions: MCP secrets = non-empty `config.headers`/`config.env` values, `config.auth_token`, credential keys of `config.auth_config`, `credential_values` of `settings` and `mcp_connect_auth_token`. Mask is `SENSITIVE_VALUE_MASK`; ten-star also masked on write.
- Spec design: helper `mask_mcp_servers`, `find_masked_fields`, `restore_masked_secrets`; test/tools use optional `assistant_id` with `check_user_can_access_assistant(user, assistant, "update", Action.WRITE)` and `restore_masked_secrets` against the stored server of the same name; without it any masked secret is a 400 before the server is contacted; the restored copy is for the call only.
- Spec non-goals: "Skills and workflows (EPMCDME-18098, -18099)"; codemie-ui changes delivered separately.
- Story context line: skills were left out because they have their own endpoints and write paths.
