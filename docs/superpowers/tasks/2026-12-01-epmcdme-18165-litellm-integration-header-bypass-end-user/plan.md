# LiteLLM integration header access and bypass end user: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `X-CodeMie-Integration` selects only the requester's own USER LiteLLM integration, never exempts the project check, and own-key (bypass) requests reach LiteLLM with no end user.

**Architecture:** The header rule lives in the cached credentials resolver (`credentials.py`), so a rejected header falls through to the default lookup. The end-user strip is a pure bytes-to-bytes helper used only by `_resolve_bypass_mode_stream`. LiteLLM's end-user sources are defined once, next to the header strip set in `proxy_router.py`.

**Tech Stack:** Python, FastAPI, pytest/pytest-asyncio, `unittest.mock`; harness: pytest + hamcrest + `codemie_sdk`.

**Spec:** `docs/superpowers/tasks/2026-12-01-epmcdme-18165-litellm-integration-header-bypass-end-user/spec.md`. Line references come from `technical-analysis.md` in the same folder.

## Global Constraints

- Commit per task using the repository's existing convention. In codemie that is `EPMCDME-18165: <summary>`. Stage only this task's files, by path. Never stage or edit `.ai-run/sdlc-factory/doctor.json`, `.codemie/codemie-cli.config.json`, `config/customer/customer-config.yaml`, `litellm_config.yaml`, `src/codemie/datasource/loader/git_loader.py` or `src/codemie/repository/hosted_applications/filesystem.py`.
- Tasks 4-5 are **harness-repo tasks** (`../codemie-test-harness`, a public fork). Branch from `upstream/main` and push to `origin`. No ticket keys anywhere: not in the branch name, commits, code or comments. New files carry the repo's Apache license header (`make license-check`).
- Run only the tests for the changed area: `poetry run pytest <file> -q` in `repos/codemie`.
- Log lines use the f-string `credential_event=<name> key=value!r` style through `codemie.configs.logger`. No key material is ever logged.
- No schema, model or migration change. No change to the CLI, the UI, `/v1/settings/user/available`, normal-routing customers, or any customer on bypass.
- No credentials-cache flush. The TTLCache (`credentials.py:37`) lives in one process, and a deploy or reload starts a new process with an empty cache.

## Review Focus

1. The same rejected header sent repeatedly: the warning fires once per credentials-cache miss, not once per request (the cache key includes `integration_id`). Pinned in Task 1.
2. A very long client header value: the log carries only `value[:200]!r`. Pinned in Task 1.
3. A header naming a real setting of another credential type (for example Jira): reason `not_found`, and the result is the default lookup. Pinned in Task 1.
4. Bypass `metadata` given as a JSON string that parses to a non-dict, or as `null`: forwarded byte-identical. Pinned in Task 3.
5. An admin requester naming another user's integration or a PROJECT integration: no exemption. Pinned in Task 1.

## Negative constraints

| Constraint (spec) | Honored by |
|---|---|
| Ignored header: no error, no admin exception | Task 1 (fall-through, admin test) |
| The check never raises | Task 1 (`getattr`, single by-id load, no attribute reads on `None`) |
| No key material in the warning | Task 1 (log assertion) |
| Default lookup behaviour unchanged | Task 1 (the PROJECT skip at `credentials.py:151` is kept as is) |
| Strip in bypass only; normal routing byte-identical | Task 3 |
| `request_body` dict (Langfuse input) not rewritten; `_resolve_bypass_mode_stream(body_bytes)` signature kept | Task 3 |
| No customer named on bypass | Task 3 sets no `litellm_customer_id` |
| No metric for ignored headers | Task 1 logs only |
| Shared `lite_llm_integration` fixture unchanged (`test_lite_llm.py:72`) | Task 4 |
| No ticket keys in the harness | Tasks 4-5 |

No task violates any of these.

---

### Task 1: Header rule in the credentials resolver

**Files:**
- Modify: `src/codemie/enterprise/litellm/credentials.py:122-138`
- Test: `tests/enterprise/litellm/test_credentials.py` (the `_setting` helper at `:21-38`, the test at `:590-623`), `tests/enterprise/litellm/test_proxy_router.py` (one admin test, written in the style of the orchestrator tests at `~:2230-2470`)

**Interfaces:**
- Produces: `_integration_header_rejection(setting: object | None, *, integration_id: str, user_id: str, project_name: str | None) -> str | None`. It returns `"not_found" | "not_user_scope" | "not_owned" | "project_mismatch"` (checked in that order), or `None` when the setting is accepted.

Test-first: yes. Another user's, PROJECT-scoped, other-project or missing integration id currently resolves to that row's key; the new tests expect the default-lookup result and one warning.

- [ ] **Step 1: Write the failing tests.** Give `_setting` the keyword arguments `user_id="user-1"`, `is_global=False` and `credential_type=CredentialTypes.LITE_LLM`. Patch `codemie.service.settings.settings_util.search_settings_by_id` for the by-id row. Patch `SettingsService.get_litellm_creds` / `retrieve_setting` so the default lookup returns `sk-default`. Requester: `user-1`, `project-a`, header `integration-1`.
  - `test_integration_header_accepts_own_user_integration_in_project`: `api_key == "sk-integration"`, `setting_id == "integration-1"`, `is_personal is True`, `get_litellm_creds` not called. Rewrite `:590-623` into this test.
  - `test_integration_header_accepts_own_global_user_integration`: row `project_name="project-b"`, `is_global=True`. Accepted.
  - `test_integration_header_ignored` parametrized as (row, reason): `project-b` non-global → `project_mismatch`; `user_id="user-2"` → `not_owned`; `setting_type="project"` → `not_user_scope`; a budget-key row (`setting_type="project"`, alias `codemie:project:project-a:category:platform`) → `not_user_scope`; another user's PROJECT row → `not_user_scope`; `None` → `not_found`; a row with `id="other-id"` → `not_found`; a row with `credential_type=CredentialTypes.JIRA` → `not_found`. Each case asserts: the result's `api_key == "sk-default"`; exactly one WARNING record containing `credential_event=integration_header_ignored`, `reason=<reason>`, `user_id='user-1'`, `project_name='project-a'` and `'integration-1'`; and no record contains `sk-integration`.
  - `test_integration_header_ignored_warns_once_per_cache_miss`: two identical calls produce one warning.
  - `test_integration_header_log_value_is_bounded`: a 500-character header value appears in the log only as its first 200 characters.
  - `test_integration_header_own_integration_with_empty_key_warns`: an own, accepted row with `api_key=""` produces reason `empty_key` and the default-lookup result.
  - In `test_proxy_router.py`, `test_admin_gets_no_integration_header_exemption` parametrized over (another user's USER row, PROJECT row): the requester is an admin `User`, the resolver is real, and the by-id row is patched to carry `sk-foreign`. The forwarded `Authorization` is not `Bearer sk-foreign`.
- [ ] **Step 2: Run** `poetry run pytest tests/enterprise/litellm/test_credentials.py -q`. Expected: the new cases FAIL.
- [ ] **Step 3: Implement.** In the `integration_id` branch, load the row once with `search_settings_by_id(integration_id)` (lazy import, as at `:117-120`). A row whose `id` differs or whose `credential_type != LITE_LLM` counts as `not_found`. Read every attribute with `getattr`. Accept the row when `setting_type == SettingType.USER.value`, `user_id == user_id`, and `project_name == project_name` or `is_global`. On acceptance, build the credentials from the same row with `SettingsService._build_credential_result(row, SettingsService.LITELLM_FIELDS, LiteLLMCredentials)`. If `api_key` is set, return `_build_resolved(row, creds)`; otherwise the reason is `empty_key`. On any reason, log one WARNING with `reason`, `username`, `user_id`, `project_name` and `integration_id[:200]!r`, then continue to the default lookup at `:140`. Delete the two old lookups (`:127`, `:134`) and the precedence comment at `:122-123`.
- [ ] **Step 4: Run** `poetry run pytest tests/enterprise/litellm/test_credentials.py tests/enterprise/litellm/test_proxy_router.py tests/enterprise/litellm/test_cli_attribution_chain.py -q`. Expected: PASS.

### Task 2: Remove the project-requirement exemption and the dead unchecked lookups

**Files:**
- Modify: `src/codemie/enterprise/litellm/proxy_router.py:530-568` (the exemption at `:544-547`), `:1344-1378` (`_get_integration_api_key`)
- Modify: `src/codemie/core/project_validator.py:57-75` (delete `is_background_consumer`)
- Test: `tests/enterprise/litellm/test_proxy_router.py` (`:63`, `:205-208`, `:974`, `:1175-1246`), `tests/codemie/core/test_project_validator.py` (`:22`, `:57-91`)

Test-first: yes. `test_integration_header_does_not_exempt_project_check` currently passes validation (early return at `:547`); it expects `ProjectRequiredException`.

- [ ] **Step 1:** Replace `test_background_consumer_exempt` (`:205-208`) with `test_integration_header_does_not_exempt_project_check`. Headers carry only `X-CodeMie-Integration: integration-1`; the user has `default_project=None` and a username that is not a project. `pytest.raises(ProjectRequiredException)`.
- [ ] **Step 2: Run** `poetry run pytest tests/enterprise/litellm/test_proxy_router.py -q -k project`. Expected: FAIL.
- [ ] **Step 3:** Delete the `is_background_consumer` import and early return from `_validate_project_header`, the function in `project_validator.py`, its seven tests and their import, and `_get_integration_api_key` together with its test import (`:63`), patch (`:974`) and the `TestGetIntegrationApiKey` class (`:1175-1246`). Remove imports left unused (ruff). Confirm with Grep that neither name remains anywhere in `repos/`.
- [ ] **Step 4: Run** `poetry run pytest tests/enterprise/litellm/test_proxy_router.py tests/codemie/core/test_project_validator.py -q`. Expected: PASS.

### Task 3: Strip LiteLLM end-user sources

**Files:**
- Modify: `src/codemie/enterprise/litellm/proxy_router.py:133-172` (constants, strip set), `:1023-1024` (`_resolve_bypass_mode_stream`)
- Modify: `.ai-run/guides/integration/budget-attribution.md:26` (one line)
- Test: `tests/enterprise/litellm/test_proxy_router.py` (header strip tests `:1115-1172`, bypass tests `:1501-1560`, `_collect_stream` at `:1249`)

**Interfaces:**
- Produces, next to `LITELLM_CALL_ID_HEADER` (`:139`): `LITELLM_END_USER_ID_HEADER = "x-litellm-end-user-id"`, `LITELLM_END_USER_BODY_FIELDS: tuple[tuple[str, ...], ...] = (("user",), ("safety_identifier",), ("metadata", "user_id"), ("litellm_metadata", "user"))`, and `_strip_end_user_fields(body_bytes: bytes) -> bytes`.

Test-first: yes. A bypass body carrying `metadata.user_id` is currently forwarded unchanged, and `x-litellm-end-user-id` is forwarded.

- [ ] **Step 1: Recheck the strip list against LiteLLM.** Read `get_end_user_id_from_request_body` in `.venv/Lib/site-packages/litellm/proxy/auth/auth_utils.py` and its header constants in `litellm/constants.py`. The installed package is **1.99.2** (`litellm-1.99.2.dist-info`). Expected sources: the headers `x-litellm-customer-id` and `x-litellm-end-user-id`; `general_settings.user_header_mappings` / `user_header_name`; the body fields `user`, `litellm_metadata.user` and `metadata.user_id` (dict or JSON string); and `safety_identifier`. If the package lists a source not in the expected set, stop and report it instead of extending the list. The comment on the constants names the version checked: "read from litellm 1.99.2 `get_end_user_id_from_request_body`; recheck on upgrade; assumes no `user_header_mappings`/`user_header_name`; JSON bodies only". The local proxy runs 1.99.4. `origin/main` moves the backend to 1.101.6 (EPMCDME-16451): if this branch is rebased onto it before merge, repeat this step against 1.101.6 and update the version in the comment.
- [ ] **Step 2: Write the failing tests.**
  - `test_strip_end_user_fields` parametrized over the four fields, in dict form and in JSON-string `metadata`/`litellm_metadata` form. The parsed output equals the parsed input minus the field; sibling keys survive, and string-form `metadata` stays a string.
  - `test_strip_end_user_fields_passthrough`: these inputs come back as the same bytes (`==`): `b"not json"`, `b"[1,2]"`, `b'{"model":"m"}'`, unparsable string metadata `{"metadata":"{bad"}`, string metadata that parses to a list, and `{"metadata":null}`.
  - `test_bypass_stream_strips_end_user_fields`: the bytes collected from `_resolve_bypass_mode_stream(body)` have no `metadata.user_id`.
  - `test_normal_routing_body_is_byte_identical`: a non-bypass budget-attribution stream forwards a body carrying all four fields unchanged.
  - Add to the strip tests: a client `X-LiteLLM-End-User-Id` header is not forwarded.
- [ ] **Step 3: Run** `poetry run pytest tests/enterprise/litellm/test_proxy_router.py -q -k "end_user or bypass or strip or byte_identical"`. Expected: FAIL.
- [ ] **Step 4: Implement.** Add `LITELLM_END_USER_ID_HEADER` to `PROXY_HOP_BY_HOP_HEADERS`. `_strip_end_user_fields` parses the bytes; anything that is not a JSON dict comes back unchanged. For a nested parent given as a string, parse it, remove the key and re-serialize it as a string; leave unparsable or non-dict strings alone. Re-encode with `json.dumps(body).encode()` (precedent: `router_proxy_session.py:84`) only when a field was removed; otherwise return the input object. `_resolve_bypass_mode_stream` streams `_strip_end_user_fields(body_bytes)`; its signature is unchanged and the `request_body` dict is not touched. Add one line to `budget-attribution.md` under `:26`: the integration header selects only the requester's own USER integration (same project or global), and in bypass CodeMie strips the client's end-user fields so LiteLLM records no end user.
- [ ] **Step 5: Run** `poetry run pytest tests/enterprise/litellm/test_proxy_router.py tests/enterprise/litellm/test_spend_logs_metadata_transport.py -q`. Expected: PASS.

### Task 4 (harness repo): Proxy integration-header tests on a user-level integration

**Files:**
- Modify: `codemie_test_harness/tests/utils/proxy_utils.py:81-127`
- Create: `codemie_test_harness/tests/llm/proxy/conftest.py`
- Modify: `codemie_test_harness/tests/llm/proxy/test_llm_proxy_endpoints.py:128, 171, 214, 334`

**Interfaces:**
- Produces: `extra_headers: Optional[Dict[str, str]] = None` on `send_count_tokens_request` and `send_embeddings_request`, merged after `X-CodeMie-Integration` as in `send_messages_request` (`:56-60`). Module fixtures `proxy_integration_project -> str` and `user_lite_llm_integration -> Integration`.

Test-first: no. These are E2E tests run by a later stage against the local stack. Verify with `poetry run ruff check` on the changed files and `poetry run pytest --collect-only codemie_test_harness/tests/llm/proxy -q`.

- [ ] **Step 1:** Add the `extra_headers` parameter. `proxy_integration_project` creates `autotest-proxy-<secrets.token_hex(4)>` through `ProjectUtils(<the client used by proxy_utils>).create_project(...)` (pattern: `tests/budgets/conftest.py:328-345`) and tears down with `delete_project_cascade`. `user_lite_llm_integration` calls `integration_utils.create_user_integration(CredentialTypes.LITE_LLM, CredentialsManager.lite_llm_credentials(), project_name=proxy_integration_project)`; on a `codemie_sdk.exceptions.ApiError` with status 403 it calls `pytest.skip`, and it deletes the integration on teardown. In the four tests, replace `lite_llm_integration` with `user_lite_llm_integration` and pass `extra_headers={"X-CodeMie-Project": proxy_integration_project}`. The global `lite_llm_integration` fixture stays unchanged. Run ruff and the collect-only check.

### Task 5 (harness repo): Negative test where a PROJECT integration falls back to normal routing

**Files:**
- Modify: `codemie_test_harness/tests/llm/proxy/conftest.py`, `codemie_test_harness/tests/llm/proxy/test_llm_proxy_endpoints.py`

Test-first: no. This is an E2E test run by a later stage; against a backend without Tasks 1-2 it returns 401. Verify with ruff and collect-only, as in Task 4.

- [ ] **Step 1:** Add the module fixture `invalid_project_lite_llm_integration`: `integration_utils.create_project_integration(CredentialTypes.LITE_LLM, CredentialsManager.invalid_lite_llm_credentials(), project_name=PROJECT)`, deleted on teardown. Add `test_messages_endpoint_with_project_integration_header_uses_normal_routing`: `send_messages_request(..., integration_id=<fixture>.id, extra_headers={"X-CodeMie-Project": PROJECT})` returns 200 (hamcrest). The test must not use `user_lite_llm_integration`, so no USER fixture exists in `PROJECT`.
