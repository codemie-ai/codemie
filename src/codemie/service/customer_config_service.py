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

"""Business layer over customer configuration.

Resolves each component from two sources: a dynamic-config row wins over the YAML
default, field by field for the fields its declaration exposes. Consumers keep calling
``GET /v1/config`` and never talk to dynamic configuration themselves.
"""

from __future__ import annotations

import asyncio
import html
import json
import re
import threading
import time
from pathlib import Path
from typing import Any
from weakref import WeakKeyDictionary

import bleach
import yaml

from codemie.clients.postgres import get_async_session
from codemie.configs.config import config, mcp_connect_available
from codemie.configs import component_resolution
from codemie.configs.component_resolution import Overrides
from codemie.configs.customer_config import CONFIG_IDS, Component, ComponentSetting, customer_config
from codemie.configs.logger import logger
from codemie.service.email_brand.loader import brand_config_path
from codemie.rest_api.models.dynamic_config import ConfigValueType
from codemie.rest_api.security.user import User
from codemie.service.activity.activity_models import (
    ActivityDomain,
    ActivityEntityType,
    ActivityEventCreate,
    CustomerConfigEvent,
)
from codemie.service.activity.activity_repository import activity_event_repository
from codemie.core.exceptions import ExtendedHTTPException
from codemie.service.customer_config_declarations import (
    DECLARATIONS,
    KEY_PREFIX,
    FieldDeclaration,
    FieldType,
    Markup,
    SettingDeclaration,
    by_component_id,
    by_key,
)
from codemie.service.customer_config_invalidation import (
    is_invalidation_healthy,
    notify_customer_config_changed,
)
from codemie.service.dynamic_config_service import DynamicConfigService
from codemie.service.usage_attribution.constants import USAGE_ATTRIBUTION_COMPONENT_ID

_LEADERBOARD_COMPONENT_ID = "aiChampionsLeaderboard"
_PRIVATE_SETTINGS_COMPONENT_IDS = frozenset({USAGE_ATTRIBUTION_COMPONENT_ID})
# The UI reads these as available when absent, so they must stay in the response when disabled.
_REPORTED_WHEN_DISABLED_COMPONENT_IDS = frozenset({CONFIG_IDS["core"], CONFIG_IDS["mermaid"]})
_PUBLIC_SETTING_FIELDS = ("enabled", "availableForExternal", "name", "description")


class OverrideCache:
    """Process-local cache of customer-config overrides with a bounded staleness window.

    The pod that performs a write invalidates its own copy immediately; every other pod
    picks the change up within the TTL. When the database is unreachable the last known
    good snapshot is served, and if there is none the caller falls back to YAML.
    """

    def __init__(self, ttl_seconds: int):
        self.ttl_seconds = ttl_seconds
        self._loaded = False
        self._expires_at: float = 0.0

    def invalidate(self) -> None:
        """Drop the snapshot entirely, leaving readers on YAML until the next load.

        The write path uses ``refresh_overrides`` instead: synchronous readers have no
        reload path of their own, so discarding their only source would revert every
        override to YAML for up to a TTL on the very pod that served the write.
        """
        self._loaded = False
        self._expires_at = 0.0
        component_resolution.clear_snapshot()

    def expire_now(self) -> None:
        """Mark the snapshot stale while keeping it as the degradation fallback."""
        self._expires_at = 0.0

    async def get(self, *, raise_on_error: bool = False) -> Overrides:
        if self._loaded and time.monotonic() < self._expires_at:
            return component_resolution.current_snapshot()

        try:
            overrides = await _load_overrides()
        except Exception as error:
            if raise_on_error:
                raise
            if self._loaded:
                logger.warning(f"Failed to load customer config overrides, serving last snapshot. {error=}")
                return component_resolution.current_snapshot()
            logger.warning(f"Failed to load customer config overrides, falling back to YAML. {error=}")
            return {}

        component_resolution.publish_snapshot(overrides)
        self._loaded = True
        self._expires_at = time.monotonic() + self.ttl_seconds
        return overrides


override_cache = OverrideCache(ttl_seconds=config.CUSTOMER_CONFIG_CACHE_TTL_SECONDS)

_FRESH_COALESCE_WINDOW_S = 2.0
_async_fresh_locks: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()
_last_fresh_async_at: float = 0.0
_sync_fresh_lock = threading.Lock()
_last_fresh_sync_at: float = 0.0


def reset_fresh_coalesce_state() -> None:
    """Reset single-flight fresh-read timestamps (primarily for tests)."""
    global _last_fresh_async_at, _last_fresh_sync_at  # noqa: PLW0603 - module-level coalescing state
    _last_fresh_async_at = 0.0
    _last_fresh_sync_at = 0.0


def _get_async_fresh_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _async_fresh_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _async_fresh_locks[loop] = lock
    return lock


async def refresh_overrides(*, raise_on_error: bool = False) -> None:
    """Reload the override snapshot, keeping the last good one if the source is unreachable.

    ``expire_now`` marks the snapshot stale without dropping it, so a failed reload degrades
    to the last known good values rather than to YAML. When ``raise_on_error=True`` (used by
    the cross-pod invalidation listener), DB failures propagate so retry backoff stays active.
    """
    override_cache.expire_now()
    await override_cache.get(raise_on_error=raise_on_error)


async def ensure_fresh_overrides_async() -> None:
    """Single-flight coalesced async refresh when cross-pod LISTEN/NOTIFY is unavailable or dirty."""
    global _last_fresh_async_at  # noqa: PLW0603 - module-level coalescing timestamp
    if is_invalidation_healthy():
        return
    if time.monotonic() - _last_fresh_async_at < _FRESH_COALESCE_WINDOW_S:
        return
    async with _get_async_fresh_lock():
        if is_invalidation_healthy():
            return
        if time.monotonic() - _last_fresh_async_at < _FRESH_COALESCE_WINDOW_S:
            return
        await refresh_overrides()
        _last_fresh_async_at = time.monotonic()


def ensure_fresh_overrides_sync() -> None:
    """Single-flight coalesced sync refresh when cross-pod LISTEN/NOTIFY is unavailable or dirty."""
    global _last_fresh_sync_at  # noqa: PLW0603 - module-level coalescing timestamp
    if is_invalidation_healthy():
        return
    if time.monotonic() - _last_fresh_sync_at < _FRESH_COALESCE_WINDOW_S:
        return
    with _sync_fresh_lock:
        if is_invalidation_healthy():
            return
        if time.monotonic() - _last_fresh_sync_at < _FRESH_COALESCE_WINDOW_S:
            return
        try:
            rows = DynamicConfigService.list_by_key_prefix(KEY_PREFIX)
        except Exception as error:
            logger.debug(f"Customer config sync fallback refresh skipped: {type(error).__name__}")
            return
        overrides = _build_overrides(rows)
        component_resolution.publish_snapshot(overrides)
        override_cache._loaded = True  # noqa: SLF001 - synchronized snapshot publication
        override_cache._expires_at = time.monotonic() + override_cache.ttl_seconds  # noqa: SLF001
        _last_fresh_sync_at = time.monotonic()


def _build_overrides(rows: list[Any]) -> Overrides:
    overrides: Overrides = {}
    for row in rows:
        declaration = by_key(row.key)
        if declaration is None:
            logger.warning(f"Ignoring override for an undeclared customer config key: {row.key=}")
            continue

        parsed = _parse_override(row.key, row.value, declaration)
        if parsed is not None:
            overrides[declaration.component_id] = parsed

    return overrides


async def _load_overrides() -> Overrides:
    rows = await DynamicConfigService.alist_by_key_prefix(KEY_PREFIX)
    return _build_overrides(rows)


def _parse_override(key: str, raw_value: str, declaration: SettingDeclaration) -> dict | None:
    try:
        value = json.loads(raw_value)
    except (TypeError, ValueError) as error:
        logger.warning(f"Ignoring unparseable customer config override. {key=}, {error=}")
        return None

    if not isinstance(value, dict):
        logger.warning(f"Ignoring customer config override that is not an object. {key=}")
        return None

    return {name: value[name] for name in declaration.field_names if name in value}


_BRAND_OVERLAY_FIELDS = ("name", "url")
_BRAND_MAX_LENGTH = {"name": 100, "url": 2000}

# (key, links): key is (path, mtime_ns, size); a missing or unreadable file gets the (path, -1, -1) key.
# Failures are cached under the key too, so a broken file is parsed and logged once per file version.
_brand_links_cache: tuple[tuple[str, int, int], dict[str, Any]] | None = None
_brand_links_checked_at = 0.0
_brand_links_lock = threading.Lock()


def _known_component_ids() -> set[str]:
    return {c.id for c in customer_config.components} | {c.id for c in customer_config.get_runtime_components()}


def _is_safe_brand_value(component_id: str, field: str, link: dict[str, Any]) -> bool:
    """Fail closed: a brand value that is blank, too long, not text, or whose scheme executes script is dropped."""
    value = link.get(field)
    if value is None:
        return False
    if not isinstance(value, str):
        logger.warning(f"Ignoring brand link value that is not text. {component_id=}, {field=}")
        return False
    if not value.strip():
        logger.warning(f"Ignoring blank brand link value. {component_id=}, {field=}")
        return False
    if len(value) > _BRAND_MAX_LENGTH[field]:
        logger.warning(f"Ignoring brand link value that is too long. {component_id=}, {field=}")
        return False
    if _has_scripting_scheme(value):
        logger.warning(f"Ignoring brand link value with a disallowed URL scheme. {component_id=}, {field=}")
        return False
    return True


def _clean_brand_links(links: dict[str, Any]) -> dict[str, Any]:
    """Keep known components with safe ``name``/``url`` values; every drop is logged once per file version."""
    known_ids = _known_component_ids()
    cleaned: dict[str, Any] = {}
    for component_id, link in links.items():
        if component_id not in known_ids:
            logger.warning(f"Ignoring brand link for an unknown component. {component_id=}")
        elif not isinstance(link, dict):
            logger.warning(f"Ignoring brand link entry that is not an object. {component_id=}")
        else:
            safe = {f: link[f] for f in _BRAND_OVERLAY_FIELDS if _is_safe_brand_value(component_id, f, link)}
            if safe:
                cleaned[component_id] = safe
    return cleaned


def _read_brand_links(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except FileNotFoundError:
        return {}
    except Exception as error:
        logger.warning(f"Failed to load brand links overlay. {path=}, {error=}")
        return {}
    links = data.get("links") if isinstance(data, dict) else None
    if links is None:
        return {}
    if not isinstance(links, dict):
        logger.warning(f"Ignoring brand links section that is not an object. {path=}")
        return {}
    return _clean_brand_links(links)


def _brand_file_key(path: Path) -> tuple[str, int, int]:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return (str(path), -1, -1)
    except OSError as error:
        logger.warning(f"Failed to stat brand links overlay. {path=}, {error=}")
        return (str(path), -1, -1)
    return (str(path), stat.st_mtime_ns, stat.st_size)


def _load_brand_links() -> dict[str, Any]:
    """Return the cleaned white-label links overlay from brand.yaml; empty when absent or unreadable.

    The file is checked at most once per ``CUSTOMER_CONFIG_CACHE_TTL_SECONDS``, so a request in between does no
    filesystem call. A check re-parses only when (path, mtime_ns, size) changed.
    """
    global _brand_links_cache, _brand_links_checked_at  # noqa: PLW0603 - cache of the brand.yaml overlay, guarded by the lock
    with _brand_links_lock:
        now = time.monotonic()
        cached = _brand_links_cache
        if cached is not None and now - _brand_links_checked_at < config.CUSTOMER_CONFIG_CACHE_TTL_SECONDS:
            return cached[1]
        path = brand_config_path()
        key = _brand_file_key(path)
        if cached is None or cached[0] != key:
            cached = _brand_links_cache = (key, _read_brand_links(path))
        _brand_links_checked_at = now
        return cached[1]


def _apply_brand_links(components: list[Component], brand_links: dict[str, Any]) -> list[Component]:
    """Overlay ``name``/``url`` from the cleaned brand links on matching components; every other field is untouched."""
    overlaid = []
    for component in components:
        update = brand_links.get(component.id)
        if not update:
            overlaid.append(component)
            continue
        overlaid.append(component.model_copy(update={"settings": component.settings.model_copy(update=update)}))
    return overlaid


async def resolve_components() -> list[Component]:
    """Return the enabled components, plus those reported when disabled, with overrides and the brand links
    overlay applied before the enabled filter.

    Precedence for ``name`` and ``url`` is: YAML default < DB override < brand overlay. The
    brand.yaml overlay runs after the DB overrides, so it overwrites a link name or URL that an
    admin saved. Link components are not declared as dynamic configuration, so an admin cannot save
    a link name or URL today. Other fields are not touched by the overlay.
    """
    await override_cache.get()

    resolved = component_resolution.resolve_all(
        customer_config.components,
        customer_config.get_runtime_components(),
        set(CONFIG_IDS.values()),
    )

    brand_links = _load_brand_links()
    if brand_links:
        resolved = _apply_brand_links(resolved, brand_links)

    enabled = [
        component
        for component in resolved
        if component.settings.enabled or component.id in _REPORTED_WHEN_DISABLED_COMPONENT_IDS
    ]

    if not config.LEADERBOARD_ENABLED:
        enabled = [component for component in enabled if component.id != _LEADERBOARD_COMPONENT_ID]

    if config.STANDALONE and not mcp_connect_available(config):
        enabled = [component for component in enabled if component.id != "mcpConnect"]

    return [_public_view(component) for component in enabled]


def _public_view(component: Component) -> Component:
    """Drop the private settings of a component (the Usage Attribution analysis settings are served only by its own
    gated endpoint)."""
    if component.id not in _PRIVATE_SETTINGS_COMPONENT_IDS:
        return component
    settings = component.settings.model_dump()
    public = {key: settings[key] for key in _PUBLIC_SETTING_FIELDS if key in settings}
    return Component(id=component.id, settings=ComponentSetting(**public))


_INVALID_VALUE_MESSAGE = "Invalid configuration value"
_UNSAFE_LINK_MESSAGE = "Unsafe link in configuration value"

_SCRIPTING_SCHEMES = "javascript|data|vbscript"

# the same schemes reach a browser two ways: inside markdown link syntax, and as a bare value
_DANGEROUS_LINK_SCHEMES = re.compile(rf"\]\(\s*(?:{_SCRIPTING_SCHEMES})\s*:", re.IGNORECASE)
_DANGEROUS_VALUE_SCHEMES = re.compile(rf"^(?:{_SCRIPTING_SCHEMES}):", re.IGNORECASE)

# bleach strips tags but keeps their text, which would leave script bodies behind as plain text
_SCRIPTING_BLOCKS = re.compile(r"<\s*(script|style|iframe)\b[^>]*>.*?<\s*/\s*\1\s*>", re.IGNORECASE | re.DOTALL)

_EXPECTED_TYPES: dict[FieldType, type | tuple[type, ...]] = {
    FieldType.SWITCH: bool,
    FieldType.INPUT: str,
    FieldType.TEXTAREA: str,
}


def validate_and_sanitize(declaration: SettingDeclaration, payload: dict) -> dict:
    """Check a submitted settings payload against its declaration and clean markup.

    Only declared field names are accepted, which is what keeps undeclared YAML fields
    out of the database. Nothing is returned unless every field passes.
    """
    _reject_undeclared_fields(declaration, payload)

    return {field.name: _validate_field(field, payload) for field in declaration.fields}


def _reject_undeclared_fields(declaration: SettingDeclaration, payload: dict) -> None:
    undeclared = sorted(set(payload) - declaration.field_names)
    if undeclared:
        raise ExtendedHTTPException(
            code=400,
            message="Unknown configuration fields",
            details=f"Fields not declared for '{declaration.component_id}': {', '.join(undeclared)}",
        )


def _validate_field(field: FieldDeclaration, payload: dict) -> Any:
    if field.name not in payload:
        raise ExtendedHTTPException(
            code=400,
            message="Missing configuration field",
            details=f"Field '{field.name}' is required by the declaration",
        )

    value = payload[field.name]
    expected = _EXPECTED_TYPES[field.type]

    # bool is a subclass of int, so an explicit check keeps True out of text fields
    if not isinstance(value, expected) or (expected is str and isinstance(value, bool)):
        raise ExtendedHTTPException(
            code=400,
            message=_INVALID_VALUE_MESSAGE,
            details=f"Field '{field.name}' must be of type {expected.__name__}",
        )

    if isinstance(value, str):
        return _validate_text(field, value)

    return value


def _validate_text(field: FieldDeclaration, value: str) -> str:
    if field.required and not value.strip():
        raise ExtendedHTTPException(
            code=400,
            message="Missing configuration value",
            details=f"Field '{field.name}' cannot be empty",
        )

    if field.max_length is not None and len(value) > field.max_length:
        raise ExtendedHTTPException(
            code=400,
            message="Configuration value too long",
            details=f"Field '{field.name}' exceeds its limit of {field.max_length} characters",
        )

    # an empty optional value has nothing to match; requiredness is the check above
    if field.pattern is not None and value and not re.match(field.pattern, value):
        raise ExtendedHTTPException(
            code=400,
            message=_INVALID_VALUE_MESSAGE,
            details=field.pattern_message or f"Field '{field.name}' does not match {field.pattern}",
        )

    _reject_scripting_scheme(field, value)

    stored = _sanitize_markdown(field, value) if field.markup is Markup.MARKDOWN else value
    _run_field_validator(field, stored)
    return stored


def _run_field_validator(field: FieldDeclaration, stored: str) -> None:
    """Apply the declaration's own check to the value that will be stored; an empty value has nothing to check."""
    if field.validator is None or not stored:
        return
    message = field.validator(stored)
    if message is not None:
        raise ExtendedHTTPException(
            code=400,
            message=_INVALID_VALUE_MESSAGE,
            details=message,
        )


def _has_scripting_scheme(value: str) -> bool:
    """Whether a value, once a browser has decoded and de-noised it, starts with a scripting scheme."""
    # \s already covers \x09-\x0d, so the range starts after it to keep the class duplicate-free
    canonical = re.sub(r"[\s\x00-\x08\x0e-\x1f]", "", html.unescape(value))

    return bool(_DANGEROUS_VALUE_SCHEMES.match(canonical))


def _reject_scripting_scheme(field: FieldDeclaration, value: str) -> None:
    """Refuse a value whose own scheme executes script when a browser follows it.

    Character references and inner control characters are stripped first: a browser
    decodes and ignores them inside an href, so the raw spelling alone is not enough.
    """
    if _has_scripting_scheme(value):
        raise ExtendedHTTPException(
            code=400,
            message=_UNSAFE_LINK_MESSAGE,
            details=f"Field '{field.name}' uses a disallowed URL scheme",
        )


def _sanitize_markdown(field: FieldDeclaration, value: str) -> str:
    # Character references are decoded first: a browser decodes them inside an href, so
    # checking the raw spelling alone would let `java&#115;cript:` through unnoticed.
    canonical = html.unescape(value)

    if _DANGEROUS_LINK_SCHEMES.search(canonical):
        raise ExtendedHTTPException(
            code=400,
            message=_UNSAFE_LINK_MESSAGE,
            details=f"Field '{field.name}' contains a link with a disallowed scheme",
        )

    without_scripting = _SCRIPTING_BLOCKS.sub("", canonical)
    stripped = bleach.clean(without_scripting, tags=[], attributes={}, strip=True)

    # bleach escapes bare &, < and >; the stored value is Markdown source, not HTML,
    # and escaping it would surface as `AT&amp;T` in the admin form and the tooltip
    return html.unescape(stripped)


def _settings_to_store(declaration: SettingDeclaration, payload: dict, previous: dict | None) -> dict:
    """What a save stores: a payload with every declared field replaces the override. A payload with some of them
    (one switch or one text of a block) stores just those, over the stored override: a field it does not carry keeps
    its stored value, or, with none stored, keeps following YAML (and its ``FEATURE_*`` override)."""
    carried = [field for field in declaration.fields if field.name in payload]
    if not carried or len(carried) == len(declaration.fields):
        return validate_and_sanitize(declaration, payload)
    _reject_undeclared_fields(declaration, payload)
    return (previous or {}) | {field.name: _validate_field(field, payload) for field in carried}


async def save_setting(component_id: str, payload: dict, actor: User) -> dict:
    """Validate, sanitise and store an override for one declared component."""
    declaration = _require_declaration(component_id)
    previous = await _read_stored_settings(declaration)
    settings = _settings_to_store(declaration, payload, previous)

    await DynamicConfigService.aset(
        key=declaration.key,
        value=json.dumps(settings),
        value_type=ConfigValueType.STRING,
        description=declaration.label,
        updated_by=actor.id,
    )
    await refresh_overrides()
    await notify_customer_config_changed(component_id)

    await _audit(CustomerConfigEvent.SETTING_UPDATED, declaration, actor, previous, settings)
    logger.info(f"Customer config setting updated: {component_id=}, actor={actor.id}")
    return settings


async def reset_setting(component_id: str, actor: User) -> None:
    """Drop the override for one declared component so its value comes from YAML again.

    The YAML value is never copied into the database, so a reset setting keeps following
    later deployments. Resetting a setting that has no override is a no-op.
    """
    declaration = _require_declaration(component_id)

    previous = await _read_stored_settings(declaration)
    deleted = await DynamicConfigService.adelete(declaration.key)

    if not deleted:
        logger.debug(f"Customer config setting had no override to reset: {component_id=}")
        return

    await refresh_overrides()
    await notify_customer_config_changed(component_id)

    await _audit(CustomerConfigEvent.SETTING_RESET, declaration, actor, previous, None)
    logger.info(f"Customer config setting reset: {component_id=}, actor={actor.id}")


def _require_declaration(component_id: str) -> SettingDeclaration:
    declaration = by_component_id(component_id)
    if declaration is None:
        raise ExtendedHTTPException(
            code=404,
            message="Setting not found",
            details=f"Component '{component_id}' is not declared as dynamic configuration",
        )
    return declaration


async def _read_stored_settings(declaration: SettingDeclaration) -> dict | None:
    row = await DynamicConfigService.aget_by_key(declaration.key)
    if row is None:
        return None
    return _parse_override(declaration.key, row.value, declaration)


async def _audit(
    event_type: str,
    declaration: SettingDeclaration,
    actor: User,
    old_value: dict | None,
    new_value: dict | None,
) -> None:
    event = ActivityEventCreate(
        domain=ActivityDomain.CUSTOMER_CONFIG,
        event_type=event_type,
        entity_type=ActivityEntityType.CUSTOMER_CONFIG_SETTING,
        entity_id=declaration.component_id,
        entity_label=declaration.key,
        actor_id=actor.id,
        attributes={"key": declaration.key, "old_value": old_value, "new_value": new_value},
        actor_email=actor.email,
        actor_display_name=actor.name or None,
    )

    # The config write is already committed; an audit failure must not turn it into a 500
    try:
        async with get_async_session() as session:
            await activity_event_repository.async_insert(event, session)
            await session.commit()
    except Exception as error:
        logger.error(f"Failed to record customer config audit event. {event_type=}, {declaration.key=}, {error=}")


async def list_settings() -> list[dict]:
    """Declared settings with their resolved value and override marker, for the admin UI.

    Only declared fields are exposed: configuration that has not been migrated never
    reaches the frontend.
    """
    # Read through, not through the cache: the admin must see their own write immediately
    # even when the refresh lands on a pod that did not serve it
    overrides = await _load_overrides()
    yaml_settings = {component.id: component.settings for component in customer_config.components}

    settings = []
    for declaration in DECLARATIONS:
        defaults = yaml_settings.get(declaration.component_id)
        override = overrides.get(declaration.component_id)
        resolved = _resolved_value(declaration, defaults, override)

        settings.append(
            {
                "component_id": declaration.component_id,
                "label": declaration.label,
                "description": declaration.description,
                "link": {"label": declaration.link.label, "path": declaration.link.path}
                if declaration.link is not None
                else None,
                "overridden": override is not None,
                "value": resolved,
                "fields": [field.model_dump(exclude={"validator"}) for field in declaration.fields],
            }
        )

    return settings


def _resolved_value(
    declaration: SettingDeclaration,
    defaults: ComponentSetting | None,
    override: dict | None,
) -> dict:
    default_values = defaults.model_dump(exclude_none=True) if defaults is not None else {}
    merged = declaration.empty_value() | default_values | (override or {})
    return {name: merged[name] for name in declaration.field_names}
