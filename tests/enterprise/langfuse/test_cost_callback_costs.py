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

from unittest.mock import patch

import pytest

from codemie.configs.llm_config import CostConfig
from codemie.enterprise.langfuse import cost_callback as cc
from codemie.enterprise.langfuse.cost_callback import (
    cache_hit_cost_details,
    direct_cost_details,
    litellm_header_cost_details,
    litellm_stream_cost_details,
)


@pytest.fixture(autouse=True)
def _clear_warned():
    cc._warned.clear()
    yield
    cc._warned.clear()


def test_headers_forward_components_and_exact_total():
    headers = {
        "x-litellm-response-cost": "0.5",
        "x-litellm-response-cost-input": "0.1",
        "x-litellm-response-cost-output": "0.2",
        "x-litellm-response-cost-cache-read": "0.01",
        "x-litellm-response-cost-cache-creation": "0.02",
        "x-litellm-response-cost-reasoning": "0.05",
        "x-litellm-response-cost-tool-usage": "0.04",
        "x-litellm-response-cost-original": "0.9",
        "x-litellm-response-cost-discount-amount": "0.1",
        "x-litellm-response-cost-margin-amount": "0.05",
        "x-litellm-response-cost-margin-percent": "5",
    }
    result = litellm_header_cost_details(headers)
    assert set(result) == {
        "total",
        "input",
        "output",
        "input_cache_read",
        "input_cache_creation",
        "output_reasoning",
        "tool_usage",
    }
    assert result["total"] == 0.5
    # LiteLLM's input header is the whole prompt cost; Langfuse keys are disjoint, so input excludes the cache lines.
    assert result["input"] == pytest.approx(0.07)
    # LiteLLM's output header includes reasoning; Langfuse keys are disjoint, so output excludes it.
    assert result["output"] == pytest.approx(0.15)
    assert result["output_reasoning"] == 0.05
    assert result["input_cache_read"] == 0.01
    assert result["input_cache_creation"] == 0.02
    assert result["tool_usage"] == 0.04


def test_headers_output_minus_reasoning_clamped_at_zero():
    headers = {
        "x-litellm-response-cost": "0.5",
        "x-litellm-response-cost-output": "0.01",
        "x-litellm-response-cost-reasoning": "0.05",
    }
    result = litellm_header_cost_details(headers)
    assert result["output"] == 0.0
    assert result["output_reasoning"] == 0.05


def test_headers_input_minus_cache_lines_clamped_at_zero():
    headers = {
        "x-litellm-response-cost": "0.5",
        "x-litellm-response-cost-input": "0.01",
        "x-litellm-response-cost-cache-read": "0.02",
        "x-litellm-response-cost-cache-creation": "0.03",
    }
    result = litellm_header_cost_details(headers)
    assert result["input"] == 0.0
    assert result["input_cache_read"] == 0.02 and result["input_cache_creation"] == 0.03


def test_headers_input_without_cache_lines_left_alone():
    result = litellm_header_cost_details(
        {
            "x-litellm-response-cost": "0.5",
            "x-litellm-response-cost-input": "0.1",
            "x-litellm-response-cost-cache-read": "0.04",
        }
    )
    assert result["input"] == pytest.approx(0.06)


def test_headers_reasoning_without_output_left_alone():
    result = litellm_header_cost_details(
        {"x-litellm-response-cost": "0.5", "x-litellm-response-cost-reasoning": "0.05"}
    )
    assert result == {"total": 0.5, "output_reasoning": 0.05}


def test_headers_missing_component_absent_and_no_total_is_none():
    result = litellm_header_cost_details({"x-litellm-response-cost": "0.5", "x-litellm-response-cost-input": "bad"})
    assert result == {"total": 0.5}
    assert litellm_header_cost_details({"x-litellm-response-cost-input": "0.1"}) is None


COST = CostConfig(
    input=1.0,
    output=5.0,
    cache_read_input_token_cost=0.1,
    cache_creation_input_token_cost=1.25,
    input_cost_per_token_batches=0.5,
    output_cost_per_token_batches=0.5,
)


def test_stream_split_proportional_with_exact_total():
    result = litellm_stream_cost_details(0.9, COST, "m", uncached=100, read=9000, write=1000, output=20)
    weights = {"input": 100.0, "input_cache_read": 900.0, "input_cache_creation": 1250.0, "output": 100.0}
    s = sum(weights.values())
    assert result["total"] == 0.9
    for key, w in weights.items():
        assert result[key] == pytest.approx(0.9 * w / s)
    assert set(result) == set(weights) | {"total"}


def test_stream_split_missing_price_total_only_with_warning():
    cfg = CostConfig(input=1.0, output=5.0)
    with patch.object(cc, "logger") as log:
        result = litellm_stream_cost_details(0.9, cfg, "my-model", uncached=100, read=9000, write=0, output=20)
    assert result == {"total": 0.9}
    assert log.warning.call_count == 1
    assert "my-model" in log.warning.call_args[0][0]


def test_stream_split_no_cost_config_has_its_own_warning():
    with patch.object(cc, "logger") as log:
        assert litellm_stream_cost_details(0.9, None, "m", 1, 0, 0, 1) == {"total": 0.9}
    assert log.warning.call_count == 1
    assert "no cost config" in log.warning.call_args[0][0]
    assert "missing price" not in log.warning.call_args[0][0]


def test_stream_split_write_without_write_price_uses_input_price():
    """Matches calculate_token_cost: a write with no cache_creation_input_token_cost costs the input price."""
    cfg = CostConfig(input=1.0, output=5.0, cache_read_input_token_cost=0.1)
    result = litellm_stream_cost_details(0.9, cfg, "m", uncached=100, read=9000, write=1000, output=20)
    weights = {"input": 100.0, "input_cache_read": 900.0, "input_cache_creation": 1000.0, "output": 100.0}
    s = sum(weights.values())
    assert result["total"] == 0.9
    for key, w in weights.items():
        assert result[key] == pytest.approx(0.9 * w / s)


def test_stream_split_zero_token_bucket_with_none_price_ignored():
    cfg = CostConfig(input=1.0, output=5.0)
    result = litellm_stream_cost_details(1.0, cfg, "m", uncached=10, read=0, write=0, output=10)
    assert set(result) == {"input", "output", "total"}
    assert result["total"] == 1.0


def test_direct_cost_details_total_matches_calculate_token_cost():
    from codemie.core.utils import calculate_token_cost

    total, read_cost, write_cost = calculate_token_cost("m", COST, 10050, 20, 9000, 1000)
    result = direct_cost_details(COST, "m", 10050, 20, 9000, 1000)
    assert result["total"] == total
    assert result["output"] == 20 * 5.0
    assert result["input_cache_read"] == read_cost
    assert result["input_cache_creation"] == write_cost
    assert result["input"] == pytest.approx(max(0.0, total - 100.0 - read_cost - write_cost))


def test_direct_cost_details_without_cache_has_no_cache_keys():
    result = direct_cost_details(CostConfig(input=1.0, output=2.0), "m", 10, 5, 0, 0)
    assert set(result) == {"total", "output", "input"}
    assert result["input"] == pytest.approx(10.0)


def test_cache_hit_cost_details():
    assert cache_hit_cost_details() == {"total": 0.0}
