# Technical Research

**Task**: openai litellm audio transcription
**Generated**: 2026-12-04
**Research path**: filesystem

---

## 1. Original Context

Jira EPMCDME-18314 — Restrict direct OpenAI API usage in CodeMie and migrate key-based integrations to managed model access.
Summary: Identify CodeMie integrations that use provider API keys directly, provide Azure-hosted audio models through LiteLLM, migrate the affected callers, and restrict direct OpenAI API usage.
Description: CodeMie needs a managed route for model access rather than having individual integrations call OpenAI directly with provider keys. This task covers discovering existing key-based usage, establishing the required audio-model route, migrating callers, and enforcing the restriction without breaking supported functionality.
Scenarios: (1) Inventory CodeMie features, services, and configuration that use provider API keys or call OpenAI directly. Record each caller, its purpose, environment, and proposed migration path without recording secret values. (2) Deploy the required audio models in Azure, configure their routes in LiteLLM, make the managed route accessible to authorized callers (external dependency EPMCDME-18316 — Azure deploy + LiteLLM config are outside this repo; here it must be config-driven). (3) Migrate each identified key-based caller to the approved managed route and validate its functionality. (4) Once callers have migrated, restrict direct OpenAI API usage and verify CodeMie functionality continues to work through the managed route.
Affected areas: CodeMie model integrations and deployment configuration; LiteLLM / AI Gateway routing; credential management; audio transcription and any other key-based integrations found.
Acceptance criteria: inventory of all direct OpenAI calls and provider-key integrations with owner and migration outcome; each caller migrated or documented approved exception; direct OpenAI API usage restricted for migrated workloads and tests or operational checks detect unintended direct calls; deployment/operating guidance describing new route, access requirements, migration/exception process.
Scope decided by the user: repo-side whole story in this codemie backend repo, ASAP, cut corners. Already done separately (other repos, do NOT research): the CI/CD autoreview bot now uses a CodeMie service account through the CodeMie LLM proxy.
Research focus: find every place in this repo that builds an OpenAI/AzureOpenAI client or calls api.openai.com directly (openai SDK, langchain_openai ChatOpenAI/OpenAIEmbeddings, whisper/audio transcription, TTS, images, moderation, realtime), every env/config var holding provider keys (OPENAI_API_KEY etc.), how the managed LiteLLM route is already used elsewhere (existing helpers/patterns to reuse, LiteLLM base URL config, model registry / llm config yaml), the audio transcription code path in detail, existing tests for these, and helm/deploy config in-repo referencing provider keys. Include for each caller: file:line, purpose, config/env it reads, whether LiteLLM already covers it, proposed migration path.

---

## 2. Codebase Findings

Searched `src/` for `OpenAI(`, `AzureOpenAI(`, `AsyncOpenAI`, `ChatOpenAI(`, `AzureChatOpenAI(`, `OpenAIEmbeddings(`, `api.openai.com`, `audio.transcriptions`, `audio.speech`, `images.generate`, `moderations`, `whisper`, `from openai`/`from langchain_openai`. **No code calls `api.openai.com` and no `OPENAI_API_KEY` setting exists**; every direct client targets an **Azure OpenAI** endpoint with an Azure key. No TTS (`audio.speech`), moderation or realtime calls exist. `src/codemie_tools/git/*_openai_tools.py` are only OpenAI-function-format tool names (no client).

### Existing Implementations

**Purpose A — model calls go through the managed LiteLLM route (LiteLLM-first, direct fallback).** Gate everywhere: `is_litellm_enabled()` (`enterprise/litellm/dependencies.py:44`, = enterprise package present AND `LLM_PROXY_ENABLED`) plus `LLM_PROXY_MODE == "lite_llm"`. On `None` the caller falls back to a direct provider client.

| # | Caller | Purpose | Direct path reads | LiteLLM path today |
|---|---|---|---|---|
| 1 | `core/dependecies.py:384` `get_llm_by_credentials` → `:507` `get_llm_by_credentials_raw` → `AzureChatOpenAI` `:570` | all chat (assistants, workflows, tools) | `AZURE_OPENAI_URL`, `AZURE_OPENAI_API_KEY`, `OPENAI_API_VERSION`, `OPENAI_API_TYPE`, `AZURE_OPENAI_MAX_RETRIES`; or per-request `dial_credentials` (`:137`, set `:145`) url/key | yes: `get_litellm_chat_model` (`enterprise/litellm/llm_factory.py:~1316`) tried first `:397-421`; raw path only when it returns None |
| 2 | `core/dependecies.py:106` `AzureOpenAIEmbeddings` in `get_embeddings_model` | datasource indexing / search embeddings | same Azure vars | yes: `get_litellm_embedding_model` (`llm_factory.py:~1380`); bypassed when `LLM_PROXY_EMBEDDINGS_DISABLED` (`config.py:831`, read `llm_factory.py:1401`) |
| 3 | `core/dependecies.py:721` `get_stt_openai_client` → `AzureOpenAI(STT_API_URL, STT_API_KEY, STT_API_DEPLOYMENT_NAME, OPENAI_API_VERSION)` | audio transcription, "legacy" env model | `STT_API_URL/KEY/DEPLOYMENT_NAME/MODEL_NAME` (`config.py:70-73`) | parallel route exists (see Purpose B); legacy chosen by default |
| 4 | `codemie_tools/data_management/file_system/image_generator.py:77` `LiteLLMImageGenerator` → `AzureOpenAI(...).images.generate/edit` (`:103`, `:132`); built in `service/tools/toolkit_settings_service.py:61-103` (`_build_image_generator`) and `:106-137` (`_build_workspace_image_generator`) | image generation tool | branch 2 (`:92`, `:130`): `AZURE_OPENAI_URL` + `AZURE_OPENAI_API_KEY` | branch 1 (`:81`, `:119`): `LITE_LLM_URL` + `LITE_LLM_APP_KEY`, gated on `LLM_PROXY_ENABLED` only (not `LLM_PROXY_MODE`), no user creds / budget headers; branch 3 falls to `ChatModelImageGenerator` via `get_llm_by_credentials` |
| 5 | `core/dependecies.py:658` `get_anthropic_llm` → `ChatAnthropic` | chat for `provider: anthropic` models | `ANTHROPIC_API_KEY` (`config.py:65`) | only reached when LiteLLM returned None (raw path `:528`) |
| 6 | `rest_api/routers/admin.py:180` `GET /speech/config` (admin only) | hands Azure **Speech Service** key + region to the frontend for browser STT/TTS avatar | `AZURE_SPEECH_SERVICE_KEY`, `AZURE_SPEECH_REGION` (`config.py:544-545`) | none; not an OpenAI API, key is returned in a response body |

Other provider keys found, not model calls: `GOOGLE_SEARCH_API_KEY`, `TAVILY_API_KEY` (`config.py:456-458`, used `service/tools/toolkit_service.py:200-202`), `GCP_API_KEY` (`config.py:513`).

**Purpose B — audio transcription.** Flow: `POST /v1/speech-recognition` (`rest_api/routers/conversation/messages.py:312`) → `ConversationService.recognize_speech` (`service/conversation_service.py:1616`) → `SttService.transcribe` (`service/stt_service.py:253`).
- Model choice: `llm_service.resolve_stt_model` (`llm_service.py:1485`) → `get_allowed_audio_transcription_models` (`:1475-1483`) → `merge_stt_models(build_legacy_stt_model(), litellm_models)` (`service/llm_service/stt_models.py:40`). Rules: legacy env model exists iff `STT_API_KEY` set (`stt_models.py:28`); it is listed **first and is the default**; on a name clash the LiteLLM model wins; LiteLLM models listed only when `LLM_PROXY_MODE == lite_llm`. `pick_stt_model` (`:55`) takes the named one or first.
- Client: `SttService._build_client` (`stt_service.py:235`) — `model is None` (unauthenticated) or `LegacySttModel` → `_build_legacy_client` (`:224`, direct Azure, 503 if no `STT_API_KEY`); else `get_litellm_stt_client` (`enterprise/litellm/stt_client.py:35`) — `openai.OpenAI(base_url=LITE_LLM_URL, api_key=user creds or LITE_LLM_APP_KEY)` with tagging, budget routing (`_configure_direct_runtime_overrides`, `llm_factory.py:770`) and spend headers; 503 if None.
- LiteLLM STT models are discovered from LiteLLM `model_info.mode == audio_transcription` (`enterprise/litellm/models.py:359-393`, `dependencies.py:856-883`), per-model `stt_config` (`configs/llm_config.py:229`).
- Other readers of the STT model list: `GET /v1/audio_transcription_models` (`routers/llm_models.py:248`), user feature flag `routers/user.py:215`, admin catalog `routers/admin.py:480`, `llm_service.get_admin_model_catalog` (`llm_service.py:~165`).
- Repo `litellm_config.yaml` (local LiteLLM) has **no** audio/whisper model (grep for audio/whisper/transcri: none).

**Purpose C — detect/forbid unintended direct calls.** None found. Searched `tests/` for `api.openai.com`, "direct openai", "no_direct": only a fixture URL in `tests/codemie/workflows/test_summarize_conversation_node.py:35`. Nearest analogues: `configs/llm_provider_availability.py:33-39` (`_REQUIRED` settings per provider, core gating) and `service/model_provider_readiness.py:122-146` (startup readiness, short-circuits to `litellm_proxy` when LiteLLM mode is on) — both only check presence of settings.

### Decisions Already in the Code
- LiteLLM-first with silent direct fallback is the convention for chat, embeddings and STT (`get_litellm_*` returns None → caller builds direct client). Reason recorded in `llm_factory.py` docstring: "graceful degradation", core must not depend on enterprise.
- STT env model kept as default "so deployments that only had STT_API_* keep their behavior" (`stt_models.py:43-46`; EPMCDME-13944 spec `docs/superpowers/tasks/2026-11-02-epmcdme-13944-stt-litellm/spec.md`).
- Image generation gates on `LLM_PROXY_ENABLED` alone, chat/STT/embeddings on `LLM_PROXY_ENABLED` + `LLM_PROXY_MODE`. Reason: none found.
- `LLM_PROXY_EMBEDDINGS_DISABLED` is an explicit, documented opt-out to native providers; also consumed by budget routing `service/spend/routing.py:24-67` and `service/llm_service/utils.py:117-140`.
- Settings are Pydantic `config.py` fields with empty-string defaults; "set" = non-empty string (`llm_provider_availability.py:17-18`).

### Task Statements Checked Against the Code
- "integrations call OpenAI directly with provider keys" — **holds, narrowed**: direct calls are to Azure OpenAI (items 1-4), plus Anthropic (5); no `api.openai.com`/`OPENAI_API_KEY`.
- "provide Azure-hosted audio models through LiteLLM" — **holds** that the repo route already exists (Purpose B LiteLLM branch); the Azure deployment/LiteLLM entries are **unverified** (EPMCDME-18316, outside repo; repo `litellm_config.yaml` has none).
- "must be config-driven" — **holds**: LiteLLM STT models are discovered from the proxy catalog, no code change needed per model.
- "restrict direct OpenAI usage … without breaking supported functionality" — **keeps in place** `merge_stt_models` default-legacy rule (consumers: `/v1/audio_transcription_models`, `/speech-recognition`, `user.py:215`) and the unauthenticated-STT legacy path (`stt_service.py:236`, `:262-264`).
- "CI/CD autoreview bot already migrated" — **unverified** (other repo, not researched by instruction).

### Consumers of Changed Contracts
- `STT_API_*` / `build_legacy_stt_model`: `stt_models.py:27`, `llm_service.py:160`, `:1483`, `stt_service.py:224-237`, `deploy-templates/values.yaml:143-154`, tests below.
- `AZURE_OPENAI_API_KEY`/`AZURE_OPENAI_URL`: `dependecies.py:107-108`, `:552-554`; `toolkit_settings_service.py:92-97`, `:130-135`; `llm_provider_availability.py:34`; `model_provider_readiness.py:141-146`; `values.yaml:34-41`; `.env.example:24-28`.
- `get_stt_openai_client`: only `stt_service.py:225-230`.
- `LiteLLMImageGenerator`/`LiteLLMImageConfig`: only `toolkit_settings_service.py` (4 constructions) and tests.
- Branch diff: no EPMCDME-18314 commits yet.

### Architecture and Layers Affected
Config (`configs/config.py`, `llm_provider_availability.py`), core factories (`core/dependecies.py`), enterprise LiteLLM (`enterprise/litellm/llm_factory.py`, `stt_client.py`), services (`stt_service.py`, `llm_service/stt_models.py`, `tools/toolkit_settings_service.py`, `model_provider_readiness.py`), tools (`codemie_tools/.../image_generator.py`), API (`routers/admin.py`, `conversation/messages.py`), deploy (`deploy-templates/values.yaml`).

### Integration Points
LiteLLM proxy at `LITE_LLM_URL` (keys `LITE_LLM_APP_KEY`, `LITE_LLM_PROXY_APP_KEY`, `LITE_LLM_MASTER_KEY`, `config.py:832-836`); Azure OpenAI; Anthropic; Azure Speech Service (browser-side); Langfuse/Phoenix tracing in STT.

### Patterns and Conventions
`get_litellm_*_client/model(llm_model_details, litellm_context, username, user_id)` returning `Optional`; headers via `_generate_litellm_headers` + `spend_logs_metadata_header`; context via `litellm_context` contextvar + `set_llm_context`.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/integration/llm-providers.md:54-69` "Speech-to-Text Models": documents env model default, LiteLLM `audio_transcription` discovery, `stt_config`, 503 behaviour.
- `.ai-run/guides/integration/budget-attribution.md` (LiteLLM customer/budget headers).

### Architectural Decisions
EPMCDME-13944 spec (above): env STT model "stays supported and stays the default. Existing deployments need no change."

### Derived Conventions
New settings go in `config.py`, documented in `.env.example` (guarded by `tests/codemie/configs/test_env_example.py`) and helm `values.yaml` (comment: run `helm-docs` after edits, `values.yaml:33`).

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/service/test_stt_service.py` (63 tests; legacy client default `:122`, unauthenticated legacy `:176`, legacy metadata/cost `:290`, `:701`).
- `tests/codemie/service/llm_service/test_llm_service_stt.py` (legacy identification `:184-200`), `tests/codemie/rest_api/routers/test_conversation_stt.py`, `tests/enterprise/litellm/test_stt_support.py`.
- Image: `tests/codemie_tools/data_management/file_system/test_generate_image_tool.py` (patches `AzureOpenAI`), `tests/codemie/service/tools/test_disabled_image_model_fallback.py`.
- Chat/embeddings: `tests/enterprise/litellm/test_llm_factory.py`, `test_embedding_wrapper.py`, `tests/codemie/core/test_dependecies.py`, `test_dependencies_tagging_headers.py`.
- Gating: `tests/codemie/configs/test_llm_provider_availability.py`, `tests/codemie/rest_api/test_core_gating.py`, `test_standalone_startup.py`; speech token `tests/codemie/rest_api/routers/test_admin_router.py:93`.

### Testing Framework and Patterns
pytest, xdist `-n 3`, `--import-mode=importlib`, `pytest-env` (`pytest.ini`); `enterprise` marker; tests patch `config.*` attributes and mock client classes.

### Coverage Gaps
No test asserts that a direct provider client is not built when LiteLLM mode is on; no test for image-generator gate difference (`LLM_PROXY_ENABLED` vs `LLM_PROXY_MODE`).

---

## 5. Configuration and Environment

### Environment Variables
`AZURE_OPENAI_API_KEY`, `AZURE_OPENAI_URL`, `OPENAI_API_TYPE`, `OPENAI_API_VERSION`, `AZURE_OPENAI_MAX_RETRIES` (`config.py:59-63`); `ANTHROPIC_API_KEY` (`:65`); `IMAGE_GENERATION_MODEL` (`:68`); `STT_API_URL/KEY/DEPLOYMENT_NAME`, `STT_MODEL_NAME` (`:70-73`); `AZURE_SPEECH_REGION/SERVICE_KEY` (`:544-545`); `LLM_PROXY_MODE`, `LLM_PROXY_ENABLED`, `LLM_PROXY_EMBEDDINGS_DISABLED`, `LITE_LLM_*`, `LLM_PROXY_TIMEOUT` (`:824-838`).

### Configuration Files
`litellm_config.yaml` (local proxy; Azure OpenAI models via `default_azure_openai_credential`, no audio model); `config/llms/` (`MODELS_ENV` profiles); `docker-compose.yml:185-205` (LiteLLM container).

### Feature Flags and Deployment Concerns
`deploy-templates/values.yaml`: `AZURE_OPENAI_API_KEY` from secret `secret-azure-openai-api-key` (`:34-38`), `AZURE_OPENAI_URL` (`:40`), `STT_API_DEPLOYMENT_NAME/STT_MODEL_NAME = "whisper"` (`:143-146`), `STT_API_URL` (`:147`), `STT_API_KEY` from `secret-dalle-api-key` ("Whisper model is deployed to the same cognitive service", `:149-154`), `secret-azure-speech-service-api-key` (`:138-141`). Chart has no `LITE_LLM_*`/`LLM_PROXY_*` entries.

---

## 6. Risk Indicators

- The legacy STT env model stays default while `STT_API_KEY` is set (`stt_models.py:27-46`); helm sets it by default, so LiteLLM audio models are not used unless the env model is removed or the rule changes (see Task Statements).
- Unauthenticated `/speech-recognition` callers always take the direct legacy client (`stt_service.py:236`, `:262`).
- Every LiteLLM helper silently falls back to direct Azure/Anthropic clients when LiteLLM is off or mode is `internal`; nothing detects that at runtime or in tests.
- Image generation has its own gate (`LLM_PROXY_ENABLED` only) and calls LiteLLM with the app key, without user creds or budget headers (`toolkit_settings_service.py:79-88`).
- `GET /speech/config` returns the Azure Speech key to the browser (`admin.py:180-187`); not covered by LiteLLM.
- `LLM_PROXY_EMBEDDINGS_DISABLED` is a supported opt-out to direct providers, also read by spend routing.
- Speculative: the audio models from EPMCDME-18316 must appear in the LiteLLM catalog with `mode: audio_transcription` before migrated STT can be verified; the repo `litellm_config.yaml` has none for local checks.
- Speculative: renaming or removing `STT_API_*` touches the helm chart, `.env.example` (test-guarded) and `helm-docs` README.

---

## 7. Summary for Complexity Assessment

No code calls `api.openai.com` and no `OPENAI_API_KEY` exists. The "direct OpenAI" usage is direct **Azure OpenAI** with keys in four places: chat (`AzureChatOpenAI`, `dependecies.py:570`), embeddings (`dependecies.py:106`), legacy STT (`get_stt_openai_client`, `dependecies.py:721`) and image generation (`image_generator.py:77` with `AZURE_OPENAI_*`, `toolkit_settings_service.py:92`/`:130`). Other key-based provider integrations: Anthropic direct (`get_anthropic_llm`), the Azure Speech key served to the browser (`admin.py:180`) and the search API keys. Chat, embeddings and STT already have LiteLLM-first paths with silent direct fallback, gated on `LLM_PROXY_ENABLED` + `LLM_PROXY_MODE=lite_llm`. Image generation has a looser LiteLLM gate.

Audio transcription already has a complete LiteLLM route (`get_litellm_stt_client`, catalog discovery by `mode: audio_transcription`, per-model `stt_config`, tracing and budget headers), added by EPMCDME-13944. That ticket deliberately kept the `STT_API_*` Azure Whisper model as the default and the only path for unauthenticated calls. Helm still wires it to `secret-dalle-api-key`. So migrating STT is a matter of routing and config, not a new integration. The Azure audio deployment and its LiteLLM entries are outside this repo (EPMCDME-18316).

Layers touched: config, core factories, enterprise LiteLLM, the STT, model and tool services, the admin/messages routers and helm values. Tests are dense for STT (about 70), image fallback, LiteLLM factories and core gating. Nothing exists that detects or forbids direct provider client creation, so that guard has no precedent. The nearest patterns are the settings-only checks `llm_provider_availability.py` and `model_provider_readiness.py`.

---

## 8. External References

None named by the task. (EPMCDME-18316 and the autoreview bot repository are referenced but out of scope by instruction; not resolved.)
