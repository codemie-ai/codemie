# Specification: Fix LiteLLM Per-User Model Filtering

**Task**: EPMCDME-14619  
**Generated**: 2026-10-05  
**Complexity**: Medium (19/36) - 2-3 days

## Problem Statement

Model listing API endpoints show all account-level models to external users instead of filtering to only their assigned models. Backend enforcement works correctly (EPMCDME-8934) when users attempt to use models, but the discovery/listing endpoints expose models users cannot actually access. This creates a poor UX where users see models in dropdowns that fail when selected.

**Root Cause Hypothesis**: The LiteLLM proxy `/model_info` endpoint may not enforce per-user scope, and the application does not apply additional filtering based on user assignments.

## Design Decisions

Based on user input:
1. **LiteLLM proxy filtering capability**: Unknown - investigate during implementation and design for both proxy-level and application-level filtering
2. **Credential resolution paths**: Leave existing paths unchanged - focus on main bug fix
3. **Filtering scope**: Only external users (preserve `is_external_user` flag behavior)
4. **Cache invalidation**: Add TTL-based expiration matching credential cache duration

## Solution Approach

### Investigation Phase

Before implementing the fix, verify LiteLLM proxy capabilities:

**Test Query**: Make a direct call to the LiteLLM proxy `/model_info` endpoint with a user-scoped API key and observe the response:
- If response contains only user-assigned models → proxy enforces per-user scope (Scenario A)
- If response contains all account models → proxy does not filter, application must (Scenario B)

**Investigation Target**: `codemie_enterprise.litellm.LiteLLMService.get_available_models()`

### Implementation Strategy

#### Scenario A: Proxy Supports Per-User Filtering

If the LiteLLM proxy `/model_info` endpoint respects user-scoped API keys and returns only assigned models:

**No Code Changes Needed** - The existing flow already works:
1. `get_user_allowed_models()` fetches user credentials via `get_litellm_credentials_for_user()`
2. Calls `LiteLLMService.get_available_models(user_id, api_key)` with user-specific key
3. Proxy returns only user's assigned models
4. Application maps and returns them

**Root Cause**: Configuration issue or API key provisioning problem on LiteLLM side.

**Fix**: Document correct LiteLLM configuration requirements and validate existing keys have proper user scope.

#### Scenario B: Proxy Does Not Filter (Likely)

If the LiteLLM proxy returns all account models regardless of API key:

**Changes Required**:

1. **Fetch User Model Assignments** (`src/codemie/enterprise/litellm/models.py`)
   - Determine where user→model assignments are stored (LiteLLM API or CodeMie database)
   - If LiteLLM stores assignments: query a separate endpoint (e.g., `/user/{user_id}/models`)
   - If CodeMie stores assignments: query via `SettingsService` or new repository method
   - Add new function: `get_user_model_assignments(user_id: str) -> set[str]`

2. **Apply Filtering in `get_user_allowed_models()`** (`src/codemie/enterprise/litellm/models.py:185-283`)
   ```python
   def get_user_allowed_models(user_id: str, user_applications: list[str]) -> LiteLLMModels:
       credentials = get_litellm_credentials_for_user(user_id, user_applications)
       if not credentials:
           return _get_default_litellm_models()
       
       # Fetch all models from proxy
       all_models = litellm_service.get_available_models(user_id, credentials.api_key)
       
       # Fetch user's assigned model IDs
       assigned_model_ids = get_user_model_assignments(user_id)
       
       # Filter to only assigned models
       chat_models = [m for m in all_models.chat_models if m.id in assigned_model_ids]
       embedding_models = [m for m in all_models.embedding_models if m.id in assigned_model_ids]
       
       return LiteLLMModels(chat_models=chat_models, embedding_models=embedding_models)
   ```

3. **Cache User Assignments** (same TTL as credentials)
   - Add `_user_model_assignments_cache: TTLCache` in `models.py`
   - Cache key: `user_id`
   - TTL: `config.LITELLM_USER_CREDENTIALS_CACHE_TTL`
   - Invalidation: Extend `clear_litellm_user_credentials_cache()` to clear both caches

### Cache Improvements (Both Scenarios)

**Current Problem**: Model lists cached indefinitely per user - assignments may change on LiteLLM side without cache invalidation.

**Solution**: Add TTL to model cache in `codemie_enterprise.litellm.LiteLLMService`:

**Change Target**: External package `codemie_enterprise` (if owned) or local wrapper if not.

If external package is not modifiable:
- Wrap `get_available_models()` in `src/codemie/enterprise/litellm/models.py`
- Add local TTLCache with `LITELLM_USER_CREDENTIALS_CACHE_TTL` duration
- Return cached models if fresh, otherwise fetch and cache

**Implementation**:
```python
from cachetools import TTLCache

_user_models_cache = TTLCache(
    maxsize=1000,
    ttl=config.LITELLM_USER_CREDENTIALS_CACHE_TTL
)

def get_cached_litellm_models(user_id: str, api_key: str) -> dict:
    cache_key = f"models:{user_id}"
    if cache_key in _user_models_cache:
        return _user_models_cache[cache_key]
    
    models = litellm_service.get_available_models(user_id, api_key)
    _user_models_cache[cache_key] = models
    return models
```

## Affected Components

### Files to Modify

1. **`src/codemie/enterprise/litellm/models.py`** (Primary)
   - Investigation: Test LiteLLM proxy behavior
   - Scenario B: Add `get_user_model_assignments()` and filtering logic in `get_user_allowed_models()`
   - Both scenarios: Add TTL-based model caching wrapper

2. **`src/codemie/enterprise/litellm/credentials.py`** (Minor)
   - Extend `clear_litellm_user_credentials_cache()` to also clear model assignment cache

3. **`tests/enterprise/litellm/test_models.py`** (New Tests)
   - Test external user receives only assigned models
   - Test internal user receives all models (unchanged behavior)
   - Test cache TTL expiration
   - Mock both proxy scenarios (filtered vs unfiltered responses)

4. **`tests/codemie/rest_api/routers/test_llm_models.py`** (New Tests)
   - Integration test: external user listing models via `/v1/llm_models`
   - Verify only assigned models returned
   - Verify internal user behavior unchanged

### Components NOT Changed

- **API Router** (`src/codemie/rest_api/routers/llm_models.py`) - No changes needed, already calls correct service methods
- **LLM Service** (`src/codemie/service/llm_service/llm_service.py`) - No changes needed, already has correct `is_external_user` logic
- **Credential resolution paths** - Per user decision, leave both paths as-is

## Data Flow

### Current Flow (Broken)
```
External User Request
  → API Router: GET /v1/llm_models
  → LLMService.get_allowed_chat_models(user, include_all)
  → LLMService.get_allowed_models(user)
  → checks user.is_external_user = True
  → get_user_allowed_models(user_id, projects)
  → get_litellm_credentials_for_user() → user API key
  → LiteLLMService.get_available_models(user_id, api_key)
  → LiteLLM Proxy /model_info [RETURNS ALL ACCOUNT MODELS]
  → Returns unfiltered list to user ❌
```

### Fixed Flow (Scenario B)
```
External User Request
  → [same path to get_user_allowed_models()]
  → LiteLLMService.get_available_models() [returns all account models]
  → get_user_model_assignments(user_id) → assigned_model_ids
  → Filter models: [m for m in all_models if m.id in assigned_model_ids]
  → Returns filtered list to user ✓
```

## Testing Strategy

### Unit Tests

**`tests/enterprise/litellm/test_models.py`**:
- `test_get_user_allowed_models_filters_by_assignment()` - Scenario B filtering
- `test_get_user_allowed_models_external_user_only_assigned()` - E2E external user
- `test_get_user_allowed_models_internal_user_sees_all()` - Internal user unchanged
- `test_model_cache_expires_after_ttl()` - Cache expiration
- `test_get_user_model_assignments_caching()` - Assignment cache (Scenario B)

**`tests/codemie/rest_api/routers/test_llm_models.py`**:
- `test_list_models_external_user_filtered()` - Integration test via API
- `test_list_models_internal_user_unfiltered()` - Internal user sees all
- `test_list_models_no_credentials_returns_defaults()` - Fallback behavior

### Manual Testing Checklist

1. **External user with user-level credentials**:
   - List models → see only assigned models
   - Attempt to use unassigned model → receives 403 (existing enforcement)
   
2. **External user with project-level credentials**:
   - List models → see only assigned models (same as user-level)
   
3. **Internal user** (`is_external_user=False`):
   - List models → see all enabled models (unchanged)
   
4. **Account-level LiteLLM config** (no user credentials):
   - List models → see default models (unchanged)

5. **Cache invalidation**:
   - List models → cache hit
   - Wait for TTL expiration
   - List models → fetch fresh from LiteLLM

## Acceptance Criteria

1. ✅ External users see only assigned models in all listing endpoints
2. ✅ Unassigned models are hidden from external user model dropdowns/lists
3. ✅ Backend model resolution and UI listing use identical filtering rules
4. ✅ Behavior validated for `is_external_user` enabled/disabled
5. ✅ Existing account-level configs continue working (fallback to default models)
6. ✅ Regression test coverage added for external user model visibility
7. ✅ Model cache expires based on TTL to pick up assignment changes

## Non-Goals

- **Changing credential resolution paths** - Not in scope per user decision; both paths remain unchanged
- **Internal user filtering** - Internal users continue seeing all enabled models
- **Real-time cache invalidation** - Not implementing webhook/event-based invalidation; TTL-based expiration is sufficient
- **LiteLLM proxy configuration changes** - Application-side fix only; proxy behavior investigation informs approach but does not require proxy reconfiguration
- **Image generation model filtering** - Current code exempts image models from visibility filtering; maintain this behavior
- **Project-scope credential consistency fix** - Identified as risk but deferred per user decision
- **User assignment storage design** - If Scenario B applies, assignment storage location (LiteLLM vs CodeMie) determined during implementation based on what currently exists

## Open Risks

1. **Assignment storage unknown**: If Scenario B applies and no user→model assignment storage exists in either LiteLLM or CodeMie, we need to define where and how assignments are stored (requires additional design)
2. **External package modification**: If `codemie_enterprise` package is owned by external team, adding TTL cache may require coordination or local wrapper approach
3. **LiteLLM API undocumented**: If LiteLLM proxy has no documented endpoint for user model assignments, may need to reverse-engineer or contact vendor
4. **Credential scope ambiguity**: Project-level credentials may expose broader model set than intended; flagged but not fixed per user decision

## Rollout Considerations

- **Feature flag**: None needed - fix is behind existing `LLM_PROXY_ENABLED` flag
- **Breaking changes**: None - fix removes incorrectly exposed models
- **Performance impact**: Minimal - adds one cache lookup and filtering operation for external users
- **Database migrations**: None (unless Scenario B requires new assignment storage table)
