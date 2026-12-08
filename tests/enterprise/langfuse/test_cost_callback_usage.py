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

import copy

from codemie.enterprise.langfuse.cost_callback import build_direct_usage, build_litellm_usage


def test_direct_usage_none_without_cache_tokens():
    assert build_direct_usage({"input_tokens": 100, "output_tokens": 5, "total_tokens": 105}) is None
    assert build_direct_usage(None) is None


def test_direct_usage_anthropic_superset_with_ephemeral_writes():
    usage = {
        "input_tokens": 10050,
        "output_tokens": 20,
        "total_tokens": 10070,
        "input_token_details": {
            "cache_read": 9000,
            "cache_creation": 0,
            "ephemeral_5m_input_tokens": 1000,
            "ephemeral_1h_input_tokens": 0,
        },
        "output_token_details": {"reasoning": 3},
    }
    snapshot = copy.deepcopy(usage)
    result = build_direct_usage(usage)
    assert result == {
        "input": 50,
        "input_cache_read": 9000,
        "input_cache_creation": 1000,
        "output_tokens": 20,
        "total_tokens": 10070,
        "output_token_details": {"reasoning": 3},
    }
    assert usage == snapshot
    assert "input_token_details" not in result and "input_tokens" not in result


def test_direct_usage_explicit_cache_creation_not_double_counted():
    usage = {
        "input_tokens": 10050,
        "output_tokens": 20,
        "total_tokens": 10070,
        "input_token_details": {"cache_read": 9000, "cache_creation": 1000, "ephemeral_5m_input_tokens": 1000},
    }
    result = build_direct_usage(usage)
    assert result["input"] == 50
    assert result["input_cache_creation"] == 1000


def test_direct_usage_bedrock_shape_keeps_uncached_input():
    usage = {
        "input_tokens": 50,
        "output_tokens": 20,
        "total_tokens": 70,
        "input_token_details": {"cache_read": 9000, "cache_creation": 1000},
    }
    result = build_direct_usage(usage)
    assert result["input"] == 50
    assert result["input_cache_read"] == 9000
    assert result["input_cache_creation"] == 1000


def test_litellm_usage_none_without_write_count():
    usage = {"input_tokens": 100, "output_tokens": 5, "total_tokens": 105}
    assert build_litellm_usage(usage, None) is None
    assert build_litellm_usage(usage, 0) is None
    assert build_litellm_usage(None, 10) is None


def test_litellm_usage_splits_input():
    usage = {
        "input_tokens": 10050,
        "output_tokens": 20,
        "total_tokens": 10070,
        "input_token_details": {"cache_read": 9000},
    }
    result = build_litellm_usage(usage, 1000)
    assert result == {
        "input": 50,
        "input_cache_read": 9000,
        "input_cache_creation": 1000,
        "output_tokens": 20,
        "total_tokens": 10070,
    }


def test_litellm_usage_floor_zero():
    usage = {"input_tokens": 500, "output_tokens": 1, "total_tokens": 501, "input_token_details": {"cache_read": 400}}
    assert build_litellm_usage(usage, 1000)["input"] == 0
