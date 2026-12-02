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

"""Hosted application opens from Elasticsearch: period figures only (all-time figures live in PostgreSQL).

The handler returns aggregates; it never selects a user field, so no response can carry an identity.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import status

from codemie.configs import logger
from codemie.core.exceptions import ExtendedHTTPException
from codemie.repository.metrics_elastic_repository import MetricsElasticRepository
from codemie.service.analytics.query_pipeline import BUCKET_SELECTOR_FETCH_SIZE
from codemie.service.analytics.handlers.field_constants import METRIC_NAME_KEYWORD_FIELD, USER_ID_KEYWORD_FIELD
from codemie.service.analytics.metric_names import MetricName

APP_ID_FIELD = "attributes.hosted_app_id.keyword"
PURPOSE_FIELD = "attributes.hosted_app_purpose.keyword"
OPEN_PURPOSE = "published_view"
CARDINALITY_PRECISION = 3000


class PeriodUnavailable(Exception):
    """Elasticsearch could not answer; the caller still has the PostgreSQL figures and marks the period unavailable."""


@dataclass(frozen=True)
class AppPeriodUsage:
    opens: int = 0
    unique_users: int = 0
    buckets: dict[str, tuple[int, int]] = field(default_factory=dict)  # bucket start -> (opens, unique users)


def _unique_users_agg() -> dict[str, Any]:
    return {"cardinality": {"field": USER_ID_KEYWORD_FIELD, "precision_threshold": CARDINALITY_PRECISION}}


def _base_filters(start: datetime, end: datetime) -> list[dict[str, Any]]:
    return [
        {"term": {METRIC_NAME_KEYWORD_FIELD: MetricName.HOSTED_APPLICATION_OPEN_TOTAL.value}},
        {"term": {PURPOSE_FIELD: OPEN_PURPOSE}},
        {"range": {"@timestamp": {"gte": start.isoformat(), "lte": end.isoformat()}}},
    ]


@dataclass(frozen=True)
class RankedApps:
    """One page-worth of ranked applications as ``(app id, opens, unique users)`` and the count of all of them."""

    rows: list[tuple[UUID, int, int]] = field(default_factory=list)
    total: int = 0


class HostedUsageHandler:
    def __init__(self, repository: Any | None = None):
        self._repository = repository

    @property
    def repository(self) -> Any:
        if self._repository is None:
            self._repository = MetricsElasticRepository()
        return self._repository

    async def _aggregate(self, body: dict[str, Any]) -> dict[str, Any]:
        try:
            return await self.repository.execute_aggregation_query(body)
        except ExtendedHTTPException as exc:
            if exc.code != status.HTTP_503_SERVICE_UNAVAILABLE:
                raise
            raise PeriodUnavailable from exc

    async def ranked(  # noqa: PLR0913 - the pipeline, the window, the filters, the sort and the size
        self, pipeline: Any, start: datetime, end: datetime, filters: Any, sort: str, *, size: int
    ) -> RankedApps:
        """The top ``size`` applications by opens or unique users within the caller's filters, best first.

        The query is the pipeline's secure query (role-based project scope, time, metric, users, projects), so the
        list behaves like every other Insights table. ``sort`` is ``opens`` or ``unique_users``; ties rank by
        application id. ``total`` is the (approximate) number of applications with opens. At most
        ``BUCKET_SELECTOR_FETCH_SIZE`` applications are ranked, as in the other top-N analytics queries.
        """
        if size <= 0:
            return RankedApps()
        if size > BUCKET_SELECTOR_FETCH_SIZE:
            # Like the other top-N analytics queries: the bucket count Elasticsearch is asked for is capped, so a deep
            # page cannot ask for an unbounded aggregation. Pages past the cap come back empty; the total stays exact.
            logger.warning(
                f"analytics_bucket_selector_capped group_by_field={APP_ID_FIELD!r} "
                f"window=({start.isoformat()}, {end.isoformat()}) cap={BUCKET_SELECTOR_FETCH_SIZE} requested={size}"
            )
            size = BUCKET_SELECTOR_FETCH_SIZE
        by = {"unique_users": "desc"} if sort == "unique_users" else {"_count": "desc"}
        query = await pipeline.secure_query(start, end, filters)
        query["bool"]["filter"].append({"term": {PURPOSE_FIELD: OPEN_PURPOSE}})
        body = {
            "query": query,
            "size": 0,
            "aggs": {
                "apps": {
                    "terms": {"field": APP_ID_FIELD, "size": size, "order": [by, {"_key": "asc"}]},
                    "aggs": {"unique_users": _unique_users_agg()},
                },
                "total_apps": {"cardinality": {"field": APP_ID_FIELD, "precision_threshold": CARDINALITY_PRECISION}},
            },
        }
        aggregations = (await pipeline.search_aggregation(body)).get("aggregations", {})
        buckets = aggregations.get("apps", {}).get("buckets", [])
        return RankedApps(
            rows=[(UUID(b["key"]), int(b["doc_count"]), int(b["unique_users"]["value"])) for b in buckets],
            total=int(aggregations.get("total_apps", {}).get("value", 0)),
        )

    async def for_app(
        self, app_id: UUID, start: datetime, end: datetime, interval: Literal["day", "week"]
    ) -> AppPeriodUsage:
        """Total, unique users and the per-bucket (UTC day or week) opens and unique users of one application.

        One query. The period's unique users come from their own cardinality, not from the buckets (they do not add up).
        """
        body = {
            "query": {"bool": {"filter": [*_base_filters(start, end), {"term": {APP_ID_FIELD: str(app_id)}}]}},
            "size": 0,
            "aggs": {
                "buckets": {
                    "date_histogram": {
                        "field": "@timestamp",
                        "calendar_interval": interval,
                        "time_zone": "UTC",
                        "format": "yyyy-MM-dd",
                        "min_doc_count": 0,
                    },
                    "aggs": {"unique_users": _unique_users_agg()},
                },
                "opens": {"value_count": {"field": METRIC_NAME_KEYWORD_FIELD}},
                "unique_users": _unique_users_agg(),
            },
        }
        aggregations = (await self._aggregate(body)).get("aggregations", {})
        return AppPeriodUsage(
            opens=int(aggregations.get("opens", {}).get("value", 0)),
            unique_users=int(aggregations.get("unique_users", {}).get("value", 0)),
            buckets={
                bucket["key_as_string"]: (int(bucket["doc_count"]), int(bucket["unique_users"]["value"]))
                for bucket in aggregations.get("buckets", {}).get("buckets", [])
            },
        )
