# EPMCDME-18314 Restrict Direct Provider Access Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:subagent-driven-development or superpowers:executing-plans. Steps use `- [ ]`.

**Goal:** Add an opt-in `LLM_PROXY_STRICT` flag. With LiteLLM proxy mode on, it forbids direct provider fallbacks; with the flag off, every such fallback logs a warning. Also add a construction guard test and an inventory and operating guide.
**Architecture:** One config-only helper in core (`codemie/core/direct_provider_guard.py`) either raises a typed 503 or logs a structured warning. Each existing fallback point calls it. Core does not import enterprise for this.
**Spec:** none. Requirements are inline (Jira EPMCDME-18314), and the analysis is in `technical-analysis.md` in this directory.
Commit per task using the repository's existing convention. Run tests with `poetry run pytest <files> -q` (per `testing-patterns.md`).

## Acceptance criteria
- [ ] The guide lists every direct provider call and provider-key integration with its caller, purpose, env/config, owner and outcome. It contains no secret values.
- [ ] Each caller is either migrated under strict mode or listed as a documented exception.
- [ ] Strict means `LLM_PROXY_STRICT` + `LLM_PROXY_ENABLED` + `LLM_PROXY_MODE=lite_llm`. In strict mode, chat, embeddings, STT and image never build a direct client and fail with `DirectProviderDisabledError` (503).
- [ ] With the flag off, each direct fallback logs one structured warning (purpose, provider, model; no key or URL). Behaviour is otherwise unchanged.
- [ ] In strict mode, STT lists LiteLLM `audio_transcription` models only, and unauthenticated `/speech-recognition` returns 503.
- [ ] In strict mode, image generation uses the user's LiteLLM credentials and the tag and budget headers.
- [ ] A unit test fails when a provider client is constructed outside the allow-listed modules.
- [ ] The guide covers the route, access, how to enable the flag and the exception process. It is linked from `AGENTS.md`.

## Global Constraints
- `LLM_PROXY_STRICT: bool = False`. Strict needs all three flags.
- Do not modify `GET /speech/config` (`admin.py:180`), the search keys, or the Azure/LiteLLM deployment (EPMCDME-18316).
- `.env.example` rejects extra keys (`test_env_example.py:67`), so the flag goes there as a comment only. Helm is not touched: the chart has no `LLM_PROXY_*` entries and no guard test.

## Review Focus
- Flag on with `LLM_PROXY_MODE=internal` → not strict, warns only (T1).
- `LLM_PROXY_EMBEDDINGS_DISABLED=true` with strict on → explicit opt-out, warns, no raise (T2).
- Image model missing from the catalog → headers are built from a minimal `LLMModel` (T4).
- Strict on with no LiteLLM STT models → empty list, existing 503 (T3).
- The warning must not contain key or URL values (T1).

---

### Task 1: Flag, guard helper, typed error
**Files:** `src/codemie/configs/config.py:824-838` (add the field after `LLM_PROXY_EMBEDDINGS_DISABLED`); `src/codemie/core/exceptions.py:~76` (new exception); create `src/codemie/core/direct_provider_guard.py`; `.env.example:~72` (comment `# LLM_PROXY_STRICT=false` + one line). Test: `tests/codemie/core/test_direct_provider_guard.py`.
**Produces:**
```python
class DirectProviderDisabledError(ExtendedHTTPException):  # code=503, expected=True
    def __init__(self, purpose: str, model: str | None): ...
def is_strict_proxy_mode() -> bool: ...
def guard_direct_provider(purpose: str, provider: str | None, model: str | None, *, opt_out: bool = False) -> None:
    """strict and not opt_out -> raise; else logger.warning(extra={purpose, provider, model, strict})."""
```
- [ ] Tests: `test_strict_inactive_by_default`; `test_strict_requires_enabled_and_lite_llm_mode` (parametrized); `test_guard_raises_503_in_strict`; `test_guard_warns_when_not_strict` (caplog, `record.purpose == "chat"`); `test_guard_opt_out_warns_in_strict`; `test_warning_has_no_secrets` (patch the key `"sk-secret"` and URL `"https://x"`, and assert neither is in `caplog.text`). Run them and confirm they FAIL with an ImportError.
- [ ] Implement, then run them together with `tests/codemie/configs/test_env_example.py`. Expected: PASS.

Test-first: yes. The failing test is that `guard_direct_provider` raises 503 in strict mode and logs a secret-free warning otherwise.

### Task 2: Guard chat and embeddings fallbacks
**Files:** `src/codemie/core/dependecies.py:422-424`: call `guard_direct_provider("chat", details.provider, details.base_name)` before `get_llm_by_credentials_raw`. `:88`: call `guard_direct_provider("embeddings", provider, embedding_model, opt_out=config.LLM_PROXY_EMBEDDINGS_DISABLED)`. Test: `tests/codemie/core/test_dependecies.py`.
- [ ] Tests: `test_chat_strict_no_direct_fallback` (`get_litellm_chat_model` returns None → raises, and `get_llm_by_credentials_raw` is not called); `test_chat_fallback_warns_when_not_strict`; `test_embeddings_strict_no_direct_fallback`; `test_embeddings_opt_out_allowed_in_strict`. Expected: FAIL.
- [ ] Implement, then run them together with `test_dependencies_tagging_headers.py` and `tests/enterprise/litellm/test_llm_factory.py`. Expected: PASS.

Test-first: yes. The failing test is that in strict mode, when LiteLLM returns None, the code builds `AzureChatOpenAI` instead of raising.

### Task 3: STT strict routing
**Files:** `src/codemie/service/llm_service/llm_service.py:1474-1483`: when strict, pass `None` instead of `build_legacy_stt_model()` to `merge_stt_models`. `src/codemie/service/stt_service.py:235-237`: for `model is None` or a legacy model, call `guard_direct_provider("stt", "azure_openai", config.STT_MODEL_NAME)` before `_build_legacy_client()`. Tests: `tests/codemie/service/llm_service/test_llm_service_stt.py`, `tests/codemie/service/test_stt_service.py`.
**Assumption:** in strict mode, unauthenticated STT fails and is not routed with the app key. It has no user credentials, no allow-list and no budget attribution.
- [ ] Tests: `test_strict_lists_litellm_stt_models_only` (with `STT_API_KEY` set → `[whisper-az]`); `test_strict_no_litellm_stt_models_returns_empty`; `test_unauthenticated_stt_strict_raises_503` (`get_stt_openai_client` is not called); `test_legacy_stt_fallback_warns_when_not_strict`. Expected: FAIL.
- [ ] Implement, then run them together with `test_conversation_stt.py` and `tests/enterprise/litellm/test_stt_support.py`. Expected: PASS, and the legacy-default tests are unchanged.

Test-first: yes. The failing test is that in strict mode the legacy env model is still listed first.

### Task 4: Image generation via the user's LiteLLM route (strict)
**Files:** create `src/codemie/enterprise/litellm/image_client.py`, modelled on `stt_client.py:35-93` (same credentials, `_generate_litellm_headers`, `_configure_direct_runtime_overrides`, spend-logs header), and export it from `__init__.py:72,129`. In `src/codemie_tools/data_management/file_system/image_generator.py:23-28,77-82`, add `default_headers: dict[str, str] | None = None` to `LiteLLMImageConfig` and pass it to `AzureOpenAI`. Change `src/codemie/service/tools/toolkit_settings_service.py:66-139`, both builders:
- When strict, use the helper's params and raise `DirectProviderDisabledError("image_generation", model)` on None. Get the model details from `llm_service.get_model_details(name)`; on `ModelNotAllowedException`, use `LLMModel(base_name=name, deployment_name=name, label=name, enabled=True)`. Take the user context as `stt_service.py:239-247` does.
- When not strict, keep the branches unchanged and add `guard_direct_provider("image_generation", "azure_openai", model)` in the `AZURE_OPENAI_*` branch.

Tests: `tests/enterprise/litellm/test_image_client.py`, `tests/codemie/service/tools/test_disabled_image_model_fallback.py`.
**Produces:**
```python
class LiteLLMImageParams(NamedTuple):
    api_base: str; api_key: str; headers: dict[str, str]
def get_litellm_image_params(llm_model_details: LLMModel, litellm_context: LiteLLMContext | None,
                             username: str | None, user_id: str | None = None) -> LiteLLMImageParams | None: ...
```
- [ ] Tests: `test_image_params_use_user_creds_and_budget_headers`; `test_image_params_none_when_mode_internal`; `test_strict_image_generator_uses_user_route` (`AzureOpenAI` is never built with `AZURE_OPENAI_API_KEY`); `test_strict_image_generator_raises_when_litellm_unavailable`; `test_strict_image_model_not_in_catalog`; `test_azure_image_branch_warns_when_not_strict`. Expected: FAIL with an ImportError.
- [ ] Implement, then run them together with `test_generate_image_tool.py`. Expected: PASS.

Test-first: yes. The failing test is that in strict mode the generator uses `LITE_LLM_APP_KEY` without budget headers.

### Task 5: Provider-client construction guard test
**Files:** create `tests/codemie/test_provider_client_allowlist.py`. The test walks `src/**/*.py` with `ast` and collects `Call` nodes whose callee name is in {AzureChatOpenAI, ChatOpenAI, AzureOpenAIEmbeddings, OpenAIEmbeddings, OpenAI, AsyncOpenAI, AzureOpenAI, AsyncAzureOpenAI, ChatAnthropic, Anthropic, AsyncAnthropic, ChatVertexAI, VertexAIEmbeddings, BedrockEmbeddings, ChatBedrockConverse, PromptCachingChatBedrockConverse}. Each call must be in an allow-listed file: `core/dependecies.py`, `enterprise/litellm/llm_factory.py`, `enterprise/litellm/stt_client.py`, `codemie_tools/data_management/file_system/image_generator.py`. The failure message names the file and line and points to the guide.
- [ ] Write `find_provider_client_calls(source: str, path: str) -> list[tuple[str, int, str]]` and the self-test `test_scanner_flags_client_outside_allowlist`, which runs it on the inline snippet `OpenAI(api_key='x')`. Expected: FAIL until the scanner reports the call.
- [ ] Add `test_no_provider_client_outside_allowlist`. Expected: PASS on the current tree (call sites checked with grep at plan time).

Test-first: yes. The failing test is the scanner self-test on an inline `OpenAI(...)` outside the allow-list.

### Task 6: Inventory and operating guide
**Files:** create `.ai-run/guides/integration/direct-provider-access.md`; add an "AGENTS.md" Guide Imports row after "LLM Providers"; add a one-line link in the STT section of `llm-providers.md:54-69`.
The guide covers:
1. An inventory table (caller, purpose, env vars, owner, outcome). Rows: analysis items 1-6, the search keys, `GCP_API_KEY` (take its purpose from its usages), and the CI autoreview bot (migrated to the CodeMie service account in other repositories). Use variable names only. Owners: CodeMie backend for code, platform ops / EPMCDME-18316 for LiteLLM and Azure.
2. The route: `LITE_LLM_URL`, user credentials and budget headers (link `budget-attribution.md`).
3. Access: the audio models must be in the catalog with `mode: audio_transcription`.
4. Enabling order: proxy flags first, then `LLM_PROXY_STRICT` after 18316, and what returns 503 afterwards.
5. Detection: the warning fields and the T5 test.
6. Exceptions: an allow-list entry is added only together with an inventory row that records the reason.
- [ ] Write the guide, the row and the link.

Test-first: no. This task is documentation only.

---
## Negative-constraint pass
- Default off, no behaviour change: T1 sets the default to False. T2-T4 change behaviour only under `is_strict_proxy_mode()`, and the image route switches only in strict mode.
- No silent fallback in strict mode: T2, T3, T4. The embeddings opt-out is explicit and logged.
- No secrets in logs or docs: T1 test, T6 (names only).
- Unauthenticated STT must not use the direct client: T3 returns 503.
- Out of scope (`/speech/config`, search keys, Azure/LiteLLM config): no task modifies them, and T6 documents them.
- Core does not import enterprise: the T1 helper is config-only. `.env.example` gets a comment only. No git push or MR in any task.
- No task violates a constraint.
