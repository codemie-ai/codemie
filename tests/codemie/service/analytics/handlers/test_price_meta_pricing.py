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

"""The Python live pricers price a session with its effective rates (EPMCDME-17196, Step 3, B3 / AR-11): the session's
price meta for the models it lists, within the AR-2 bound (`session_rates.meta_within_bound`), the catalog for every
other model, as `session_rates.effective_rates_join` prices the SQL readers and the stored cost."""

from __future__ import annotations

import json
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from codemie.configs.llm_config import CostConfig
from codemie.service.analytics.handlers.coding_agent_pricing import CatalogPricer, TokenCounts
from codemie.service.analytics.handlers.funding_buckets import price_bucket_rows
from codemie.service.analytics.handlers.session_money import cost_available, price_row, price_session_models
from tests.codemie.service.analytics.handlers.test_cli_analytics_handler import (
    DETAIL_SCOPE,
    _dispatch_row,
    make_detail_handler,
)

_CATALOG = "codemie.service.analytics.handlers.coding_agent_pricing.llm_service.get_all_llm_model_info"
_MODEL = "claude-sonnet-4-5"
_ROUTE = "vertex_ai/claude-sonnet-4-5"
_PLAIN = "claude-sonnet-4-5-20250929"
_CAT = {"input": 3e-6, "output": 1.5e-5, "cache_read": 3e-7, "cache_write": 3.75e-6, "cache_write_1h": 6e-6}
_META = {**_CAT, "input": 1e-6, "cache_read": 1e-7}
_TOL = 1e-12


def _entry(name: str, rates: dict[str, float]) -> MagicMock:
    entry = MagicMock()
    entry.base_name = entry.deployment_name = name
    entry.cost = CostConfig(
        input=rates["input"],
        output=rates["output"],
        cache_read_input_token_cost=rates["cache_read"],
        cache_creation_input_token_cost=rates["cache_write"],
        cache_creation_input_token_cost_above_1hr=rates["cache_write_1h"],
    )
    return entry


def _catalog():
    return patch(_CATALOG, return_value=[_entry(_MODEL, _CAT), _entry(_PLAIN, _CAT)])


def _usd(rates: dict[str, float], counts: dict[str, int]) -> float:
    return sum(n * rates[kind] for kind, n in counts.items())


_COUNTS = {"input": 1_000, "output": 100, "cache_read": 10_000}
_TOKENS = TokenCounts(input=1_000, output=100, cache_read=10_000)


def test_a_model_the_session_meta_lists_prices_at_the_meta() -> None:
    with _catalog():
        pricer = CatalogPricer()
        assert pricer.price(_MODEL, _TOKENS, meta_models={_MODEL: _META}) == pytest.approx(
            _usd(_META, _COUNTS), abs=_TOL
        )
        assert pricer.price(_MODEL, _TOKENS) == pytest.approx(_usd(_CAT, _COUNTS), abs=_TOL)  # no meta: the catalog
        assert pricer.price(_MODEL, _TOKENS, meta_models={"other": _META}) == pytest.approx(
            _usd(_CAT, _COUNTS), abs=_TOL
        )


def test_a_meta_given_as_its_json_text_prices_alike() -> None:
    with _catalog():
        cost = CatalogPricer().price(_MODEL, _TOKENS, meta_models=json.dumps({_MODEL: _META}))
    assert cost == pytest.approx(_usd(_META, _COUNTS), abs=_TOL)


def test_a_route_finds_the_meta_of_its_plain_name_and_prefers_its_own_entry() -> None:
    own = {**_META, "input": 2e-6}
    with _catalog():
        pricer = CatalogPricer()
        plain_only = pricer.price(_ROUTE, _TOKENS, meta_models={_PLAIN: _META})
        both = pricer.price(_ROUTE, _TOKENS, meta_models={_PLAIN: _META, _ROUTE: own})
    assert plain_only == pytest.approx(_usd(_META, _COUNTS), abs=_TOL)
    assert both == pytest.approx(_usd(own, _COUNTS), abs=_TOL)


def test_a_meta_outside_the_bound_prices_at_the_catalog() -> None:
    with _catalog():
        cost = CatalogPricer().price(_MODEL, _TOKENS, meta_models={_MODEL: {**_CAT, "input": 3e-8}})
    assert cost == pytest.approx(_usd(_CAT, _COUNTS), abs=_TOL)


def test_a_missing_meta_rate_goes_through_the_chain_within_the_meta_and_is_partial() -> None:
    with _catalog():
        pricer = CatalogPricer()
        cost, missing = pricer.price_flagged(_MODEL, _TOKENS, meta_models={_MODEL: {"input": 1e-6, "output": 5e-6}})
    assert cost == pytest.approx(1_000 * 1e-6 + 100 * 5e-6 + 10_000 * 1e-6, abs=_TOL)  # reads at the meta input
    assert missing is True


def test_a_model_unknown_to_the_catalog_is_priced_by_the_meta_under_the_ceiling() -> None:
    meta = {"new-model": {"input": 2e-6, "output": 8e-6}}
    rows = [{"model_name": "new-model", "input_tokens": 1_000, "price_meta_models": meta}]
    with _catalog():
        pricer = CatalogPricer()
        assert pricer.is_priced("new-model", meta_models=meta) is True
        assert pricer.is_priced("new-model") is False
        assert cost_available(rows, pricer) is True
        assert pricer.price("new-model", TokenCounts(input=1_000), meta_models={"new-model": {"input": 0.5}}) == 0.0


def test_price_row_prices_a_live_row_with_the_meta_it_carries() -> None:
    row = {"session_id": "s1", "model_name": _MODEL, **_row_tokens(), "price_meta_models": {_MODEL: _META}}
    with _catalog():
        cost, missing, priced = price_row(CatalogPricer(), row, _MODEL, _TOKENS)
    assert (cost, missing, priced) == (pytest.approx(_usd(_META, _COUNTS), abs=_TOL), False, True)


def _row_tokens() -> dict[str, int]:
    return {"input_tokens": 1_000, "output_tokens": 100, "cache_read_tokens": 10_000}


def test_the_session_money_and_its_cache_read_cost_use_the_meta() -> None:
    live = {"session_id": "s1", "model_name": _MODEL, **_row_tokens(), "price_meta_models": {_MODEL: _META}}
    stored = {**live, "session_id": "s2", "stored_cost_usd": 1.0, "price_status": "priced"}
    with _catalog():
        money = price_session_models([live, stored])
    assert money.by_session["s1"] == pytest.approx(_usd(_META, _COUNTS), abs=_TOL)
    assert money.by_session["s2"] == pytest.approx(1.0, abs=_TOL)  # a stored row keeps its frozen cost
    assert money.cache_read_by_session["s1"] == pytest.approx(10_000 * _META["cache_read"], abs=_TOL)
    assert money.cache_read_by_session["s2"] == pytest.approx(10_000 * _META["cache_read"], abs=_TOL)


def test_the_funding_buckets_price_a_live_row_with_its_meta() -> None:
    row = {"session_id": "s1", "model_name": _MODEL, "funding_route": "unknown", **_row_tokens()}
    with _catalog():
        (priced,) = price_bucket_rows([{**row, "price_meta_models": {_MODEL: _META}}])
    assert priced["cost_usd"] == pytest.approx(_usd(_META, _COUNTS), abs=_TOL)


@pytest.mark.asyncio
async def test_the_session_detail_prices_its_events_dispatches_and_total_with_the_session_meta() -> None:
    meta_row = {
        "session_id": "s1",
        "started_at": datetime(2026, 1, 1),
        "duration_ms": 600_000,
        "price_meta_models": json.dumps({_MODEL: _META}),
    }
    handler = make_detail_handler(meta_row)
    tokens = {"model_name": _MODEL, **_row_tokens(), "cache_creation_tokens": 0}
    handler._repo.get_session_detail_model_costs = AsyncMock(return_value=[dict(tokens)])
    handler._repo.get_session_detail_events = AsyncMock(
        return_value=[{"timestamp": datetime(2026, 1, 1, 0, 1), "event_type": "api_request", **tokens}]
    )
    dispatch = _dispatch_row(subagent_type="Explore", offset_s=5) | {"subagent_duration_ms": 1000, "models": [tokens]}
    handler._repo.get_session_detail_dispatches = AsyncMock(return_value=[dispatch])
    expected = _usd(_META, _COUNTS)

    with _catalog():
        detail, _, _ = await handler.get_session_detail("s1", scope=DETAIL_SCOPE)

    assert detail["cost_usd"] == pytest.approx(expected, abs=_TOL)
    assert detail["cache_read_cost_usd"] == pytest.approx(10_000 * _META["cache_read"], abs=_TOL)
    assert detail["events"][0]["cost_usd"] == pytest.approx(expected, abs=_TOL)
    (explore,) = [d for d in detail["dispatches"] if d["label"] == "agent · Explore"]
    assert explore["cost_usd"] == pytest.approx(expected, abs=_TOL)


_STORED_BEFORE_THE_INGEST_CHECK = [-1, -1e-9, 10**400, 1e301, float("nan"), float("inf"), float("-inf"), True, "3e-6"]


@pytest.mark.parametrize("bad", _STORED_BEFORE_THE_INGEST_CHECK)
def test_a_stored_meta_rate_the_ingest_check_would_drop_is_missing_and_never_raises(bad) -> None:
    from codemie.service.analytics.handlers.coding_agent_pricing import _meta_rates

    rates = _meta_rates({"input": bad, "output": 1.5e-5})

    assert rates[0] is None and rates[1] == 1.5e-5


def test_a_normal_zero_and_missing_meta_rates_are_kept() -> None:
    from codemie.service.analytics.handlers.coding_agent_pricing import _meta_rates

    rates = _meta_rates({"input": 3, "output": 0, "cache_read": 3e-7})

    assert rates[:3] == (3.0, 0.0, 3e-7) and rates[3:] == (None, None)


def test_a_session_whose_meta_has_only_unusable_rates_prices_at_the_catalog() -> None:
    with _catalog():
        cost = CatalogPricer().price(_MODEL, _TOKENS, meta_models={_MODEL: {"input": 10**400, "output": -1}})
    assert cost == pytest.approx(_usd(_CAT, _COUNTS), abs=_TOL)


def test_the_python_bound_rejects_a_negative_rate_for_a_kind_the_catalog_lacks() -> None:
    from codemie.repository.cli_analytics.postgres.session_rates import meta_within_bound

    assert meta_within_bound((-1e-6, None), (None, None)) is False
    assert meta_within_bound((float("nan"), None), (None, None)) is False
    assert meta_within_bound((0.0, 1e-6), (None, None)) is True
