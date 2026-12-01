# Mask inline MCP server secrets in assistant responses — Story

**Date**: 2026-11-30
**Status**: Approved
**Architecture review**: intent, 2026-11-30, 9cefc74b001b
**Ticket**: EPMCDME-18036

---

## Context

- An assistant can hold MCP servers configured inline. Their secrets are stored and returned as entered in these places:
  - the values of `config.headers` and `config.env`;
  - `config.auth_token`;
  - credential keys inside `config.auth_config`;
  - the `credential_values` of the server's `settings` integration;
  - the `credential_values` of the server's `mcp_connect_auth_token` integration.
- No API response masks MCP configuration today. These responses return it in full:
  - the assistant detail, by id and by slug, including its `nested_assistants`;
  - the default assistant list (`GET /v1/assistants` with `minimal_response=false`, which the main UI list uses). The route declares a narrow response model but returns a raw response, so the declaration has no effect.
  - the three version endpoints, including the `differences` of a version compare.

  The leak reaches users other than the owner. A global orchestrator returns the MCP configuration of its sub-assistants to every user.
- Sensitive prompt variables already use mask-on-read and keep-on-update (`SENSITIVE_VALUE_MASK`, `********`). That pattern is followed here.
  - The detail builder masks them on the loaded assistant object in place, not on a copy.
  - Nested assistants' prompt variables are not masked at all.
- These places already handle MCP secrets correctly:
  - IaC export redacts the same MCP fields, with its own rules: env references, and placeholders kept.
  - The integrations list masks the credential values of integrations.

  So the UI's integration selector already sends masked copies of the integrations a user picks. The runtime resolves an integration referenced by id from the database and never reads the copy. It reads `credential_values` only for an inline integration that has no id.
- Version handling matters on update.
  - A changed MCP configuration creates a new assistant version.
  - On an approved marketplace assistant, it sends the assistant back to review.
  - On a parent's publish, a changed sub-assistant configuration is refused with 409 when the sub-assistant is approved or under review. That check runs in the first phase of the publish, before the settings are applied.
- Full findings with file references: `technical-analysis.md` in this folder.

---

## Complexity

**Size**: L (21/36) · **Recommended flow**: sdlc-standard

The change spans the catalog, the versions router, create and update, sub-assistant publish, and the MCP test and tools-list endpoints. It adds one shared masking and mask-back helper. The new part carries the risk: the destination guard and the new WRITE check go beyond the existing prompt-variable pattern. About 11 changed and 4–6 new files, one repository.

---

## Story

**As a** CodeMie user who puts credentials into an assistant's MCP server, **I want** the API to never return those credentials in clear text, to me or to anyone else who can see the assistant, **so that** my tokens and keys cannot be read by other users or sent to a host I did not choose.

---

## Background

Any user who can see an assistant can read the MCP secrets of that assistant and of its sub-assistants, so a global orchestrator exposes the personal tokens of everyone whose assistant it binds. Platform policy is that credential secrets are masked in every API response. The Access Control System work (EPMCDME-17675) builds on that rule, so this defect has to be repaired in today's code before that work starts (related: EPMCDME-18030).

Reproduction:
1. As user A, create an assistant with an inline MCP server. Put `Authorization: Bearer test-secret-1` in its `config.headers` and `API_KEY: test-secret-2` in its `config.env`.
2. As user A, call these endpoints:
   - `GET /v1/assistants/id/<assistant_id>`
   - `GET /v1/assistants/slug/<slug>`
   - `GET /v1/assistants`
   - `GET /v1/assistants/<assistant_id>/versions`

   Actual: both secrets are in each response.
3. Make the assistant a sub-assistant of a global assistant. As user B, call `GET /v1/assistants/id/<global_assistant_id>`.

   Actual: B gets both secrets in `nested_assistants[].mcp_servers[].config`.

Expected in every case: the values are masked.

---

## Acceptance Criteria

**Masked fields ("MCP secrets")** are these values on each of an assistant's MCP servers:
- every non-empty value of `config.headers`;
- every non-empty value of `config.env`;
- a non-empty `config.auth_token`;
- the non-empty string values under credential keys of `config.auth_config` (D12: any key, at any depth, whose name ends in `secret`, `password`, `passwd`, `pwd`, `passphrase`, `token`, `api_key`, `private_key`, `access_key` or `authorization` (case ignored; camelCase and `-` read as `_`), for example `client_secret`, `password`, `api_key`, `access_token`, `refresh_token`);
- every non-empty value in the `credential_values` of `settings`;
- every non-empty value in the `credential_values` of `mcp_connect_auth_token`.

**Destination** of a server: every field that decides where its traffic or its secrets go (D19):
- `config.url`, `config.command`, `config.args`, `mcp_connect_url`;
- the top-level `command` and `arguments`;
- `use_custom_config` and `mcp_config_id`;
- `integration_alias`, and the id of `settings` and of `mcp_connect_auth_token`;
- every non-secret value of `config.auth_config`;
- every `config.env` value that is sent in clear text and differs from the stored one, including an env key that was added or removed.

`config.single_usage` and `config.type` are not destination fields: they change caching and transport, not where traffic or secrets go (D23).

Reads:
- [ ] AC1: Given an assistant with MCP secrets, when the owner or any other user who can read it calls any of these endpoints, then every MCP secret is returned as `********`, and header names, env keys, credential keys and all other fields are returned unchanged:
  - `GET /v1/assistants/id/<id>`
  - `GET /v1/assistants/slug/<slug>`
  - `GET /v1/assistants` (both `minimal_response` values)
  - `GET /v1/assistants/<id>/versions`
  - `GET /v1/assistants/<id>/versions/<n>`
  - `GET /v1/assistants/<id>/versions/<v1>/compare/<v2>`
- [ ] AC2: Given a global assistant whose sub-assistant has MCP secrets, when a user who is not the sub-assistant's owner reads the global assistant, then the sub-assistant's MCP secrets in `nested_assistants` are `********`.
- [ ] AC3: Given two versions whose MCP secrets differ, when a user compares them, then `version1`, `version2`, `differences` and `change_summary` contain no MCP secret in clear text.
- [ ] AC4: Given a detail or list request has returned masked values, when the same assistant is later used in a chat or saved by a server-side flow (rollback, publish), then it uses the real stored values. Masking never changes the stored assistant.

Update (`PUT /v1/assistants/<id>`):
- [ ] AC5: Given an assistant with MCP secrets, when the owner saves it with every secret still `********` and every destination unchanged, then the stored secrets are kept. No new version is created, and an approved marketplace assistant is not sent back to review.
- [ ] AC6 (negative): Given an MCP server with secrets, when an update sends `********` for any of them and changes any destination field of that server, then the request fails with 400, the message names the server and each field to enter again (for example `headers.Authorization`), and nothing is saved. Examples, each giving 400:
  - `config.url` changes;
  - the clear-text env value `HOST` changes while `API_KEY` stays `********`;
  - a different integration is selected while a header stays `********`;
  - the `auth_config` token URL changes while `client_secret` stays `********`.
- [ ] AC6a: Given the same server, when the update changes a destination field and sends real values for all of its secrets, then the update is saved.
- [ ] AC7 (negative): Given an update, when it sends `********` for a server name or key that has no stored value, then the request fails with 400 naming the server and field, and nothing is saved.
- [ ] AC8: Given an update, when it holds a new key with a real value, a changed real value, or omits a stored key, then the new or changed value is stored and the omitted key is removed.
- [ ] AC9: Given a server that references an integration by id (`settings` or `mcp_connect_auth_token` with an id), when the request carries a masked copy of its `credential_values`, as the UI's integration selector sends today, then the save succeeds without a 400.
  - When the request's integration id equals the stored one, the stored copy is kept. This also applies to AC5 and AC11: no new version, no re-review, no 409.
  - When the id changed, the request's copy is stored as sent.

Create and clone (`POST /v1/assistants`):
- [ ] AC10 (negative): Given a create or clone request, when any MCP secret equals `********` (other than in an integration referenced by id, AC9), then the request fails with 400, the message names each MCP server and field to fill in, and nothing is saved.

Publish (`POST /v1/assistants/<id>/marketplace/publish`):
- [ ] AC11: Given sub-assistant publish settings whose `mcp_servers` hold `********` with an unchanged destination, when the parent is published, then the sub-assistant keeps its stored secrets. An approved or pending sub-assistant gets no 409 because of the mask.
- [ ] AC12 (negative): Given the same publish with a changed destination or a mask that has no stored value, then the publish fails with 400 naming the sub-assistant, server and field, and nothing is saved.

MCP server test (`POST /v1/assistants/mcp/test`):
- [ ] AC13: Given a saved assistant, when a user with WRITE on it tests one of its MCP servers with `assistant_id` set, secrets still `********` and an unchanged destination, then the test uses the stored secrets.
- [ ] AC14 (negative): Given the same test, when the user has no WRITE on the assistant, then it fails with 403 or 404, as the other assistant routes do. When the destination changed, it fails with 400.
- [ ] AC15 (negative): Given a test request without `assistant_id`, when any MCP secret equals `********`, then it fails with 400 naming the field.

MCP tools list of the server editor (`POST /v1/assistants/mcp_tools`):
- [ ] AC15a: Given a saved assistant, when a user with WRITE on it loads the tools of one of its MCP servers with `assistant_id` set, secrets still `********` and an unchanged destination, then the tool list loads using the stored secrets.
- [ ] AC15b (negative): Given the same request, when the user has no WRITE, it fails with 403 or 404; when the destination changed, or `assistant_id` is missing and a secret is `********`, it fails with 400 naming the field.

Storage and history:
- [ ] AC16: Given any of the write paths above, then `********` is never stored as a value the runtime reads: headers, env, auth token, auth config, or an inline integration's credential values. This applies to assistant rows and version rows alike.
- [ ] AC17: Given an assistant with MCP secrets and earlier versions, when it is rolled back, then the restored version holds the real stored values.

UI (codemie-ui, delivered separately):
- [ ] AC18: Given a saved assistant, when the user presses Test on one of its MCP servers or opens the "Select Tools" step of its server editor, then the UI sends `assistant_id`, and the test or tool list runs with the stored secrets without the user re-entering them.
- [ ] AC19: Given create, clone, update or test fails with 400 because of a masked secret, then the UI shows the backend message naming the server and field.
- [ ] AC20: Given the user opens an assistant and saves without touching the MCP config or the environment-variables section, then the UI sends the masked values back unchanged and the save succeeds.

Verification:
- [ ] AC21: Automated tests cover AC1–AC17 (with AC15a–AC15b), including a reader who is not the owner. They follow the mock-based style of the existing assistant router and service tests.
- [ ] AC22: After the fix, someone who did not implement it repeats the reproduction on the built version, and no MCP secret appears in clear text in any response in scope. The destination fields of NG8 are excluded from this check. The merge request lists every endpoint checked.

---

## Out of Scope

- NG1: Skills (EPMCDME-18098) and workflows (EPMCDME-18099). They hold the same inline MCP config and have their own bugs.
- NG2: Encryption of these values at rest. It stays deployment configuration.
- NG3: Hiding the inline MCP configuration completely from users who can only view an assistant. This is planned in the Access Control System work; this story only masks.
- NG4: Changing who can read, edit, clone or bind assistants.
- NG5: Inline credentials of toolkits and tools (not MCP). They stay returned as stored for now, and no follow-up ticket is planned (D21).
- NG6: IaC export. It already redacts these fields with its own rules.
- NG7: Copying secrets into a clone on the server. A clone always asks the user to enter them again (D10).
- NG8: Credentials typed into the destination fields themselves (`config.url`, `config.args`, `config.command`, `arguments`, `mcp_connect_url`), for example `?token=` or `--api-key=`. These fields are returned as stored, because masking them would break editing (D20).

---

## Decisions

- D1: Which fields are masked? → The values of `config.headers` and `config.env`, and `config.auth_token`. Keys stay visible. Widened by D9. — user (agreed 2026-11-30)
- D2: Placeholder values (for example a `{{...}}` token resolved at runtime)? → Every non-empty value is masked, placeholders included. One rule, no parsing; empty values and missing fields stay as they are. — user (agreed 2026-11-30)
- D3: Which mask? → The platform constant `SENSITIVE_VALUE_MASK` (`********`). The UI has the same constant. On write, the integrations list's own ten-star mask also counts as masked. — user (agreed 2026-11-30); the write-side note was proposed by PO from the architecture review: integration copies already hold the ten-star mask.
- D4: When does a masked value sent back keep the stored value? → Only when the server's destination is unchanged. Otherwise the write fails with 400 and the user enters the secret again. This stops an editor from sending a stored secret to a host of their choice. The destination was widened by D19. — user (agreed 2026-11-30)
- D5: Do create and clone copy a secret? → No. A create request holding a masked value fails with 400 naming each server and field. — user (agreed 2026-11-30)
- D6: How does the MCP test work with masked values? → `MCPServerCheckRequest` gets an optional `assistant_id`. With it, the backend checks WRITE, then fills masked values from the stored server of the same name under D4. Without it, a masked value fails with 400. — user (agreed 2026-11-30)
- D7: Skills and workflows? → Out of scope; they have their own bugs, EPMCDME-18098 and EPMCDME-18099. — user (agreed 2026-11-30)
- D8: The default assistant list (`GET /v1/assistants`, `minimal_response=false`) returns full `mcp_servers`. What should happen? → Mask it with the same helper. The response shape stays the same, so nothing breaks for the UI or API clients. — user
- D9: Which MCP secrets are covered? → All of them: `headers`, `env`, `auth_token`, the credential keys of `auth_config`, and the `credential_values` of the server's `settings` and `mcp_connect_auth_token` integrations. The fix must not change what users can do; every UI change is listed. — user
- D10: Should a clone copy secrets on the server for users with WRITE on the source? → No. Keep D5: every clone with secrets fails with 400 until the user fills them in. — user
- D11: Is the codemie-ui part a separate ticket? → No, it stays in this ticket. The user runs the UI part separately (AC18–AC20); the SDLC run covers the backend (AC1–AC17, AC21). — user
- D12: Which keys of `config.auth_config` are credential keys? → any key, at any depth, whose name ends in `secret`, `password`, `passwd`, `pwd`, `passphrase`, `token`, `api_key`, `private_key`, `access_key` or `authorization` (case ignored; camelCase and `-` read as `_`), for example `client_secret`, `password`, `api_key`, `access_token`, `refresh_token`. Only non-empty string values count. The other values (URLs, client id, scopes, token delivery) stay visible, because the user needs them to edit the OAuth setup. Mask-back matches by key path under D4. — user (MR review); the first answer named only `client_secret`, which left a `password` or `api_key` in an authentication configuration readable.
- D13: Which integration `credential_values` are masked, and how do they come back? → Every non-empty value, in line with D2. For an inline integration (no id), mask-back matches by credential key within the same server under D4. — proposed by PO: one rule for all MCP secrets.
- D14: An integration referenced by id carries masked copies of its values. How is that handled? → It is masked in responses. On update and publish, when the request's integration id equals the stored one, the stored copy is kept, with no 400. When the id changed, the request's copy is stored as sent. — proposed by PO, from the architecture review: the runtime reads that integration by id and never the copy, and the UI's selector already sends masked copies. Accepting the copy as sent would make every save look like a change: a new version, re-review and 409.
- D18: The server editor's "Select Tools" step runs the server from the form (`POST /v1/assistants/mcp_tools`). How does it work with masked values? → The same way as the MCP test (D6): an optional `assistant_id`, a WRITE check, and the fill under D4. Without `assistant_id`, a masked value fails with 400. The UI sends `assistant_id` there too. — proposed by PO, from the architecture review: without it, an owner could not change the tool selection of a saved server without retyping its secrets (D9).
- D15: Are sensitive prompt variables of nested assistants masked? → No masking is needed: nested entries are serialized as `NestedAssistantResponse`, which has no `prompt_variables`, so they never reach the response. — revised in code review; the first answer assumed they leaked.
- D16: Where does mask-back run on publish? → In the first phase of the publish, before the check that refuses changes to an approved or pending sub-assistant (409), not where the settings are applied. — proposed by PO: from code. The 409 check runs before the settings are applied (technical-analysis.md).
- D17: Where does mask-back run on update, and what does the masking work on? → Mask-back runs before the re-review check and before the version-change check, where the prompt-variable mask-back runs today. Masking works on a copy or on the serialized response, never on the loaded assistant object. — proposed by PO: a later mask-back would create a version and trigger re-review on every save. The detail builder edits the loaded object today, and execution paths copy loaded assistants (technical-analysis.md).
- D19: Which fields make up the destination that guards mask-back? → Every field that decides where a server's traffic or secrets go, as listed under "Destination" above the criteria. The four original fields cover only part of it. The runtime also takes the host from env placeholders, integrations, the catalog reference, the top-level command and arguments, and the `auth_config` URLs. A change to any of these requires re-entering that server's masked secrets. — user (architecture review AR-1)
- D20: What about credentials typed into the destination fields? → Out of scope (NG8). D9 means every dedicated secret field, not values typed into the destination. — user (architecture review AR-4)
- D21: Is a follow-up ticket opened for inline toolkit and tool credentials? → No. They stay as they are for now. — user
- D22: Are release notes part of this story? → No. They are written separately. — user
- D24: How are MCP servers with the same name matched on save? → By their visible fields, then by destination, not by position. If a delete leaves it unclear which stored server a masked one is, the save fails with 400 and the user re-enters its secrets. — user (code review, AR-5)
- D23: Do `config.single_usage` and `config.type` count as destination? → No. They change caching and transport, not where traffic or secrets go, so changing them keeps masked secrets. — user (code review)

Compatibility: API clients receive `********` in place of the secret, and the response shape does not change. A client that reads an assistant and creates a copy from it (export, clone, migration scripts) now gets 400 until it supplies the real values. Release notes are not part of this story.

User-visible changes in the UI:
- secret values in the MCP JSON config and in Credential Review show as `********`;
- changing an MCP server's URL, command, args, MCP-Connect URL, integration, catalog reference, OAuth URLs, or any clear-text env value asks for its secrets again;
- clone of an assistant with MCP secrets asks the user to fill them in;
- the MCP test and the "Select Tools" step of a saved assistant keep working once the UI sends `assistant_id`. Until then, they return a 400 naming the fields.

---

## Open Questions

- None
