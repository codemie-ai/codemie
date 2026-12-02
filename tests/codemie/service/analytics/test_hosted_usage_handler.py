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

"""Elasticsearch side of hosted application usage: the query bodies per scope shape and the parsed figures."""

from datetime import datetime, timezone
from uuid import uuid4

import pytest

from codemie.service.analytics.handlers.hosted_usage_handler import HostedUsageHandler, PeriodUnavailable, RankedApps
from codemie.service.analytics.query_pipeline import BUCKET_SELECTOR_FETCH_SIZE, AnalyticsQueryFilters

START = datetime(2026, 11, 10, tzinfo=timezone.utc)
END = datetime(2026, 11, 16, 12, tzinfo=timezone.utc)
METRIC = {"term": {"metric_name.keyword": "hosted_application_open_total"}}
PURPOSE = {"term": {"attributes.hosted_app_purpose.keyword": "published_view"}}


class FakeEs:
    def __init__(self, response=None):
        self.bodies = []
        self.response = response or {"aggregations": {}}

    async def execute_aggregation_query(self, body, **_):
        self.bodies.append(body)
        return self.response


class FakePipeline:
    """Stands in for AnalyticsQueryPipeline: a fixed secure query and a recorded aggregation search."""

    def __init__(self, response=None):
        self.bodies = []
        self.queries = []
        self.response = response or {"aggregations": {}}

    async def secure_query(self, start, end, query_filters):
        self.queries.append((start, end, query_filters))
        return {"bool": {"must": [], "filter": [{"term": {"secure": "yes"}}]}}

    async def search_aggregation(self, body):
        self.bodies.append(body)
        return self.response


QUERY_FILTERS = AnalyticsQueryFilters(metric_filters=["hosted_application_open_total"])


def buckets_response(rows, total):
    return {
        "aggregations": {
            "apps": {
                "buckets": [
                    {"key": str(app_id), "doc_count": opens, "unique_users": {"value": users}}
                    for app_id, opens, users in rows
                ]
            },
            "total_apps": {"value": total},
        }
    }


def filters(body):
    return body["query"]["bool"]["filter"]


@pytest.mark.asyncio
async def test_ranked_keeps_the_secure_query_and_adds_the_purpose():
    pipeline = FakePipeline()
    await HostedUsageHandler(FakeEs()).ranked(pipeline, START, END, QUERY_FILTERS, "opens", size=2)

    (body,) = pipeline.bodies
    assert pipeline.queries == [(START, END, QUERY_FILTERS)]
    assert filters(body) == [{"term": {"secure": "yes"}}, PURPOSE]
    assert body["size"] == 0


@pytest.mark.asyncio
async def test_ranked_buckets_by_app_id_sorted_by_opens_with_unique_users():
    pipeline = FakePipeline()
    await HostedUsageHandler(FakeEs()).ranked(pipeline, START, END, QUERY_FILTERS, "opens", size=2)

    apps = pipeline.bodies[0]["aggs"]["apps"]
    assert apps["terms"] == {
        "field": "attributes.hosted_app_id.keyword",
        "size": 2,
        "order": [{"_count": "desc"}, {"_key": "asc"}],
    }
    assert apps["aggs"]["unique_users"]["cardinality"] == {
        "field": "attributes.user_id.keyword",
        "precision_threshold": 3000,
    }


@pytest.mark.asyncio
async def test_ranked_by_unique_users_orders_on_the_cardinality_sub_aggregation():
    pipeline = FakePipeline()
    await HostedUsageHandler(FakeEs()).ranked(pipeline, START, END, QUERY_FILTERS, "unique_users", size=4)

    terms = pipeline.bodies[0]["aggs"]["apps"]["terms"]
    assert terms["order"] == [{"unique_users": "desc"}, {"_key": "asc"}]
    assert terms["size"] == 4


@pytest.mark.asyncio
async def test_ranked_reports_the_total_from_a_cardinality_and_parses_the_rows():
    first, second = uuid4(), uuid4()
    pipeline = FakePipeline(buckets_response([(first, 5, 3), (second, 1, 1)], total=7))
    result = await HostedUsageHandler(FakeEs()).ranked(pipeline, START, END, QUERY_FILTERS, "opens", size=2)

    assert pipeline.bodies[0]["aggs"]["total_apps"]["cardinality"] == {
        "field": "attributes.hosted_app_id.keyword",
        "precision_threshold": 3000,
    }
    assert result == RankedApps(rows=[(first, 5, 3), (second, 1, 1)], total=7)


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [BUCKET_SELECTOR_FETCH_SIZE + 1, BUCKET_SELECTOR_FETCH_SIZE * 5])
async def test_ranked_never_asks_for_more_buckets_than_the_pipeline_cap(size):
    pipeline = FakePipeline()
    await HostedUsageHandler(FakeEs()).ranked(pipeline, START, END, QUERY_FILTERS, "opens", size=size)

    assert pipeline.bodies[0]["aggs"]["apps"]["terms"]["size"] == BUCKET_SELECTOR_FETCH_SIZE


@pytest.mark.asyncio
async def test_ranked_below_the_cap_asks_for_exactly_the_size():
    pipeline = FakePipeline()
    await HostedUsageHandler(FakeEs()).ranked(
        pipeline, START, END, QUERY_FILTERS, "opens", size=BUCKET_SELECTOR_FETCH_SIZE
    )

    assert pipeline.bodies[0]["aggs"]["apps"]["terms"]["size"] == BUCKET_SELECTOR_FETCH_SIZE


@pytest.mark.asyncio
async def test_ranked_with_no_room_asks_nothing():
    pipeline = FakePipeline()
    assert await HostedUsageHandler(FakeEs()).ranked(
        pipeline, START, END, QUERY_FILTERS, "opens", size=0
    ) == RankedApps([], 0)
    assert pipeline.bodies == []


@pytest.mark.asyncio
@pytest.mark.parametrize("interval", ["day", "week"])
async def test_for_app_asks_one_histogram_with_unique_users_per_bucket(interval):
    app_id = uuid4()
    es = FakeEs()
    await HostedUsageHandler(es).for_app(app_id, START, END, interval)

    (body,) = es.bodies
    assert filters(body)[1] == PURPOSE
    assert filters(body)[3] == {"term": {"attributes.hosted_app_id.keyword": str(app_id)}}
    assert len(filters(body)) == 4
    histogram = body["aggs"]["buckets"]
    assert histogram["date_histogram"] == {
        "field": "@timestamp",
        "calendar_interval": interval,
        "time_zone": "UTC",
        "format": "yyyy-MM-dd",
        "min_doc_count": 0,
    }
    assert histogram["aggs"]["unique_users"]["cardinality"] == {
        "field": "attributes.user_id.keyword",
        "precision_threshold": 3000,
    }
    assert body["aggs"]["unique_users"]["cardinality"]["precision_threshold"] == 3000
    assert "value_count" in body["aggs"]["opens"]


@pytest.mark.asyncio
async def test_for_app_parses_buckets_into_opens_and_unique_users():
    es = FakeEs(
        {
            "aggregations": {
                "buckets": {
                    "buckets": [
                        {"key_as_string": "2026-11-10", "doc_count": 2, "unique_users": {"value": 2}},
                        {"key_as_string": "2026-11-12", "doc_count": 4, "unique_users": {"value": 1}},
                    ]
                },
                "opens": {"value": 6},
                "unique_users": {"value": 2},
            }
        }
    )
    figures = await HostedUsageHandler(es).for_app(uuid4(), START, END, "day")

    assert (figures.opens, figures.unique_users) == (6, 2)  # the period's uniques, not the sum of the buckets' (3)
    assert figures.buckets == {"2026-11-10": (2, 2), "2026-11-12": (4, 1)}


@pytest.mark.asyncio
async def test_for_app_without_hits_is_zero():
    figures = await HostedUsageHandler(FakeEs()).for_app(uuid4(), START, END, "week")
    assert (figures.opens, figures.unique_users, figures.buckets) == (0, 0, {})


@pytest.mark.asyncio
async def test_an_unavailable_elasticsearch_is_reported_not_zero_for_one_app():
    from fastapi import status

    from codemie.core.exceptions import ExtendedHTTPException

    class Down:
        async def execute_aggregation_query(self, body, **_):
            raise ExtendedHTTPException(code=status.HTTP_503_SERVICE_UNAVAILABLE, message="down")

    with pytest.raises(PeriodUnavailable):
        await HostedUsageHandler(Down()).for_app(uuid4(), START, END, "day")
