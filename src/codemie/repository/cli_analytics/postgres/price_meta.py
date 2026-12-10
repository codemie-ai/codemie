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

"""The `price_meta` a CLI sends with its usage and summary events: the model prices it used, per token, in USD.

Wire shape: `{"version": 1, "source": "litellm", "source_date": "YYYY-MM-DD", "models": {"<raw model name>":
{"input", "output", "cache_read", "cache_write", "cache_write_1h"}}}`. A missing or null price is allowed. A meta that
cannot be checked or is too large is dropped whole, with one warning of counts, and the event is stored without it.
"""

from __future__ import annotations

import logging
import math
from typing import Any

logger = logging.getLogger(__name__)

PRICE_META_KEY = "price_meta"
MAX_BYTES = 16 * 1024
_META_EVENTS = frozenset({"agent.session.summary", "agent.usage.request"})


def _is_price(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    try:
        return math.isfinite(value) and value >= 0
    except OverflowError:  # an int too large to convert to a float is a bad price, never a failed request
        return False


is_price = _is_price  # the shared rule: the live pricer applies it to a meta stored before the ingest check


def _models(value: dict[str, Any]) -> dict[str, Any] | None:
    """The `models` object, `{}` when absent; None when it or an entry is not an object."""
    models = value.get("models", {})
    if not isinstance(models, dict) or not all(isinstance(entry, dict) for entry in models.values()):
        return None
    return models


def _size(value: Any) -> int:
    # Imported here: otlp imports this module, not the reverse.
    from codemie.repository.cli_analytics.postgres.otlp import json_text

    return len(json_text(value).encode())


def invalid_price_meta_reason(value: Any) -> str | None:
    """None when storable; else a short reason code: not_object, too_large, bad_price, bad_models."""
    if not isinstance(value, dict):
        return "not_object"
    models = _models(value)
    if models is None:
        return "bad_models"
    if _size(value) > MAX_BYTES:
        return "too_large"
    if not all(_is_price(price) for entry in models.values() for price in entry.values()):
        return "bad_price"
    return None


def strip_invalid_price_meta(fields: dict[str, Any], event_type: str) -> int:
    """Remove `price_meta` from the fields of a summary or usage event when it is not storable.

    Returns 1 when a meta was dropped with a warning, else 0. A JSON null is removed silently (it carries nothing),
    and other event types are left alone. The warning holds counts only: no model name, price or session data.
    """
    if event_type not in _META_EVENTS or PRICE_META_KEY not in fields:
        return 0
    value = fields[PRICE_META_KEY]
    if value is None:
        del fields[PRICE_META_KEY]
        return 0
    reason = invalid_price_meta_reason(value)
    if reason is None:
        return 0
    del fields[PRICE_META_KEY]
    models = _models(value) if isinstance(value, dict) else None
    logger.warning(
        "cli_analytics: dropped price_meta (reason=%s, models=%d, bytes=%d)",
        reason,
        len(models) if models else 0,
        _size(value),
    )
    return 1
