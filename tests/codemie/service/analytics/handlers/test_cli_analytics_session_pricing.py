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

"""`cost_incomplete` and `unpriced_models` of ONE session (Sessions list, Session Details), EPMCDME-17152: computed from
that session's own (session, model) rows with the pricing the cost already uses, never from the window's metadata."""

from unittest.mock import AsyncMock

import pytest

from tests.codemie.service.analytics.handlers.test_cli_analytics_handler import (
    BASE_COST_ROW,
    DETAIL_SCOPE,
    UNPRICED_MODEL,
    _priced_detail_handler,
    _two_model_catalog,
    make_filter,
    make_handler,
)

_MIXED = [  # a partial session, a fully unpriced one and a complete sibling, in one page
    {"session_id": "partial", "model_name": UNPRICED_MODEL, "input_tokens": 1_000_000},
    {"session_id": "partial", "model_name": "claude-haiku", "input_tokens": 1_000_000},
    {"session_id": "unpriced", "model_name": UNPRICED_MODEL, "input_tokens": 1_000_000},
    {"session_id": "complete", "model_name": "claude-haiku", "input_tokens": 1_000_000},
    {"session_id": "idle", "model_name": UNPRICED_MODEL, "input_tokens": 0},  # a zero-token row is no usage
]


@pytest.mark.asyncio
async def test_each_listed_session_carries_the_pricing_of_its_own_rows():
    handler = make_handler(
        cost_facts=[{**BASE_COST_ROW, "session_id": s} for s in ("partial", "unpriced", "complete", "idle")]
    )
    handler._repo.get_session_model_costs = AsyncMock(return_value=_MIXED)

    with _two_model_catalog():
        data, pricer, _ = await handler.get_sessions(
            make_filter(), page=0, per_page=20, sort_by="start_time", search=None
        )

    by_id = {s["trace_id"]: s for s in data["sessions"]}
    seen = {sid: (s["cost_incomplete"], s["unpriced_models"], s["cost_available"]) for sid, s in by_id.items()}
    assert seen == {
        "partial": (True, [UNPRICED_MODEL], True),  # the priced part kept, still marked
        "unpriced": (True, [UNPRICED_MODEL], False),
        "complete": (False, [], True),  # the window's warning is never copied onto a complete sibling
        "idle": (False, [], True),
    }
    assert pricer.unpriced == [UNPRICED_MODEL]  # the window metadata is unchanged
    assert by_id["partial"]["cost_usd"] == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_the_detail_carries_the_pricing_of_its_one_session():
    mixed = [{k: v for k, v in r.items() if k != "session_id"} for r in _MIXED[:2]]
    complete = [{"model_name": "claude-haiku", "input_tokens": 1_000_000}]
    unpriced = [{"model_name": UNPRICED_MODEL, "input_tokens": 1_000_000}]

    with _two_model_catalog():
        seen = {}
        for name, rows in (("mixed", mixed), ("complete", complete), ("unpriced", unpriced)):
            detail, _, _ = await _priced_detail_handler(rows).get_session_detail("s1", scope=DETAIL_SCOPE)
            seen[name] = (detail["cost_incomplete"], detail["unpriced_models"], detail["cost_available"])

    assert seen == {
        "mixed": (True, [UNPRICED_MODEL], True),
        "complete": (False, [], True),
        "unpriced": (True, [UNPRICED_MODEL], False),
    }


# ── Stage D: the stored cost of a (session, model) row, read from `session_model_groups` ──────────────────────────
# A row with `price_status` priced/partial and a `stored_cost_usd` keeps that amount and its flag; the others price live.


def _stored(session_id, model, cost, status, **tokens):
    return {
        "session_id": session_id,
        "model_name": model,
        "stored_cost_usd": cost,
        "price_status": status,
        **({"input_tokens": 1_000_000} | tokens),
    }


def _price(rows):
    from codemie.service.analytics.handlers.session_money import price_session_models

    with _two_model_catalog():
        return price_session_models(rows)


def test_a_stored_priced_row_keeps_its_amount_and_a_stored_partial_stays_flagged():
    from decimal import Decimal

    money = _price(
        [
            _stored("a", "claude-haiku", Decimal("7.5"), "priced"),  # live would be 1.0
            _stored("b", "claude-haiku", Decimal("0.25"), "partial"),
        ]
    )

    assert money.by_session == {"a": pytest.approx(7.5), "b": pytest.approx(0.25)}
    assert money.session_pricing("a") == {"cost_incomplete": False, "unpriced_models": []}
    assert money.session_pricing("b") == {"cost_incomplete": True, "unpriced_models": ["claude-haiku"]}
    assert money.pricer.unpriced == ["claude-haiku"]


def test_unpriced_and_null_rows_are_priced_live_next_to_stored_ones():
    money = _price(
        [
            _stored("a", "claude-haiku", 2.0, "priced"),
            _stored("a", "claude-haiku", None, "unpriced"),  # live 1.0
            _stored("a", "claude-haiku", None, None),  # live 1.0
            _stored("a", "claude-haiku", None, "priced"),  # a damaged stored row: live 1.0, never a silent 0
            _stored("a", UNPRICED_MODEL, None, "unpriced"),  # live: no catalog entry
        ]
    )

    assert money.by_session["a"] == pytest.approx(5.0)
    assert money.session_pricing("a") == {"cost_incomplete": True, "unpriced_models": [UNPRICED_MODEL]}


def test_a_stored_priced_row_of_a_model_the_catalog_dropped_keeps_amount_and_is_not_incomplete():
    from codemie.service.analytics.handlers.session_money import cost_available

    rows = [_stored("a", UNPRICED_MODEL, 3.0, "priced")]
    money = _price(rows)

    assert money.by_session["a"] == pytest.approx(3.0)
    assert money.session_pricing("a")["cost_incomplete"] is False
    with _two_model_catalog():
        from codemie.service.analytics.handlers.coding_agent_pricing import CatalogPricer

        assert cost_available(rows, CatalogPricer()) is True  # a frozen amount is a known cost
        assert cost_available([_stored("a", UNPRICED_MODEL, None, "unpriced")], CatalogPricer()) is False
        assert cost_available([_stored("a", UNPRICED_MODEL, None, None, input_tokens=0)], CatalogPricer()) is True


def test_a_rows_without_the_stored_keys_behave_as_before():
    money = _price([{"session_id": "a", "model_name": "claude-haiku", "input_tokens": 1_000_000}])

    assert money.by_session == {"a": pytest.approx(1.0)}


def test_the_cache_read_cost_never_exceeds_the_stored_cost_of_its_row():
    money = _price(
        [
            # live cache-read: 10M * 0.1e-6 = 1.0, above the frozen 0.4 (the catalog moved after the write)
            _stored("a", "claude-haiku", 0.4, "priced", input_tokens=0, cache_read_tokens=10_000_000),
            _stored("b", "claude-haiku", 0.0, "priced", input_tokens=0, cache_read_tokens=10_000_000),
            _stored("c", "claude-haiku", 5.0, "priced", input_tokens=0, cache_read_tokens=10_000_000),
        ]
    )

    assert money.cache_read_by_session == {"a": pytest.approx(0.4), "b": 0.0, "c": pytest.approx(1.0)}
    assert money.cache_read == pytest.approx(1.4)


def test_the_cache_read_cap_applies_to_partial_stored_rows_too():
    """CR-006, a decision: a `partial` stored cost is a frozen figure like a priced one, so the cap is the same (the
    SQL stored form caps the same rows, see `test_grouped_cost_stored_read`); the cost never drops below the cache-read."""
    money = _price([_stored("p", "claude-haiku", 0.2, "partial", input_tokens=0, cache_read_tokens=10_000_000)])

    assert money.by_session == {"p": pytest.approx(0.2)}
    assert money.cache_read_by_session == {"p": pytest.approx(0.2)}
