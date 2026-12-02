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

"""Tests for LLM analytics handler."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from codemie.service.analytics.handlers.llm_handler import LLMHandler


def test_parse_llms_expenses_result_filters_null_buckets():
    """Parser skips buckets whose key is None or empty string."""
    handler = LLMHandler.__new__(LLMHandler)
    es_result = {
        "aggregations": {
            "paginated_results": {
                "buckets": [
                    {"key": None, "total_cost": {"value": 0.5}},
                    {"key": "", "total_cost": {"value": 0.1}},
                    {"key": "gpt-4o", "total_cost": {"value": 2.0}},
                ]
            }
        }
    }
    rows = handler._parse_llms_expenses_result(es_result)
    assert rows == [{"model_name": "gpt-4o"}]


def test_build_llms_expenses_aggregation_lists_models_only():
    handler = LLMHandler.__new__(LLMHandler)
    body = handler._build_llms_expenses_aggregation({"query": {"match_all": {}}}, 10)
    assert body["aggs"]["paginated_results"].get("aggs", {}) == {}


def _spend(figure):
    return MagicMock(figure=figure, unavailable=None, partial={})


_VARIANT_ROWS = [
    {"model_name": "claude-4-5-haiku-20251001"},
    {"model_name": "converse/us.anthropic.claude-haiku-4-5-20251001-v1:0"},
    {"model_name": "gpt-4o"},
]
_WINDOW = (datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 2, 1, tzinfo=timezone.utc))


@pytest.mark.asyncio
async def test_enrich_llms_expenses_reads_each_variant_and_sums_under_canonical_name():
    handler = LLMHandler.__new__(LLMHandler)
    handler._pipeline = MagicMock()
    ledger = {
        "claude-4-5-haiku-20251001": _spend(1.0),
        "converse/us.anthropic.claude-haiku-4-5-20251001-v1:0": _spend(2.5),
        "gpt-4o": _spend(1.0),
    }
    with patch(
        "codemie.service.analytics.handlers.llm_handler.spend_service.aggregate_by_dimension",
        AsyncMock(return_value=ledger),
    ) as read:
        enriched = await handler._enrich_llms_expenses(_VARIANT_ROWS, *_WINDOW)

    assert read.call_args.args[2] == [row["model_name"] for row in _VARIANT_ROWS]
    assert [(r["model_name"], r["total_cost_usd"]) for r in enriched.rows] == [
        ("claude-4-5-haiku-20251001", 3.5),
        ("gpt-4o", 1.0),
    ]


@pytest.mark.asyncio
async def test_enrich_llms_expenses_shows_no_figure_for_a_client_source():
    handler = LLMHandler.__new__(LLMHandler)
    handler._pipeline = MagicMock()
    with patch(
        "codemie.service.analytics.handlers.llm_handler.spend_service.aggregate_by_dimension", AsyncMock()
    ) as read:
        enriched = await handler._enrich_llms_expenses(_VARIANT_ROWS, *_WINDOW, client_source="codemie-cli")

    read.assert_not_called()
    assert all(r["total_cost_usd"] is None for r in enriched.rows)
