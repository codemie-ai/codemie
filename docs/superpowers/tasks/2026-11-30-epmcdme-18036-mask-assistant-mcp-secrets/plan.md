# Plan: mask inline MCP secrets in assistant responses (EPMCDME-18036, backend)

Spec: `spec.md`. Facts: `technical-analysis.md`, `arch-review/facts-topup.local/technical-analysis.md`. Paths are under `src/codemie/` and `tests/codemie/`.

Conventions: commit per task using the repository's existing convention. No code comments, no docs under `docs/`. Tests are mock-based in the style of `tests/codemie/rest_api/routers/test_assistant_prompt_variable_wiring.py`, `test_sub_assistant_mcp_validation.py` and `service/mcp/test_mcp_tester.py` (no real Postgres). Guides: `.ai-run/guides/api/endpoint-conventions.md` and `rest-api-patterns.md` (routes), `architecture/service-layer-patterns.md` (helper placement), `development/security-patterns.md` and `error-handling.md` (`ExtendedHTTPException`), `testing/testing-patterns.md` (a seam test per call site, per branch).

Design decisions for the whole plan:
- Masking runs on serialized dicts or on copies, never on the loaded entity (D17). Detail and list mask after `jsonable_encoder`, so the unverified `nested_assistants` shape does not matter.
- One internal generator of secret slots (path, get, set) feeds `mask`, `find_masked_fields` and `restore`. Destination is the complement of the slots and a short named non-destination list (`name`, `description`, `enabled`, `tools`, `tools_tokens_size_limit`, `allow_user_context`, plus `config.single_usage` and `config.type` per D23), so a new field fails closed.
- Why not reuse `restore_existing_encrypted_values`: an unmatched mask is a 400 for MCP (it has a destination) and a pass-through for prompt variables. Why not `hide_sensitive_fields`: it mutates in place, uses the ten-star mask and passes `!!!changeme!!!` through. One `is_masked()` accepts the eight-star `SENSITIVE_VALUE_MASK` and the ten-star mask of `service/settings/base_settings.py:46`.
- Storage rule (AC16): the mask is never stored as a value the runtime reads. For an id-referenced integration with a changed id the request copy is stored as sent (D14); it is inert while the id is set.
- Out of this run: UI AC18-AC20, manual AC22, skills, workflows, IaC export, toolkit credentials, destination-field credentials (NG8), prompt-variable masking on the list, the usage metric's `arguments`.

## Task 1 — Read-side helper: slots, `is_masked`, mask
Files: new `service/assistant/mcp_secrets.py`, new `tests/codemie/service/assistant/test_mcp_secrets.py`.
Create the slot generator over a server dict: non-empty values of `config.headers` and `config.env`, non-empty `config.auth_token`, string values under credential keys (D12) at any depth of `config.auth_config`, non-empty `settings.credential_values[*].value` and `mcp_connect_auth_token.credential_values[*].value`. Function-local imports of `SENSITIVE_VALUE_MASK`, as in `sensitive_prompt_variables.py`.
```
def is_masked(value) -> bool
def mask_mcp_server_payloads(servers: list[dict]) -> list[dict]
def mask_mcp_servers(servers: list[MCPServerDetails]) -> list[MCPServerDetails]
```
Both mask on deep copies; input untouched; keys, names and every other field unchanged; `None` and empty lists pass through.
Test-first: yes — a server with headers, env, auth_token, nested `auth_config.client_secret` and both credential_values lists comes back with every secret `********`, keys and `url` unchanged, and the input object still holds real values.

## Task 2 — Detail, slug and nested reads
Files: `rest_api/routers/assistant/catalog.py:234-282`, `tests/codemie/rest_api/routers/test_assistant_mcp_secrets_wiring.py` (new), `tests/codemie/rest_api/routers/test_assistant.py` (patch at ~:1110).
First step: a test serializing a parent with `nested_assistants` built by `_enrich_nested_assistants` and asserting the emitted JSON shape (settles the open risk). Then, after `jsonable_encoder(assistant)` at :274, mask `response_data["mcp_servers"]` and each `nested_assistants[*]["mcp_servers"]` with `mask_mcp_server_payloads`; mask sensitive prompt variables of the parent and of each nested entry with `get_masked_prompt_variables` on the dicts. Remove the in-place `mask_sensitive_prompt_variables(assistant)` call at :260 and fix the test that patches it.
Test-first: yes — a non-owner reads by id and by slug a global assistant whose sub-assistant holds MCP secrets and gets `********` for parent and nested MCP secrets and for the parent's sensitive variable; after the call the loaded `Assistant` and its nested instances still hold real values (AC1, AC2, AC4, non-regression).

## Task 3 — Default list
Files: `rest_api/routers/assistant/catalog.py:144`.
After `jsonable_encoder(result)`, mask `mcp_servers` of every `data` entry that has one; response shape unchanged. Leave prompt variables on the list as is.
Test-first: yes — `GET /v1/assistants` with `minimal_response=false` returns masked `mcp_servers`, and with `true` is unchanged (AC1).

## Task 4 — Versions history, single version, compare
Files: `rest_api/routers/assistant/versions.py:43-126`.
Add a router-local function returning `config.model_copy(update={"mcp_servers": mask_mcp_servers(config.mcp_servers)})`. Apply it to each entry of the history response, the single version, and to both configs before `compare_versions`, so `differences` and `change_summary` never see a secret. `AssistantVersionService` and `AssistantVersionCompareService` stay untouched (`requires_re_review` keeps real values).
Test-first: yes — two versions differing only in a header value and an env value: history, single and compare payloads contain no real value anywhere, including `differences` (AC1, AC3).

## Task 5 — Write-side helper: find and restore
Files: `service/assistant/mcp_secrets.py`, `tests/codemie/service/assistant/test_mcp_secrets.py`.
```
def find_masked_fields(servers) -> list[tuple[str, str]]
def restore_masked_secrets(request_servers, stored_servers) -> list[MCPServerDetails]
```
Reuse the Task 1 slots. `restore_masked_secrets` matches by name; among same-named stored servers it prefers the one equal to the request apart from secrets, then one with the same destination, then the next unused one. When a masked server's name has fewer masked request servers than stored ones and the preferred candidates hold different secrets, the server is ambiguous and gets 400 (D24). Then it matches header by name, env by key, `auth_config` by key path, credential by key. Rules: no masked value in a server leaves it as sent; a masked value with unchanged destination and a stored counterpart takes the stored value; a masked value with a changed destination, or with no stored counterpart, is collected. Destination is the complement defined above, plus `use_custom_config`, `mcp_config_id`, `integration_alias`, ids of `settings` and `mcp_connect_auth_token`, non-secret `auth_config` values, and any clear-text env value that differs from stored (an added or removed env key counts). Compare env through one function so encryption at rest later changes one place. `settings` and `mcp_connect_auth_token` with an equal id keep the stored copy and raise nothing; a changed id stores the request copy. Raise one `ExtendedHTTPException(400, ...)` listing every server and dotted field (`headers.Authorization`, `env.API_KEY`, `auth_token`, `auth_config.client_secret`, `settings.credential_values.<key>`). Integrations referenced by id are exempt in `find_masked_fields`.
Test-first: yes — table-driven: unchanged destination restores; each AC6 example (url, clear env value, other integration, auth_config token URL) gives 400 naming server and field; AC6a real values accepted; AC7 unmatched name or key gives 400; AC8 omitted key dropped and, per D19, an env value change with another masked secret gives 400; AC9 equal id kept silently; same-named servers keep their own secrets after a delete or reorder, and an indistinguishable delete gives 400 (D24).

## Task 6 — Update (`PUT /v1/assistants/{id}`)
Files: `rest_api/routers/assistant/management.py:519-526`, `tests/codemie/rest_api/routers/test_assistant_mcp_secrets_wiring.py`.
Run `request.mcp_servers = restore_masked_secrets(request.mcp_servers, assistant.mcp_servers)` unconditionally, directly after `sanitize_for_save` (:519) and before the `localize_icon` block (:523), so a 400 leaves the icon and assistant untouched (arch review AR-1; still ahead of `requires_re_review` and `has_configuration_changes`). Skip when `request.mcp_servers` is empty.
Test-first: yes — (a) all-masked save with unchanged destination keeps stored secrets, creates no version and does not trigger re-review (AC5); (b) a 400 changes nothing and never calls icon localization; (c) masked secret with empty `prompt_variables` is restored; (d) the persisted payload never contains `********` (AC16).

## Task 7 — Create, clone and virtual model
Files: `rest_api/routers/assistant/management.py` (create handler), `rest_api/routers/assistant/execution.py:98`.
Call `find_masked_fields(request.mcp_servers)` before any save; any hit returns 400 naming each server and field, nothing saved. Same check on the `virtual/model` body after `sanitize_for_save`, returning the same 400.
Test-first: yes — create with `source_assistant_id` and a masked header returns 400 and `save` is not called; id-referenced integration mask passes (AC9, AC10); virtual/model returns 400.

## Task 8 — Marketplace publish
Files: `rest_api/routers/assistant/_sub_assistants.py:316-325`, `tests/codemie/rest_api/routers/test_sub_assistant_mcp_validation.py`.
In phase 1 of `_publish_sub_assistants`, for each sub-assistant with `settings.mcp_servers is not None`, assign `settings.mcp_servers = restore_masked_secrets(settings.mcp_servers, sub_assistant.mcp_servers)` before `validate_on_save` and before `_reject_unreviewed_sub_assistant_changes`, whether or not the gate is armed. Wrap the 400 so the message names the sub-assistant.
Test-first: yes — an APPROVED sub-assistant with masked unchanged-destination settings gets no 409 and keeps stored secrets, with the gate on and off; a changed destination gives 400 naming sub-assistant, server and field (AC11, AC12).

## Task 9 — MCP test and tools list
Files: `rest_api/models/assistant.py:472`, `rest_api/routers/assistant/generation.py:203`, `rest_api/routers/assistant/toolkits.py:136`, a shared function in `service/assistant/mcp_secrets.py` or the router utilities, `tests/codemie/rest_api/routers/test_assistant_mcp_tools.py`, new check-endpoint test.
Add `assistant_id: Optional[str] = None` to `MCPServerCheckRequest`; `mcp_config_service.py:552` stays unchanged. `mcp_tools` takes `assistant_id` as an optional query parameter. One shared function `resolve_mcp_server_for_call(mcp_server, assistant_id, user)`: without `assistant_id`, a `find_masked_fields` hit gives 400 before any contact; with it, `get_assistant_by_id_or_raise` (404), `check_user_can_access_assistant(user, assistant, "update", Action.WRITE)`, then `restore_masked_secrets` against the stored server of the same name, returning a copy used for the call only (nothing persisted). Both routes call it before `MCPServerTester` / `MCPToolsInfoService`.
Test-first: yes — with `assistant_id` and WRITE the tester receives stored secrets; no WRITE gives 403/404; changed destination gives 400; no `assistant_id` plus mask gives 400 and the tester is not constructed (AC13-AC15b).

## Task 10 — Regression pins
Files: `tests/codemie/rest_api/routers/test_assistant_versions_rollback_report.py`, `tests/codemie/rest_api/routers/test_assistant_mcp_secrets_wiring.py`.
Add (a) a rollback test asserting the new version holds the real stored values after earlier masked reads (AC17); (b) one router-level test that walks the app's OpenAPI response models and fails when a route whose response reaches `MCPServerDetails` is not on an explicit masked-route list (the raw `JSONResponse` list and detail routes named by hand).
Test-first: no — characterisation tests over behaviour the previous tasks establish.

## Negative-constraint pass
Non-goals honored: no task touches skills, workflows, IaC export, toolkit credentials, encryption at rest, read permissions (the only new check is WRITE on the two test routes, as specified), server-side clone copying (Task 7 rejects), destination-field credentials, list prompt variables, or the usage metric. No task adds code comments, docs under `docs/`, or UI changes. Masking never touches the loaded object (Tasks 2-4); the mask is never persisted (Tasks 5-9).
