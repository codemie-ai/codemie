# Technical Research

**Task**: assistant mcp_servers MCPServerConfig masking SENSITIVE_VALUE_MASK sensitive_prompt_variables assistant versions compare publish sub-assistants mcp test
**Generated**: 2026-11-30
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-18036 (Bug, Critical) — Assistant responses return inline MCP server secrets (config.headers values, config.env values, config.auth_token) unmasked. Mask them with SENSITIVE_VALUE_MASK (codemie/core/constants.py) in GET /v1/assistants/id/<id>, GET /v1/assistants/slug/<slug> (incl. nested_assistants via NestedAssistantResponse.mcp_servers), GET /v1/assistants/<id>/versions, /versions/<n>, /versions/<v1>/compare/<v2> (incl. differences and change_summary), and any other endpoint returning an assistant/version with mcp_servers. Write paths: PUT /v1/assistants/<id> mask-back (match server by name, header by name, env by key; keep stored value only when destination config.url, config.command, config.args, mcp_connect_url unchanged else 400; mask never stored; apply before AssistantVersionCompareService.requires_re_review and before has_configuration_changes in Assistant.update_assistant, same place as restore_existing_encrypted_values); POST /v1/assistants (create/clone) with mask -> 400 naming server and field; POST /v1/assistants/<id>/marketplace/publish SubAssistantPublishSettings.mcp_servers mask-back in _apply_sub_assistant_settings (rest_api/routers/assistant/_sub_assistants.py) before the 409 approved/pending check; POST /v1/assistants/mcp/test gets optional assistant_id in MCPServerCheckRequest, WRITE check, then fill masked values. Mask on a copy, not on loaded DB object (_build_assistant_detail_response in rest_api/routers/assistant/catalog.py mutates in place today). Follow service/assistant/sensitive_prompt_variables.py pattern. Rollback copies stored values server-side (regression test). Check: AssistantListResponse has no mcp_servers; marketplace moderation detail returns only MCP names; _track_assistant_management_metric uses str(mcp.config) with repr=False. Out of scope: skills, workflows, encryption at rest, hiding config from viewers, permission changes, inline toolkit credentials. UI (codemie-ui, separate repo): send assistant_id with testMCP in src/store/assistants.ts, show 400 messages, env variables section sends mask back unchanged. Need to verify every claim in the ticket against current code, and find other endpoints/paths that return or accept assistant mcp_servers (e.g. export, marketplace, A2A agent card, assistant templates/prebuilt, chat/conversation responses, sub-assistant settings, assistant configuration in workflows), and whether MCPServerConfig has auth_token/headers/env and repr=False.

---

## 2. Codebase Findings

Paths below are under `src/codemie/` unless they start with `tests/`.

### Existing Implementations

**Purpose A — a secret stored on an assistant is shown as a mask on read**
- `core/constants.py:75` `SENSITIVE_VALUE_MASK = "********"`. Used by `service/assistant/sensitive_prompt_variables.py` and `rest_api/routers/marketplace_management.py:50`.
- `service/assistant/sensitive_prompt_variables.py` covers prompt variables only:
  - `get_masked_prompt_variables` (:89) works on a copy: it calls `model_dump()` and puts the mask in `default_value` when `is_sensitive` is set and the value is truthy.
  - `mask_sensitive_prompt_variables` (:124) writes the mask back onto the loaded objects in place.
  - Callers: `rest_api/routers/assistant/catalog.py:260` (detail) and `service/assistant/inline_credentials.py:47` (copy variant).
- `rest_api/routers/assistant/catalog.py:234` `_build_assistant_detail_response`, shared by by-id (:291) and by-slug (:305):
  - It mutates the loaded `Assistant`: it sets `user_abilities`, the toolkit `settings_config`, `nested_assistants` (:172–177) and the prompt-variable mask.
  - It then serializes with `jsonable_encoder(assistant)` (:274). `mcp_servers` passes through unchanged.
- Marketplace moderation detail `EntityReviewDetail` (`marketplace_management.py:~1822`) is an allow-list:
  - MCP servers appear as names only (`mcp_server_names`, :2257).
  - Prompt variables go through `_mask_prompt_variables` (:~1926–1940).
- IaC export `service/iac_export/exporters/assistant.py:192` `_mcp_config_spec` already redacts MCP config:
  - `headers` and `env` go through `redact_positional_map`: each non-empty value that is not a placeholder becomes `env:IDENT_KEY` (`service/iac_export/redaction.py:219,250`). `{{...}}` placeholders are kept.
  - `auth_token` becomes `env_ref`. `command`, `url` and `args` go through `redact_positional`.
  - An `auth_config` that holds a credential raises `ExportError`.
- Inline-credential detection: `service/assistant/inline_credentials.py:27` and `service/inline_credentials_collector.py:37–63` report MCP `settings`/`mcp_connect_auth_token` credential_values and `config.env` **key names** only (`env_vars=list(server.config.env.keys())`).
- **Nothing found** that masks `MCPServerConfig.headers`, `.env` or `.auth_token` in any API response. Searched: `SENSITIVE_VALUE_MASK`, `mask`, `headers`, `auth_token` in `src/codemie/rest_api` and `src/codemie/service`.

**Purpose B — a mask sent back on write keeps the stored secret**
- `restore_existing_encrypted_values` (`sensitive_prompt_variables.py:65`):
  - Matches by `var.key`, only when `is_sensitive` is set and the value equals the mask, and copies in the stored value. A key with no stored value keeps the mask (no error).
  - Single caller: `rest_api/routers/assistant/management.py:535`.
  - It runs after `encrypt_prompt_variables_in_request` (:530), which skips the mask, and before `requires_re_review`.
  - Convention recorded in `.ai-run/guides/api/endpoint-conventions.md:42`.
- No mask-back exists for `mcp_servers` (searched for the mask in `management.py`, `_sub_assistants.py` and `generation.py`).

**Purpose C — the MCP test runs with stored secrets**
- `POST /v1/assistants/mcp/test`:
  - Handler: `rest_api/routers/assistant/generation.py:200–203`. Request: `MCPServerCheckRequest` (`rest_api/models/assistant.py:472`), with the single field `mcp_server`.
  - It calls `MCPServerTester(request, user).test()` → `run_test(allow_inline_credentials=True)` (`service/mcp/mcp_tester.py:94`).
  - No assistant lookup and no permission check beyond `authenticate`.
- Second constructor of `MCPServerCheckRequest`: `service/mcp_config_service.py:552`, which tests catalog servers.

**Data shapes**
- `MCPServerConfig` (`service/mcp/models.py:222`), as declared in the model:

  | Fields | `repr` |
  |---|---|
  | `url` :240, `args` :245, `headers: dict[str,str]` :248, `env: dict[str,Any]` :256, `auth_token` :266, `auth_config` :282, `mcp_config_id`, `allow_issuer_prefix_match` | `repr=False` |
  | `command`, `type`, `single_usage`, `tools`, `audience`, `allow_user_context` | included |

  `mcp_config_name` and `bucket_key` are also `exclude=True`. The description of `headers` says values may hold `{{variable}}` placeholders, resolved from `env` or integrations (:251–254).
- `MCPServerDetails` (`rest_api/models/assistant.py:177`) has `name`, `config: MCPServerConfig`, `mcp_connect_url`, `command`, `arguments: str` (a free string), `settings: SettingsBase`, `mcp_connect_auth_token: SettingsBase` and more.
  - Names are not validated as unique within a list.
  - `settings` and `mcp_connect_auth_token` carry `credential_values`. These are not in the ticket's field list.
- Holders of `list[MCPServerDetails]`:

  | Holder | Location |
  |---|---|
  | `AssistantRequest.mcp_servers` | :362 |
  | `SubAssistantPublishSettings.mcp_servers` | :504 |
  | `NestedAssistantResponse.mcp_servers` | :656 |
  | `Assistant.mcp_servers` | :765 (Postgres `PydanticListType`) |
  | `AssistantConfiguration.mcp_servers` | :1521 (versions table) |
  | virtual-assistant request | :1743 |
  | workflow assistants | `core/workflow_models/workflow_models.py` |
  | skills | `rest_api/models/skill.py` |

### Decisions Already in the Code
- Masking happens on the loaded entity in place, not on a response copy (`catalog.py:260` → `sensitive_prompt_variables.py:137–139`). Alternative: copy then mask, as `get_masked_prompt_variables` does. Reason: none found.
- Version endpoints return SQLModel rows as stored, with no response filtering:
  - `AssistantVersionService.get_version` (`service/assistant/assistant_version_service.py:156`) and `get_version_history` (:209) return `AssistantConfiguration` / `AssistantVersionHistoryResponse` (`assistant.py:1609`).
  - `compare_versions` (`assistant_version_compare_service.py:137`):
    - It returns both full configs plus `DeepDiff(..., verbose_level=2).to_dict()`. That diff holds old and new **values** under `values_changed` and `dictionary_item_added`.
    - `_generate_summary` (:258) outputs field paths and counts only. Paths can contain dict keys, i.e. header names and env keys (`_extract_field_path`, :310).
- Prompt variables are not in `AssistantConfiguration` (:1482–1536), so version endpoints never needed masking before.
- The detail path stores versioned configuration in two places (the `assistants` row and the `assistant_configurations` rows); `has_configuration_changes` (:68) compares the request against the current version row with `DeepDiff` (:111 dumps `request.mcp_servers` in full).
- `sanitize_for_save` (`service/mcp/access_control.py:327`) only validates and returns the servers unmutated (`endpoint-conventions.md` row).
- Clone is client-side. `POST /v1/assistants` receives the full body. `source_assistant_id` (`assistant.py:385`) is used only for clone telemetry (`management.py:253`); no server-side copy exists.

### Task Statements Checked Against the Code
- **"MCPServerConfig has auth_token/headers/env and repr=False"** — holds (`service/mcp/models.py:248,256,266`).
- **"_build_assistant_detail_response mutates in place"** — holds (`catalog.py:260`; also `nested_assistants`, `user_abilities` and toolkits).
- **"apply before requires_re_review and before has_configuration_changes in Assistant.update_assistant, same place as restore_existing_encrypted_values"** — holds as an ordering:
  1. `restore_existing_encrypted_values` at `management.py:535`.
  2. `requires_re_review` at ~:555.
  3. `_commit_assistant_update` at :565 → `AssistantRepository.update` (`assistant_repository.py:229`) → `Assistant.update_assistant` (`assistant.py:1244`) → `has_configuration_changes` (:1255).

  `update_assistant` has a single caller (`assistant_repository.py:242`).
- **"mask-back in _apply_sub_assistant_settings before the 409 approved/pending check"** — contradicted on placement. In `_publish_sub_assistants` (`_sub_assistants.py:278`):
  - Phase 1 runs `MCPAccessControlService.validate_on_save(settings.mcp_servers)` (:319–320). When `gate_armed`, it then runs `_reject_unreviewed_sub_assistant_changes` (:83). That function returns 409 when the `model_dump` of `settings.mcp_servers` differs from the stored one (:100).
  - `_apply_sub_assistant_settings` (:113, MCP assignment :137–139) runs in phase 2, from `_publish_single_sub_assistant` (:180), after the 409 check.
  - Caller: `rest_api/routers/assistant/marketplace.py:627`.
- **"MCPServerCheckRequest gets optional assistant_id"** — today it has only `mcp_server` (`assistant.py:472`). Consumers: `generation.py:203` and `mcp_config_service.py:552`.
- **"AssistantListResponse has no mcp_servers"** — holds for the model (`assistant.py:599`), but `GET /v1/assistants` returns `mcp_servers`:
  - `minimal_response` defaults to `False` (`catalog.py:94`). The repository then returns full `Assistant` rows (`assistant_repository.py:222`), and the route returns a raw `JSONResponse` (:144), which bypasses `response_model=list[AssistantListResponse]`.
  - So the list returns `mcp_servers` (and prompt variables, which are not masked here) for every assistant in scope, including marketplace scopes.
  - codemie-ui `indexAssistants` defaults to `minimal_response = false` (`codemie-ui/src/store/assistants.ts:262`). Some other calls pass `true` (:588, :1009, :1115).
- **"marketplace moderation detail returns only MCP names"** — holds (`marketplace_management.py:2257`).
- **"_track_assistant_management_metric uses str(mcp.config) with repr=False"** — holds with one addition:
  - It builds `f"{mcp.config}_{mcp.arguments}"` (`rest_api/routers/assistant/_shared.py:134`). Pydantic `__str__` leaves out `repr=False` fields, so `headers`, `env`, `auth_token`, `url` and `args` are omitted.
  - `MCPServerDetails.arguments` (a free string) is appended raw.
- **"Rollback copies stored values server-side"** — holds:
  - `rollback_to_version` (`assistant_version_service.py:233`) reads `target_config.mcp_servers` from the versions table.
  - `restore_mcp_servers` (`access_control.py:285`) returns non-links as-is and copies links with only `enabled=False` changed.
  - It writes through `update_assistant_config_fields` (:374, :399), with no request body involved.
- **"nested_assistants via NestedAssistantResponse.mcp_servers"** — partly unverified:
  - `_enrich_nested_assistants` (`catalog.py:172`) assigns full `Assistant` instances from `Assistant.get_by_ids` (`assistant.py:1372`) to a field typed `list[NestedAssistantResponse]` (:774). The emitted JSON shape therefore depends on how pydantic serializes a mismatched instance. A serialization test settles it.
  - Nested prompt variables and nested toolkit credentials are not masked today: `mask_sensitive_prompt_variables` touches only the top level.
- **Other surfaces:**

  | Surface | Status | Evidence |
  |---|---|---|
  | A2A agent card | no MCP data | `rest_api/a2a/utils.py:224`, no `mcp` reference |
  | Prebuilt/templates | no `mcp_servers` | `rest_api/models/prebuilt_assistants.py` has no `mcp_servers` reference; `/assistants/prebuilt` :328/:341, TEMPLATES scope :119 |
  | Conversations | no `mcp_servers` | `AssistantDetails` in `rest_api/models/conversation.py` has no `mcp_servers` reference |
  | Marketplace ES index | not indexed | `service/marketplace_management/marketplace_index_sync.py` has no `mcp_servers` reference |
  | IaC export | redacted already | see Purpose A |
  | Workflows (`workflow.py`, `service/mcp/workflow_yaml_editor.py`) and skills | carry `mcp_servers` | task marks them out of scope |
- **"Out of scope: inline toolkit credentials"** — the MCP-level `settings.credential_values` and `mcp_connect_auth_token.credential_values` on `MCPServerDetails` are neither toolkit credentials nor in the ticket's field list. They stay returned as stored.
- **UI statements (codemie-ui)** — `testMCP` posts `{ mcp_server }` only (`codemie-ui/src/store/assistants.ts:967–969`): holds.

### Consumers of Changed Contracts
- `Assistant.mcp_servers` read for execution or compute must keep real values:

  | Consumer | Location |
  |---|---|
  | `_ask.py` copy | :119 `Assistant(**assistant.model_dump())` |
  | `apply_version_to_assistant` | `assistant_version_service.py:438` |
  | `assistant_service.py` | :431 |
  | `service/mcp/toolkit_service.py` | — |
  | `history_projection_service.py` | :143 |
  | `conversation_analysis_service.py` | :464 |
  | `assistant_share_service.py` | :141 |
  | `_track_mcp_usage_*` | `management.py:691–721` |
  | `llm_assessment_service.py` (names) | :304 |
  | `entity_adapter.py` (ids) | :154 |

  None of these goes through the detail-response path.
- `MCPServerCheckRequest`: `generation.py:203`, `mcp_tester.py:94`, `mcp_config_service.py:552`.
- `AssistantVersionCompareResponse` (`assistant.py:1618`): built only by `compare_versions`, returned by `versions.py:96`.
- `SubAssistantPublishSettings.mcp_servers`: read at `_sub_assistants.py:100, 137–139, 319–320`.

### Architecture and Layers Affected
- Router:
  - `rest_api/routers/assistant/catalog.py`: detail and list.
  - `versions.py`: history, version and compare.
  - `management.py`: create and update.
  - `_sub_assistants.py` and `marketplace.py`: publish.
  - `generation.py`: MCP test.
- Service: `service/assistant/sensitive_prompt_variables.py` (pattern), `assistant_version_compare_service.py`, `assistant_version_service.py`, `assistant_repository.py` (list wrapper), `service/mcp/mcp_tester.py`.
- Models: `rest_api/models/assistant.py` (`MCPServerCheckRequest`, response models).

### Integration Points
- MCP-Connect is reached through `MCPToolkitService.get_mcp_server_tools` from the tester, and needs real header, env and token values.
- Permission checks use `check_user_can_access_assistant(user, assistant, "update", Action.WRITE)` (`rest_api/routers/utils.py:120`); the same call is used at `management.py:509` and in rollback.

### Patterns and Conventions
- Helpers are module functions with function-local imports of `SENSITIVE_VALUE_MASK` and `EncryptionFactory` (`sensitive_prompt_variables.py`).
- Errors are raised as `ExtendedHTTPException(code, message, details, help)`. Example: the 409 at `_sub_assistants.py:104–110`.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/api/endpoint-conventions.md:42` documents restoring a masked prompt variable on PUT. Row :44 says `sanitize_for_save` only validates.
- `.ai-run/guides/testing/testing-patterns.md` asks for a seam test at each callsite of a policy helper, per branch.

### Architectural Decisions
- The `EntityReviewDetail` docstring (`marketplace_management.py:~1822`) records an allow-list decision: `toolkits` and `mcp_servers` embed credentials and raw MCP arguments, so the moderation view exposes names and counts only.

### Derived Conventions
- Mask value: the shared constant. Mask-back key: a natural key (`var.key`). A masked value with no stored counterpart passes through silently (prompt variables).

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/service/assistant/test_sensitive_prompt_variables.py` (17 tests): the helper units.
- `tests/codemie/rest_api/routers/test_assistant_prompt_variable_wiring.py`: handler wiring for create, update and detail, with real helpers and fake encryption and persistence. Closest template.
- `tests/codemie/rest_api/routers/test_assistant.py:1583–1610`: a masked PUT keeps the stored value, including a double PUT. At :1110 the test patches `catalog.mask_sensitive_prompt_variables`.
- `tests/codemie/service/assistant/test_assistant_version_compare_service.py` (21 tests), `test_assistant_version_compare_metadata.py`, `test_marketplace_re_review_triggers.py`.
- `tests/codemie/rest_api/routers/test_sub_assistant_mcp_validation.py` (5 tests), `tests/codemie/service/assistant/test_sub_assistant_publish_persistence.py`.
- `tests/codemie/service/mcp/test_mcp_tester.py` (32 tests), `tests/codemie/service/test_mcp_config_service_test_capability.py`.
- `tests/codemie/rest_api/routers/test_assistant_versions_rollback_report.py` (3 tests).
- `tests/codemie/rest_api/routers/test_marketplace_management_security.py`, `test_export_roundtrip.py`.

### Testing Framework and Patterns
- pytest with `unittest.mock.patch` on module paths, plus `SimpleNamespace` and `MagicMock` collaborators. The tests are mock-based, with no real Postgres.

### Coverage Gaps
- No test asserts MCP header, env or auth_token values in any response.
- No router test calls `check_mcp_server` (`generation.py:203`).
- No test covers `GET /v1/assistants` with `minimal_response=false` content.
- No test covers how `nested_assistants` is serialized in the detail response.

---

## 5. Configuration and Environment

### Environment Variables
None found in the feature area.

### Configuration Files
- `mcp_commands_config` holds the allowed commands and paths (`service/mcp/models.py:218–219`).
- The customer config component `mcpCustomServersDisabled` is read in `access_control.py:257`.

### Feature Flags and Deployment Concerns
- `is_approval_gate_armed()` decides whether the sub-assistant 409 check runs (`_sub_assistants.py`, phase 1).
- Secrets are not encrypted at rest for MCP config: `PydanticListType` JSONB. Out of scope per the task.

---

## 6. Risk Indicators

- `GET /v1/assistants` returns full `Assistant` rows by default, including `mcp_servers`, and is not named in the ticket's endpoint list (`assistant_repository.py:222`, `catalog.py:144`). See *Task Statements*.
- Sub-assistant publish ordering: the 409 comparison (`_sub_assistants.py:100`) runs before `_apply_sub_assistant_settings`. A mask sent for an APPROVED or PENDING sub-assistant would differ from the stored value under the current dump comparison.
- `compare_versions` exposes values through `differences` (DeepDiff `verbose_level=2`). `change_summary` paths include header names and env keys, but no values.
- In-place mutation in `_build_assistant_detail_response`: execution paths copy and reuse the loaded `Assistant` (`_ask.py:119`, `assistant_version_service.py:438`). No cache of loaded assistants was found.
- `nested_assistants` holds `Assistant` instances under a `NestedAssistantResponse` annotation (`catalog.py:174`, `assistant.py:774`). The serialized shape is unverified, and nested prompt variables are not masked.
- `MCPServerDetails.settings` / `mcp_connect_auth_token` `credential_values` and the free-text `arguments` (`_shared.py:134` metric) are outside the ticket's field list. They stay in place. See *Task Statements*.
- Header values may be `{{var}}` placeholders (`models.py:251`). IaC export treats placeholders as non-secret (`redaction.py:224`); the ticket's rule masks every header value.
- Server names are not unique within `mcp_servers`, which affects matching by name.
- Speculative: `MCPServerCheckRequest` gains a field used by two constructors (`generation.py:203`, `mcp_config_service.py:552`).

---

## 7. Summary for Complexity Assessment

The change touches the router layer: assistant catalog detail and list, the versions router, management create and update, sub-assistant publish, and the MCP test. It also touches the service layer: `sensitive_prompt_variables`-style helpers, the version compare and version services, and the repository list wrapper, plus one request model in `rest_api/models/assistant.py`. The pattern to follow already exists for prompt variables: mask on read, restore on PUT by natural key, using `SENSITIVE_VALUE_MASK`. IaC export already redacts the same three MCP fields with different semantics (env refs, with placeholders kept). No masking of MCP config exists anywhere in API responses.

Several ticket statements hold: the config fields and their `repr=False`, the in-place mutation, the update ordering, the moderation detail showing names only, rollback copying stored values, and the metric omitting the secret fields. Three findings change the scope picture:
- The default `GET /v1/assistants` list returns full `mcp_servers`.
- In sub-assistant publish, the 409 check precedes `_apply_sub_assistant_settings`.
- `compare_versions.differences` carries raw values.

Nested assistants are serialized from full `Assistant` instances, and the resulting shape is unverified.

Test coverage is good for the prompt-variable masking pattern, the compare service, sub-assistant MCP validation and the MCP tester, all mock-based. There are no tests for MCP secret values in responses, for the `/assistants/mcp/test` router, or for the full-list response. The key risks are endpoint completeness (list, nested, compare diff) and write-path ordering, especially in sub-assistant publish.

---

## 8. External References

- `codemie-ui/src/store/assistants.ts` (resolved, `/Users/bohdan_maliar/Projects/codemie-dev/codemie-ui/src/store/assistants.ts`):
  - `testMCP(mcpServer)` posts `v1/assistants/mcp/test` with body `{ mcp_server: mcpServer }` (:967–969); the type is at :194.
  - `indexAssistants(..., minimal_response = false, ...)` sends `&minimal_response=${minimal_response}` (:262, :279).
  - Other list calls send `minimal_response=true` (:588, :1009, :1115).
- `codemie/core/constants.py`: in-repo (`src/codemie/core/constants.py:75`), `"********"`.
