# Direct Provider Access

Which CodeMie callers reach a model provider directly with a provider key, and how strict proxy mode stops them
(EPMCDME-18314). The managed route is the LiteLLM proxy. Variable names only: this guide never records a key value.

No CodeMie setting holds an `OPENAI_API_KEY`, and the direct "OpenAI" clients go to Azure OpenAI endpoints with Azure
keys. The one path that can reach `api.openai.com` is the Switchyard classifier when `LITE_LLM_URL` is empty: the
LiteLLM SDK then uses its default OpenAI base URL and an `OPENAI_API_KEY` from the process environment.

## Inventory

| Caller | Purpose | Env / config | Owner | Outcome |
|---|---|---|---|---|
| `get_llm_by_credentials` → `get_llm_by_credentials_raw` (`AzureChatOpenAI`, `ChatVertexAI`, `PromptCachingChatBedrockConverse`, `ChatAnthropic`) in `src/codemie/core/dependecies.py` | Chat for assistants, workflows and tools when `get_litellm_chat_model` returns None | `AZURE_OPENAI_URL`, `AZURE_OPENAI_API_KEY`, `OPENAI_API_VERSION`, `OPENAI_API_TYPE`, `AZURE_OPENAI_MAX_RETRIES`, `ANTHROPIC_API_KEY`, `GOOGLE_PROJECT_ID`, `AWS_BEDROCK_*` | CodeMie team | Migrated: LiteLLM first. Strict: 503 `DirectProviderDisabledError`. Off: warning `purpose=chat` |
| `get_embeddings_model` (`AzureOpenAIEmbeddings`, `VertexAIEmbeddings`, `BedrockEmbeddings`) in `src/codemie/core/dependecies.py` | Datasource indexing and search embeddings when `get_litellm_embedding_model` returns None | Same Azure, Vertex and Bedrock variables | CodeMie team | Migrated. Strict: 503. Native embeddings (`LLM_PROXY_EMBEDDINGS_DISABLED=true`) are an exception only with `LLM_PROXY_STRICT_ALLOW_NATIVE_EMBEDDINGS=true` and an approved exception ticket for that deployment; then allowed and logged with `purpose=embeddings`. `LLM_PROXY_EMBEDDINGS_DISABLED=true` alone in strict mode stops startup |
| `SttService._build_legacy_client` → `get_stt_openai_client` (`AzureOpenAI`) | Audio transcription with the env model, and every unauthenticated `/v1/speech-recognition` call | `STT_API_URL`, `STT_API_KEY`, `STT_API_DEPLOYMENT_NAME`, `STT_MODEL_NAME` | CodeMie team | Migrated. Strict: the env model is not listed, only LiteLLM `audio_transcription` models, and a LiteLLM model named `STT_MODEL_NAME` stays the default; unauthenticated calls get 503. The guard sits in `get_stt_openai_client` itself, so a new caller is covered. Off: warning `purpose=stt` |
| `ToolkitSettingService._build_image_generator` / `_build_workspace_image_generator` → `LiteLLMImageGenerator` (`AzureOpenAI`) | Image generation tool | `IMAGE_GENERATION_MODEL`, `AZURE_OPENAI_URL`, `AZURE_OPENAI_API_KEY`, `LITE_LLM_URL`, `LITE_LLM_APP_KEY` | CodeMie team | Migrated. Strict: the user's LiteLLM route (`get_litellm_image_params`), resolved on the first image call, not when the toolkit is built; 503 when LiteLLM is unavailable. Off: unchanged, the Azure branch logs `purpose=image_generation` |
| `get_anthropic_llm` (`ChatAnthropic`) | Chat for `provider: anthropic` models | `ANTHROPIC_API_KEY` | CodeMie team | Reached only from the chat fallback above, so it is covered by the same guard |
| `_ClassifierLlmClient._call_litellm` (`litellm.acompletion`) in `src/codemie/enterprise/switchyard/llm_clients.py` | Switchyard routing classifier for switchyard model aliases | `LITE_LLM_URL`, `LITE_LLM_APP_KEY`; with `LITE_LLM_URL` empty, `OPENAI_API_KEY` from the environment | CodeMie team | Through the LiteLLM proxy when `LITE_LLM_URL` is set. With it empty: strict 503, off warning `purpose=chat`, `provider=openai` |
| Web search tools in `src/codemie/service/tools/toolkit_service.py` | Google and Tavily search | `GOOGLE_SEARCH_API_KEY`, `GOOGLE_SEARCH_CSE_ID`, `TAVILY_API_KEY` | CodeMie team | Out of scope: search APIs, not model access. Unchanged |
| Bedrock Agents, Flows, Knowledge Bases and Guardrails in `src/codemie/service/aws_bedrock/` (`bedrock-agent-runtime`, `bedrock-runtime` through `get_aws_client_for_service`) | Assistants and workflows backed by a customer's own Bedrock agent, flow or knowledge base, and Bedrock guardrails | AWS credentials of the user's AWS integration (`get_setting_aws_credentials`), not a CodeMie setting | CodeMie team | Out of scope: calls the customer's own AWS resources with the customer's credentials, and LiteLLM does not proxy these APIs. Strict mode does not affect them. Unchanged |
| `GCP_API_KEY` in `src/codemie/configs/config.py` | Declared for a GCP service account key; nothing in `src/` reads it | `GCP_API_KEY` | CodeMie team | No caller. Vertex AI clients use `GOOGLE_PROJECT_ID` and the ambient Google credentials |
| `GET /v1/speech/config` (removed) | Returned the configured Azure Speech key and region to an admin's browser for in-browser speech | `AZURE_SPEECH_SERVICE_KEY`, `AZURE_SPEECH_REGION` (removed from config and the chart) | CodeMie team | Removed in EPMCDME-18314: no client called it; voice input goes through `/v1/speech-recognition` and the STT models above. Leftover values of the two variables are ignored, and the `secret-azure-speech-service-api-key` secret can be deleted |
| CI/CD autoreview bot (other repositories) | Merge request review | CodeMie service account | CodeMie team | Migrated to the CodeMie service account through the CodeMie LLM proxy |
| Azure audio deployments and their LiteLLM entries | Managed STT route | LiteLLM proxy configuration | CodeMie team (EPMCDME-18316) | Configured outside this repository |

### Status by Environment

Checked on 2026-12-07; preview speech-to-text checked again on 2026-12-14. Preview and production were read through `GET /v1/audio_transcription_models` and
`GET /v1/models` (the LiteLLM model list with each model's `mode`, proxied by CodeMie); sandbox from the
litellm-stack chart and the codemie-api chart defaults. The speech-to-text route was read from LiteLLM's own model
list, not from the CodeMie entry: an env-configured STT model is listed with `tools: true` and no `cost`, but a LiteLLM
model with function calling and no price in `model_info` looks the same.

| Route | Sandbox (dev) | Preview | Production |
|---|---|---|---|
| Speech-to-text | The litellm-stack chart has a `whisper` entry with `mode: audio_transcription` since 2026-12-14 (litellm-stack!17). Not verified live | LiteLLM: LiteLLM lists `whisper` with `mode: audio_transcription` (`preview-litellm` and `preview-litellm-rc-version` in edp4edp-cluster-add-ons), and CodeMie lists it with LiteLLM's price. The older `whisper-litellm` entry is still listed | Direct: the prod LiteLLM values have no `whisper` entry |
| Chat, embeddings, image generation | Not verified | LiteLLM: CodeMie serves the LiteLLM proxy routes, and LiteLLM lists chat, embedding and `image_generation` models. A remaining direct fallback shows as a `Direct provider fallback` warning | LiteLLM, same as preview |
| `LLM_PROXY_STRICT` | Off (new setting, default `false`) | Off | Off |
| `GET /v1/speech/config` | Removed by this change; the `secret-azure-speech-service-api-key` secret is still mounted until the chart values drop it | Same | Same |

Speech-to-text moves to LiteLLM in an environment once its LiteLLM has a `whisper` entry with `mode: audio_transcription`
(EPMCDME-18316); because the entry has the env model's name, it takes the env model's place and stays the default.
Update this table when an environment changes.

## Managed Route

Model calls go to the LiteLLM proxy at `LITE_LLM_URL`. The key is the user's LiteLLM credentials, or
`LITE_LLM_APP_KEY` when the user has none. Each call carries the tagging header, the budget routing headers and the
spend-logs metadata header, built by the shared LiteLLM helpers in `src/codemie/enterprise/litellm/`
(`get_litellm_chat_model`, `get_litellm_embedding_model`, `get_litellm_stt_client`, `get_litellm_image_params`).
Which budget pays is described in [budget-attribution.md](budget-attribution.md).

## Access Requirements

- Chat, embedding and image models must be in the LiteLLM catalog the user can reach.
- Audio transcription models must be in the LiteLLM catalog with `model_info.mode: audio_transcription`. Only then
  are they listed by `GET /v1/audio_transcription_models` and used by `/v1/speech-recognition`
  (see the STT section of [llm-providers.md](llm-providers.md)).
- An image model absent from the catalog still goes through LiteLLM with the tag and budget headers.

### Network

- The CodeMie API calls LiteLLM at `LITE_LLM_URL` from inside its cluster. Browsers and users never call LiteLLM or
  Azure for transcription or images; they call the CodeMie API.
- LiteLLM calls the Azure OpenAI accounts (`codemie-<region>.openai.azure.com`, managed in `codemie-terraform-dial`).
  Their firewall denies by default and allows only listed addresses: the EPAM US and UA VPN ranges, the KubeRocketCI EKS
  sandbox egress and the GKE production NAT addresses. A new cluster or egress address must be added there before its
  LiteLLM can reach the models.
- Manual checks from a workstation need the EPAM VPN, plus a LiteLLM key: your own from the LiteLLM admin UI, or the
  application key for the CodeMie team.
- Connectivity check: from the CodeMie API pod, send one transcription straight to LiteLLM
  (`POST $LITE_LLM_URL/audio/transcriptions` with the audio model name). Azure answers 403 "Access denied due to Virtual
  Network/Firewall rules" for a network problem, 401 for a credential problem; LiteLLM answers 400 "model not allowed"
  when the key or team does not have the model. This shows the gateway reaches the model, not that users can use it.
- Cutover check, before setting `LLM_PROXY_STRICT=true`: sign in as a representative user (an ordinary account, not an
  admin, and not the application key) and send a short recording through CodeMie, either by dictating in the chat or
  with `POST /v1/speech-recognition` (multipart `file`, no `model`, so the default is used) and that user's token. It
  must return a transcript, and the LiteLLM spend logs must show the request for that user and the audio model.
  CodeMie picks the model from the user's allowed models and calls LiteLLM with the user's own LiteLLM key when the
  user has one, so only this request tests the access users get.

## Enabling Strict Mode

Strict mode needs all three settings: `LLM_PROXY_ENABLED=true`, `LLM_PROXY_MODE=lite_llm` and `LLM_PROXY_STRICT=true`.
`LLM_PROXY_STRICT` defaults to `false`, which keeps the current behaviour.

1. Turn on the proxy (`LLM_PROXY_ENABLED`, `LLM_PROXY_MODE=lite_llm`, `LITE_LLM_URL`, `LITE_LLM_APP_KEY`) and watch
   the warnings below until none appear for traffic you expect to be proxied.
2. Wait for the Azure audio models in LiteLLM (EPMCDME-18316) if speech recognition must keep working, then run the
   connectivity and cutover checks under [Network](#network).
3. If the deployment uses native embeddings (`LLM_PROXY_EMBEDDINGS_DISABLED=true`), either route them through LiteLLM
   or get an approved exception and set `LLM_PROXY_STRICT_ALLOW_NATIVE_EMBEDDINGS=true`.
4. Set `LLM_PROXY_STRICT=true`.

After that, these return 503 instead of calling a provider directly: chat and embeddings when the LiteLLM route is
unavailable, which in practice means a build without the enterprise LiteLLM package; speech recognition without a LiteLLM audio model, and every unauthenticated `/v1/speech-recognition` call;
image generation when LiteLLM is unavailable; the Switchyard classifier when `LITE_LLM_URL` is empty. Native embeddings
keep working only with `LLM_PROXY_STRICT_ALLOW_NATIVE_EMBEDDINGS=true`. With the enterprise package installed, every chat and embeddings
call goes to LiteLLM, and LiteLLM itself rejects a model it does not offer to the caller (400, model not allowed).

The application refuses to start (`StrictModeConfigError`) when `LLM_PROXY_STRICT=true` is set without the other two
settings, or with `LLM_PROXY_EMBEDDINGS_DISABLED=true` but without `LLM_PROXY_STRICT_ALLOW_NATIVE_EMBEDDINGS=true`.
This keeps every worker of a deployment on the same policy. With `LLM_PROXY_STRICT=false` nothing is checked.

What callers see in strict mode:

- HTTP requests get 503 with the message `Direct provider access is disabled for <purpose>`.
- Datasource indexing builds its vector store once, before any document is processed, so the error is not retried: the
  datasource is marked failed and its error reads `Direct provider access is disabled for embeddings. The managed
  LiteLLM route is not available ...`.
- Knowledge base and tool-selection vector search raise the error instead of returning an empty vector result.
- Toolkits with an image tool are built without image generation, and log why, when LiteLLM is not configured. The
  user's LiteLLM key, budget headers and project setup for images are resolved on the first image call, so a chat turn
  without an image does not wait for them, and their failure fails only that image call. The chat model build in the
  same toolkit still raises when it has no LiteLLM route.
- Other background callers (workflows, schedulers) get the same exception; how they report it is up to the caller.

### Rollback

- **Strict mode only:** set `LLM_PROXY_STRICT=false` and restart the pods. The direct fallbacks work again, and each one
  logs the `Direct provider fallback` warning.
- **Backend to a build without strict mode** (any build before EPMCDME-18314): that build ignores `LLM_PROXY_STRICT` and
  uses every direct route whose credentials are set, so a deployment that keeps them is no longer proxy-only after the
  rollback. To keep speech-to-text on LiteLLM through such a rollback, remove `STT_API_KEY` from the deployment first:
  without it, builds since EPMCDME-13944 list only the LiteLLM `audio_transcription` models. Builds before
  EPMCDME-13944 have no LiteLLM speech-to-text and need `STT_API_KEY` to transcribe at all.
- **After any rollback**, repeat the cutover check above before you restore traffic: a transcript for a representative
  user, and the request in the LiteLLM spend logs. `GET /v1/audio_transcription_models` shows which model is the default
  (the first), but its fields do not tell the env model from a LiteLLM one, so do not infer the route from them.
- A build before this change still has `GET /v1/speech/config`, which returns `AZURE_SPEECH_SERVICE_KEY` to an admin's
  browser. Delete the `secret-azure-speech-service-api-key` secret and the variable before rolling back that far, so the
  restored endpoint has no key to return.

## Detection

- Runtime: each direct fallback logs one warning, `Direct provider fallback`, with the fields `purpose`, `provider`,
  `model` and `strict`. It never contains a key or URL.
- Tests: `tests/codemie/test_provider_client_allowlist.py` scans `src/` and fails when a provider client
  (`AzureChatOpenAI`, `OpenAI`, `AzureOpenAI`, `ChatAnthropic`, `ChatAnthropicVertex`, ...) or a LiteLLM SDK call
  (`litellm.completion`, `acompletion`, `embedding`, `transcription`, `image_generation`, ...) is made outside the
  allow-listed (module, function) pairs. It resolves `import ... as` aliases. It also fails when an allow-listed pair
  no longer builds a client.
- What the scanner cannot see: subclasses of provider clients built under their own name (the LiteLLM wrappers in
  `llm_factory.py` are such subclasses), a client class passed around in a variable, factories and
  `functools.partial`, `init_chat_model("openai:...")`, boto3 `bedrock-runtime` clients, and a second unguarded
  construction added inside an already allow-listed function. Review covers these.

## Exception Process

A new direct provider call, or a deployment that keeps one in strict mode (native embeddings), needs an approved
exception:

1. Request it with a Jira ticket in the EPMCDME project, linked to EPMCDME-18314. Name the caller, purpose,
   environments, variables, and why LiteLLM cannot serve it.
2. The CodeMie team lead approves or rejects it in that ticket.
3. The inventory row above names the ticket. A rollout operator checks that ticket before setting
   `LLM_PROXY_STRICT=true` or `LLM_PROXY_STRICT_ALLOW_NATIVE_EMBEDDINGS=true`.

For a new call in code, add its (module, qualified function) pair to
`ALLOWED_CALL_SITES` in `tests/codemie/test_provider_client_allowlist.py` in the same change as a row in the inventory
above that records the caller, purpose, variables, owner and the reason it cannot use LiteLLM. A runtime fallback must call
`guard_direct_provider` from `src/codemie/core/direct_provider_guard.py` before it builds the client.
