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

"""Usage analytics of hosted applications.

Two views, two audiences. The list is people-centric and behaves like every other Insights table: the caller's analytics
role decides what is visible and every common filter applies. The one-app view feeds the app's Usage tab and is
app-centric: access is checked against the application itself. Pages are zero-indexed, like the other analytics routes.
"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import JSONResponse

from codemie.clients.postgres import get_async_session
from codemie.core.hosted_applications.errors import HostedApplicationError
from codemie.core.hosted_applications.usage_view import View
from codemie.hosted_apps_gateway.management import hosted_error_response
from codemie.rest_api.models.analytics import HostedUsageAppResponse, TabularResponse
from codemie.rest_api.routers.analytics._common import (
    AnalyticsQueryParams,
    _create_response,
    handle_analytics_errors,
)
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.hosted_applications import hosted_runtime
from codemie.rest_api.security.user import User
from codemie.service.analytics.handlers.hosted_usage_handler import HostedUsageHandler
from codemie.service.hosted_applications import usage_service

router = APIRouter()

VIEW_DESC = "`daily_30d` (last 30 days, by day) or `weekly_6m` (last 6 months, by week)"


def _reply(model_class, data: dict) -> JSONResponse:
    # Scope depends on the caller, so the answer is never shared-cacheable.
    return _create_response(data, model_class, cache_control="no-store")


# The fixed path is registered before the `{app_id}` one.
@router.get(
    "/hosted-applications/usage",
    status_code=status.HTTP_200_OK,
    response_model=TabularResponse,
    summary="Hosted application opens in the caller's analytics scope",
    description=(
        "Opens and distinct users per hosted application, grouped by application, for the time window given by "
        "`time_period` or `start_date`/`end_date` (default: last 30 days). Like the other Insights tables, what is "
        "visible follows the caller's analytics role (platform admins and auditors see every open, a project admin "
        "the opens by users of their projects, a plain user their own) and the `projects` and `users` filters apply. "
        "`manageable` tells whether the caller manages the application, so the UI can link to its details page. "
        "**Paging:** `page` is zero-indexed."
    ),
)
@handle_analytics_errors("hosted application usage")
async def get_hosted_usage(
    _hosted: object = Depends(hosted_runtime),  # noqa: B008 - FastAPI dependency injection; the feature gate
    user: User = Depends(authenticate),  # noqa: B008 - FastAPI dependency injection
    params: AnalyticsQueryParams = Depends(),  # noqa: B008 - FastAPI dependency injection
    sort: Literal["opens", "unique_users"] = Query("opens", description="Sort key, descending"),
) -> JSONResponse:
    data = await usage_service.list_usage(
        get_async_session,
        HostedUsageHandler(),
        user,
        time_period=params.time_period,
        start_date=params.start_date,
        end_date=params.end_date,
        users=params.users_list,
        projects=params.projects_list,
        sort=sort,
        page=params.page,
        per_page=params.per_page,
    )
    return _reply(TabularResponse, data)


@router.get(
    "/hosted-applications/{app_id}/usage",
    status_code=status.HTTP_200_OK,
    response_model=HostedUsageAppResponse,
    summary="Usage of one hosted application (the application's Usage tab)",
    description=(
        "Opens and distinct users of one application, across every user who opened it, for the chosen `view`: "
        "`daily_30d` (last 30 days, by day; default) or `weekly_6m` (last 6 months, by ISO week, Monday start), UTC. "
        "The histogram has opens and distinct users per bucket (bucket uniques do not add up to the window's unique "
        "users), zero-filled. Also all-time distinct users and the last "
        "open. Aggregates only. "
        "Access is checked against the application, not the analytics role: its creator, a project admin of its "
        "project, a platform admin or maintainer and auditors may read it; any other caller gets 404, exactly like "
        "a missing application."
    ),
)
@handle_analytics_errors("hosted application usage")
async def get_hosted_app_usage(
    app_id: str,
    request: Request,
    _hosted: object = Depends(hosted_runtime),  # noqa: B008 - FastAPI dependency injection; the feature gate
    user: User = Depends(authenticate),  # noqa: B008 - FastAPI dependency injection
    view: Annotated[View, Query(description=VIEW_DESC)] = "daily_30d",
) -> JSONResponse:
    try:
        data = await usage_service.app_usage(get_async_session, HostedUsageHandler(), user, app_id, view=view)
    except HostedApplicationError as exc:  # the hosted 404, answered like the hosted routes do
        return hosted_error_response(request, exc)
    return _reply(HostedUsageAppResponse, data)
