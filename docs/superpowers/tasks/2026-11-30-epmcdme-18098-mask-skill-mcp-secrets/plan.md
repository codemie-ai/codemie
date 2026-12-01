# EPMCDME-18098 Mask skill MCP secrets Implementation Plan

**Goal:** Apply the EPMCDME-18036 masking rules to skills, reusing `service/assistant/mcp_secrets.py` as is.

**Architecture:** Mask on a copy inside `Skill.to_detail_response` (the single seam for all four skill responses). Restore on `update_skill`, reject on `create_skill` (import goes through it). Generalize `resolve_mcp_server_for_call` with an optional `skill_id`.

**Conventions:** Commit per task using the repository's existing convention. Mock-based tests like the 18036 suites. No code comments, no docs pages, no UI changes. Do not touch `.ai-run/sdlc-factory/doctor.json` or `.codemie/codemie-cli.config.json`.

## Acceptance criteria

- GET/POST/PUT `/v1/skills` and POST `/v1/skills/import` responses carry `SENSITIVE_VALUE_MASK` for every secret the 18036 helper masks, keys visible, for the author and for a non-author reader.
- PUT with masked values and an unchanged destination keeps stored values; a changed destination gives 400 naming server and field.
- POST `/v1/skills` or import with a masked value gives 400 naming server and field; nothing is saved.
- POST `/v1/assistants/mcp/test` and `/v1/assistants/mcp_tools` accept optional `skill_id` (404 unknown, 403 without WRITE, restore from the same-named stored server, call-only copy); without an id a masked value gives 400 before the server is contacted; both ids give 400.
- The four skill routes are covered by the masked-route registry test, no longer exempt.

## Task 1: Mask skill responses

**Files:** `src/codemie/rest_api/models/skill.py:744`; tests `tests/codemie/rest_api/models/test_skill_response_format.py`, new `tests/codemie/service/test_skill_mcp_secrets.py`.

Test-first: yes — `to_detail_response` of a skill holding header, env, auth_token and auth_config credential values returns `SENSITIVE_VALUE_MASK` with keys unchanged, and the entity's own `mcp_servers` still hold the real values (runtime readers `toolkit_service.py:456`, `skill_contributions.py:140` depend on it). Service-level: `SkillService.get_skill_by_id` for a non-author reader with READ on a public skill returns masked values.

- [ ] Replace `mcp_servers=self.mcp_servers or []` with `mask_mcp_servers(self.mcp_servers) or []` (`mask_mcp_servers` deep-copies). Import at module top; if that creates an import cycle, import inside the method.

## Task 2: Reject masked values on create and import

**Files:** `src/codemie/service/skill_service.py:529` (`create_skill`); tests in `tests/codemie/service/test_skill_mcp_secrets.py`.

Test-first: yes — `create_skill` with a masked header gives `ExtendedHTTPException` 400 whose message names server and field, and `SkillRepository.create` is not called. Also: an id-referenced integration server with masked slots passes (helper exemption).

- [ ] Right after `_require_project_access`, before any repository call: `if offenders := find_masked_fields(request.mcp_servers): raise masked_secrets_error(offenders)`.
- `import_skill` (`skill_service.py:914`) builds its request without `mcp_servers` and calls `create_skill`, so it is covered by the same guard; no separate code. A test cannot send a mask through import today; state this in the digest.

## Task 3: Restore masked values on update

**Files:** `src/codemie/service/skill_service.py:708` (`update_skill`); tests in `tests/codemie/service/test_skill_mcp_secrets.py`.

Test-first: yes — (a) masked values with unchanged destination: `SkillRepository.update` receives the stored real values; (b) changed url: 400 naming server and field, `SkillRepository.update` not called; (c) `request.mcp_servers is None` leaves `mcp_servers` out of `updates`; (d) a user without WRITE gets 403 before any restore (a masked request from a reader never reaches the helper).

- [ ] After the WRITE check at :708, when `request.mcp_servers is not None`, set `request.mcp_servers = restore_masked_secrets(request.mcp_servers, skill.mcp_servers)` (same shape as `management.py:525`). `sanitize_for_save` at :738 then runs on restored values, unchanged.
- [ ] Write-amplification finding (record in the digest): `update_skill` already does `get_by_id`, then in `SkillRepository.update` a `session.get`, `setattr` per key, an unconditional `updated_date` write and `refresh`. Restore is pure in-memory over the already-loaded skill, so a no-op masked re-send issues the same SQL as a clear re-send today: no new query and no new write. Add test (e): a no-op masked re-send calls `SkillRepository.update` once and `get_by_id` once, with `mcp_servers` equal to the stored list.

## Task 4: `skill_id` on MCP test and tools-list

**Files:** `src/codemie/rest_api/models/assistant.py:472` (`MCPServerCheckRequest`); `src/codemie/rest_api/routers/utils.py:106-143`; `routers/assistant/generation.py:208`; `routers/assistant/toolkits.py:137-174`; `tests/codemie/rest_api/router_guards/baselines/openapi.json`; tests `test_assistant_mcp_check.py`, `test_assistant_mcp_tools.py`, and a resolver test beside them.

Test-first: yes — with `skill_id`, the tester receives the stored skill's secrets (skill patched via `routers.utils.Skill.find_by_id`, `routers.utils.Ability`, same style as `test_assistant_mcp_check.py:37-38`); unknown skill 404; read-only user 403; changed url 400; skill's stored data not modified; both `assistant_id` and `skill_id` 400 and tester not constructed; no id plus masked value 400 before the tester is built; same cases for `/assistants/mcp_tools` with `?skill_id=`.

- [ ] Add `skill_id: str | None = None` to `MCPServerCheckRequest`; add `skill_id: str | None = Query(default=None, ...)` to `get_mcp_tools`, mirroring `assistant_id`; pass it through both routes.
- [ ] In `routers/utils.py` add `get_skill_by_id_or_raise` (404) and `check_user_can_access_skill(user, skill, Action.WRITE)` (403), modeled on the assistant pair at :106 and :121.
- [ ] Extend `resolve_mcp_server_for_call(mcp_server, assistant_id, user, skill_id=None)`: both ids set gives 400 first; otherwise only the lookup and permission step differ per entity, then `restore_masked_secrets([mcp_server], stored.mcp_servers)[0]`. Keep the no-id branch unchanged. The result stays a copy for the call.
- [ ] Refresh the baseline with `poetry run python -m tests.codemie.rest_api.router_guards.regenerate_baselines`; the diff must contain only the two new `skill_id` entries.

## Task 5: Register the skill routes as masked

**Files:** `tests/codemie/rest_api/routers/test_assistant_mcp_secrets_wiring.py:541-557`.

Test-first: yes — `test_every_route_whose_response_reaches_mcp_server_details_is_accounted_for` fails once `"/v1/skills"` leaves `_OUT_OF_SCOPE_PREFIXES` and passes only after the four routes are in `_MASKED_ROUTES`.

- [ ] Drop `"/v1/skills"` from `_OUT_OF_SCOPE_PREFIXES`; add `GET /v1/skills/{skill_id}`, `POST /v1/skills`, `PUT /v1/skills/{skill_id}`, `POST /v1/skills/import` to `_MASKED_ROUTES`. Leave `/v1/workflows` exempt.

## Self-review

- negative-constraints: mask never stored on create/import (Task 2, guard before `SkillRepository.create`); no mutation of the stored entity, runtime readers keep real values (Task 1 entity assertion); restored copy is call-only and nothing persisted (Task 4); no new write on a no-op re-send (Task 3 test e); both ids is 400, not a silent pick (Task 4); no code comments, docs pages, UI changes or edits to the two dirty files (header).
- Coverage: criteria 1 to 4 map to Tasks 1 to 4 (reader who is not the author: Tasks 1 and 3d); item 5 is Task 5; item 6 is the Task 3 finding.
