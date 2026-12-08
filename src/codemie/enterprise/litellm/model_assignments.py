# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Per-user LiteLLM model listings and key model assignments, cached with a TTL.

Both caches are keyed by ``(user_id, sha256(api_key))`` so that entries always correspond to the
key they were fetched with, the raw key is never stored, and a per-user clear can drop both.
Only successful lookups are cached; a failed lookup returns ``None`` so callers can tell it
apart from an empty result and the next request retries.
"""

from __future__ import annotations

import hashlib
import threading
from fnmatch import fnmatchcase
from typing import Any

from cachetools import TTLCache

from codemie.configs import config, logger

# Key entries meaning "no per-model restriction"; the proxy already scopes its listing for the key.
# LiteLLM access-group names are not resolved: they are matched literally against model names.
UNRESTRICTED_ENTRIES = frozenset({"all-proxy-models", "all-team-models"})

_CacheKey = tuple[str, str]

_cache_lock = threading.Lock()
_models_cache: TTLCache[_CacheKey, list[dict[str, Any]]] = TTLCache(
    maxsize=1000, ttl=config.LITELLM_USER_CREDENTIALS_CACHE_TTL
)
_assignments_cache: TTLCache[_CacheKey, frozenset[str]] = TTLCache(
    maxsize=1000, ttl=config.LITELLM_USER_CREDENTIALS_CACHE_TTL
)


def _cache_key(user_id: str, api_key: str) -> _CacheKey:
    return user_id, hashlib.sha256(api_key.encode("utf-8")).hexdigest()


def clear_user_model_caches(user_id: str | None = None) -> None:
    """Drop cached model listings and assignments for one user, or for everyone when ``user_id`` is None."""
    with _cache_lock:
        if user_id is None:
            _models_cache.clear()
            _assignments_cache.clear()
            return
        for cache in (_models_cache, _assignments_cache):
            for key in [key for key in cache if key[0] == user_id]:
                cache.pop(key, None)


def get_cached_litellm_models(user_id: str, api_key: str) -> list[dict[str, Any]] | None:
    """Fetch the models LiteLLM lists for ``api_key``, cached per user and key.

    Returns:
        The model dicts (possibly empty), or None when the lookup failed. Failures are not cached.
    """
    from .dependencies import get_litellm_service_or_none

    key = _cache_key(user_id, api_key)
    with _cache_lock:
        cached = _models_cache.get(key)
    if cached is not None:
        logger.debug(f"Models cache hit for user {user_id}")
        return list(cached)

    litellm = get_litellm_service_or_none()
    if litellm is None:
        logger.warning("LiteLLM service not available")
        return None

    try:
        models = list(litellm.get_available_models(user_id=user_id, api_key=api_key) or [])
    except Exception as e:
        logger.error(f"Error fetching models from LiteLLM for user {user_id}: {e}")
        return None

    # An empty listing may be a swallowed upstream error, so it is returned but never cached.
    if models:
        with _cache_lock:
            _models_cache[key] = models
        logger.debug(f"Cached {len(models)} models for user {user_id}")
    return list(models)


def _parse_key_models(key_info: Any) -> list[str] | None:
    """The key's ``models`` list, or None when the key info is not in the expected shape."""
    if not isinstance(key_info, dict) or not key_info:
        return None
    if "models" not in key_info:
        return None
    models = key_info["models"]
    if models is None:
        return []
    if not isinstance(models, list) or not all(isinstance(entry, str) for entry in models):
        return None
    return models


def get_user_model_assignments(user_id: str, api_key: str) -> frozenset[str] | None:
    """Fetch the model names or patterns that ``api_key`` is restricted to.

    Returns:
        - a non-empty frozenset: the key is restricted to these names (``*`` wildcards allowed);
        - an empty frozenset: the key is unrestricted (empty or null ``models`` list,
          ``all-proxy-models`` or ``all-team-models``);
        - None: the lookup failed or the key info has no ``models`` field. Not cached.
    """
    from .dependencies import get_litellm_service_or_none

    key = _cache_key(user_id, api_key)
    with _cache_lock:
        cached = _assignments_cache.get(key)
    if cached is not None:
        return cached

    litellm = get_litellm_service_or_none()
    if litellm is None:
        logger.warning("LiteLLM service not available for model assignments query")
        return None

    try:
        key_info = litellm.get_key_spending_info(api_key)
    except Exception as e:
        logger.error(f"Error fetching model assignments from LiteLLM: {e}")
        return None

    models_list = _parse_key_models(key_info)
    if models_list is None:
        logger.warning(f"Unexpected LiteLLM key info for user {user_id}")
        return None

    if UNRESTRICTED_ENTRIES.intersection(models_list):
        models_list = []
    assignments = frozenset(models_list)
    if not assignments:
        logger.debug(f"LiteLLM key for user {user_id} has no model restrictions")

    with _cache_lock:
        _assignments_cache[key] = assignments
    return assignments


def is_model_assigned(model_name: str | None, assignments: frozenset[str]) -> bool:
    """True when ``model_name`` is allowed by ``assignments`` (empty means unrestricted)."""
    if not assignments:
        return True
    if not model_name:
        return False
    return any(model_name == entry or ("*" in entry and fnmatchcase(model_name, entry)) for entry in assignments)
