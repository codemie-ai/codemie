# Verification scenarios — EPMCDME-18314

11 scenarios

| ID | Title | Priority | Layer | Covers |
|---|---|---|---|---|
| EPMCDME-18314_TC_001 | Flag off: the legacy STT model stays listed and the user's STT support is unchanged | P1 | e2e_api | AC4 |
| EPMCDME-18314_TC_002 | Flag off: a legacy STT fallback logs one structured warning without key or URL | P2 | e2e_api | AC4 |
| EPMCDME-18314_TC_003 | Strict mode: STT model list holds LiteLLM audio_transcription models only | P1 | e2e_api | AC5 |
| EPMCDME-18314_TC_004 | Strict mode: speech recognition with no LiteLLM STT model returns 503 without a direct client | P1 | e2e_api | AC3, AC5 |
| EPMCDME-18314_TC_005 | Strict mode: the legacy STT model cannot be picked by name | P2 | e2e_api |  |
| EPMCDME-18314_TC_006 | Strict flag with LLM_PROXY_MODE=internal is inert and warns at startup | P2 | e2e_api |  |
| EPMCDME-18314_TC_007 | Strict mode: an assistant chat through the LiteLLM route still answers | P1 | e2e_api | AC3 |
| EPMCDME-18314_TC_008 | Strict mode: image generation goes through the user's LiteLLM key with tag and budget headers | P1 | e2e_api | AC6 |
| EPMCDME-18314_TC_009 | Strict mode with LLM_PROXY_EMBEDDINGS_DISABLED: embeddings opt-out is allowed and logged | P3 | e2e_api |  |
| EPMCDME-18314_TC_010 | Strict mode: chat on a model outside the LiteLLM catalog never reaches a direct provider | P2 | e2e_api | AC3 |
| EPMCDME-18314_TC_011 | Strict mode: speech-to-text through a LiteLLM audio_transcription model returns a transcript | P1 | e2e_api | AC5 |

### EPMCDME-18314_TC_001 — Flag off: the legacy STT model stays listed and the user's STT support is unchanged

**Preconditions**

- backend started from the branch HEAD with LLM_PROXY_ENABLED=true, LLM_PROXY_MODE=lite_llm and LLM_PROXY_STRICT unset
- STT_API_KEY and STT_MODEL_NAME set (a placeholder key is enough, no STT call is made)
- authenticated as the local admin test account

1. GET /v1/audio_transcription_models → 200; the list contains the env-configured STT model (STT_MODEL_NAME)
2. GET /v1/user/data → 200; stt_support is true
3. read the backend startup log → no 'LLM_PROXY_STRICT is set but has no effect' warning

- Verification: plan.md Acceptance criteria item 4 (flag off: behaviour unchanged) and Negative-constraint pass 'Default off, no behaviour change'; assert status codes and the listed model names
- Disposition: automate — run by verification

### EPMCDME-18314_TC_002 — Flag off: a legacy STT fallback logs one structured warning without key or URL

**Preconditions**

- backend as in TC_001, with STT_API_URL pointing to a closed local port so no provider is reached
- authenticated as the local admin test account

1. POST /v1/speech-recognition with a short wav file and model = the env-configured STT model → the request fails at the unreachable local STT URL; it is not a 503 'Direct provider access is disabled'
2. read the backend log lines written during the request → one line 'Direct provider fallback: purpose=stt, provider=azure_openai, model=<STT_MODEL_NAME>, strict=False'; the line contains neither the STT key value nor the STT URL

- Verification: plan.md Acceptance criteria item 4 and Review Focus 'The warning must not contain key or URL values'; grep the backend log for the warning and for the placeholder key and URL
- Disposition: automate — run by verification

### EPMCDME-18314_TC_003 — Strict mode: STT model list holds LiteLLM audio_transcription models only

**Preconditions**

- backend restarted with LLM_PROXY_STRICT=true, LLM_PROXY_ENABLED=true, LLM_PROXY_MODE=lite_llm
- STT_API_KEY and STT_MODEL_NAME still set
- authenticated as the local admin test account

1. GET /v1/audio_transcription_models → 200; the env-configured STT model is absent; every listed model comes from the LiteLLM catalog (empty when LiteLLM has no audio_transcription model)
2. GET /v1/user/data → 200; stt_support is true only when the list above is non-empty

- Verification: plan.md Acceptance criteria item 5 and Review Focus 'Strict on with no LiteLLM STT models -> empty list'; compare with the TC_001 list
- Disposition: automate — run by verification

### EPMCDME-18314_TC_004 — Strict mode: speech recognition with no LiteLLM STT model returns 503 without a direct client

**Preconditions**

- backend as in TC_003; LiteLLM catalog has no audio_transcription model
- authenticated as the local admin test account

1. POST /v1/speech-recognition with a short wav file and no model → 503; the error message says direct provider access is disabled for stt
2. read the backend log lines written during the request → no outbound STT call and no 'Direct provider fallback' warning for stt (the guard raises instead)

- Verification: plan.md Acceptance criteria items 3 and 5 (strict STT fails with DirectProviderDisabledError 503)
- Disposition: automate — run by verification

### EPMCDME-18314_TC_005 — Strict mode: the legacy STT model cannot be picked by name

**Preconditions**

- backend as in TC_003
- authenticated as the local admin test account

1. POST /v1/speech-recognition with a short wav file and model = the env-configured STT model name → 4xx or 503; never a transcription and never a call to the STT URL

- Verification: inferred from llm_service.get_allowed_audio_transcription_models and resolve_stt_model in the diff: a model outside the allowed list is rejected
- Disposition: automate — run by verification

### EPMCDME-18314_TC_006 — Strict flag with LLM_PROXY_MODE=internal is inert and warns at startup

**Preconditions**

- backend restarted with LLM_PROXY_STRICT=true, LLM_PROXY_ENABLED=true, LLM_PROXY_MODE=internal
- STT_API_KEY and STT_MODEL_NAME set
- authenticated as the local admin test account

1. read the backend startup log → one warning 'LLM_PROXY_STRICT is set but has no effect' naming LLM_PROXY_ENABLED and LLM_PROXY_MODE values
2. GET /v1/audio_transcription_models → 200; the env-configured STT model is listed (strict not active)

- Verification: plan.md Review Focus 'Flag on with LLM_PROXY_MODE=internal -> not strict, warns only'; startup warning comes from warn_if_strict_mode_inert in the diff
- Disposition: automate — run by verification

### EPMCDME-18314_TC_007 — Strict mode: an assistant chat through the LiteLLM route still answers

**Preconditions**

- backend as in TC_003; LiteLLM serves a chat model locally
- authenticated as the local admin test account

1. create an assistant on a LiteLLM catalog chat model and send one short message → 200 with a non-empty answer
2. read the backend log lines written during the request → no 'Direct provider fallback' warning and no 503

- Verification: plan.md Acceptance criteria item 3: strict forbids only direct clients, the managed route keeps working
- Disposition: automate — run by verification

### EPMCDME-18314_TC_008 — Strict mode: image generation goes through the user's LiteLLM key with tag and budget headers

**Preconditions**

- backend as in TC_003 with IMAGE_GENERATION_MODEL set to a temporary LiteLLM catalog image model served by a local OpenAI-compatible mock upstream
- authenticated as the local admin test account

1. create an assistant with the generate_image_tool (image model from IMAGE_GENERATION_MODEL) and ask it once for a small image → 200; the generate_image_tool ran and returned an image; no 503 and no 'Direct provider fallback' warning
2. read the LiteLLM spend log entries for the chat call and the image call of that request → the image call went through the local LiteLLM with the same LiteLLM key and end user (budget customer) as the user's chat call, and carries the spend-logs metadata (user attribution)
3. read the mock upstream request log → one images/generations request for the catalog image model, received from LiteLLM

- Verification: plan.md Acceptance criteria item 6
- Disposition: automate — run by verification

### EPMCDME-18314_TC_009 — Strict mode with LLM_PROXY_EMBEDDINGS_DISABLED: embeddings opt-out is allowed and logged

**Preconditions**

- backend restarted with LLM_PROXY_STRICT=true, LLM_PROXY_ENABLED=true, LLM_PROXY_MODE=lite_llm, LLM_PROXY_EMBEDDINGS_DISABLED=true
- authenticated as the local admin test account

1. create a small file datasource → indexing completes; it is not failed with 'Direct provider access is disabled'
2. read the backend log → 'Direct provider fallback: purpose=embeddings ... strict=True' with no key or URL

- Verification: plan.md Review Focus 'LLM_PROXY_EMBEDDINGS_DISABLED=true with strict on -> explicit opt-out, warns, no raise'
- Disposition: automate — run by verification

### EPMCDME-18314_TC_010 — Strict mode: chat on a model outside the LiteLLM catalog never reaches a direct provider

**Preconditions**

- backend as in TC_003
- authenticated as the local admin test account

1. ask an assistant one short message with llm_model set to a model name the LiteLLM catalog does not have → the request is refused with an error (503 'Direct provider access is disabled for chat', or the unknown-model error raised before any client is built); no answer is generated
2. read the backend log lines written during the request → no 'Direct provider fallback' warning and no direct provider client built

- Verification: plan.md Acceptance criteria item 3: in strict mode chat never builds a direct client; assert the error status and the absence of a fallback log line
- Disposition: automate — run by verification

### EPMCDME-18314_TC_011 — Strict mode: speech-to-text through a LiteLLM audio_transcription model returns a transcript

**Preconditions**

- backend as in TC_003; a temporary LiteLLM catalog entry with mode audio_transcription is served by a local OpenAI-compatible mock upstream
- authenticated as the local admin test account

1. GET /v1/audio_transcription_models → 200; the LiteLLM audio model is listed and the env-configured STT model is not
2. POST /v1/speech-recognition with a short generated speech clip and model = the LiteLLM audio model → 200 with a non-empty transcript
3. read the backend log lines written during the request → no 'Direct provider fallback' warning
4. read the mock upstream request log and the LiteLLM spend log → one audio/transcriptions request reached the mock through LiteLLM; the spend log row names the requesting user as end user

- Verification: plan.md Acceptance criteria item 5: in strict mode STT uses LiteLLM audio_transcription models only
- Disposition: automate — run by verification

