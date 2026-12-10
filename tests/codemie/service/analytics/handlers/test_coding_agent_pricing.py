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

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

from codemie.configs.llm_config import CostConfig

_MODULE = "codemie.service.analytics.handlers.coding_agent_pricing"


def _make_llm_model(base_name: str, cache_read_rate: float | None) -> MagicMock:
    model = MagicMock()
    model.base_name = base_name
    model.deployment_name = None
    if cache_read_rate is not None:
        model.cost = CostConfig(input=0.000003, output=0.000015, cache_read_input_token_cost=cache_read_rate)
    else:
        model.cost = None
    return model


def _patch_config(models: list) -> patch:
    return patch(f"{_MODULE}.llm_service.get_all_llm_model_info", return_value=models)


@contextmanager
def _patch_catalog(models: list, routes: dict[str, CostConfig], source: str = "litellm"):
    """The runtime catalog: its chat models, its route -> price map as LiteLLM's catalog stores it, and its source."""
    from codemie.service.llm_service.llm_service import llm_service

    with (
        _patch_config(models),
        patch.object(llm_service, "_litellm_route_costs", routes),
        patch.object(llm_service, "catalog_source", return_value=source),
    ):
        yield


class TestNormalizeModel:
    def test_passthrough_bare_id(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import normalize_model

        assert normalize_model("claude-sonnet-4-6") == "claude-sonnet-4-6"

    def test_strips_anthropic_prefix(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import normalize_model

        assert normalize_model("anthropic.claude-sonnet-4-6") == "claude-sonnet-4-6"

    def test_strips_us_anthropic_prefix(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import normalize_model

        assert normalize_model("us.anthropic.claude-opus-4-8") == "claude-opus-4-8"

    @pytest.mark.parametrize(
        ("route", "plain"),
        [
            ("bedrock/eu.anthropic.claude-sonnet-4-6", "claude-sonnet-4-6"),
            ("bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0", "claude-haiku-4-5-20251001"),
            ("bedrock/global.anthropic.claude-fable-5-1", "claude-fable-5-1"),
            ("vertex_ai/claude-sonnet-4-6", "claude-sonnet-4-6"),
            ("anthropic/anthropic.claude-sonnet-4-6", "claude-sonnet-4-6"),
            ("bedrock/anthropic.claude-sonnet-4-6", "claude-sonnet-4-6"),
            ("BEDROCK/EU.ANTHROPIC.claude-sonnet-4-6", "claude-sonnet-4-6"),
            ("bedrock/converse/us.anthropic.claude-haiku-4-5-20251001-v1:0", "claude-haiku-4-5-20251001"),
            ("bedrock/eu.anthropic.claude-haiku-5-5", "claude-haiku-5-5"),
            ("anthropic/claude-sonnet-4-6", "claude-sonnet-4-6"),
            ("vertex_ai/claude-haiku-4-5@20251001", "claude-haiku-4-5-20251001"),
            ("vertex_ai/claude-sonnet-4-5@20250929", "claude-sonnet-4-5-20250929"),
            ("claude-sonnet-4-5@2025", "claude-sonnet-4-5@2025"),
            ("vertex_ai/claude-sonnet-4-5@20250929-foo", "claude-sonnet-4-5@20250929-foo"),
        ],
    )
    def test_strips_litellm_route_prefixes(self, route, plain):
        from codemie.service.analytics.handlers.coding_agent_pricing import normalize_model

        assert normalize_model(route) == plain

    @pytest.mark.parametrize(
        ("raw", "plain"),
        [
            ("bedrock/eu.anthropic.claude-opus-4-6-v1", "claude-opus-4-6"),
            ("bedrock/us.anthropic.claude-opus-4-6-v1", "claude-opus-4-6"),
            ("anthropic.claude-opus-4-6-v1", "claude-opus-4-6"),
            ("us.anthropic.claude-opus-4-6-v1", "claude-opus-4-6"),
            ("claude-3-5-sonnet-v2", "claude-3-5-sonnet-v2"),
            ("claude-opus-router-v1", "claude-opus-router-v1"),
            ("qwen.qwen3-coder-30b-a3b-v1", "qwen.qwen3-coder-30b-a3b-v1"),
            ("anthropic.claude-3-5-sonnet-20241022-v2:0", "claude-3-5-sonnet-20241022"),
            ("anthropic.claude-v2", "claude-v2"),
            ("anthropic.claude-opus-4-6-v2", "claude-opus-4-6-v2"),
            ("bedrock/eu.anthropic.claude-opus-4-6-v2", "claude-opus-4-6-v2"),
        ],
    )
    def test_drops_the_bedrock_version_of_a_claude_id_only(self, raw, plain):
        from codemie.service.analytics.handlers.coding_agent_pricing import normalize_model

        assert normalize_model(raw) == plain


class TestNormalizeBedrockForms:
    @pytest.mark.parametrize(
        "raw",
        [
            "anthropic.claude-haiku-4-5-20251001-v1:0",
            "converse/global.anthropic.claude-haiku-4-5-20251001-v1:0",
            "converse/us.anthropic.claude-haiku-4-5-20251001-v1:0",
            "converse/eu.anthropic.claude-haiku-4-5-20251001-v1:0",
            "bedrock/invoke/us-gov-west-1.anthropic.claude-haiku-4-5-20251001-v1:0",
        ],
    )
    def test_ticket_ids_reduce_to_catalog_id(self, raw):
        from codemie.service.analytics.handlers.coding_agent_pricing import normalize_model

        assert normalize_model(raw) == "claude-haiku-4-5-20251001"

    def test_canonical_and_dated_ids_unchanged(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import normalize_model

        for m in ("claude-haiku-4-5-20251001", "claude-sonnet-5-5", "claude-4-5-haiku", ""):
            assert normalize_model(m) == m


def _alias_model(base: str, deployment: str | None, inp: float, out: float) -> MagicMock:
    model = MagicMock()
    model.base_name = base
    model.deployment_name = deployment
    model.cost = CostConfig(input=inp, output=out, cache_read_input_token_cost=inp / 10)
    return model


class TestBedrockAliasPricing:
    _BEDROCK_IDS = (
        "anthropic.claude-haiku-4-5-20251001-v1:0",
        "converse/global.anthropic.claude-haiku-4-5-20251001-v1:0",
        "converse/us.anthropic.claude-haiku-4-5-20251001-v1:0",
        "converse/eu.anthropic.claude-haiku-4-5-20251001-v1:0",
    )

    @pytest.mark.parametrize("raw", _BEDROCK_IDS)
    def test_ticket_ids_price_at_catalog_rates(self, raw):
        from codemie.service.analytics.handlers.coding_agent_pricing import CatalogPricer, TokenCounts

        with _patch_config([_alias_model("claude-haiku-4-5-20251001", None, 1e-6, 5e-6)]):
            pricer = CatalogPricer()
            assert pricer.price(raw, TokenCounts(input=796, output=23)) == pytest.approx(0.000911, abs=1e-12)
            assert pricer.unpriced == []

    def test_raw_deployment_name_matches_exactly(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import lookup_cost_config

        deployment = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
        haiku = _alias_model("claude-4-5-haiku", deployment, 1e-6, 5e-6)
        with _patch_config([haiku]):
            assert lookup_cost_config(deployment) is haiku.cost
            assert lookup_cost_config("converse/us.anthropic.claude-haiku-4-5-20251001-v1:0") is haiku.cost

    def test_exact_match_wins_over_alias(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import lookup_cost_config

        exact = _alias_model("claude-haiku-4-5-20251001", None, 1e-6, 5e-6)
        other = _alias_model("other", "anthropic.claude-haiku-4-5-20251001-v1:0", 9e-6, 9e-6)
        with _patch_config([other, exact]):
            assert lookup_cost_config("claude-haiku-4-5-20251001") is exact.cost

    def test_date_and_version_distinctions_are_kept(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import lookup_cost_config

        with _patch_config([_alias_model("claude-haiku-4-5-20251001", None, 1e-6, 5e-6)]):
            assert lookup_cost_config("anthropic.claude-haiku-4-5-20260101-v1:0") is None
            assert lookup_cost_config("anthropic.claude-haiku-4-5-v1:0") is None

    def test_a_dial_alias_prices_at_its_own_catalog_entry_and_is_unpriced_without_one(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import lookup_cost_config

        plain = _alias_model("claude-sonnet-4-6", None, 3.3e-06, 1.65e-05)
        dial = _alias_model("claude-sonnet-4-6-dial", None, 3.0e-06, 1.5e-05)
        with _patch_config([plain, dial]):
            assert lookup_cost_config("claude-sonnet-4-6-dial").input == 3.0e-06
        with _patch_config([plain]):
            assert lookup_cost_config("claude-sonnet-4-6-dial") is None

    @pytest.mark.parametrize(
        "raw",
        [
            "us.anthropic.claude-haiku-4-5-20251001-v1:0",
            "converse/us.anthropic.claude-haiku-4-5-20251001-v1:0",
            "bedrock/converse/us.anthropic.claude-haiku-4-5-20251001-v1:0",
            "invoke/us.anthropic.claude-haiku-4-5-20251001-v1:0",
        ],
    )
    def test_routing_wrapper_keeps_the_exact_deployment_price(self, raw):
        from codemie.service.analytics.handlers.coding_agent_pricing import lookup_cost_config

        canonical = _alias_model("claude-haiku-4-5-20251001", None, 1e-6, 5e-6)
        us = _alias_model("claude-4-5-haiku", "us.anthropic.claude-haiku-4-5-20251001-v1:0", 1.1e-6, 5.5e-6)
        with _patch_config([canonical, us]):
            assert lookup_cost_config(raw) is us.cost

    @pytest.mark.parametrize(
        "raw", ["us.anthropic.claude-haiku-4-5-20251001-v1:0", "converse/us.anthropic.claude-haiku-4-5-20251001-v1:0"]
    )
    def test_deployment_without_tariff_does_not_fall_back_to_another_entry(self, raw):
        from codemie.service.analytics.handlers.coding_agent_pricing import (
            CatalogPricer,
            TokenCounts,
            lookup_cost_config,
        )

        canonical = _alias_model("claude-haiku-4-5-20251001", None, 1e-6, 5e-6)
        us = _alias_model("claude-4-5-haiku", "us.anthropic.claude-haiku-4-5-20251001-v1:0", 1.1e-6, 5.5e-6)
        us.cost = None
        with _patch_config([canonical, us]):
            assert lookup_cost_config(raw) is None
            pricer = CatalogPricer()
            assert pricer.price(raw, TokenCounts(input=10)) == 0.0
            assert pricer.unpriced == [raw]

    def test_deployment_with_partial_rates_prices_the_missing_kind_at_input_and_is_partial(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import CatalogPricer, TokenCounts

        raw = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
        canonical = _alias_model("claude-haiku-4-5-20251001", None, 1e-6, 5e-6)
        us = _alias_model("claude-4-5-haiku", raw, 1.1e-6, 5.5e-6)
        us.cost = CostConfig(input=1.1e-6, output=5.5e-6)
        with _patch_config([canonical, us]):
            pricer = CatalogPricer()
            assert pricer.price(raw, TokenCounts(input=10, cache_read=1000)) == pytest.approx(1010 * 1.1e-6)
            assert pricer.unpriced == [raw]

    def test_same_deployment_uses_its_priced_duplicate_when_another_has_no_tariff(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import lookup_cost_config

        raw = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
        a = _alias_model("a", raw, 1e-6, 5e-6)
        b = _alias_model("b", raw, 1e-6, 5e-6)
        c = _alias_model("c", raw, 1e-6, 5e-6)
        c.cost = None
        with _patch_config([a, b]):
            assert lookup_cost_config(raw) == a.cost
        with _patch_config([a, b, c]):
            assert lookup_cost_config(raw) == a.cost

    @pytest.mark.parametrize("missing_first", [True, False])
    def test_shared_canonical_base_name_skips_missing_tariffs(self, missing_first):
        from codemie.service.analytics.handlers.coding_agent_pricing import lookup_cost_config

        name = "claude-haiku-4-5-20251001"
        priced = _alias_model(name, "haiku-primary", 1e-6, 5e-6)
        missing = _alias_model(name, "haiku-without-price", 2e-6, 10e-6)
        missing.cost = None
        models = [missing, priced] if missing_first else [priced, missing]
        with _patch_config(models):
            assert lookup_cost_config(name) is priced.cost

    def test_shared_canonical_base_name_keeps_first_priced_catalog_entry_and_logs_the_tier(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import lookup_cost_config

        name = "claude-haiku-4-5-20251001"
        first = _alias_model(name, "haiku-primary", 1e-6, 5e-6)
        second = _alias_model(name, "haiku-secondary", 2e-6, 10e-6)
        with _patch_config([first, second]), patch(f"{_MODULE}.logger.warning") as warning:
            assert lookup_cost_config(name) is first.cost
        assert warning.call_args.args[1:] == (name, "raw", "base_name")

    def test_exact_deployment_wins_over_a_shared_base_name_regardless_of_catalog_order(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import lookup_cost_config

        name = "claude-haiku-4-5-20251001"
        shared_base = _alias_model(name, "haiku-other", 2e-6, 10e-6)
        deployment = _alias_model("haiku-exact", name, 1e-6, 5e-6)
        with _patch_config([shared_base, deployment]):
            assert lookup_cost_config(name) is deployment.cost

    def test_conflicting_exact_deployment_tariffs_are_unpriced_and_log_the_tier(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import lookup_cost_config

        raw = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
        first = _alias_model("haiku-one", raw, 1e-6, 5e-6)
        second = _alias_model("haiku-two", raw, 2e-6, 10e-6)
        with _patch_config([first, second]), patch(f"{_MODULE}.logger.warning") as warning:
            assert lookup_cost_config("converse/" + raw) is None
        assert warning.call_args.args[1:] == ("converse/" + raw, "unwrapped", "deployment_name")

    def test_historical_session_cache_read_cost_matches_the_ticket(self):
        """Ticket trace f61ea7aa: 80,579 Haiku (Bedrock id) at 1e-7 + 212,878 Opus at 5.5e-7 = 0.1251408."""
        from codemie.service.analytics.handlers.session_money import price_session_models

        haiku = _alias_model("claude-haiku-4-5-20251001", None, 1e-6, 5e-6)
        haiku.cost = CostConfig(input=1e-6, output=5e-6, cache_read_input_token_cost=1e-7)
        opus = _alias_model("claude-opus-5", None, 5e-6, 25e-6)
        opus.cost = CostConfig(input=5e-6, output=25e-6, cache_read_input_token_cost=5.5e-7)
        rows = [
            {
                "session_id": "f61ea7aa",
                "model_name": "anthropic.claude-haiku-4-5-20251001-v1:0",
                "cache_read_tokens": 80_579,
            },
            {"session_id": "f61ea7aa", "model_name": "claude-opus-5", "cache_read_tokens": 212_878},
        ]
        with _patch_config([haiku, opus]):
            money = price_session_models(rows)
        assert money.cache_read == pytest.approx(0.1251408, abs=1e-12)
        assert money.cache_read_by_session["f61ea7aa"] == pytest.approx(0.1251408, abs=1e-12)
        assert money.pricer.unpriced == []

    def test_ambiguous_aliases_with_different_prices_yield_none(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import lookup_cost_config

        a = _alias_model("a", "us.anthropic.claude-haiku-4-5-20251001-v1:0", 1e-6, 5e-6)
        b = _alias_model("b", "eu.anthropic.claude-haiku-4-5-20251001-v1:0", 2e-6, 5e-6)
        with _patch_config([a, b]), patch(f"{_MODULE}.logger.warning") as warning:
            assert lookup_cost_config("converse/global.anthropic.claude-haiku-4-5-20251001-v1:0") is None
        assert "normalized_alias" in warning.call_args.args[0]

    @pytest.mark.parametrize(
        ("route", "name", "route_rates", "plain_rates"),
        [
            ("bedrock/eu.anthropic.claude-opus-4-8", "claude-opus-4-8", (5.5e-06, 2.75e-05), (5.0e-06, 2.5e-05)),
            ("bedrock/eu.anthropic.claude-haiku-5-5", "claude-haiku-5-5", (1.1e-07, 5.5e-07), (1.0e-07, 5.0e-07)),
        ],
    )
    def test_a_route_in_the_route_map_prices_at_its_own_deployment_price(self, route, name, route_rates, plain_rates):
        from codemie.service.analytics.handlers.coding_agent_pricing import lookup_cost_config

        plain = _alias_model(name, None, *plain_rates)
        routes = {route: CostConfig(input=route_rates[0], output=route_rates[1])}
        with _patch_catalog([plain], routes), patch(f"{_MODULE}.logger.debug") as debug:
            assert lookup_cost_config(route).input == route_rates[0]
            assert lookup_cost_config(name).input == plain_rates[0]
        debug.assert_not_called()

    def test_a_zero_rate_route_prices_at_its_plain_name(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import lookup_cost_config

        plain = _alias_model("claude-opus-4-8", None, 5.0e-06, 2.5e-05)
        routes = {"bedrock/eu.anthropic.claude-opus-4-8": CostConfig(input=0.0, output=0.0)}
        with _patch_catalog([plain], routes), patch(f"{_MODULE}.logger.debug") as debug:
            assert lookup_cost_config("bedrock/eu.anthropic.claude-opus-4-8").input == 5.0e-06
        debug.assert_called_once_with(
            "cli_analytics: route %s has no usable rate in the route map, priced by its plain name",
            "bedrock/eu.anthropic.claude-opus-4-8",
        )

    def test_a_route_outside_the_route_map_prices_at_its_plain_name(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import lookup_cost_config

        plain = _alias_model("claude-sonnet-4-6", None, 3.3e-06, 1.65e-05)
        dated = _alias_model("claude-haiku-4-5-20251001", None, 1.0e-06, 5.0e-06)
        routes = {"bedrock/eu.anthropic.claude-sonnet-4-6": CostConfig(input=9e-06, output=9e-06)}
        with _patch_catalog([plain, dated], routes):
            assert lookup_cost_config("anthropic/anthropic.claude-sonnet-4-6").input == 3.3e-06
            assert lookup_cost_config("vertex_ai/claude-haiku-4-5@20251001").input == 1.0e-06

    def test_with_the_yaml_catalog_a_route_prices_at_its_plain_name(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import lookup_cost_config

        plain = _alias_model("claude-opus-4-8", None, 5.0e-06, 2.5e-05)
        routes = {"bedrock/eu.anthropic.claude-opus-4-8": CostConfig(input=5.5e-06, output=2.75e-05)}
        with _patch_catalog([plain], routes, source="yaml"):
            assert lookup_cost_config("bedrock/eu.anthropic.claude-opus-4-8").input == 5.0e-06

    def test_an_undated_name_takes_the_one_tariff_of_its_dated_and_vertex_entries(self):
        # EPMCDME-16928: no `claude-opus-4-6` entry; its dated and -vertex entries share one tariff
        from codemie.service.analytics.handlers.coding_agent_pricing import lookup_cost_config

        catalog = [
            _alias_model("claude-opus-4-6-20260205", None, 5.0e-06, 2.5e-05),
            _alias_model("claude-opus-4-6-vertex", None, 5.0e-06, 2.5e-05),
            _alias_model("claude-opus-4-7", None, 6.0e-06, 3.0e-05),
            _alias_model("claude-opus-4-9-20260301", None, 1.0e-06, 5.0e-06),
            _alias_model("claude-opus-4-9-vertex", None, 2.0e-06, 5.0e-06),
        ]
        with _patch_catalog(catalog, {}), patch(f"{_MODULE}.logger.warning") as warning:
            assert lookup_cost_config("claude-opus-4-6").input == 5.0e-06
            assert lookup_cost_config("claude-opus-4-7").input == 6.0e-06
            assert lookup_cost_config("claude-opus-4-9") is None
        assert "normalized_alias" in warning.call_args.args[0]

    def test_a_name_priced_by_alias_keeps_its_price_beside_a_vertex_sibling(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import lookup_cost_config

        alias = _alias_model("claude-x-label", "anthropic.claude-x", 1e-06, 5e-06)
        sibling = _alias_model("claude-x-vertex", None, 2e-06, 5e-06)
        with _patch_catalog([alias, sibling], {}):
            assert lookup_cost_config("claude-x").input == 1e-06

    def test_an_undated_name_with_different_tariffs_stays_unpriced(self):
        # preview's catalog: Opus 4.6 dated at 5.5e-06, -vertex at 5.0e-06
        from codemie.service.analytics.handlers.coding_agent_pricing import CatalogPricer, TokenCounts

        catalog = [
            _alias_model("claude-opus-4-6-20260205", None, 5.5e-06, 2.75e-05),
            _alias_model("claude-opus-4-6-vertex", None, 5.0e-06, 2.5e-05),
        ]
        with _patch_catalog(catalog, {}):
            pricer = CatalogPricer()
            assert pricer.price("claude-opus-4-6", TokenCounts(input=1_000)) == 0.0
            assert pricer.unpriced == ["claude-opus-4-6"]

    def test_a_bedrock_v1_route_in_the_route_map_prices_at_its_deployment_and_outside_it_as_its_model_raw(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import lookup_cost_config

        route = "bedrock/eu.anthropic.claude-opus-4-6-v1"
        catalog = [
            _alias_model("claude-opus-4-6-20260205", None, 5.5e-06, 2.75e-05),
            _alias_model("claude-opus-4-6-vertex", None, 5.0e-06, 2.5e-05),
        ]
        with _patch_catalog(catalog, {route: CostConfig(input=5.5e-06, output=2.75e-05)}):
            assert lookup_cost_config(route).input == 5.5e-06
            assert lookup_cost_config("claude-opus-4-6") is None
        with _patch_catalog(catalog, {}):
            assert lookup_cost_config(route) is None
            assert lookup_cost_config("claude-opus-4-6") is None
        one_tariff = [
            _alias_model("claude-opus-4-6-20260205", None, 5.0e-06, 2.5e-05),
            _alias_model("claude-opus-4-6-vertex", None, 5.0e-06, 2.5e-05),
        ]
        with _patch_catalog(one_tariff, {}):
            assert lookup_cost_config(route).input == 5.0e-06
            assert lookup_cost_config("claude-opus-4-6").input == 5.0e-06

    def test_the_yaml_bedrock_v1_deployment_prices_its_plain_bedrock_and_route_names(self):
        # keeps: the price `claude-opus-4-6` has on config/llms/llm-aws-config.yaml
        from codemie.service.analytics.handlers.coding_agent_pricing import lookup_cost_config

        catalog = [_alias_model("claude-opus-4-6-20260205", "us.anthropic.claude-opus-4-6-v1", 5.5e-06, 2.75e-05)]
        with _patch_catalog(catalog, {}, source="yaml"):
            for name in ("claude-opus-4-6", "anthropic.claude-opus-4-6-v1", "bedrock/us.anthropic.claude-opus-4-6-v1"):
                assert lookup_cost_config(name).input == 5.5e-06

    def test_unknown_bedrock_model_stays_unpriced(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import CatalogPricer, TokenCounts

        raw = "anthropic.claude-unknown-9-20251001-v1:0"
        with _patch_config([_alias_model("claude-haiku-4-5-20251001", None, 1e-6, 5e-6)]):
            pricer = CatalogPricer()
            assert pricer.price(raw, TokenCounts(input=10)) == 0.0
            assert pricer.unpriced == [raw]

    def test_mixed_canonical_and_raw_sessions_total_and_cache_read_agree(self):
        from codemie.service.analytics.handlers.session_money import price_session_models

        rows = [
            {
                "session_id": "s1",
                "model_name": "claude-haiku-4-5-20251001",
                "input_tokens": 10,
                "cache_read_tokens": 1000,
            },
            {"session_id": "s1", "model_name": self._BEDROCK_IDS[0], "input_tokens": 10, "cache_read_tokens": 1000},
            {"session_id": "s2", "model_name": self._BEDROCK_IDS[2], "output_tokens": 2},
        ]
        with _patch_config([_alias_model("claude-haiku-4-5-20251001", None, 1e-6, 5e-6)]):
            money = price_session_models(rows)
        assert money.by_session["s1"] == pytest.approx(2 * (10e-6 + 1000e-7))
        assert money.cache_read_by_session["s1"] == pytest.approx(2 * 1000e-7)
        assert money.by_session["s2"] == pytest.approx(10e-6)
        assert money.total == pytest.approx(money.by_session["s1"] + money.by_session["s2"])
        assert money.pricer.unpriced == []


class TestLookupCostConfig:
    def test_returns_cost_config_for_known_model(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import lookup_cost_config

        model = _make_llm_model("claude-sonnet-4-6", cache_read_rate=0.00000033)
        with _patch_config([model]):
            result = lookup_cost_config("claude-sonnet-4-6")
        assert result is not None
        assert result.cache_read_input_token_cost == 0.00000033

    def test_normalizes_bedrock_prefix_before_lookup(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import lookup_cost_config

        model = _make_llm_model("claude-sonnet-4-6", cache_read_rate=0.00000033)
        with _patch_config([model]):
            result = lookup_cost_config("us.anthropic.claude-sonnet-4-6")
        assert result is not None

    def test_resolves_dotted_claude_name_so_it_is_not_unpriced(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import lookup_cost_config

        model = _make_llm_model("claude-sonnet-4-6", cache_read_rate=0.00000033)
        with _patch_config([model]):
            config = lookup_cost_config("claude-sonnet-4.6")
        assert config is not None
        assert config.cache_read_input_token_cost == 0.00000033

    def test_catalog_id_stored_with_dots_still_resolves(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import lookup_cost_config

        model = _make_llm_model("claude-3.5-sonnet", cache_read_rate=0.0000003)
        with _patch_config([model]):
            config = lookup_cost_config("claude-3.5-sonnet")
        assert config is not None
        assert config.cache_read_input_token_cost == 0.0000003

    def test_unresolved_dotted_name_stays_unpriced(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import lookup_cost_config

        with _patch_config([]), patch("litellm.get_model_info", side_effect=Exception("unknown")):
            assert lookup_cost_config("claude-nonexistent-9.9") is None

    def test_returns_none_for_unknown_model(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import lookup_cost_config

        library_info = {"input_cost_per_token": 0.000001, "output_cost_per_token": 0.000002}
        with _patch_config([]), patch("litellm.get_model_info", return_value=library_info):
            assert lookup_cost_config("definitely-not-a-real-model-xyz-9999") is None

    def test_returns_none_when_model_has_no_cost(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import lookup_cost_config

        model = _make_llm_model("no-cost-model-xyz-9999", cache_read_rate=None)
        with _patch_config([model]):
            assert lookup_cost_config("no-cost-model-xyz-9999") is None


def _priced_model(name: str, inp, out, read, write_5m, write_1h) -> MagicMock:
    model = MagicMock()
    model.deployment_name = None
    model.base_name = name
    model.cost = CostConfig(
        input=inp,
        output=out,
        cache_read_input_token_cost=read,
        cache_creation_input_token_cost=write_5m,
        cache_creation_input_token_cost_above_1hr=write_1h,
    )
    return model


_OPUS = _priced_model("claude-opus-5-5", 4.4e-6, 22e-6, 0.22e-6, 5.5e-6, 8.8e-6)
_SONNET = _priced_model("claude-sonnet-4-6", 3.3e-6, 16.5e-6, 0.33e-6, 4.125e-6, 6.6e-6)
_HAIKU = _priced_model("claude-haiku-4-5", 1.0e-6, 5.0e-6, 0.10e-6, 1.25e-6, 2.0e-6)
_NO_1H = _priced_model("no-1h-model", 1.0e-6, 5.0e-6, 0.10e-6, 1.25e-6, None)


class TestCatalogPricer:
    @pytest.mark.parametrize(
        ("model", "counts", "expected"),
        [
            (
                "claude-opus-5-5",
                {
                    "input": 374,
                    "output": 66_483,
                    "cache_read": 40_356_538,
                    "cache_creation": 1_888_908,
                    "cache_1h": 1_888_908,
                },
                26.96510036,
            ),
            ("claude-opus-5-5", {"cache_read": 40_356_538}, 8.87843836),
            (
                "claude-sonnet-4-6",
                {"input": 6, "output": 708, "cache_read": 107_215, "cache_creation": 41_644, "cache_1h": 41_644},
                0.32193315,
            ),
            (
                "claude-haiku-4-5",
                {"input": 10, "output": 100, "cache_read": 68_589, "cache_creation": 1_000, "cache_5m": 1_000},
                0.0086189,
            ),
            ("claude-haiku-4-5", {"cache_creation": 1_000}, 0.00125),
            ("claude-haiku-4-5", {"cache_creation": 1_000, "cache_1h": 400}, 0.00155),
            ("claude-haiku-4-5", {"cache_creation": 1_000, "cache_5m": 1_000, "cache_1h": 1_000}, 0.002),
            ("claude-haiku-4-5", {"cache_creation": 0, "cache_5m": 300, "cache_1h": 700}, 0.0),
        ],
    )
    def test_prices_at_catalog(self, model, counts, expected):
        from codemie.service.analytics.handlers.coding_agent_pricing import CatalogPricer, TokenCounts

        with _patch_config([_OPUS, _SONNET, _HAIKU]):
            pricer = CatalogPricer()
            assert pricer.price(model, TokenCounts(**counts)) == pytest.approx(expected, abs=1e-12)
            assert pricer.unpriced == []

    def test_missing_1h_price_marks_unpriced_only_when_1h_tokens_used(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import CatalogPricer, TokenCounts

        with _patch_config([_NO_1H]):
            pricer = CatalogPricer()
            assert pricer.price("no-1h-model", TokenCounts(input=10, cache_creation=1_000)) == pytest.approx(0.00126)
            assert pricer.unpriced == []
            # the missing 1h rate falls back to the cache_write rate: priced, but partial
            assert pricer.price("no-1h-model", TokenCounts(cache_creation=100, cache_1h=100)) == pytest.approx(0.000125)
            assert pricer.unpriced == ["no-1h-model"]

    def test_empty_and_unknown_models_are_unpriced(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import CatalogPricer, TokenCounts

        with _patch_config([_OPUS]):
            pricer = CatalogPricer()
            assert pricer.price("", TokenCounts(output=5)) == 0.0
            assert pricer.unpriced == [""]
            assert pricer.price("unknown-model", TokenCounts(input=5)) == 0.0
            assert pricer.price("unknown-model", TokenCounts(input=5)) == 0.0
            assert pricer.unpriced == ["", "unknown-model"]

    def test_unknown_model_without_tokens_is_not_unpriced(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import CatalogPricer, TokenCounts

        with _patch_config([]):
            pricer = CatalogPricer()
            assert pricer.price("unknown-model", TokenCounts()) == 0.0
            assert pricer.unpriced == []

    def test_resolves_each_distinct_model_once(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import CatalogPricer, TokenCounts

        with _patch_config([_OPUS]):
            pricer = CatalogPricer()
            assert pricer.price("claude-opus-5-5", TokenCounts(input=1_000)) == pytest.approx(0.0044)
            assert pricer.price("claude-sonnet-4-6", TokenCounts(input=1_000)) == 0.0
        with _patch_config([_SONNET]):
            assert pricer.price("claude-opus-5-5", TokenCounts(input=1_000)) == pytest.approx(0.0044)
            assert pricer.price("claude-sonnet-4-6", TokenCounts(input=1_000)) == 0.0
        assert pricer.unpriced == ["claude-sonnet-4-6"]

    def test_exposes_catalog_source(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import CatalogPricer

        with patch(f"{_MODULE}.llm_service.catalog_source", return_value="litellm"):
            assert CatalogPricer().catalog_source == "litellm"


_PARTIAL = _priced_model("partial-model", 1.0e-6, 5.0e-6, None, None, None)

# Shared token/rate case table (also drives the SQL cost key twin): (model, counts, expected cost, unpriced).
# Kinds in order: input, output, cache_read, cache_write (5m + unsplit), cache_write_1h.
PRICING_CASES = [
    pytest.param("claude-haiku-4-5", {"input": 10, "output": 100}, 0.00051, False, id="plain"),
    pytest.param("claude-haiku-4-5", {"cache_creation": 1_000}, 0.00125, False, id="unsplit-cache"),
    pytest.param(
        "claude-haiku-4-5", {"cache_creation": 1_000, "cache_5m": 600, "cache_1h": 400}, 0.00155, False, id="split"
    ),
    pytest.param(
        "claude-haiku-4-5",
        {"cache_creation": 1_000, "cache_5m": 1_000, "cache_1h": 1_000},
        0.002,
        False,
        id="split-clamped-to-creation",
    ),
    pytest.param(
        "claude-haiku-4-5",
        {"cache_creation": 0, "cache_5m": 300, "cache_1h": 700},
        0.0,
        False,
        id="split-without-write",
    ),
    pytest.param("claude-haiku-4-5", {"input": -5, "output": 0}, 0.0, False, id="negative-and-zero-sums"),
    pytest.param("no-1h-model", {"cache_creation": 100, "cache_1h": 100}, 0.000125, True, id="missing-1h-rate-used"),
    pytest.param("no-1h-model", {"input": 10, "cache_creation": 1_000}, 0.00126, False, id="missing-1h-rate-unused"),
    pytest.param("partial-model", {"input": 10, "cache_read": 10}, 0.00002, True, id="missing-cache-read-rate-used"),
    pytest.param("partial-model", {"input": 10, "output": 2}, 0.00002, False, id="missing-rates-unused"),
    pytest.param("unknown-model", {"input": 5}, 0.0, True, id="uncatalogued-with-tokens"),
    pytest.param("unknown-model", {"input": 0, "cache_5m": 300}, 0.0, False, id="uncatalogued-zero-tokens"),
    # a negative sum is not usage: no kind is used, so the model is not unpriced (the SQL flags are tokens > 0)
    pytest.param("unknown-negative-model", {"input": -5, "output": 0}, 0.0, False, id="uncatalogued-negative-sums"),
    pytest.param(
        "unknown-negative-model", {"cache_creation": -100}, 0.0, False, id="uncatalogued-negative-cache-write"
    ),
    pytest.param("unknown-mixed-model", {"input": -5, "output": 7}, 0.0, True, id="uncatalogued-negative-and-positive"),
    # LiteLLM routes outside the route map price at their plain name
    pytest.param(
        "bedrock/eu.anthropic.claude-haiku-4-5", {"input": 10, "output": 100}, 0.00051, False, id="route-bedrock"
    ),
    pytest.param("vertex_ai/claude-haiku-4-5", {"input": 10, "output": 100}, 0.00051, False, id="route-vertex"),
    pytest.param("anthropic/anthropic.claude-haiku-4-5", {"input": 10}, 0.00001, False, id="route-anthropic"),
]


class TestFallbackChain:
    """The shared rate chain (EPMCDME-17196): a missing 1h rate falls back to the cache_write rate, then to input; a
    missing cache_write or cache_read rate to input. Tokens a fallback priced are priced, the model stays partial."""

    def _price(self, model: str, **counts) -> tuple[float, bool, bool]:
        from codemie.service.analytics.handlers.coding_agent_pricing import CatalogPricer, TokenCounts

        with _patch_config([_NO_1H, _PARTIAL]):
            pricer = CatalogPricer()
            cost, missing = pricer.price_flagged(model, TokenCounts(**counts))
            return cost, missing, pricer.prices_some_usage(model, TokenCounts(**counts))

    def test_a_missing_1h_rate_prices_1h_tokens_at_the_cache_write_rate(self):
        cost, missing, priced = self._price("no-1h-model", cache_creation=1_000, cache_1h=1_000)

        assert cost == pytest.approx(1_000 * 1.25e-6, abs=1e-15)
        assert (missing, priced) == (True, True)

    def test_a_missing_cache_read_rate_prices_reads_at_input(self):
        cost, missing, priced = self._price("partial-model", cache_read=1_000)

        assert cost == pytest.approx(1_000 * 1.0e-6, abs=1e-15)
        assert (missing, priced) == (True, True)

    def test_missing_cache_write_and_1h_rates_price_writes_at_input(self):
        cost, missing, _ = self._price("partial-model", cache_creation=1_000, cache_5m=400, cache_1h=600)

        assert cost == pytest.approx(1_000 * 1.0e-6, abs=1e-15)
        assert missing is True

    def test_unused_kinds_without_a_rate_leave_the_row_priced(self):
        cost, missing, _ = self._price("no-1h-model", input=10, cache_creation=1_000)

        assert cost == pytest.approx(0.00126, abs=1e-15)
        assert missing is False


class TestUnpricedFromFlags:
    @pytest.mark.parametrize(("model", "counts", "expected", "unpriced"), PRICING_CASES)
    def test_flags_record_what_price_records(self, model, counts, expected, unpriced):
        from codemie.service.analytics.handlers.coding_agent_pricing import (
            CatalogPricer,
            TokenCounts,
            kind_tokens,
        )

        tc = TokenCounts(**counts)
        with _patch_config([_HAIKU, _NO_1H, _PARTIAL]):
            priced = CatalogPricer()
            assert priced.price(model, tc) == pytest.approx(expected, abs=1e-12)
            assert (priced.unpriced == [model]) is unpriced

            flagged = CatalogPricer()
            flagged.record_unpriced_from_flags([(model, tuple(t > 0 for t in kind_tokens(tc)))])
            assert flagged.unpriced == priced.unpriced

    @pytest.mark.parametrize(
        ("model", "counts", "meta", "unpriced_at_meta"),
        [
            # priced only by the meta (the catalog lacks the model): a candidate, settled as priced
            ("meta-only", {"input": 10, "output": 5}, {"meta-only": {"input": 1e-6, "output": 2e-6}}, False),
            # the meta is outside the AR-2 bound: an uncatalogued model has no anchor and a rate above the ceiling is
            # refused (falls back to the catalog: unpriced); a catalogued one stays priced at the catalog
            ("meta-only", {"input": 10}, {"meta-only": {"input": 0.5}}, True),
            ("claude-haiku-4-5", {"input": 10}, {"claude-haiku-4-5": {"input": 2e-5}}, False),
            # the catalog lacks a used kind's rate and the meta supplies it
            (
                "partial-model",
                {"input": 10, "cache_read": 100},
                {"partial-model": {"input": 1e-6, "cache_read": 1e-7}},
                False,
            ),
            # the meta lacks that rate as well: unpriced as at the catalog
            ("partial-model", {"input": 10, "cache_read": 100}, {"partial-model": {"input": 1e-6}}, True),
            # the meta has no usable rate: the catalog decides
            ("partial-model", {"input": 10, "cache_read": 100}, {"partial-model": {"input": "x", "output": -1}}, True),
            ("meta-only", {"input": 10}, {"meta-only": {"input": "x"}}, True),
            # an unused kind (0 tokens) never counts
            ("partial-model", {"input": 10}, {"partial-model": {"input": 1e-6}}, False),
        ],
    )
    def test_flags_are_the_catalog_candidates_of_what_the_meta_settles(self, model, counts, meta, unpriced_at_meta):
        """`unpriced_from_flags` judges at the catalog (the flags carry no session): it lists every model a session's
        meta leaves unpriced (the candidates), and the extra ones are exactly those the meta prices. The SQL settle
        (`priced_groups`) makes the cut, with `price_flagged(.., meta_models)` as its Python twin."""
        from codemie.service.analytics.handlers.coding_agent_pricing import CatalogPricer, TokenCounts, kind_tokens

        tc = TokenCounts(**counts)
        flags = [(model, tuple(t > 0 for t in kind_tokens(tc)))]
        with _patch_config([_HAIKU, _NO_1H, _PARTIAL]):
            at_catalog = CatalogPricer()
            at_catalog.price(model, tc)
            candidates = CatalogPricer().unpriced_from_flags(flags)
            assert candidates == at_catalog.unpriced  # the catalog verdict, as without a meta

            at_meta = CatalogPricer()
            _, missing = at_meta.price_flagged(model, tc, meta)
            assert missing is unpriced_at_meta
            assert set(at_meta.unpriced) <= set(candidates)  # never a model the candidates lack

    def test_flags_without_any_used_kind_record_nothing(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import CatalogPricer

        with _patch_config([]):
            pricer = CatalogPricer()
            pricer.record_unpriced_from_flags([("unknown-model", (False,) * 5)])
            assert pricer.unpriced == []


class TestModelRatesFor:
    def test_builds_rates_through_catalog(self):
        from codemie.repository.cli_analytics.ports import ModelRates
        from codemie.service.analytics.handlers.coding_agent_pricing import model_rates_for

        with _patch_config([_NO_1H]):
            assert model_rates_for("no-1h-model") == ModelRates(
                model="no-1h-model",
                input=1.0e-6,
                output=5.0e-6,
                cache_read=0.10e-6,
                cache_write=1.25e-6,
                cache_write_1h=None,
            )

    def test_uncatalogued_model_has_no_rates(self):
        from codemie.repository.cli_analytics.ports import ModelRates
        from codemie.service.analytics.handlers.coding_agent_pricing import model_rates_for

        with _patch_config([]):
            assert model_rates_for("unknown-model") == ModelRates(model="unknown-model")


class TestZeroRateEntry:
    """A zero-rate catalog entry is no price, not a free model: it is treated exactly like a missing entry."""

    _MODEL = "gpt-5.5-2026-04-24"

    def _entry(self, **rates) -> MagicMock:
        model = MagicMock()
        model.deployment_name = None
        model.base_name = self._MODEL
        model.cost = CostConfig(**rates)
        return model

    @pytest.mark.parametrize("cache_read_rate", [0.0, None])
    def test_zero_rate_entry_is_unpriced(self, cache_read_rate):
        from codemie.service.analytics.handlers.coding_agent_pricing import CatalogPricer, TokenCounts

        entry = self._entry(input=0.0, output=0.0, cache_read_input_token_cost=cache_read_rate)
        with _patch_config([entry]):
            pricer = CatalogPricer()
            assert pricer.price(self._MODEL, TokenCounts(cache_read=40_110)) == 0.0
            assert pricer.unpriced == [self._MODEL]
            assert pricer.is_priced(self._MODEL) is False

    @pytest.mark.parametrize("cache_read_rate", [0.0, None])
    def test_model_rates_for_a_zero_rate_entry_has_no_rates(self, cache_read_rate):
        """The request-time cost sort and the stored keys both resolve rates through `model_rates_for`."""
        from codemie.repository.cli_analytics.ports import ModelRates
        from codemie.service.analytics.handlers.coding_agent_pricing import model_rates_for

        entry = self._entry(input=0.0, output=0.0, cache_read_input_token_cost=cache_read_rate)
        with _patch_config([entry]):
            assert model_rates_for(self._MODEL) == ModelRates(model=self._MODEL)

    def test_model_rates_for_a_positive_cache_read_rate_alone_keeps_the_rates(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import model_rates_for

        entry = self._entry(input=0.0, output=0.0, cache_read_input_token_cost=1e-08)
        with _patch_config([entry]):
            rates = model_rates_for(self._MODEL)

        assert rates.model == self._MODEL
        assert rates.cache_read == pytest.approx(1e-08)

    def test_positive_cache_read_rate_alone_is_priced(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import CatalogPricer, TokenCounts

        entry = self._entry(input=0.0, output=0.0, cache_read_input_token_cost=1e-08)
        with _patch_config([entry]):
            pricer = CatalogPricer()
            assert pricer.price(self._MODEL, TokenCounts(cache_read=40_110)) == pytest.approx(40_110 * 1e-08)
            assert pricer.unpriced == []
            assert pricer.is_priced(self._MODEL) is True

    def test_positive_output_rate_is_priced(self):
        from codemie.service.analytics.handlers.coding_agent_pricing import CatalogPricer, TokenCounts

        entry = self._entry(input=0.0, output=1e-06)
        with _patch_config([entry]):
            pricer = CatalogPricer()
            assert pricer.price(self._MODEL, TokenCounts(output=1_000)) == pytest.approx(0.001)
            assert pricer.unpriced == []
            assert pricer.is_priced(self._MODEL) is True


class TestCatalogRateFingerprint:
    _ROUTE = "bedrock/eu.anthropic.claude-opus-4-6"

    def _version(self, routes: dict[str, CostConfig], source: str = "litellm") -> str:
        from codemie.repository.cli_analytics.postgres.rates_version import rates_version
        from codemie.service.analytics.handlers.coding_agent_pricing import catalog_rate_fingerprint

        with _patch_catalog([_make_llm_model("claude-opus-4-6", 1e-07)], routes, source):
            return rates_version(catalog_rate_fingerprint())

    def test_a_route_price_change_changes_the_version(self):
        before = self._version({self._ROUTE: CostConfig(input=1e-05, output=5e-05)})
        after = self._version({self._ROUTE: CostConfig(input=2e-05, output=5e-05)})

        assert before != after

    def test_a_new_route_changes_the_version(self):
        assert self._version({}) != self._version({self._ROUTE: CostConfig(input=1e-05, output=5e-05)})

    def test_equal_route_maps_give_equal_versions(self):
        routes = {self._ROUTE: CostConfig(input=1e-05, output=5e-05)}

        assert self._version(routes) == self._version(dict(routes))

    def test_routes_of_a_yaml_catalog_are_not_part_of_the_version(self):
        routes = {self._ROUTE: CostConfig(input=1e-05, output=5e-05)}

        assert self._version(routes, source="yaml") == self._version({}, source="yaml")

    def test_an_empty_catalog_stays_the_empty_rate_set_whatever_the_routes_hold(self):
        from codemie.repository.cli_analytics.postgres.rates_version import EMPTY_RATES_VERSION, rates_version
        from codemie.service.analytics.handlers.coding_agent_pricing import catalog_rate_fingerprint

        with _patch_catalog([], {self._ROUTE: CostConfig(input=1e-05, output=5e-05)}):
            assert rates_version(catalog_rate_fingerprint()) == EMPTY_RATES_VERSION

    def test_the_pricing_logic_version_changes_the_version(self):
        from codemie.service.analytics.handlers import coding_agent_pricing

        before = self._version({})
        with patch.object(
            coding_agent_pricing, "PRICING_LOGIC_VERSION", coding_agent_pricing.PRICING_LOGIC_VERSION + 1
        ):
            after = self._version({})

        assert before != after
