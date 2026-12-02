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

"""Usage views of hosted applications: the Insights list and the figures of one application.

The list is people-centric: Elasticsearch decides what the caller may see and ranks the applications (the secure
query's role-based scope and the common filters), then PostgreSQL adds names and ``manageable`` in one short session on
the core pool (``sessions``). The one-app view (the Usage tab) is app-centric: the app is checked in PostgreSQL first
(that session is released before Elasticsearch is called), then the period figures come from Elasticsearch and the
all-time ones from PostgreSQL. When Elasticsearch cannot answer, the one-app view keeps the PostgreSQL figures and
returns the period figures as ``None`` with ``period_available`` false, never 0; the list follows the repository's own
rule like every other Insights table. Responses hold only aggregates and the owner's display name, never a user name,
email or id.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa

from codemie.core.hosted_applications.usage_scope import scope_condition, usage_scope
from codemie.core.hosted_applications.usage_view import View, bucket_starts, view_window
from codemie.repository.hosted_applications import usage_repository
from codemie.repository.hosted_applications.repository import as_uuid, not_found
from codemie.rest_api.models.hosted_application import HostedApplications as App
from codemie.rest_api.security.user import User
from codemie.service.analytics.handlers.hosted_usage_handler import (
    AppPeriodUsage,
    HostedUsageHandler,
    PeriodUnavailable,
)
from codemie.service.analytics.metric_names import MetricName
from codemie.service.analytics.query_pipeline import (
    AnalyticsQueryFilters,
    AnalyticsQueryPipeline,
    tabular_filters_applied,
)
from codemie.service.analytics.response_formatter import ResponseFormatter
from codemie.service.analytics.time_parser import TimeParser

DEFAULT_OWNER_NAME = "CodeMie user"
SORT_FIELDS = ("opens", "unique_users")

_APPS = App.__table__


def _now() -> datetime:
    return datetime.now(UTC)


def _identity(row: Any, sees_every_app: bool) -> dict[str, Any]:
    """Name, project and owner of an application, or nothing when the viewer may neither read nor manage it.

    The list is scoped by the analytics role, so a viewer can meet an app they opened earlier and may no longer read.
    The row and its figures stay, so totals and paging do not change; only who the app is stays private.
    Platform admins and auditors see every app.
    """
    if sees_every_app or row.manageable or row.readable:
        return {"name": row.name, "project": row.project, "owner": _owner_name(row.created_by)}
    return {"name": None, "project": None, "owner": None}


def _owner_name(created_by: Any) -> str:
    """Same rule as the catalog's publisher: ``name`` or else ``username``; ``created_by`` is a dict or an object."""
    if not created_by:
        return DEFAULT_OWNER_NAME
    read = created_by.get if isinstance(created_by, dict) else lambda key: getattr(created_by, key, None)
    return read("name") or read("username") or DEFAULT_OWNER_NAME


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


LIST_COLUMNS = [
    {"id": "app_id", "label": "Application ID", "type": "string"},
    {"id": "name", "label": "Application", "type": "string"},
    {"id": "project", "label": "Project", "type": "string"},
    {"id": "owner", "label": "Owner", "type": "string"},
    {"id": "opens", "label": "Opens", "type": "number"},
    {"id": "unique_users", "label": "Unique users", "type": "number"},
    {"id": "manageable", "label": "Viewer manages the application", "type": "boolean"},
]


async def list_usage(  # noqa: PLR0913 - keyword-only query options
    sessions: Any,
    handler: HostedUsageHandler,
    user: User,
    *,
    time_period: str | None = None,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    users: list[str] | None = None,
    projects: list[str] | None = None,
    sort: str = "opens",
    page: int = 0,
    per_page: int = 20,
) -> dict[str, Any]:
    """Opens per application within the caller's analytics scope and filters, (tabular); ``page`` is 0-based.

    People-centric, like the other Insights tables: Elasticsearch decides what the caller may see (the secure query's
    role-based project scope) and ranks the applications; PostgreSQL only adds the names and whether the caller
    manages each one, in one short session after the ranking. Applications without opens are not listed, and ones
    that are no longer active are left out of the page. Unknown ``sort`` falls back to opens.
    """
    started = time.time()
    start, end = TimeParser.parse(time_period, start_date, end_date)
    key = sort if sort in SORT_FIELDS else "opens"
    query_filters = AnalyticsQueryFilters(
        metric_filters=[MetricName.HOSTED_APPLICATION_OPEN_TOTAL.value],
        time_period=time_period,
        start_date=start_date,
        end_date=end_date,
        users=users,
        projects=projects,
        page=page,
        per_page=per_page,
    )
    first, last = page * per_page, (page + 1) * per_page
    ranked = await handler.ranked(
        AnalyticsQueryPipeline(user, handler.repository), start, end, query_filters, key, size=last
    )
    page_rows = ranked.rows[first:last]
    async with sessions() as session:
        details = await usage_repository.page_details(session, user.id, [app_id for app_id, _, _ in page_rows])
        sees_every_app = (await usage_scope(session, user)).kind == "all"
    rows = [
        {
            "app_id": str(app_id),
            **_identity(details[app_id], sees_every_app),
            "opens": opens,
            "unique_users": unique_users,
            "manageable": bool(details[app_id].manageable),
        }
        for app_id, opens, unique_users in page_rows
        if app_id in details
    ]
    return ResponseFormatter.format_tabular_response(
        columns=LIST_COLUMNS,
        rows=rows,
        filters_applied=tabular_filters_applied(query_filters, start, end),
        execution_time_ms=(time.time() - started) * 1000,
        page=page,
        per_page=per_page,
        total_count=ranked.total,
    )


async def app_usage(
    sessions: Any,
    handler: HostedUsageHandler,
    user: User,
    app_id: str,
    *,
    view: View = "daily_30d",
) -> dict[str, Any]:
    """The Usage tab of one application: the chosen ``view``'s figures, histogram, and the all-time ones.

    Out of scope, purging and unknown ids all answer the hosted ``not_found()``. Buckets are zero-filled, so before the
    release a bucket simply carries zeros.
    """
    window = view_window(view, _now())
    wanted = as_uuid(app_id)
    async with sessions() as session:
        scope = await usage_scope(session, user)
        found = (
            await session.execute(
                sa.select(_APPS.c.id).where(_APPS.c.id == wanted, scope_condition(scope, _APPS, user.id))
            )
        ).first()
        if found is None:
            raise not_found()
        all_time = await usage_repository.all_time(session, [wanted])

    try:
        figures: AppPeriodUsage | None = await handler.for_app(wanted, window.start, window.end, window.interval)
    except PeriodUnavailable:
        figures = None
    total_users, last_opened = all_time.get(wanted, (0, None))
    return {
        "app_id": str(wanted),
        "view": window.view,
        "interval": window.interval,
        "period_start": window.start.isoformat(),
        "period_end": window.end.isoformat(),
        "period_available": figures is not None,
        "opens": figures.opens if figures else None,
        "unique_users": figures.unique_users if figures else None,
        "buckets": _buckets(window, figures) if figures else [],
        "all_time_unique_users": total_users,
        "last_opened_at": _iso(last_opened),
    }


def _buckets(window: Any, figures: AppPeriodUsage) -> list[dict[str, Any]]:
    """Every bucket of the window, zero-filled."""
    buckets = []
    for start in bucket_starts(window):
        key = start.date().isoformat()
        opens, unique = figures.buckets.get(key, (0, 0))
        buckets.append({"start": key, "opens": opens, "unique_users": unique})
    return buckets
