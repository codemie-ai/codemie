# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

"""LLM usage analytics handler."""

from __future__ import annotations

import logging
from datetime import datetime
from functools import partial

from codemie.repository.metrics_elastic_repository import MetricsElasticRepository
from codemie.rest_api.security.user import User
from codemie.service.analytics.handlers.query_filters import build_error_filtering_query
from codemie.service.analytics.handlers.report_filter import report_filter_for
from codemie.service.analytics.metric_names import MetricName
from codemie.service.analytics.query_pipeline import (
    CANDIDATE_ORDER,
    AnalyticsQueryFilters,
    AnalyticsQueryPipeline,
    EnrichedRows,
    ordered_spend_rows,
)
from codemie.service.spend.coverage import SpendDimension
from codemie.service.spend.ledger import ReportFilter
from codemie.service.spend.rendering import combine_rendered_spend, render_spend, report_period_or_none
from codemie.service.spend.spend_service import spend_service

logger = logging.getLogger(__name__)

LLM_MODEL_KEYWORD_FIELD = "attributes.llm_model.keyword"

# Model name mapping: canonical name → list of variants to combine
# This mapping handles cases where the same model is reported with different names
MODEL_NAME_MAPPING: dict[str, list[str]] = {
    "claude-4-5-sonnet": [
        "claude-4-5-sonnet",
        "claude-sonnet-4-5-20250929",
        "claude-sonnet-4-5",
    ],
    "claude-4-5-haiku-20251001": [
        "converse/eu.anthropic.claude-haiku-4-5-20251001-v1:0",
        "converse/global.anthropic.claude-haiku-4-5-20251001-v1:0",
        "converse/us.anthropic.claude-haiku-4-5-20251001-v1:0",
        "converse/jp.anthropic.claude-haiku-4-5-20251001-v1:0",
        "claude-haiku-4-5-20251001",
    ],
}


def _combine_model_names(rows: list[dict]) -> list[dict]:
    """
    Combine model name variants in the response rows.

    Takes rows from analytics response and combines variants based on MODEL_NAME_MAPPING.
    For example, if rows contain both "claude-4-5-sonnet" and "claude-sonnet-4-5-20250929",
    they will be combined into a single row under the canonical name "claude-4-5-sonnet"
    with summed total_requests.

    Note: This only combines variants that appear on the same page. Variants on different
    pages will not be combined (per-page combining only).

    Args:
        rows: List of row dicts with 'model_name' and 'total_requests' keys

    Returns:
        List of combined rows, sorted by total_requests descending
    """
    # Build reverse mapping for O(1) lookup: variant_name -> canonical_name
    reverse_mapping: dict[str, str] = {}
    for canonical_name, variants in MODEL_NAME_MAPPING.items():
        for variant in variants:
            reverse_mapping[variant] = canonical_name

    # Combine rows by canonical model name
    combined: dict[str, int] = {}
    for row in rows:
        model_name = row["model_name"]
        canonical_name = reverse_mapping.get(model_name, model_name)  # Use original if not in mapping

        # Sum request counts for all variants of the same canonical name
        combined[canonical_name] = combined.get(canonical_name, 0) + row["total_requests"]

    # Convert back to rows
    result = [{"model_name": name, "total_requests": count} for name, count in combined.items()]

    # Sort by total_requests descending (maintain same sort order as original)
    result.sort(key=lambda x: x["total_requests"], reverse=True)

    logger.debug(
        f"Combined model names: input_rows={len(rows)}, "
        f"output_rows={len(result)}, "
        f"variants_merged={len(rows) - len(result)}"
    )

    return result


def _canonical_model_name(model_name: str) -> str:
    """Map a reported model-name variant to its canonical name (see MODEL_NAME_MAPPING)."""
    for canonical_name, variants in MODEL_NAME_MAPPING.items():
        if model_name in variants:
            return canonical_name
    return model_name


class LLMHandler:
    """Handler for LLM usage analytics."""

    def __init__(self, user: User, repository: MetricsElasticRepository):
        """Initialize LLM handler."""
        self._pipeline = AnalyticsQueryPipeline(user, repository)
        self.repository = repository

    async def get_llms_usage(
        self,
        time_period: str | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        users: list[str] | None = None,
        projects: list[str] | None = None,
        page: int = 0,
        per_page: int = 20,
        client_source: str | None = None,
    ) -> dict:
        """Get LLMs usage analytics with model name combining."""
        logger.info("Requesting llms-usage analytics with model name aggregation")

        # Get response from pipeline (standard flow)
        response = await self._pipeline.execute_tabular_query(
            agg_builder=lambda query, fetch_size: self._build_llms_usage_aggregation(query, fetch_size),
            result_parser=self._parse_llms_usage_result,
            columns=self._get_llms_usage_columns(),
            group_by_field=LLM_MODEL_KEYWORD_FIELD,
            filters=AnalyticsQueryFilters(
                metric_filters=[
                    MetricName.CONVERSATION_ASSISTANT_USAGE.value,
                    MetricName.CLI_TOOL_USAGE_TOTAL.value,
                    MetricName.CLI_AGENT_USAGE_TOTAL.value,
                    MetricName.LLM_PROXY_REQUESTS_TOTAL.value,
                    MetricName.WORKFLOW_EXECUTION_TOTAL.value,
                ],
                time_period=time_period,
                start_date=start_date,
                end_date=end_date,
                users=users,
                projects=projects,
                page=page,
                per_page=per_page,
                client_source=client_source,
            ),
        )

        # Apply model name combining to rows before returning to frontend
        response["data"]["rows"] = _combine_model_names(response["data"]["rows"])

        return response

    def _build_llms_usage_aggregation(self, query: dict, fetch_size: int) -> dict:
        """Build terms aggregation for LLMs usage with fetch-and-slice."""
        from codemie.service.analytics.aggregation_builder import AggregationBuilder

        sub_aggs = {}

        terms_agg = AggregationBuilder.build_terms_agg(
            group_by_field=LLM_MODEL_KEYWORD_FIELD,
            fetch_size=fetch_size,
            order={"_count": "desc"},
            sub_aggs=sub_aggs,
        )

        # Add filter to query to exclude errors from LLM_PROXY_REQUESTS_TOTAL and CLI metrics with errors
        modified_query = build_error_filtering_query(query)

        agg_body = {
            "query": modified_query,
            "size": 0,
            "aggs": {
                "paginated_results": terms_agg,
            },
        }

        return agg_body

    def _parse_llms_usage_result(self, result: dict) -> list[dict]:
        """Parse result for LLMs usage."""
        buckets = result.get("aggregations", {}).get("paginated_results", {}).get("buckets", [])
        rows = [
            {"model_name": bucket["key"], "total_requests": bucket["doc_count"]} for bucket in buckets if bucket["key"]
        ]
        logger.debug(f"Parsed llms-usage result: total_model_buckets={len(buckets)}, rows_parsed={len(rows)}")
        return rows

    def _get_llms_usage_columns(self) -> list[dict]:
        """Get column definitions for LLMs usage."""
        return [
            {"id": "model_name", "label": "Model", "type": "string"},
            {"id": "total_requests", "label": "Total Requests", "type": "number"},
        ]

    async def get_llms_expenses(  # noqa: PLR0913 - same filter and paging arguments as the sibling analytics methods
        self,
        time_period: str | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        users: list[str] | None = None,
        projects: list[str] | None = None,
        page: int = 0,
        per_page: int = 20,
        client_source: str | None = None,
    ) -> dict:
        """Get LLMs expenses analytics, one row per canonical model.

        Elasticsearch only lists the models that were used; the cost of each is read from the spend
        port (CLI traffic included), so it equals what the spending endpoints report for the same filters.
        """
        logger.info("Requesting llms-expenses analytics with cost from the spend port")

        return await self._pipeline.execute_enriched_tabular_query(
            agg_builder=lambda query, fetch_size: self._build_llms_expenses_aggregation(query, fetch_size),
            result_parser=self._parse_llms_expenses_result,
            columns=self._get_llms_expenses_columns(),
            group_by_field=LLM_MODEL_KEYWORD_FIELD,
            row_enricher=partial(
                self._enrich_llms_expenses,
                report_filter=await report_filter_for(users, projects),
                client_source=client_source,
            ),
            filters=AnalyticsQueryFilters(
                metric_filters=[m.value for m in MetricName.SPENDING_METRICS],
                time_period=time_period,
                start_date=start_date,
                end_date=end_date,
                users=users,
                projects=projects,
                page=page,
                per_page=per_page,
                client_source=client_source,
            ),
        )

    async def _enrich_llms_expenses(
        self,
        rows: list[dict],
        start_dt: datetime,
        end_dt: datetime,
        report_filter: ReportFilter | None = None,
        client_source: str | None = None,
    ) -> EnrichedRows:
        """Read each reported model name's cost from the spend port, then merge name variants.

        The port matches exact model values, so costs are read per reported name and combined under
        the canonical name afterwards.

        Decision (PO-accepted change to the filter-parity AC, EPMCDME-10668): cost is NOT filtered by
        client source. No ledger row records the client, so with a client source selected
        `report_period_or_none` makes the port unanswerable and every cost is absent - never the
        unfiltered figure shown as one client's. Usage counts keep the client_source filter. The
        other spending tables behave the same way.
        """
        period = report_period_or_none(start_dt, end_dt, client_source)
        names = list(dict.fromkeys(row["model_name"] for row in rows))
        spend = {}
        if names and period:
            spend = await spend_service.aggregate_by_dimension(
                period,
                SpendDimension.MODEL,
                names,
                access=self._pipeline.access_scope,
                report_filter=report_filter,
            )
        parts: dict[str, list] = {}
        for name in names:
            parts.setdefault(_canonical_model_name(name), []).append(render_spend(spend.get(name)))
        merged = [{"model_name": name} for name in parts]
        return ordered_spend_rows(merged, [combine_rendered_spend(p) for p in parts.values()], "total_cost_usd")

    def _build_llms_expenses_aggregation(self, query: dict, fetch_size: int) -> dict:
        """Build terms aggregation listing the models used (cost comes from the spend port)."""
        from codemie.service.analytics.aggregation_builder import AggregationBuilder

        terms_agg = AggregationBuilder.build_terms_agg(
            group_by_field=LLM_MODEL_KEYWORD_FIELD,
            fetch_size=fetch_size,
            order=CANDIDATE_ORDER,
            sub_aggs={},
        )

        return {
            "query": build_error_filtering_query(query),
            "size": 0,
            "aggs": {"paginated_results": terms_agg},
        }

    def _parse_llms_expenses_result(self, result: dict) -> list[dict]:
        """Parse ES result for LLMs expenses; skips null/empty model buckets."""
        buckets = result.get("aggregations", {}).get("paginated_results", {}).get("buckets", [])
        rows = [{"model_name": bucket["key"]} for bucket in buckets if bucket.get("key")]
        logger.debug(f"Parsed llms-expenses result: total_buckets={len(buckets)}, rows_parsed={len(rows)}")
        return rows

    def _get_llms_expenses_columns(self) -> list[dict]:
        """Get column definitions for LLMs expenses."""
        return [
            {"id": "model_name", "label": "Model", "type": "string"},
            {"id": "total_cost_usd", "label": "Total Cost (USD)", "type": "number", "format": "currency"},
        ]
