# Copyright 2026 EPAM Systems, Inc. ("EPAM")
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

"""The one meaning of "CodeMinions off".

The flag is read through customer_config.is_feature_enabled; this is the only place that does it.

* The flag is resolved through ``component_resolution`` (``OverrideCache`` over customer config YAML and
  ``FEATURE_CODEMINIONS`` env override), so runtime dynamic-config toggles take effect without a restart.
* Cross-pod invalidation (``customer_config_invalidation``) broadcasts PostgreSQL ``LISTEN``/``NOTIFY`` on
  customer-config changes and registers coalesced sync/async freshness hooks invoked by
  ``codeminions_enabled_fresh()`` / ``codeminions_enabled_fresh_async()`` at gate boundaries.
* When off, non-global API surfaces answer 404 (global admins retain admin Sessions/Snapshots/``/access``) and the
  reconciler runs its disabled cleanup-only pass (``_run_disabled_steps``: settling stopping/revoked/stop-requested
  work, deleting leftover actors/tags, and pruning expired bulk operations without waking or replacing sandboxes).
* When configured, pairs and the owner (``_start_codeminions_pairs`` / ``_start_codeminions_owner`` in
  ``rest_api/main.py``) start unconditionally at boot even when off; while off, the owner claims only ``stopping`` or
  ``revoked`` sessions (cleanup-only mode) and resumes full claiming automatically if the flag is re-enabled at
  runtime.
* Sandboxes are not touched on disable: they keep running and billing until stopped or re-enabled.

Callers use ``feature.codeminions_enabled()`` or ``feature.codeminions_enabled_fresh()`` through the module, so one
patch on ``feature.codeminions_enabled`` flips every reader.
"""

from __future__ import annotations

from codemie.configs.customer_config import customer_config

# Component `features:codeminions`; env FEATURE_CODEMINIONS overrides it.
FEATURE = "codeminions"

_fresh_refresh_hook: object = None
_async_fresh_refresh_hook: object = None


def register_fresh_refresh_hook(hook: object = None) -> None:
    """Register an optional zero-arg sync callable invoked by ``codeminions_enabled_fresh``."""
    global _fresh_refresh_hook  # noqa: PLW0603 - process-wide hook wired by app lifespan
    _fresh_refresh_hook = hook


def register_async_fresh_refresh_hook(hook: object = None) -> None:
    """Register an optional zero-arg async callable invoked by ``codeminions_enabled_fresh_async``."""
    global _async_fresh_refresh_hook  # noqa: PLW0603 - process-wide hook wired by app lifespan
    _async_fresh_refresh_hook = hook


def codeminions_enabled() -> bool:
    return customer_config.is_feature_enabled(FEATURE)


def codeminions_enabled_fresh() -> bool:
    """Read ``features:codeminions`` after running any registered sync cross-pod/DB refresh hook.

    Delegates to ``codeminions_enabled()`` so one patch on ``feature.codeminions_enabled`` still
    flips every reader in tests.
    """
    if callable(_fresh_refresh_hook):
        _fresh_refresh_hook()
    return codeminions_enabled()


async def codeminions_enabled_fresh_async() -> bool:
    """Read ``features:codeminions`` after running any registered async cross-pod/DB refresh hook.

    Delegates to ``codeminions_enabled()`` so one patch on ``feature.codeminions_enabled`` still
    flips every reader in tests.
    """
    if callable(_async_fresh_refresh_hook):
        await _async_fresh_refresh_hook()
    return codeminions_enabled()
