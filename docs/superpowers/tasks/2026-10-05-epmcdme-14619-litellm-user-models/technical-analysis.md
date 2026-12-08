# Technical Research

**Task**: LiteLLM per-user model filtering
**Generated**: 2026-10-05
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-14619: LiteLLM per-user model access bug - model listing API shows all account-level models instead of filtering to user-assigned models only.

**Problem**: Backend correctly enforces per-user access (EPMCDME-8934), but listing endpoints do not apply the same filtering.

**Need to investigate**:
- Model listing/discovery API endpoints
- EPMCDME-8934 per-user access implementation (filtering logic to reuse)
- LiteLLM integration layer
- External User flag handling
- Related code from EPMCDME-8959

**Acceptance Criteria**:
1. Users see only assigned models in listings
2. Backend and UI use identical access rules
3. External User flag behavior validated
4. Account-level configs still work
5. Regression tests added

---

## 2. Codebase Findings

### Existing Implementations

**Model Listing Endpoints** (`src/codemie/rest_api/routers/llm_models.py`):
- `GET /v1/llm_models` — calls `llm_service.get_allowed_chat_models(user, include_all)`
- `GET /v1/llm_models/image_generation` — calls `llm_service.get_allowed_image_generation_models(user, include_all)`
- `GET /v1/embeddings_models` — calls `llm_service.get_allowed_embedding_models(user, include_all)`
- `GET /v1/default_models/{category_id}` — calls `llm_service.get_allowed_chat_models(user, include_all)` and filters by category

**LLM Service Layer** (`src/codemie/service/llm_service/llm_service.py`):
- `LLMService.get_allowed_models(user)` — internal method that calls `get_user_allowed_models()` from enterprise layer
- Logic flow in `get_allowed_models()` (lines 536-578):
  - If `LLM_PROXY_ENABLED` is False: return all enabled models from YAML config
  - If user is NOT external (`user.is_external_user` is False): return all enabled models
  - If user IS external: call `get_user_allowed_models(user_id, user.project_names)`
  - If no user-specific integration found: return default LiteLLM models
- `get_allowed_chat_models()` (lines 606-633): filters by visibility and applies premium flags
- `get_allowed_embedding_models()` (lines 660-681): filters by visibility
- `get_allowed_image_generation_models()` (lines 649-658): returns image generation models without visibility filtering

**Per-User Model Access Implementation** (`src/codemie/enterprise/litellm/models.py`):
- `get_user_allowed_models(user_id, user_applications)` (lines 185-283):
  - Calls `get_litellm_credentials_for_user()` to find user-level credentials
  - If credentials found: fetches models from LiteLLM using user-specific API key
  - Maps raw LiteLLM model dicts to `LLMModel` objects
  - Returns `LiteLLMModels` with chat and embedding models

**LiteLLM Credentials Resolution** (`src/codemie/enterprise/litellm/credentials.py`):
- `get_litellm_credentials_for_user()` (lines 210-246):
  - First tries to find user-level credentials
  - Then iterates through user's applications to find app-level credentials
  - Uses `SettingsService.get_litellm_creds()`
  - Returns first found credentials or None

**LiteLLM Service** (external package `codemie_enterprise.litellm`):
- `LiteLLMService.get_available_models(user_id, api_key)` — fetches models from LiteLLM proxy
- Uses caching with key `f"models:{user_id}"`

### Architecture and Layers Affected

**API Layer**:
- `src/codemie/rest_api/routers/llm_models.py` — router endpoints that expose model listings

**Service Layer**:
- `src/codemie/service/llm_service/llm_service.py` — core LLM service orchestrating model access
- Depends on enterprise layer for LiteLLM integration

**Enterprise Layer**:
- `src/codemie/enterprise/litellm/models.py` — per-user model filtering logic
- `src/codemie/enterprise/litellm/credentials.py` — credential resolution
- `src/codemie/enterprise/litellm/dependencies.py` — service initialization and helpers
- External package: `codemie_enterprise.litellm.LiteLLMService` — communicates with LiteLLM proxy

### Integration Points

**Internal Dependencies**:
- Router → LLM Service → Enterprise LiteLLM → External LiteLLM Service
- Credentials: Settings Service (core) → LiteLLM credentials (enterprise)
- User model: Authentication → Security layer → User object with `is_external_user` flag

**External Services**:
- LiteLLM Proxy API: `/model_info` endpoint called by `LiteLLMService.get_available_models()`
- Uses HTTP client with configurable API key per user

**Configuration Dependencies**:
- `config.LLM_PROXY_ENABLED` — feature flag controlling LiteLLM integration
- `config.LITELLM_USER_CREDENTIALS_CACHE_TTL` — credential cache TTL
- User settings stored via `SettingsService` with credential type `LITE_LLM`

### Patterns and Conventions

**Service Layer Pattern**:
- Service methods accept `User` object and delegate to enterprise layer
- `get_allowed_models(user)` returns `LiteLLMModels` dataclass with `chat_models` and `embedding_models`
- Filtering applied in service layer: `_filter_models_by_visibility()` and `_apply_premium_flags()`

**Enterprise Integration Pattern**:
- Enterprise functions imported from `codemie.enterprise.litellm`
- Enterprise layer depends on core types (`LLMModel`, `User`) but not vice versa
- External package `codemie_enterprise` provides HTTP client implementation

**Caching Strategy**:
- User credentials cached with TTL in `_user_credentials_cache` (TTLCache)
- Models cached per user in LiteLLM service: `models_cache` with key `f"models:{user_id}"`
- Cache invalidation via `clear_litellm_user_credentials_cache(user_id)`

**External User Handling**:
- `User.is_external_user` property determines if per-user filtering applies
- External users: fetch models from their LiteLLM integration (user or project credentials)
- Internal users: return all enabled models from config

---

## 3. Documentation Findings

### Guides and Architecture Docs

**LLM Providers Guide** (`.ai-run/guides/integration/llm-providers.md`):
- Treat LiteLLM proxy as provider-backed enterprise functionality
- Gate behavior with `is_litellm_enabled` and config
- App startup registers LiteLLM providers conditionally

**No guides found** specifically covering:
- Per-user model filtering logic
- EPMCDME-8934 implementation details
- Model listing API behavior

Conventions derived from code exploration: 
- Service layer orchestrates user-specific access control
- External users filtered by credentials, internal users get all models
- Cache invalidation manual via service methods

### Architectural Decisions

No explicit ADRs found for per-user model access, but inferred from implementation:
- **Decision**: External users get filtered models based on LiteLLM integration
- **Decision**: Internal users bypass filtering and see all enabled models
- **Decision**: Model visibility controlled via `forbidden_for_web` flag
- **Decision**: User vs project credentials resolved via `SettingsService`

### Derived Conventions

From code patterns:
- User-specific filtering only applies when `LLM_PROXY_ENABLED=True`
- Credential resolution: user-level first, then iterate through projects
- Model listing includes both chat models and routers (via `get_allowed_router_options()`)
- Image generation models exempt from web visibility filtering

---

## 4. Testing Landscape

### Existing Coverage

**Router Tests** (`tests/codemie/rest_api/routers/test_llm_models.py`):
- Tests for `/v1/llm_models`, `/v1/embeddings_models`, `/v1/llm_models/image_generation`
- Tests for `include_all` parameter behavior
- Tests for default model selection per category
- Tests for premium model serialization
- Does NOT test external user vs internal user filtering

**Service Tests** (`tests/codemie/service/llm_service/test_litellm_service.py`):
- Tests for `get_available_models()` with caching
- Tests for mapping LiteLLM models to `LLMModel` objects
- Does NOT test `get_allowed_models(user)` with different user types

**Enterprise Tests**:
- `tests/enterprise/litellm/test_models.py` — model mapping tests
- `tests/enterprise/litellm/test_credentials.py` — credential resolution tests
- `tests/enterprise/litellm/test_dependencies.py` — dependency injection tests

### Testing Framework and Patterns

**Framework**: pytest with unittest.mock
**Patterns**:
- FastAPI TestClient for router tests
- Mocking: `@patch` decorator for service dependencies
- Fixtures: `user` fixture providing test User objects
- `app.dependency_overrides` for authentication bypass in tests

### Coverage Gaps

**Critical gaps** for this task:
1. No tests for `get_allowed_chat_models(user)` with external vs internal users
2. No tests for per-user model filtering in `get_user_allowed_models()`
3. No tests verifying external user sees only assigned models
4. No tests verifying internal user sees all models
5. No integration tests for credential resolution → model fetching flow
6. No tests for model listing endpoints with external users

---

## 5. Configuration and Environment

### Environment Variables

**LiteLLM Feature Flags**:
- `LLM_PROXY_ENABLED` — enables LiteLLM proxy integration (default: False)
- `LITELLM_USER_CREDENTIALS_CACHE_TTL` — credential cache duration (default: 300 seconds)

**User Settings** (stored in database via `SettingsService`):
- Credential type: `CredentialTypes.LITE_LLM`
- Fields: `api_key`, `api_base`
- Scope: user-level or project-level
- Setting type: `SettingType.USER` or `SettingType.PROJECT`

### Configuration Files

**Model Configuration**:
- `config/llms/` — YAML files for static model definitions
- `litellm_config.yaml` — LiteLLM proxy configuration
- Not used for per-user filtering (models come from live LiteLLM API)

### Feature Flags and Deployment Concerns

**Feature Flag**: `config.LLM_PROXY_ENABLED`
- Controls whether LiteLLM integration is active
- When False: all users get static YAML models
- When True: external users filtered, internal users get all

**Deployment Considerations**:
- LiteLLM proxy must be deployed and accessible
- User credentials must be configured in Settings
- Model cache invalidation needed when credentials change
- No explicit feature flag for per-user filtering (tied to `LLM_PROXY_ENABLED`)

---

## 6. Risk Indicators

- **Missing filtering in listing endpoints**: `get_allowed_models()` filters by external user flag, but may not apply correct filtering when credentials are found at project level vs user level.
- **Credential resolution ambiguity**: `get_litellm_credentials_for_user()` returns first found credentials (user or project), but `get_user_allowed_models()` always fetches models with that key regardless of scope. PROJECT-scoped keys may expose account-level models.
- **Cache invalidation risk**: User credentials cached, but model cache in LiteLLM service keyed only by `user_id`. If user's assigned models change on LiteLLM side, cache not invalidated.
- **Test coverage gap**: No tests verify external user model filtering behavior in listing endpoints.
- **Setting type filtering**: `_resolve_litellm_user_credentials_uncached()` skips PROJECT-scoped settings (line 151), but `get_litellm_credentials_for_user()` does not — potential inconsistency.
- **Model assignment enforcement**: Backend enforces per-user access at runtime (proxy layer), but listing endpoints show all models user's credentials can see. If LiteLLM doesn't enforce per-user model assignment on `/model_info`, listings leak models.
- **External service dependency**: LiteLLM proxy must correctly filter `/model_info` response by API key. If proxy returns all account models regardless of key, filtering won't work.

---

## 7. Summary for Complexity Assessment

The codebase implements a **three-layer model access control system**: API router → LLM service → enterprise LiteLLM integration. External users are filtered based on LiteLLM credentials (user or project level), while internal users see all enabled models. The implementation correctly delegates to `get_user_allowed_models()` for external users, but the **root cause of the bug is likely in the LiteLLM proxy `/model_info` endpoint not respecting per-user model assignments**.

**Layers touched**: API router (minimal changes likely), service layer (already has filtering logic), enterprise layer (credential resolution and model fetching).

**File change surface**: 
- Investigation needed in `get_user_allowed_models()` to verify API key passed includes user-specific model scope
- Potential fix in how API key or headers are constructed for LiteLLM `/model_info` call
- Test additions required in router and service layers

**Technical novelty**: Low. The filtering logic exists and is called correctly. The bug is likely in external service integration (LiteLLM proxy not filtering by user) or in how the API key is passed (missing user context in request). Fix will involve debugging the LiteLLM API call and potentially adding headers or parameters to enforce user-level filtering.

**Test coverage posture**: Adequate for model mapping and credential resolution, but **gaps exist for end-to-end external user filtering**. New tests needed to verify listing endpoints return only assigned models for external users.

**Key risk factors**:
1. External dependency on LiteLLM proxy behavior — if proxy doesn't support per-user filtering, backend fix is not possible
2. Credential resolution logic has two paths (`get_litellm_credentials_for_user` vs `resolve_litellm_user_credentials`) with different PROJECT-scoped filtering
3. Cache invalidation not automated — model changes on LiteLLM side require manual cache clear
4. No existing test coverage for the specific bug scenario (external user listing models)

---

## 8. External References

None named by the task.
