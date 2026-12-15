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
from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from codemie.configs.llm_config import CostConfig
from codemie.service.analytics.handlers.coding_agent_pricing import CatalogPricer
from codemie.service.analytics.handlers.session_money import (
    cost_available,
    price_session_models,
    stored_cache_read,
    token_counts,
    unpriced_session_ids,
)

_CATALOG = "codemie.service.analytics.handlers.coding_agent_pricing.llm_service.get_all_llm_model_info"


def _catalog_model(name: str, cost: CostConfig) -> MagicMock:
    model = MagicMock()
    model.base_name = name
    model.deployment_name = name
    model.cost = cost
    return model


def _catalog() -> list[MagicMock]:
    return [
        _catalog_model("priced-model", CostConfig(input=0.000003, output=0.000015)),
        _catalog_model("free-model", CostConfig(input=0.0, output=0.0)),
    ]


def test_cost_available_true_when_one_usage_model_has_a_catalog_price():
    rows = [{"model_name": "no-such-model", "input_tokens": 1}, {"model_name": "priced-model", "input_tokens": 1}]
    with patch(_CATALOG, return_value=_catalog()):
        assert cost_available(rows, CatalogPricer()) is True


def test_cost_available_false_when_no_usage_model_has_a_catalog_price():
    with patch(_CATALOG, return_value=_catalog()):
        assert cost_available([{"model_name": "no-such-model", "input_tokens": 1}], CatalogPricer()) is False


def test_cost_available_false_for_usage_under_an_empty_model_name():
    with patch(_CATALOG, return_value=_catalog()):
        assert cost_available([{"model_name": "", "output_tokens": 3}], CatalogPricer()) is False


def test_cost_available_false_for_a_zero_rate_catalog_entry():
    """A zero-rate entry is no price, not a free model (EPMCDME-16522)."""
    with patch(_CATALOG, return_value=_catalog()):
        assert cost_available([{"model_name": "free-model", "input_tokens": 1}], CatalogPricer()) is False


def test_cost_available_stays_true_for_a_model_priced_for_only_some_token_kinds():
    """A catalogued model with no cache-read rate is priced: the session keeps `cost_available: true`, the cache-read
    tokens are priced through the shared rate chain (at the input rate, EPMCDME-17196 Formula) and the model is flagged
    partial (in `unpriced`), so the figure is marked, not unknown (EPMCDME-17138 review CR-002, chain since B2)."""
    row = {"session_id": "s1", "model_name": "no-cache-rate-model", "input_tokens": 1000, "cache_read_tokens": 5000}
    catalog = [_catalog_model("no-cache-rate-model", CostConfig(input=0.000003, output=0.000015))]
    with patch(_CATALOG, return_value=catalog):
        pricer = CatalogPricer()
        assert cost_available([row], pricer) is True
        assert unpriced_session_ids([row], pricer) == set()
        cost, missing = pricer.price_flagged("no-cache-rate-model", token_counts(row))
    assert missing is True
    assert cost == pytest.approx((1000 + 5000) * 0.000003, abs=1e-12)  # the cache reads at the input rate (chain)
    assert pricer.unpriced == ["no-cache-rate-model"]


def test_cost_available_true_without_rows():
    """No model usage is a known $0.00 cost (EPMCDME-17138)."""
    with patch(_CATALOG, return_value=_catalog()):
        assert cost_available([], CatalogPricer()) is True


def test_cost_available_ignores_zero_and_negative_token_rows():
    rows = [
        {"model_name": "no-such-model"},
        {"model_name": "no-such-model", "input_tokens": -5},
        {"model_name": "no-such-model", "cache_read_tokens": 0.4},
    ]
    with patch(_CATALOG, return_value=_catalog()):
        assert cost_available(rows, CatalogPricer()) is True


def test_cost_available_counts_a_cache_creation_only_row_as_usage():
    rows = [{"model_name": "no-such-model", "cache_creation_tokens": 10}]
    with patch(_CATALOG, return_value=_catalog()):
        assert cost_available(rows, CatalogPricer()) is False


def test_unpriced_session_ids_names_only_sessions_with_unpriced_usage():
    rows = [
        {"session_id": "s1", "model_name": "no-such-model", "input_tokens": 1},
        {"session_id": "s1", "model_name": "priced-model", "input_tokens": 1},
        {"session_id": "s2", "model_name": "no-such-model", "input_tokens": 1},
        {"session_id": "s3", "model_name": "no-such-model"},
    ]
    with patch(_CATALOG, return_value=_catalog()):
        assert unpriced_session_ids(rows, CatalogPricer()) == {"s2"}


def test_token_counts_rounds_a_fractional_split_share_instead_of_truncating():
    """A fallback dispatch's token sums are request_share fractions (reader.py's request_shares CTE), delivered
    as numeric (Decimal) or float values; truncating them toward zero (the old int()) would drop up to one token
    per field. round() keeps the nearest whole token instead."""
    counts = token_counts(
        {
            "input_tokens": 2.9,
            "output_tokens": Decimal("1.6"),
            "cache_read_tokens": Decimal("3.8"),
            "cache_creation_tokens": 5.9,
            "cache_creation_5m_tokens": 2.9,
            "cache_creation_1h_tokens": None,
        }
    )
    assert (counts.input, counts.output, counts.cache_read, counts.cache_creation) == (3, 2, 4, 6)
    assert (counts.cache_5m, counts.cache_1h) == (3, None)


# EPMCDME-18941: the stored cache-read cost of a stored row. priced-model has a cache-read rate of 3e-07 here.
_READ_CATALOG = [
    _catalog_model("priced-model", CostConfig(input=3e-06, output=1.5e-05, cache_read_input_token_cost=3e-07))
]
_READ_ROW = {"session_id": "s1", "model_name": "priced-model", "input_tokens": 1_000, "cache_read_tokens": 10_000}


def _stored(cost, status="priced", read=None) -> dict:
    return {**_READ_ROW, "stored_cost_usd": cost, "price_status": status, "stored_cache_read_cost_usd": read}


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        pytest.param(_stored(Decimal("0.5"), read=Decimal("0.002")), 0.002, id="stored"),
        pytest.param(_stored(Decimal("0.5"), "partial", Decimal("0.002")), 0.002, id="stored-partial"),
        pytest.param(_stored(Decimal("0.5")), None, id="legacy-null-read"),
        pytest.param(_stored(None, read=Decimal("0.002")), None, id="damaged-no-cost"),
        pytest.param(_stored(None, "unpriced", Decimal("0.002")), None, id="unpriced"),
        pytest.param({**_READ_ROW, "stored_cache_read_cost_usd": Decimal("0.002")}, None, id="no-status"),
    ],
)
def test_stored_cache_read_only_for_a_stored_row_with_a_stored_value(row, expected):
    assert stored_cache_read(row) == expected


def test_price_session_models_reads_the_stored_cache_read_of_a_stored_row_whatever_the_catalog():
    row = _stored(Decimal("0.5"), read=Decimal("0.002"))
    for catalog in (_READ_CATALOG, []):
        with patch(_CATALOG, return_value=catalog):
            money = price_session_models([row], CatalogPricer())
        assert (money.total, money.cache_read, money.cache_read_by_session) == (0.5, 0.002, {"s1": 0.002})


def test_price_session_models_caps_the_live_cache_read_of_a_legacy_stored_row_at_its_cost():
    with patch(_CATALOG, return_value=_READ_CATALOG):
        legacy = price_session_models([_stored(Decimal("0.5"))], CatalogPricer())
        capped = price_session_models([_stored(Decimal("0.001"))], CatalogPricer())
    assert legacy.cache_read == pytest.approx(10_000 * 3e-07)
    assert capped.cache_read == pytest.approx(0.001)


def test_price_session_models_prices_the_cache_read_of_a_live_row_live():
    with patch(_CATALOG, return_value=_READ_CATALOG):
        money = price_session_models([{**_READ_ROW, "stored_cache_read_cost_usd": Decimal("9")}], CatalogPricer())
    assert money.cache_read == pytest.approx(10_000 * 3e-07)
    assert money.total == pytest.approx(1_000 * 3e-06 + 10_000 * 3e-07)
