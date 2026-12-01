# Spec: Mask inline MCP server secrets in assistant responses (EPMCDME-18036, backend)

Source of truth for intent: `story.md` (approved, architecture review "intent"). Facts about today's code: `technical-analysis.md`. This spec fixes the backend design for this run (story D11: AC1-AC17 and AC21).

## Problem

Assistant responses return inline MCP secrets as stored, to every reader including non-owners (global orchestrators expose their sub-assistants' MCP config). Reads must mask them; writes must accept the mask back without storing it and without letting an editor redirect a stored secret to another host.

## Definitions

- **MCP secrets** (per MCP server): non-empty values of `config.headers`, `config.env`; non-empty `config.auth_token`; string values under credential keys at any depth of `config.auth_config` (D12); non-empty values in `settings.credential_values` and `mcp_connect_auth_token.credential_values` (D13). Keys, names and every other field are never masked.
- **Mask**: `SENSITIVE_VALUE_MASK` (`core/constants.py:75`). On write, the integrations list's ten-star mask (`service/settings/base_settings.py:46`) also counts as masked.
- **Destination** of a server (D19): `config.url`, `config.command`, `config.args`, `mcp_connect_url`, top-level `command` and `arguments`, `use_custom_config`, `mcp_config_id`, `integration_alias`, ids of `settings` and `mcp_connect_auth_token`, non-secret values of `config.auth_config`, and every `config.env` value sent in clear text that differs from stored, including an env key added or removed. Every other server and config field counts too, so a new field fails closed (for example `config.audience`, `config.allow_issuer_prefix_match`, `resolve_dynamic_values_in_arguments`). Not destination: `name`, `description`, `enabled`, `tools`, `tools_tokens_size_limit`, `allow_user_context`, `config.single_usage`, `config.type` (D23).

## Design

### One new helper module
`service/assistant/mcp_secrets.py`, pure functions modelled on `sensitive_prompt_variables.py` (function-local imports, no I/O):

```
mask_mcp_servers(servers) -> list[MCPServerDetails]            # deep copy, secrets masked
find_masked_fields(servers) -> list[(server_name, field_path)] # for create/clone and no-assistant_id tests
restore_masked_secrets(request_servers, stored_servers) -> list[MCPServerDetails]  # raises on 400 conditions
```

Field paths in messages use dotted form: `headers.Authorization`, `env.API_KEY`, `auth_token`, `auth_config.client_secret`, `settings.credential_values.<key>`, `mcp_connect_auth_token.credential_values.<key>`. A 400 lists every offending server and field in one `ExtendedHTTPException` message.

### Reads (mask on a copy, never on the loaded entity)
- Detail by id and slug (`catalog.py:_build_assistant_detail_response`): the response is built from masked copies; the loaded `Assistant` is not modified for `mcp_servers` or prompt variables (D17). (story AC1, AC4)
- `nested_assistants` in the same response: MCP secrets masked with the helper. Nested entries are serialized as `NestedAssistantResponse`, which has no `prompt_variables`, so there is nothing else to mask there (D15). (story AC2)
- `GET /v1/assistants`: the raw-`JSONResponse` path masks `mcp_servers` for both `minimal_response` values, same response shape (D8). (story AC1)
- Versions endpoints (`versions.py`): history, single version and compare return masked copies of `mcp_servers`. (story AC1)
- Compare: both version configs are masked before `DeepDiff` runs, so `version1`, `version2`, `differences` and `change_summary` carry no secret. The masking happens for the HTTP response only; `requires_re_review` and other internal callers of the compare service keep real values. (story AC3)

### Writes (restore by name + destination guard, D4)
`restore_masked_secrets` matches request server to stored server by name; among same-named stored servers it prefers the one equal to the request apart from secrets, then one with the same destination, then the next unused one. When a masked server's name has fewer masked request servers than stored ones and the preferred candidates hold different secrets, the server is ambiguous and gets 400 (D24). Then it matches header by name, env by key, `auth_config` by key path, credential value by key. Per server:
- No masked value in the request: no restore, the request is stored as sent. (story AC6a, AC8)
- Masked value, destination unchanged, stored counterpart exists: stored value is put back.
- Masked value and destination changed, or no stored counterpart (new server, new key): 400 naming server and field. (story AC6, AC7)
- `settings` / `mcp_connect_auth_token` referenced by id: request id equal to stored id keeps the stored copy and raises nothing; id changed stores the request copy as sent (D14). (story AC9)
- Omitted stored keys are dropped; new and changed real values are stored. (story AC8)

Call sites:
- `PUT /v1/assistants/<id>` (`management.py`): directly after `restore_existing_encrypted_values` (:535), before `requires_re_review` and before `has_configuration_changes`; stored source is the assistant loaded by the handler. (story AC5, AC16)
- `POST /v1/assistants` (create and clone): `find_masked_fields` over the request; any hit returns 400, nothing saved; integrations referenced by id are exempt. (story AC10)
- `POST /v1/assistants/<id>/marketplace/publish` (`_sub_assistants.py:_publish_sub_assistants`, phase 1): restore runs per sub-assistant before `validate_on_save` and before `_reject_unreviewed_sub_assistant_changes` (409), so the 409 comparison and the later `_apply_sub_assistant_settings` see real values (D16). 400 names the sub-assistant. (story AC11, AC12)
- Rollback is unchanged: it copies stored values server-side. A regression test pins it. (story AC17)

### MCP test and tools list (D6, D18)
- `MCPServerCheckRequest` gets optional `assistant_id`. `POST /v1/assistants/mcp_tools` takes the same optional `assistant_id` as a query parameter, because its body is a bare `MCPServerDetails`. (story AC13, AC15a)
- With `assistant_id`: load the assistant (404 if missing), `check_user_can_access_assistant(user, assistant, "update", Action.WRITE)` (403/404 as other assistant routes), then `restore_masked_secrets` against the stored server of the same name; changed destination or unmatched mask gives 400. The restored copy is used only for the call; nothing is persisted. (story AC13, AC14, AC15a, AC15b)
- Without `assistant_id`: any masked secret gives 400 naming the field, before the server is contacted. (story AC15, AC15b)
- The other constructor of `MCPServerCheckRequest` (`mcp_config_service.py:552`, catalog test) is unchanged.

### Storage
`********` is never written to assistant rows or version rows on any path above, because every write path restores or rejects before persisting. (story AC16)

## Acceptance criteria for this run

AC1-AC17 including AC6a, AC15a, AC15b as in `story.md` and as mapped above, plus:
- [ ] Automated mock-based tests (style of `test_assistant_prompt_variable_wiring.py`, `test_sub_assistant_mcp_validation.py`, `test_mcp_tester.py`) cover AC1-AC17, include a non-owner reader, a seam test per call site, and the nested-assistants serialized shape. (story AC21)
- [ ] Non-regression: after a detail/list/version read, the loaded `Assistant` still holds real values (chat path, rollback).

## Non-goals

- Skills and workflows (EPMCDME-18098, -18099). (story NG1)
- Encryption of these values at rest. (story NG2)
- Hiding inline MCP config from view-only users. (story NG3)
- Changing who can read, edit, clone or bind assistants. (story NG4)
- Inline credentials of toolkits and tools. (story NG5)
- IaC export. (story NG6)
- Server-side copy of secrets into a clone. (story NG7)
- Credentials typed into destination fields (`url`, `args`, `command`, `arguments`, `mcp_connect_url`). (story NG8)
- codemie-ui changes: `assistant_id` on test/tools list, 400 display, env section round-trip. Delivered separately. (story AC18, AC19, AC20)
- Manual re-check of the reproduction by a second person. (story AC22)
- Documentation under `docs/`, release notes (D22), code comments.
- Masking sensitive prompt variables on the `GET /v1/assistants` list.
- Masking `MCPServerDetails.arguments` in the usage metric (`_shared.py:134`).

## Decisions

- D1: mask values of `config.headers`, `config.env` and `config.auth_token`; keys stay visible; widened by D9 — user
- D2: every non-empty value is masked, placeholders included — user
- D3: the mask is `SENSITIVE_VALUE_MASK`; on write the ten-star integrations mask also counts — user
- D4: a masked value keeps the stored one only when the server's destination is unchanged, otherwise 400 — user
- D5: create and clone with a masked value fail with 400 — user
- D6: MCP test takes optional `assistant_id`, WRITE check, fill under D4 — user
- D7: skills and workflows out of scope — user
- D8: the default list is masked with the same helper — user
- D9: all MCP secret fields are covered, including `auth_config`, `settings`, `mcp_connect_auth_token` — user
- D10: clone does not copy secrets on the server — user
- D11: backend only in this run — user
- D12: a credential key of `config.auth_config` is any key, at any depth, whose name ends in `secret`, `password`, `passwd`, `pwd`, `passphrase`, `token`, `api_key`, `private_key`, `access_key` or `authorization` (case ignored; camelCase and `-` read as `_`), for example `client_secret`, `password`, `api_key`, `access_token`, `refresh_token`; only non-empty string values count. Masking, masked-value detection and the destination comparison use this one rule. `token_url`, `authorization_url`, `client_id`, `scopes` and `token_delivery` (including its `key`) are not credential keys, so the user can still edit the OAuth setup (revised after MR review; the first version masked only `client_secret`)
- D13: integration `credential_values` masked in full; inline integrations restore by credential key
- D14: id-referenced integrations keep the stored copy when the id is unchanged
- D15: nested assistants' prompt variables need no masking: `NestedAssistantResponse` does not serialize them (revised in code review; the first version masked them on the assumption they leaked)
- D16: publish mask-back runs in phase 1, before the 409 check
- D17: update mask-back runs before re-review and version-change checks; masking never touches the loaded object
- D18: the tools list works like the MCP test
- D19: destination is the full list above — user, answers AR-1
- D20: credentials typed into destination fields are out of scope — user, answers AR-4
- D21: no follow-up ticket for toolkit credentials — user
- D22: release notes are not part of this story — user
- D24: same-named servers match by visible fields, then destination; an ambiguous delete gets 400 instead of a guess — user (code review, AR-5)
- D23: `config.single_usage` and `config.type` are not destination fields: they change caching and transport, not where traffic or secrets go — user (code review)
- Compare masks both version configs before diffing over diffing real values and masking the diff: a change that touches only a secret then shows no difference; one mechanism, no secret ever reaches the diff.
- Same-named servers are told apart by their visible fields and destination, not by position, over rejecting duplicate names: names are not unique today and existing assistants must keep saving, and position alone let a delete or reorder restore another server's secret (AR-5).
- `mcp_tools` carries `assistant_id` as a query parameter over adding a field to `MCPServerDetails`: that model is persisted and nested in many holders.
- AC8 describes what is stored on an accepted save; D19 prevails when they meet: adding, changing or removing a clear-text env value in a server also requires re-entering that server's other masked secrets.
- One helper module with pure functions over a per-endpoint implementation: seven call sites share the matching and destination rules.
- Mask-back result for test and tools list is used for the call only and never persisted.

## Open risks

- A secret-only change between versions is invisible in compare output.
- The UI must send `assistant_id` (body field for test, query parameter for tools list) before test and Select Tools work on saved assistants; until then they return 400.
- `nested_assistants` is serialized from full `Assistant` instances under a `NestedAssistantResponse` annotation; the emitted shape is unverified and a test must settle it before masking is wired.
- The ten-star and eight-star masks are both treated as masked on write; a real secret equal to either is indistinguishable.
