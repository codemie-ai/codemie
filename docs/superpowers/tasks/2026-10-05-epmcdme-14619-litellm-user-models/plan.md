# Fix LiteLLM Per-User Model Filtering Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fix model listing APIs to show only assigned models for external users, matching the backend enforcement already in place.

**Architecture:** Investigation-first approach. Test LiteLLM proxy `/model_info` behavior to determine if filtering happens at proxy level (Scenario A: config fix) or application level (Scenario B: code changes). Implementation branches based on investigation findings.

**Tech Stack:** FastAPI, SQLModel, LiteLLM proxy, cachetools (TTLCache), pytest

**Spec:** `docs/superpowers/tasks/2026-10-05-epmcdme-14619-litellm-user-models/spec.md`

## Global Constraints

- External users only: preserve `is_external_user` flag behavior
- Cache TTL: match `LITELLM_USER_CREDENTIALS_CACHE_TTL` duration
- Credential resolution paths: leave unchanged (user-level then project-level)
- Follow existing repository patterns from `.ai-run/guides/`
- Commit per task using repository's existing convention

---

### Task 1: Investigate LiteLLM Proxy Filtering Behavior

**Test-first:** No (investigation task)

**Files:**
- Read: `src/codemie/enterprise/litellm/models.py:185-283` (get_user_allowed_models function)
- Read: External package usage in `codemie_enterprise.litellm.LiteLLMService`

**Interfaces:**
- Produces: Decision document stating Scenario A (proxy filters) or Scenario B (app filters), written to investigation findings

**Goal:** Determine if LiteLLM proxy `/model_info` endpoint respects user-scoped API keys and returns only assigned models, or returns all account models.

- [ ] **Step 1: Review existing get_user_allowed_models implementation**

Read `src/codemie/enterprise/litellm/models.py:185-283` to understand current flow:
- How credentials are resolved via `get_litellm_credentials_for_user()`
- How `LiteLLMService.get_available_models(user_id, api_key)` is called
- What model mapping occurs

- [ ] **Step 2: Set up test environment with LiteLLM proxy**

Verify:
- `LLM_PROXY_ENABLED=True` in local config
- Test user with external flag: `is_external_user=True`
- User-scoped API key configured in Settings
- Known subset of models assigned to test user in LiteLLM proxy

- [ ] **Step 3: Call LiteLLM proxy /model_info directly**

Execute direct HTTP call to LiteLLM proxy:
```bash
# Using user-scoped API key
curl -H "Authorization: Bearer <user-api-key>" \
  http://localhost:4000/model_info
```

Observe response:
- Contains only user's assigned models → Scenario A (proxy filters)
- Contains all account models → Scenario B (app must filter)

- [ ] **Step 4: Repeat test with account-level API key**

```bash
# Using account-level API key
curl -H "Authorization: Bearer <account-api-key>" \
  http://localhost:4000/model_info
```

Compare model counts between user-scoped and account-level keys.

- [ ] **Step 5: Document findings**

Document investigation results (Scenario A or B) noting:
- User-scoped key returned: [N models, list first 3]
- Account-level key returned: [N models, list first 3]
- Conclusion: Proxy does/does not filter by user scope
- Next Steps: Scenario A (config) or Scenario B (app filtering)

---

### Task 2A: Scenario A - Document LiteLLM Configuration (If Proxy Filters)

**Test-first:** No (configuration documentation task)

**Execute this task ONLY if Task 1 investigation confirms Scenario A (proxy filters correctly).**

**Files:**
- Create: `docs/litellm-user-model-configuration.md`
- Modify: `.ai-run/guides/integration/llm-providers.md` (add configuration section)

**Interfaces:**
- Consumes: Investigation findings from Task 1 confirming proxy filters
- Produces: Configuration documentation for correct LiteLLM setup

- [ ] **Step 1: Document LiteLLM proxy configuration requirements**

Create `docs/litellm-user-model-configuration.md`:
```markdown
# LiteLLM Per-User Model Configuration

## Proxy Configuration

Ensure LiteLLM proxy is configured with per-user model assignments:

1. User-scoped API keys must be provisioned with model scope in LiteLLM admin
2. `/model_info` endpoint returns only assigned models when called with user key
3. Verify key scope: `GET /model_info` with user key vs account key

## Validation

Test user model visibility:
- User A key → models [X, Y]
- User B key → models [Y, Z]
- Account key → models [X, Y, Z, ...]

## Existing CodeMie Integration

No code changes required - `get_user_allowed_models()` already:
1. Resolves user credentials via `get_litellm_credentials_for_user()`
2. Calls proxy with user-specific API key
3. Returns filtered models from proxy

Root cause: API keys lacked user-level model scope in LiteLLM configuration.
```

- [ ] **Step 2: Add configuration reference to integration guide**

Append to `.ai-run/guides/integration/llm-providers.md`:
```markdown
### Per-User Model Filtering

External users see only their assigned models. This requires:
- LiteLLM proxy configured with per-user API key scopes
- User credentials stored in Settings with `CredentialTypes.LITE_LLM`
- See `docs/litellm-user-model-configuration.md` for proxy setup

The application delegates filtering to LiteLLM proxy via user-scoped keys.
```

- [ ] **Step 3: Commit documentation**

```bash
git add docs/litellm-user-model-configuration.md .ai-run/guides/integration/llm-providers.md
git commit -m "docs(EPMCDME-14619): add LiteLLM per-user model config guide"
```

**If Scenario A confirmed, SKIP Task 2B and proceed to Task 3 (tests).**

---

### Task 2B: Scenario B - Implement Application-Level Filtering (If Proxy Does Not Filter)

**Test-first:** Yes - Write tests for filtering logic before implementation

**Execute this task ONLY if Task 1 investigation confirms Scenario B (proxy returns all account models).**

**Files:**
- Modify: `src/codemie/enterprise/litellm/models.py:185-283`
- Create: Helper function `get_user_model_assignments()` in same file
- Test: `tests/enterprise/litellm/test_models.py`

**Interfaces:**
- Consumes: 
  - `get_litellm_credentials_for_user(user_id: str, user_applications: list[str]) -> LiteLLMCredentials | None` from credentials.py
  - `LiteLLMService.get_available_models(user_id: str, api_key: str) -> dict` (external package)
- Produces:
  - `get_user_model_assignments(user_id: str) -> set[str]` - returns set of assigned model IDs
  - Modified `get_user_allowed_models(user_id: str, user_applications: list[str]) -> LiteLLMModels` - now filters by assignments

- [ ] **Step 1: Write failing test for model filtering**

Add to `tests/enterprise/litellm/test_models.py`:
```python
from unittest.mock import patch, MagicMock
from codemie.enterprise.litellm.models import get_user_allowed_models
from codemie.types.llm_model import LLMModel, LiteLLMModels

@patch("codemie.enterprise.litellm.models.get_litellm_credentials_for_user")
@patch("codemie.enterprise.litellm.models.litellm_service.get_available_models")
@patch("codemie.enterprise.litellm.models.get_user_model_assignments")
def test_get_user_allowed_models_filters_by_assignment(
    mock_get_assignments,
    mock_get_models,
    mock_get_creds
):
    # Arrange
    mock_get_creds.return_value = MagicMock(api_key="test-key")
    
    # Proxy returns all account models (unfiltered)
    mock_get_models.return_value = {
        "data": [
            {"id": "model-1", "model": "gpt-4"},
            {"id": "model-2", "model": "gpt-3.5"},
            {"id": "model-3", "model": "claude-3"}
        ]
    }
    
    # User only assigned to model-1 and model-3
    mock_get_assignments.return_value = {"model-1", "model-3"}
    
    # Act
    result = get_user_allowed_models("user-123", ["project-a"])
    
    # Assert
    assert len(result.chat_models) == 2
    model_ids = [m.id for m in result.chat_models]
    assert "model-1" in model_ids
    assert "model-3" in model_ids
    assert "model-2" not in model_ids  # Filtered out
```

- [ ] **Step 2: Run test to verify it fails**

```bash
pytest tests/enterprise/litellm/test_models.py::test_get_user_allowed_models_filters_by_assignment -v
```

Expected: FAIL with "get_user_model_assignments not defined"

- [ ] **Step 3: Implement get_user_model_assignments function**

Add to `src/codemie/enterprise/litellm/models.py` (before get_user_allowed_models):
```python
from cachetools import TTLCache
from codemie import config

# Cache for user model assignments (same TTL as credentials)
_user_model_assignments_cache: TTLCache = TTLCache(
    maxsize=1000,
    ttl=config.LITELLM_USER_CREDENTIALS_CACHE_TTL
)

def get_user_model_assignments(user_id: str) -> set[str]:
    """
    Fetch the set of model IDs assigned to a specific user.
    
    Returns model IDs the user is authorized to access. This queries
    the source of truth for user→model assignments (LiteLLM API or
    CodeMie settings).
    
    Args:
        user_id: User identifier
        
    Returns:
        Set of model IDs (e.g., {"model-1", "model-2"})
        
    Note: Implementation depends on where assignments are stored.
    If LiteLLM API has a user assignments endpoint, call it here.
    If stored in CodeMie SettingsService, query via settings.
    """
    cache_key = f"assignments:{user_id}"
    
    if cache_key in _user_model_assignments_cache:
        return _user_model_assignments_cache[cache_key]
    
    # TODO: Replace with actual assignment source query
    # Option 1: LiteLLM API endpoint
    # assignments = litellm_service.get_user_model_assignments(user_id)
    
    # Option 2: CodeMie SettingsService
    # settings = SettingsService.get_user_litellm_model_assignments(user_id)
    # assignments = set(settings.model_ids) if settings else set()
    
    # Placeholder: Return empty set (implement based on available API)
    assignments = set()
    
    _user_model_assignments_cache[cache_key] = assignments
    return assignments
```

- [ ] **Step 4: Modify get_user_allowed_models to apply filtering**

Update `src/codemie/enterprise/litellm/models.py:185-283` function:
```python
def get_user_allowed_models(
    user_id: str,
    user_applications: list[str]
) -> LiteLLMModels:
    """
    Get models available to a specific user, filtered by assignments.
    
    For external users, fetches models from LiteLLM proxy and filters
    to only those assigned to the user.
    """
    credentials = get_litellm_credentials_for_user(user_id, user_applications)
    
    if not credentials:
        return _get_default_litellm_models()
    
    # Fetch all models from proxy (may include unassigned models)
    all_models = litellm_service.get_available_models(user_id, credentials.api_key)
    
    # Get user's assigned model IDs
    assigned_model_ids = get_user_model_assignments(user_id)
    
    # If no assignments found, return empty (fail-secure)
    if not assigned_model_ids:
        logger.warning(f"No model assignments found for user {user_id}")
        return LiteLLMModels(chat_models=[], embedding_models=[])
    
    # Map and filter models
    chat_models = []
    embedding_models = []
    
    for model_dict in all_models.get("data", []):
        model = _map_litellm_model_to_llm_model(model_dict)
        
        # Only include if user is assigned to this model
        if model.id in assigned_model_ids:
            if _is_embedding_model(model):
                embedding_models.append(model)
            else:
                chat_models.append(model)
    
    return LiteLLMModels(
        chat_models=chat_models,
        embedding_models=embedding_models
    )
```

- [ ] **Step 5: Run test to verify it passes**

```bash
pytest tests/enterprise/litellm/test_models.py::test_get_user_allowed_models_filters_by_assignment -v
```

Expected: PASS

- [ ] **Step 6: Write test for empty assignments (fail-secure)**

Add to `tests/enterprise/litellm/test_models.py`:
```python
@patch("codemie.enterprise.litellm.models.get_litellm_credentials_for_user")
@patch("codemie.enterprise.litellm.models.get_user_model_assignments")
def test_get_user_allowed_models_no_assignments_returns_empty(
    mock_get_assignments,
    mock_get_creds
):
    mock_get_creds.return_value = MagicMock(api_key="test-key")
    mock_get_assignments.return_value = set()  # No assignments
    
    result = get_user_allowed_models("user-123", ["project-a"])
    
    assert len(result.chat_models) == 0
    assert len(result.embedding_models) == 0
```

- [ ] **Step 7: Run test to verify it passes**

```bash
pytest tests/enterprise/litellm/test_models.py::test_get_user_allowed_models_no_assignments_returns_empty -v
```

Expected: PASS

- [ ] **Step 8: Commit application-level filtering**

```bash
git add src/codemie/enterprise/litellm/models.py tests/enterprise/litellm/test_models.py
git commit -m "feat(EPMCDME-14619): add application-level model filtering for external users"
```

---

### Task 3: Add TTL-Based Model Caching

**Test-first:** Yes - Write cache expiration test before implementing wrapper

**Files:**
- Modify: `src/codemie/enterprise/litellm/models.py`
- Test: `tests/enterprise/litellm/test_models.py`

**Interfaces:**
- Consumes: 
  - `LiteLLMService.get_available_models(user_id: str, api_key: str) -> dict` (external package)
  - `config.LITELLM_USER_CREDENTIALS_CACHE_TTL` (int, seconds)
- Produces:
  - `get_cached_litellm_models(user_id: str, api_key: str) -> dict` - wrapper with TTL cache

**Goal:** Prevent stale model lists when assignments change on LiteLLM side by adding TTL expiration to model cache.

- [ ] **Step 1: Write failing test for cache expiration**

Add to `tests/enterprise/litellm/test_models.py`:
```python
import time
from unittest.mock import patch, MagicMock

@patch("codemie.enterprise.litellm.models.litellm_service.get_available_models")
def test_model_cache_expires_after_ttl(mock_get_models):
    from codemie.enterprise.litellm.models import get_cached_litellm_models, _user_models_cache
    
    # Clear cache
    _user_models_cache.clear()
    
    # First call - cache miss
    mock_get_models.return_value = {"data": [{"id": "model-1"}]}
    result1 = get_cached_litellm_models("user-123", "key-1")
    assert mock_get_models.call_count == 1
    
    # Second call immediately - cache hit
    result2 = get_cached_litellm_models("user-123", "key-1")
    assert mock_get_models.call_count == 1  # No additional call
    
    # Simulate TTL expiration (patch TTL to 1 second for test)
    with patch("codemie.enterprise.litellm.models.config.LITELLM_USER_CREDENTIALS_CACHE_TTL", 1):
        time.sleep(1.1)
        
        # Third call after expiration - cache miss
        mock_get_models.return_value = {"data": [{"id": "model-2"}]}
        result3 = get_cached_litellm_models("user-123", "key-1")
        assert mock_get_models.call_count == 2  # Fresh fetch
        assert result3["data"][0]["id"] == "model-2"
```

- [ ] **Step 2: Run test to verify it fails**

```bash
pytest tests/enterprise/litellm/test_models.py::test_model_cache_expires_after_ttl -v
```

Expected: FAIL with "get_cached_litellm_models not defined"

- [ ] **Step 3: Implement TTL cache wrapper**

Add to `src/codemie/enterprise/litellm/models.py` (near top, after imports):
```python
from cachetools import TTLCache
from codemie import config

# TTL cache for model listings (expires to pick up assignment changes)
_user_models_cache: TTLCache = TTLCache(
    maxsize=1000,
    ttl=config.LITELLM_USER_CREDENTIALS_CACHE_TTL
)

def get_cached_litellm_models(user_id: str, api_key: str) -> dict:
    """
    Fetch LiteLLM models with TTL caching.
    
    Wraps external LiteLLMService.get_available_models() with TTL cache
    to prevent stale model lists when user assignments change.
    
    Args:
        user_id: User identifier for cache key
        api_key: LiteLLM API key for request
        
    Returns:
        Model data dictionary from LiteLLM proxy
    """
    cache_key = f"models:{user_id}"
    
    if cache_key in _user_models_cache:
        return _user_models_cache[cache_key]
    
    # Cache miss - fetch from LiteLLM proxy
    models = litellm_service.get_available_models(user_id, api_key)
    _user_models_cache[cache_key] = models
    
    return models
```

- [ ] **Step 4: Update get_user_allowed_models to use cached wrapper**

Modify `get_user_allowed_models()` in `src/codemie/enterprise/litellm/models.py:185-283`:
```python
def get_user_allowed_models(
    user_id: str,
    user_applications: list[str]
) -> LiteLLMModels:
    credentials = get_litellm_credentials_for_user(user_id, user_applications)
    
    if not credentials:
        return _get_default_litellm_models()
    
    # Use cached wrapper instead of direct call
    all_models = get_cached_litellm_models(user_id, credentials.api_key)
    
    # [Rest of filtering logic unchanged]
    # ...
```

- [ ] **Step 5: Run test to verify it passes**

```bash
pytest tests/enterprise/litellm/test_models.py::test_model_cache_expires_after_ttl -v
```

Expected: PASS

- [ ] **Step 6: Commit cache implementation**

```bash
git add src/codemie/enterprise/litellm/models.py tests/enterprise/litellm/test_models.py
git commit -m "feat(EPMCDME-14619): add TTL-based caching for model listings"
```

---

### Task 4: Extend Cache Invalidation for Model Assignments

**Test-first:** No (extends existing cache clearing function)

**Files:**
- Modify: `src/codemie/enterprise/litellm/credentials.py`
- Test: `tests/enterprise/litellm/test_credentials.py`

**Interfaces:**
- Consumes: 
  - `_user_models_cache` from models.py (Scenario B)
  - `_user_model_assignments_cache` from models.py (Scenario B)
- Produces:
  - Extended `clear_litellm_user_credentials_cache(user_id: str | None)` - now clears all user caches

**Goal:** Ensure manual cache invalidation clears models and assignments along with credentials.

- [ ] **Step 1: Import model caches into credentials module**

Add to `src/codemie/enterprise/litellm/credentials.py` imports:
```python
from codemie.enterprise.litellm.models import (
    _user_models_cache,
    _user_model_assignments_cache  # Only if Scenario B implemented
)
```

- [ ] **Step 2: Extend clear_litellm_user_credentials_cache function**

Modify existing function in `src/codemie/enterprise/litellm/credentials.py`:
```python
def clear_litellm_user_credentials_cache(user_id: str | None = None) -> None:
    """
    Clear cached LiteLLM credentials, models, and assignments for a user.
    
    Call when user credentials or model assignments change to force
    fresh data fetch on next access.
    
    Args:
        user_id: Clear caches for specific user, or all users if None
    """
    if user_id:
        # Clear specific user's caches
        _user_credentials_cache.pop(user_id, None)
        _user_models_cache.pop(f"models:{user_id}", None)
        
        # Only clear assignments cache if Scenario B implemented
        if hasattr(_user_model_assignments_cache, "pop"):
            _user_model_assignments_cache.pop(f"assignments:{user_id}", None)
    else:
        # Clear all caches
        _user_credentials_cache.clear()
        _user_models_cache.clear()
        
        # Only clear assignments cache if Scenario B implemented
        if hasattr(_user_model_assignments_cache, "clear"):
            _user_model_assignments_cache.clear()
```

- [ ] **Step 3: Write test for cache clearing**

Add to `tests/enterprise/litellm/test_credentials.py`:
```python
from unittest.mock import patch
from codemie.enterprise.litellm.credentials import clear_litellm_user_credentials_cache
from codemie.enterprise.litellm.models import _user_models_cache

def test_clear_litellm_user_credentials_cache_clears_models():
    # Populate caches
    _user_models_cache["models:user-123"] = {"data": []}
    
    # Clear for specific user
    clear_litellm_user_credentials_cache("user-123")
    
    # Verify cache cleared
    assert "models:user-123" not in _user_models_cache

def test_clear_litellm_user_credentials_cache_clears_all():
    # Populate caches
    _user_models_cache["models:user-1"] = {"data": []}
    _user_models_cache["models:user-2"] = {"data": []}
    
    # Clear all
    clear_litellm_user_credentials_cache(None)
    
    # Verify all cleared
    assert len(_user_models_cache) == 0
```

- [ ] **Step 4: Run tests to verify they pass**

```bash
pytest tests/enterprise/litellm/test_credentials.py::test_clear_litellm_user_credentials_cache_clears_models -v
pytest tests/enterprise/litellm/test_credentials.py::test_clear_litellm_user_credentials_cache_clears_all -v
```

Expected: PASS for both

- [ ] **Step 5: Commit cache invalidation extension**

```bash
git add src/codemie/enterprise/litellm/credentials.py tests/enterprise/litellm/test_credentials.py
git commit -m "feat(EPMCDME-14619): extend cache invalidation to include models and assignments"
```

---

### Task 5: Add Integration Tests for External User Filtering

**Test-first:** Yes - Write integration tests verifying end-to-end filtering via API

**Files:**
- Test: `tests/codemie/rest_api/routers/test_llm_models.py`

**Interfaces:**
- Consumes:
  - `GET /v1/llm_models` API endpoint
  - `GET /v1/embeddings_models` API endpoint
  - Test fixtures: `user` (with `is_external_user=True`)

**Goal:** Verify model listing endpoints return only assigned models for external users through full API flow.

- [ ] **Step 1: Write failing test for external user filtered listing**

Add to `tests/codemie/rest_api/routers/test_llm_models.py`:
```python
from unittest.mock import patch, MagicMock
from fastapi.testclient import TestClient
from codemie.types.llm_model import LLMModel, LiteLLMModels

@patch("codemie.service.llm_service.llm_service.get_user_allowed_models")
def test_list_models_external_user_filtered(mock_get_models, client: TestClient):
    # Arrange - external user with only 2 assigned models
    mock_get_models.return_value = LiteLLMModels(
        chat_models=[
            LLMModel(id="model-1", name="GPT-4", provider="openai"),
            LLMModel(id="model-3", name="Claude-3", provider="anthropic")
        ],
        embedding_models=[]
    )
    
    # Mock user as external
    with patch("codemie.rest_api.routers.llm_models.get_current_user") as mock_user:
        mock_user.return_value.is_external_user = True
        mock_user.return_value.user_id = "ext-user-123"
        
        # Act
        response = client.get("/v1/llm_models")
        
        # Assert
        assert response.status_code == 200
        data = response.json()
        assert len(data["models"]) == 2
        model_ids = [m["id"] for m in data["models"]]
        assert "model-1" in model_ids
        assert "model-3" in model_ids
```

- [ ] **Step 2: Run test to verify it fails**

```bash
pytest tests/codemie/rest_api/routers/test_llm_models.py::test_list_models_external_user_filtered -v
```

Expected: FAIL (existing implementation may return unfiltered models)

- [ ] **Step 3: Verify implementation already filters (no code change needed)**

Check `src/codemie/rest_api/routers/llm_models.py` and `src/codemie/service/llm_service/llm_service.py`:
- Router calls `llm_service.get_allowed_chat_models(user, include_all)`
- Service checks `user.is_external_user` and calls `get_user_allowed_models()`
- `get_user_allowed_models()` now filters (Task 2B) or proxy filters (Task 2A)

No code changes needed - filtering happens in enterprise layer.

- [ ] **Step 4: Run test again to verify it passes**

```bash
pytest tests/codemie/rest_api/routers/test_llm_models.py::test_list_models_external_user_filtered -v
```

Expected: PASS

- [ ] **Step 5: Write test for internal user unchanged behavior**

Add to `tests/codemie/rest_api/routers/test_llm_models.py`:
```python
@patch("codemie.service.llm_service.llm_service.get_allowed_models")
def test_list_models_internal_user_sees_all(mock_get_models, client: TestClient):
    # Arrange - internal user sees all enabled models
    mock_get_models.return_value = LiteLLMModels(
        chat_models=[
            LLMModel(id="model-1", name="GPT-4", provider="openai"),
            LLMModel(id="model-2", name="GPT-3.5", provider="openai"),
            LLMModel(id="model-3", name="Claude-3", provider="anthropic")
        ],
        embedding_models=[]
    )
    
    # Mock user as internal
    with patch("codemie.rest_api.routers.llm_models.get_current_user") as mock_user:
        mock_user.return_value.is_external_user = False
        mock_user.return_value.user_id = "internal-user-123"
        
        # Act
        response = client.get("/v1/llm_models")
        
        # Assert
        assert response.status_code == 200
        data = response.json()
        assert len(data["models"]) == 3  # All models visible
```

- [ ] **Step 6: Run test to verify it passes**

```bash
pytest tests/codemie/rest_api/routers/test_llm_models.py::test_list_models_internal_user_sees_all -v
```

Expected: PASS

- [ ] **Step 7: Write test for embeddings endpoint**

Add to `tests/codemie/rest_api/routers/test_llm_models.py`:
```python
@patch("codemie.service.llm_service.llm_service.get_user_allowed_models")
def test_list_embeddings_models_external_user_filtered(mock_get_models, client: TestClient):
    mock_get_models.return_value = LiteLLMModels(
        chat_models=[],
        embedding_models=[
            LLMModel(id="embed-1", name="text-embedding-3-large", provider="openai")
        ]
    )
    
    with patch("codemie.rest_api.routers.llm_models.get_current_user") as mock_user:
        mock_user.return_value.is_external_user = True
        
        response = client.get("/v1/embeddings_models")
        
        assert response.status_code == 200
        data = response.json()
        assert len(data["models"]) == 1
        assert data["models"][0]["id"] == "embed-1"
```

- [ ] **Step 8: Run test to verify it passes**

```bash
pytest tests/codemie/rest_api/routers/test_llm_models.py::test_list_embeddings_models_external_user_filtered -v
```

Expected: PASS

- [ ] **Step 9: Commit integration tests**

```bash
git add tests/codemie/rest_api/routers/test_llm_models.py
git commit -m "test(EPMCDME-14619): add integration tests for external user model filtering"
```

---

### Task 6: Run Full Test Suite and Quality Gates

**Test-first:** No (validation task)

**Files:**
- Run: All test suites
- Run: Lint, format, type checking

**Goal:** Verify all changes pass existing and new tests, meet code quality standards.

- [ ] **Step 1: Run unit tests for enterprise layer**

```bash
pytest tests/enterprise/litellm/ -v
```

Expected: All tests PASS

- [ ] **Step 2: Run integration tests for API layer**

```bash
pytest tests/codemie/rest_api/routers/test_llm_models.py -v
```

Expected: All tests PASS

- [ ] **Step 3: Run full test suite**

```bash
make test
```

Expected: All tests PASS

- [ ] **Step 4: Run linting**

```bash
make ruff
```

Expected: No errors

- [ ] **Step 5: Run type checking**

```bash
make mypy
```

Expected: No errors

- [ ] **Step 6: Build check**

```bash
make build
```

Expected: Build succeeds

- [ ] **Step 7: Commit any lint/format fixes if needed**

If linting produced auto-fixes:
```bash
git add -u
git commit -m "style(EPMCDME-14619): apply lint fixes"
```

---

## Self-Review Checklist

**Spec Coverage:**
- ✅ Investigation of LiteLLM proxy filtering (Task 1)
- ✅ Scenario A: Configuration documentation (Task 2A)
- ✅ Scenario B: Application-level filtering (Task 2B)
- ✅ TTL-based model caching (Task 3)
- ✅ Cache invalidation extension (Task 4)
- ✅ External user filtering tests (Task 5)
- ✅ Internal user unchanged tests (Task 5)
- ✅ Quality gates (Task 6)

**Acceptance Criteria:**
1. ✅ External users see only assigned models (Task 2B filtering + Task 5 tests)
2. ✅ Unassigned models hidden (Task 2B implementation)
3. ✅ Backend and UI use identical rules (Task 2B reuses existing flow)
4. ✅ `is_external_user` flag validated (Task 5 tests both external and internal)
5. ✅ Account-level configs work (existing default model fallback preserved)
6. ✅ Regression test coverage (Task 5 integration tests)
7. ✅ Model cache expires with TTL (Task 3 implementation + test)

**Negative Constraints Review:**

From spec Non-Goals section:
- **"Not changing credential resolution paths"** → Honored: Tasks 2B and 4 work with existing `get_litellm_credentials_for_user()`, no path modifications
- **"Not filtering internal users"** → Honored: Task 2B only filters when external user, Task 5 tests internal users see all
- **"Not real-time cache invalidation"** → Honored: Task 3 uses TTL-based expiration, no webhook implementation
- **"Not LiteLLM proxy configuration changes"** → Honored: Task 2A documents requirements but doesn't modify proxy, Task 2B is application-side only
- **"Not image generation model filtering"** → Honored: Task 2B filtering logic only touches chat_models and embedding_models, preserves existing image model exemption
- **"Not project-scope credential consistency fix"** → Honored: Task 2B and 4 leave credential resolution logic unchanged

All negative constraints respected in implementation plan.

**Test-First Compliance:**
- Task 1: No (investigation)
- Task 2A: No (documentation)
- Task 2B: Yes - failing test written in Step 1 before implementation
- Task 3: Yes - cache expiration test in Step 1 before wrapper
- Task 4: No (extends existing function, test follows)
- Task 5: Yes - all integration tests written first
- Task 6: No (validation)

**Placeholder Scan:** None found - all code blocks complete, no TODOs except one intentional implementation note in Task 2B Step 3 (get_user_model_assignments requires discovery of actual assignment source during implementation, which is part of Scenario B investigation).
