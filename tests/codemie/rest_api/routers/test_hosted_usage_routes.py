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

"""Hosted application usage analytics routes."""

from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.hosted_applications.errors import HostedApplicationError
from codemie.hosted_apps_gateway.management import hosted_error_response
from codemie.repository.hosted_applications.repository import not_found
from codemie.rest_api.routers.analytics import hosted_applications as routes
from codemie.rest_api.security.authentication import authenticate
from codemie.service.analytics.time_parser import TimeParser

APP_ID = "6f1c1a52-3a43-4d55-9d43-0d6f1d7b3a10"
LIST_BODY = {
    "data": {
        "columns": [
            {"id": "app_id", "label": "Application ID", "type": "string"},
            {"id": "name", "label": "Application", "type": "string"},
            {"id": "opens", "label": "Opens", "type": "number"},
        ],
        "rows": [{"app_id": APP_ID, "name": "Demo", "opens": 5}],
    },
    "metadata": {
        "timestamp": "2026-11-16T12:00:00+00:00",
        "data_as_of": "2026-11-16T12:00:00+00:00",
        "filters_applied": {"time_period": "last_7_days", "users": ["a"], "projects": ["p1"]},
        "execution_time_ms": 1.5,
    },
    "pagination": {"page": 0, "per_page": 20, "total_count": 1, "has_more": False},
}
APP_BODY = {
    "app_id": APP_ID,
    "view": "daily_30d",
    "interval": "day",
    "period_start": "2026-10-20T00:00:00+00:00",
    "period_end": "2026-11-18T12:00:00+00:00",
    "period_available": True,
    "opens": 5,
    "unique_users": 2,
    "buckets": [
        {"start": "2026-10-31", "opens": 0, "unique_users": 0},
        {"start": "2026-11-18", "opens": 5, "unique_users": 2},
    ],
    "all_time_unique_users": 3,
    "last_opened_at": None,
}


def build(enabled=True):
    app = FastAPI()
    app.include_router(routes.router, prefix="/v1/analytics")
    app.add_exception_handler(HostedApplicationError, hosted_error_response)
    # The real app answers ExtendedHTTPException with its own code (main.py); the 400 mapping is what is tested.
    app.add_exception_handler(
        ExtendedHTTPException, lambda _request, exc: JSONResponse(status_code=exc.code, content={"error": exc.details})
    )
    app.dependency_overrides[authenticate] = lambda: SimpleNamespace(id="u1")
    value = SimpleNamespace(settings=SimpleNamespace(enabled=enabled), repository=object())
    app.state.hosted_applications = value
    return app


def client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api.test")


@pytest.mark.asyncio
async def test_list_is_tabular_and_passes_the_common_filters(monkeypatch):
    seen = {}

    async def fake(repository, handler, user, **kwargs):
        seen.update(kwargs)
        return LIST_BODY

    monkeypatch.setattr(routes.usage_service, "list_usage", fake)
    async with client(build()) as c:
        response = await c.get(
            "/v1/analytics/hosted-applications/usage?time_period=last_7_days&users=a,b&projects=p1"
            "&sort=unique_users&page=2&per_page=5"
        )
    assert response.status_code == 200
    body = response.json()
    assert set(body) >= {"data", "metadata", "pagination"}
    assert body["data"]["rows"] == LIST_BODY["data"]["rows"]
    assert body["metadata"]["filters_applied"]["projects"] == ["p1"]
    assert response.headers["cache-control"] == "no-store"
    assert seen == {
        "time_period": "last_7_days",
        "start_date": None,
        "end_date": None,
        "users": ["a", "b"],
        "projects": ["p1"],
        "sort": "unique_users",
        "page": 2,
        "per_page": 5,
    }


@pytest.mark.asyncio
async def test_fixed_usage_path_is_not_taken_as_app_id(monkeypatch):
    async def boom(*args, **kwargs):
        raise AssertionError("one-app view must not serve the list path")

    async def fake(repository, handler, user, **kwargs):
        return LIST_BODY

    monkeypatch.setattr(routes.usage_service, "app_usage", boom)
    monkeypatch.setattr(routes.usage_service, "list_usage", fake)
    async with client(build()) as c:
        response = await c.get("/v1/analytics/hosted-applications/usage")
    assert response.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(("query", "view"), [("", "daily_30d"), ("?view=weekly_6m", "weekly_6m")])
async def test_one_app_takes_the_view_and_defaults_to_the_daily_one(monkeypatch, query, view):
    seen = {}

    async def fake(repository, handler, user, app_id, **kwargs):
        seen.update(app_id=app_id, **kwargs)
        return APP_BODY

    monkeypatch.setattr(routes.usage_service, "app_usage", fake)
    async with client(build()) as c:
        response = await c.get(f"/v1/analytics/hosted-applications/{APP_ID}/usage{query}")
    assert response.status_code == 200 and response.json() == APP_BODY
    assert seen == {"app_id": APP_ID, "view": view}


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["view=monthly", "view=", "view=daily_30d,weekly_6m"])
async def test_one_app_rejects_an_unknown_view(monkeypatch, query):
    async def boom(*args, **kwargs):
        raise AssertionError("an unknown view must not reach the service")

    monkeypatch.setattr(routes.usage_service, "app_usage", boom)
    async with client(build()) as c:
        response = await c.get(f"/v1/analytics/hosted-applications/{APP_ID}/usage?{query}")
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_one_app_takes_no_time_range_and_no_users_or_projects_filters(monkeypatch):
    seen = {}

    async def fake(repository, handler, user, app_id, **kwargs):
        seen.update(kwargs)
        return APP_BODY

    monkeypatch.setattr(routes.usage_service, "app_usage", fake)
    async with client(build()) as c:
        response = await c.get(
            f"/v1/analytics/hosted-applications/{APP_ID}/usage"
            "?time_period=last_7_days&start_date=2026-11-01T00:00:00Z&end_date=2026-11-10T00:00:00Z&users=a&projects=p"
        )
    assert response.status_code == 200
    assert set(seen) == {"view"}


@pytest.mark.asyncio
async def test_list_ignores_the_old_period_param_and_has_no_usage_scope(monkeypatch):
    seen = {}

    async def fake(repository, handler, user, **kwargs):
        seen.update(kwargs)
        return LIST_BODY

    monkeypatch.setattr(routes.usage_service, "list_usage", fake)
    async with client(build()) as c:
        response = await c.get("/v1/analytics/hosted-applications/usage?period=7&usage_scope=all")
    assert response.status_code == 200
    assert seen["time_period"] is None
    assert not {"period", "usage_scope"} & seen.keys()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["usage"])
@pytest.mark.parametrize(
    "query",
    [
        "time_period=garbage",
        "start_date=2026-11-10T00:00:00Z&end_date=2026-11-01T00:00:00Z",
        "end_date=2999-01-01T00:00:00Z",
    ],
)
async def test_invalid_window_is_400(monkeypatch, path, query):
    async def resolve(repository, handler, user, *args, time_period, start_date, end_date, **kwargs):
        TimeParser.parse(time_period, start_date, end_date)
        return LIST_BODY

    monkeypatch.setattr(routes.usage_service, "list_usage", resolve)
    monkeypatch.setattr(routes.usage_service, "app_usage", resolve)
    async with client(build()) as c:
        response = await c.get(f"/v1/analytics/hosted-applications/{path}?{query}")
    assert response.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["usage", f"{APP_ID}/usage"])
async def test_feature_off_is_403(path):
    async with client(build(enabled=False)) as c:
        response = await c.get(f"/v1/analytics/hosted-applications/{path}")
    assert response.status_code == 403
    assert "FEATURE_DISABLED" in response.text


@pytest.mark.asyncio
async def test_out_of_scope_app_answers_like_a_missing_one(monkeypatch):
    async def refuse(repository, handler, user, app_id, **kwargs):
        raise not_found()

    monkeypatch.setattr(routes.usage_service, "app_usage", refuse)
    async with client(build()) as c:
        known = await c.get(f"/v1/analytics/hosted-applications/{APP_ID}/usage")
        missing = await c.get("/v1/analytics/hosted-applications/not-an-id/usage")
    assert known.status_code == missing.status_code == 404
    assert known.json() == missing.json()
