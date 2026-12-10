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

"""The price_meta validator: which metas are storable and what the drop logs."""

from __future__ import annotations

import json

from unittest.mock import patch

import pytest

from codemie.repository.cli_analytics.postgres import price_meta
from codemie.repository.cli_analytics.postgres.price_meta import (
    MAX_BYTES,
    PRICE_META_KEY,
    invalid_price_meta_reason,
    strip_invalid_price_meta,
)

SUMMARY = "agent.session.summary"
USAGE = "agent.usage.request"
WIDE = "я"  # two bytes in UTF-8
FULL = {
    "version": 1,
    "source": "litellm",
    "source_date": "2026-12-01",
    "models": {
        "claude-sonnet-4": {
            "input": 3e-06,
            "output": 1.5e-05,
            "cache_read": 3e-07,
            "cache_write": 3.75e-06,
            "cache_write_1h": 6e-06,
        }
    },
}


def _compact(meta: dict) -> bytes:
    return json.dumps(meta, separators=(",", ":"), ensure_ascii=False).encode()


def _padded(size: int, name: str = "m") -> dict:
    """A meta of exactly `size` bytes of compact JSON: one model plus a padding source string."""
    meta = {"source": "", "models": {name: {"input": 1}}}
    meta["source"] = "x" * (size - len(_compact(meta)))
    assert len(_compact(meta)) == size
    return meta


def _many_models(count: int) -> dict:
    entry = {"input": 3e-06, "output": 1.5e-05, "cache_read": 3e-07, "cache_write": 3.75e-06}
    return {"version": 1, "models": {f"vendor/model-{i:04d}": dict(entry) for i in range(count)}}


VALID = [
    {},
    {"version": 1, "source": "litellm"},
    {"models": {}},
    FULL,
    {**FULL, "extra": {"anything": [1, 2]}, "source": 7},
    {"models": {"m": {"input": 1e-06}}},
    {"models": {"m": {"input": None, "output": None}}},
    {"models": {"m": {"input": 0, "output": 3, "cache_read": 0.0}}},
    {"models": {"m": {"future_token_type": 2e-06}}},
    _many_models(120),
    _padded(MAX_BYTES),
    _padded(MAX_BYTES, name=WIDE * 20),
]


@pytest.mark.parametrize("meta", VALID)
def test_a_storable_meta_has_no_reason(meta) -> None:
    assert invalid_price_meta_reason(meta) is None


def test_the_about_120_models_example_is_under_the_limit() -> None:
    assert len(_compact(_many_models(120))) < MAX_BYTES


def test_a_multibyte_model_name_is_counted_in_bytes() -> None:
    meta = {"models": {WIDE * 4000: {"input": 1}, WIDE * 4001: {"input": 1}, WIDE * 4002: {"input": 1}}}
    assert len(json.dumps(meta, separators=(",", ":"), ensure_ascii=False)) < MAX_BYTES < len(_compact(meta))
    assert invalid_price_meta_reason(meta) == "too_large"


INVALID = [
    ([1, 2], "not_object"),
    ("{}", "not_object"),
    (3, "not_object"),
    (True, "not_object"),
    (_padded(MAX_BYTES + 1), "too_large"),
    ({"models": {WIDE * 4500: {"input": 1}, WIDE * 4501: {"input": 1}}}, "too_large"),
    ({"models": []}, "bad_models"),
    ({"models": "x"}, "bad_models"),
    ({"models": None}, "bad_models"),
    ({"models": {"m": "x"}}, "bad_models"),
    ({"models": {"m": [1]}}, "bad_models"),
    ({"models": {"m": None}}, "bad_models"),
    ({"models": {"m": {"input": -1e-06}}}, "bad_price"),
    ({"models": {"m": {"input": "1e-6"}}}, "bad_price"),
    ({"models": {"m": {"input": True}}}, "bad_price"),
    ({"models": {"m": {"input": False}}}, "bad_price"),
    ({"models": {"m": {"input": float("nan")}}}, "bad_price"),
    ({"models": {"m": {"input": float("inf")}}}, "bad_price"),
    ({"models": {"m": {"input": float("-inf")}}}, "bad_price"),
    ({"models": {"m": {"input": {"x": 1}}}}, "bad_price"),
    ({"models": {"m": {"input": [1]}}}, "bad_price"),
    ({"models": {"m": {"input": 1, "unknown_token": -5}}}, "bad_price"),
    ({"models": {"m": {"input": 10**400}}}, "bad_price"),  # an int beyond float range: isfinite raises OverflowError
    ({"models": {"m": {"input": -(10**400)}}}, "bad_price"),
]


@pytest.mark.parametrize(("meta", "reason"), INVALID)
def test_an_unstorable_meta_has_one_reason(meta, reason) -> None:
    assert invalid_price_meta_reason(meta) == reason


@pytest.fixture
def log():
    with patch.object(price_meta, "logger") as logger:
        yield logger


def _warnings(log) -> list[str]:
    return [call.args[0] % call.args[1:] for call in log.warning.call_args_list]


def _anything_logged(log) -> bool:
    return bool(log.method_calls)


@pytest.mark.parametrize("event_type", [SUMMARY, USAGE])
def test_a_valid_meta_stays_and_nothing_is_logged(event_type, log) -> None:
    fields = {"a": 1, PRICE_META_KEY: FULL}
    assert strip_invalid_price_meta(fields, event_type) == 0
    assert fields == {"a": 1, PRICE_META_KEY: FULL}
    assert not _anything_logged(log)


def test_an_invalid_meta_is_removed_with_one_counted_warning_and_no_names(log) -> None:
    secret = "secret-model-name"
    fields = {"session_id": "s-private", "keep": [1], PRICE_META_KEY: {"models": {secret: {"input": -0.123}}}}
    assert strip_invalid_price_meta(fields, SUMMARY) == 1
    assert strip_invalid_price_meta(fields, SUMMARY) == 0  # a second call changes nothing
    assert fields == {"session_id": "s-private", "keep": [1]}
    assert len(log.method_calls) == 1
    (text,) = _warnings(log)
    assert "reason=bad_price" in text and "models=1" in text and "bytes=" in text
    assert secret not in text and "0.123" not in text and "s-private" not in text


def test_a_null_meta_is_removed_without_a_warning(log) -> None:
    fields = {"a": 1, PRICE_META_KEY: None}
    assert strip_invalid_price_meta(fields, USAGE) == 0
    assert fields == {"a": 1} and not _anything_logged(log)


def test_a_non_object_meta_is_logged_with_zero_models(log) -> None:
    fields = {PRICE_META_KEY: "{}"}
    assert strip_invalid_price_meta(fields, SUMMARY) == 1
    assert "reason=not_object, models=0" in _warnings(log)[0]


def test_other_event_types_keep_an_unrelated_price_meta_key(log) -> None:
    fields = {PRICE_META_KEY: [1]}
    assert strip_invalid_price_meta(fields, "agent.tool.call") == 0
    assert fields == {PRICE_META_KEY: [1]} and not _anything_logged(log)


# --- the event names the validator and the storage must agree on ----------------------------------------------------


def test_the_validated_events_are_the_ones_ingest_and_the_rollup_use() -> None:
    from codemie.repository.cli_analytics.postgres import otlp, rollups

    assert otlp.USAGE_REQUEST_EVENT == rollups._USAGE_EVENT == "agent.usage.request"
    assert frozenset({rollups._SUMMARY_EVENT, otlp.USAGE_REQUEST_EVENT}) == price_meta._META_EVENTS


# --- a price_meta of an old pod is picked into session_dims only when its text is not oversized ---------------------


def test_the_rollup_picks_a_price_meta_only_up_to_a_bound_derived_from_the_ingest_limit() -> None:
    from codemie.repository.cli_analytics.postgres import rollups

    assert rollups._PRICE_META_MAX_TEXT == 2 * MAX_BYTES
    branch = " ".join(rollups._LATEST_FIELD.split())
    assert (
        f"e.key = 'price_meta' AND jsonb_typeof(e.value) = 'object' "
        f"AND octet_length(e.value::text) <= {2 * MAX_BYTES} AND r.event_type" in branch
    )


@pytest.mark.parametrize(
    "value",
    [
        {f"k{i}": i for i in range(3000)},  # many tiny members: the most separators per byte
        {"models": {f"m{i}": {"input": 1e-06, "output": 2e-06} for i in range(200)}},
        list(range(9000)),  # one-digit elements: a separator for every second byte
    ],
)
def test_jsonb_text_of_a_meta_the_ingest_accepts_stays_within_the_sql_bound(value) -> None:
    """jsonb prints `, ` and `: `; it adds at most one byte per separator, so a value of at most MAX_BYTES compact
    bytes never reaches twice that in text."""
    compact = len(json.dumps(value, separators=(",", ":")).encode())
    jsonb_text = len(json.dumps(value, separators=(", ", ": ")).encode())
    # at most one extra byte per two bytes of compact text, so the 2x bound has room to spare
    assert jsonb_text <= 1.5 * compact
