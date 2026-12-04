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


"""Strict loader for the ``identity`` and ``email`` sections of brand.yaml."""

from __future__ import annotations

import os
import re
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from codemie.configs import logger
from codemie.service.email_brand.models import (
    TOKEN_RE,
    BrandConfigError,
    EmailBrand,
    LogoImage,
    substitute_tokens,
)

TEMPLATES_DIR = Path(__file__).resolve().parents[2] / "templates" / "email"
DEFAULTS_PATH = TEMPLATES_DIR / "defaults.yaml"

# Single definition of the default brand.yaml location; customer_config_service imports it.
DEFAULT_CONFIG_PATH = "/etc/codemie/brand.yaml"
DEFAULT_ASSETS_DIR = "/etc/codemie/brand-assets"
MAX_LOGO_BYTES = 256 * 1024

_HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
# "links" is read by customer_config_service; this loader ignores its content.
_ROOT_KEYS = {"identity", "email", "links"}
_EMAIL_KEYS = {"senderName", "signature", "palette", "images", "messages"}
_NON_BLANK = {"productName", "senderName", "subject"}
# Tokens allowed beyond {productName}: (message id, field) -> extra tokens.
_EXTRA_TOKENS: dict[tuple[str, str], set[str]] = {
    ("budget_stopped", "subject"): {"projectName", "costCenterName"},
    ("budget_stopped", "intro"): {"projectName", "costCenterName"},
    ("budget_restored", "subject"): {"projectName"},
    ("budget_restored", "intro"): {"projectName"},
}
_IMAGE_TYPES = {
    ".png": ("image/png", (b"\x89PNG\r\n\x1a\n",)),
    ".jpg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".jpeg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".gif": ("image/gif", (b"GIF87a", b"GIF89a")),
}


def _read_yaml(path: Path, *, required: bool) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if required:
            raise BrandConfigError(f"brand file: packaged defaults missing at {path}") from None
        return {}
    except OSError as e:
        raise BrandConfigError(f"brand file: cannot read {path}: {e}") from e
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as e:
        raise BrandConfigError(f"brand file: invalid YAML in {path}: {e}") from e
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise BrandConfigError(f"brand file: root of {path} must be a mapping")
    return data


def _section(parent: dict[str, Any], key: str, path: str) -> dict[str, Any]:
    value = parent.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise BrandConfigError(f"{path}: must be a mapping")
    return value


def _check_keys(section: dict[str, Any], allowed: set[str], path: str) -> None:
    for key in section:
        if key not in allowed:
            raise BrandConfigError(f"{path}.{key}: unknown key")


def _check_string(value: Any, path: str, leaf: str) -> str:
    if not isinstance(value, str):
        raise BrandConfigError(f"{path}: must be a string")
    if leaf in _NON_BLANK and not value.strip():
        raise BrandConfigError(f"{path}: must not be empty")
    return value


def _require_value(value: Any, path: str) -> Any:
    """A key that is present but empty is a mistake, not "use the default"."""
    if value is None:
        raise BrandConfigError(f"{path}: must not be empty (quote values that start with #)")
    return value


def _check_tokens(value: str, allowed: set[str], path: str) -> None:
    for name in TOKEN_RE.findall(value):
        if name not in allowed:
            raise BrandConfigError(f"{path}: token {{{name}}} is not allowed here")


def _merge_strings(
    defaults: dict[str, Any],
    override: dict[str, Any],
    path: str,
    tokens_for: Callable[[str], set[str]] | None = None,
) -> dict[str, str]:
    """Validate ``override`` against the leaf set of ``defaults`` and merge."""
    _check_keys(override, set(defaults), path)
    merged: dict[str, str] = {}
    for key, default in defaults.items():
        leaf = f"{path}.{key}"
        if key not in override:
            merged[key] = default
            continue
        merged[key] = _check_string(_require_value(override[key], leaf), leaf, key)
        if tokens_for is not None:
            _check_tokens(merged[key], tokens_for(key), leaf)
    return merged


def _merge_palette(defaults: dict[str, Any], override: dict[str, Any]) -> dict[str, str]:
    palette = _merge_strings(defaults, override, "email.palette")
    for role, value in palette.items():
        if not _HEX_RE.match(value):
            raise BrandConfigError(f"email.palette.{role}: not a #RRGGBB colour")
        palette[role] = value.upper()
    return palette


def _merge_messages(defaults: dict[str, Any], override: dict[str, Any]) -> dict[str, dict[str, str]]:
    _check_keys(override, set(defaults), "email.messages")
    messages: dict[str, dict[str, str]] = {}
    for message_id, fields in defaults.items():
        path = f"email.messages.{message_id}"
        message_override = _section(override, message_id, path)
        messages[message_id] = _merge_strings(
            fields,
            message_override,
            path,
            tokens_for=lambda f, m=message_id: {"productName"} | _EXTRA_TOKENS.get((m, f), set()),
        )
    return messages


def _load_logo(images_override: dict[str, Any], assets_dir: Path) -> LogoImage | None:
    _check_keys(images_override, {"logo"}, "email.images")
    if "logo" not in images_override:
        return None
    path = "email.images.logo"
    name = _require_value(images_override["logo"], path)
    _check_string(name, path, "logo")
    if not name or "/" in name or "\\" in name or ".." in name or name != Path(name).name:
        raise BrandConfigError(f"{path}: must be a plain file name")
    ext = Path(name).suffix.lower()
    if ext not in _IMAGE_TYPES:
        raise BrandConfigError(f"{path}: extension must be one of png, jpg, jpeg, gif")
    mime, magics = _IMAGE_TYPES[ext]
    file_path = assets_dir / name
    try:
        if file_path.stat().st_size > MAX_LOGO_BYTES:
            raise BrandConfigError(f"{path}: larger than {MAX_LOGO_BYTES // 1024} KiB")
        data = file_path.read_bytes()
    except FileNotFoundError:
        raise BrandConfigError(f"{path}: file {name} not found in assets directory") from None
    except OSError as e:
        raise BrandConfigError(f"{path}: cannot read {name}: {e}") from e
    if len(data) > MAX_LOGO_BYTES:
        raise BrandConfigError(f"{path}: larger than {MAX_LOGO_BYTES // 1024} KiB")
    if not data.startswith(magics):
        raise BrandConfigError(f"{path}: content does not match the {ext} extension")
    return LogoImage(file_name=name, mime=mime, data=data)


def brand_config_path() -> Path:
    """The brand.yaml location: BRAND_CONFIG_PATH when set and not empty, else the default path."""
    explicit = os.getenv("BRAND_CONFIG_PATH")
    return Path(explicit) if explicit else Path(DEFAULT_CONFIG_PATH)


def _load_brand_file() -> dict[str, Any]:
    """Read brand.yaml. An explicit BRAND_CONFIG_PATH must exist; the default path may be absent."""
    path = brand_config_path()
    if os.getenv("BRAND_CONFIG_PATH"):
        if not path.is_file():
            raise BrandConfigError(f"brand file: BRAND_CONFIG_PATH {path} does not exist or is not a file")
        logger.info(f"Brand file used: {path}")
        return _read_yaml(path, required=True)
    data = _read_yaml(path, required=False)
    if path.is_file():
        logger.info(f"Brand file used: {path}")
    else:
        logger.info(f"No brand file found at {path}; using neutral defaults")
    return data


def load_email_brand() -> EmailBrand:
    """Read packaged defaults and the brand file, validate, merge and return the brand."""
    defaults = _read_yaml(DEFAULTS_PATH, required=True)
    brand = _load_brand_file()
    assets_dir = Path(os.getenv("BRAND_ASSETS_DIR", DEFAULT_ASSETS_DIR))

    _check_keys(brand, _ROOT_KEYS, "<root>")
    identity = _section(brand, "identity", "identity")
    _check_keys(identity, {"productName"}, "identity")
    if "productName" in identity:
        product_name = _require_value(identity["productName"], "identity.productName")
        _check_string(product_name, "identity.productName", "productName")
    else:
        product_name = defaults["identity"]["productName"]

    email_defaults = defaults["email"]
    email = _section(brand, "email", "email")
    _check_keys(email, _EMAIL_KEYS, "email")

    top = _merge_strings(
        {"senderName": email_defaults["senderName"], "signature": email_defaults["signature"]},
        {k: email[k] for k in ("senderName", "signature") if k in email},
        "email",
        tokens_for=lambda _f: {"productName"},
    )
    palette = _merge_palette(email_defaults["palette"], _section(email, "palette", "email.palette"))
    messages = _merge_messages(email_defaults["messages"], _section(email, "messages", "email.messages"))
    logo = _load_logo(_section(email, "images", "email.images"), assets_dir)

    values = {"productName": product_name}
    return EmailBrand(
        product_name=product_name,
        sender_name=substitute_tokens(top["senderName"], values),
        signature=substitute_tokens(top["signature"], values),
        palette=palette,
        logo=logo,
        messages=messages,
        sender_name_explicit="senderName" in email,
    )


_cache: EmailBrand | None = None
_lock = threading.Lock()


def get_email_brand() -> EmailBrand:
    """Return the cached brand, loading it on first use. Raises BrandConfigError when invalid."""
    global _cache  # noqa: PLW0603 - lazy cache of the loaded brand, guarded by _lock
    if _cache is None:
        with _lock:
            if _cache is None:
                _cache = load_email_brand()
    return _cache


def reset_email_brand_cache() -> None:
    global _cache  # noqa: PLW0603 - clears the lazy cache (reload and tests)
    with _lock:
        _cache = None
