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

"""Unit tests for LLMHandler (llms-usage): metric allow-list, model-name merging, parser, query shape.

Pagination note: model-name merging is per page; an alias that lands on another page is not merged.
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from codemie.repository.metrics_elastic_repository import MetricsElasticRepository
from codemie.rest_api.security.user import User
from codemie.service.analytics.handlers.llm_handler import MODEL_NAME_MAPPING, LLMHandler, _combine_model_names
from codemie.service.analytics.handlers.query_filters import build_error_filtering_query
from codemie.service.analytics.metric_names import MetricName


@pytest.fixture
def mock_user():
    user = MagicMock(spec=User)
    user.project_names = []
    user.admin_project_names = []
    user.is_global_user = False
    user.is_admin = False
    user.id = "test-user-id"
    return user


@pytest.fixture
def mock_repository():
    return MagicMock(spec=MetricsElasticRepository)


@pytest.fixture
def handler(mock_user, mock_repository):
    return LLMHandler(mock_user, mock_repository)


def _row(name, count):
    return {"model_name": name, "total_requests": count}


async def _call(handler, rows=None, **kwargs):
    handler._pipeline.execute_tabular_query = AsyncMock(return_value={"data": {"rows": rows or []}})
    result = await handler.get_llms_usage(**kwargs)
    return result, handler._pipeline.execute_tabular_query.call_args.kwargs


@pytest.mark.asyncio
class TestMetricFilters:
    async def test_metric_filters_exact_set(self, handler):
        _, kw = await _call(handler)
        metrics = kw["filters"].metric_filters
        assert set(metrics) == {
            MetricName.CONVERSATION_ASSISTANT_USAGE.value,
            MetricName.CLI_TOOL_USAGE_TOTAL.value,
            MetricName.CLI_AGENT_USAGE_TOTAL.value,
            MetricName.LLM_PROXY_REQUESTS_TOTAL.value,
            MetricName.WORKFLOW_EXECUTION_TOTAL.value,
        }
        assert len(metrics) == 5


class TestCombineModelNames:
    @pytest.mark.parametrize("alias", ["claude-sonnet-4-5", "claude-sonnet-4-5-20250929"])
    def test_alias_maps_to_canonical(self, alias):
        assert _combine_model_names([_row(alias, 7)]) == [_row("claude-4-5-sonnet", 7)]

    def test_canonical_alone_unchanged(self):
        assert _combine_model_names([_row("claude-4-5-sonnet", 3)]) == [_row("claude-4-5-sonnet", 3)]

    def test_alias_plus_canonical_summed(self):
        rows = [_row("claude-sonnet-4-5", 92), _row("claude-4-5-sonnet", 60)]
        assert _combine_model_names(rows) == [_row("claude-4-5-sonnet", 152)]

    def test_all_variants_summed(self):
        rows = [_row("claude-sonnet-4-5", 1), _row("claude-sonnet-4-5-20250929", 2), _row("claude-4-5-sonnet", 3)]
        assert _combine_model_names(rows) == [_row("claude-4-5-sonnet", 6)]

    def test_provider_id_not_merged(self):
        name = "us.anthropic.claude-sonnet-4-5-20250929-v1:0"
        rows = [_row(name, 5), _row("claude-4-5-sonnet", 3)]
        assert {r["model_name"] for r in _combine_model_names(rows)} == {name, "claude-4-5-sonnet"}

    def test_unknown_and_near_miss_untouched(self):
        rows = [_row("gpt-4.1", 5), _row("claude-sonnet-4-5-20250929-v1", 4)]
        assert _combine_model_names(rows) == rows

    def test_haiku_still_merges(self):
        rows = [_row("claude-haiku-4-5-20251001", 2), _row("converse/us.anthropic.claude-haiku-4-5-20251001-v1:0", 3)]
        assert _combine_model_names(rows) == [_row("claude-4-5-haiku-20251001", 5)]

    def test_variant_belongs_to_one_canonical(self):
        all_variants = [v for variants in MODEL_NAME_MAPPING.values() for v in variants]
        assert len(all_variants) == len(set(all_variants))

    def test_empty(self):
        assert _combine_model_names([]) == []

    def test_sorted_desc_after_merge(self):
        rows = [_row("gpt-4.1", 100), _row("claude-sonnet-4-5", 60), _row("claude-4-5-sonnet", 60)]
        assert _combine_model_names(rows) == [_row("claude-4-5-sonnet", 120), _row("gpt-4.1", 100)]

    def test_ties_keep_input_order(self):
        rows = [_row("b", 5), _row("a", 5), _row("c", 5)]
        assert [r["model_name"] for r in _combine_model_names(rows)] == ["b", "a", "c"]

    def test_input_not_mutated(self):
        rows = [_row("claude-sonnet-4-5", 1), _row("claude-4-5-sonnet", 2)]
        before = copy.deepcopy(rows)
        _combine_model_names(rows)
        assert rows == before

    def test_zero_counts_preserved_and_summed(self):
        rows = [_row("x", 0), _row("claude-sonnet-4-5", 0), _row("claude-4-5-sonnet", 0)]
        assert _combine_model_names(rows) == [_row("x", 0), _row("claude-4-5-sonnet", 0)]


class TestParser:
    def test_no_aggregations(self, handler):
        assert handler._parse_llms_usage_result({}) == []
        assert handler._parse_llms_usage_result({"aggregations": {}}) == []
        assert handler._parse_llms_usage_result({"aggregations": {"paginated_results": {"buckets": []}}}) == []

    @pytest.mark.parametrize("key", [None, ""])
    def test_parse_skips_empty_key_bucket(self, handler, key):
        result = {"aggregations": {"paginated_results": {"buckets": [{"key": key, "doc_count": 4}]}}}
        assert handler._parse_llms_usage_result(result) == []

    def test_normal_buckets(self, handler):
        buckets = [{"key": name, "doc_count": count} for name, count in (("gpt-4.1", 3), ("claude-4-5-sonnet", 2))]
        result = {"aggregations": {"paginated_results": {"buckets": buckets}}}
        assert handler._parse_llms_usage_result(result) == [_row("gpt-4.1", 3), _row("claude-4-5-sonnet", 2)]


class TestQueryStructure:
    def test_aggregation_shape(self, handler):
        query = {"match_all": {}}
        body = handler._build_llms_usage_aggregation(query, 25)
        terms = body["aggs"]["paginated_results"]["terms"]
        assert terms["field"] == "attributes.llm_model.keyword"
        assert terms["size"] == 25
        assert terms["order"] == {"_count": "desc"}
        assert body["size"] == 0
        assert body["query"] == build_error_filtering_query(query)

    def test_error_filter_semantics(self):
        clauses = build_error_filtering_query({"match_all": {}})["bool"]["should"]
        non_proxy, proxy = clauses
        assert non_proxy["bool"]["must_not"] == [
            {"term": {"metric_name.keyword": MetricName.LLM_PROXY_REQUESTS_TOTAL.value}}
        ]
        inner = non_proxy["bool"]["must"][0]["bool"]["should"]
        assert {"term": {"attributes.had_errors": False}} in inner  # had_errors=true matches nothing
        assert {"bool": {"must_not": {"exists": {"field": "attributes.had_errors"}}}} in inner  # workflow docs pass
        assert {"range": {"attributes.response_status": {"lt": 400}}} in proxy["bool"]["must"]
        # failed workflow executions are counted by design
        assert "execution_status" not in str(clauses)


@pytest.mark.asyncio
class TestForwarding:
    async def test_filters_forwarded(self, handler):
        start, end = datetime(2026, 1, 1), datetime(2026, 1, 2)
        _, kw = await _call(
            handler,
            time_period="last_7_days",
            start_date=start,
            end_date=end,
            users=["u"],
            projects=["p"],
            page=2,
            per_page=5,
            client_source="codemie-cli",  # workflow docs carry no client_source: excluded by it (intended)
        )
        f = kw["filters"]
        assert (f.time_period, f.start_date, f.end_date) == ("last_7_days", start, end)
        assert (f.users, f.projects, f.page, f.per_page, f.client_source) == (["u"], ["p"], 2, 5, "codemie-cli")

    async def test_defaults(self, handler):
        _, kw = await _call(handler)
        f = kw["filters"]
        assert (f.page, f.per_page, f.client_source) == (0, 20, None)

    async def test_response_shape_and_merge(self, handler):
        result, kw = await _call(handler, rows=[_row("claude-sonnet-4-5", 92), _row("claude-4-5-sonnet", 60)])
        assert result["data"]["rows"] == [_row("claude-4-5-sonnet", 152)]
        assert [c["id"] for c in kw["columns"]] == ["model_name", "total_requests"]


# llms-expenses (EPMCDME-10668)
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
