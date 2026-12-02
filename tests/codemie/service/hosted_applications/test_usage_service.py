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

"""Usage orchestration: scope from PostgreSQL, period figures from a fake Elasticsearch, all-time from PostgreSQL."""

import json
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests.codemie.core.hosted_applications.test_usage_scope import PERSONAS, seed
from tests.codemie.service.hosted_applications.conftest import database  # noqa: F401
from codemie.core.hosted_applications.errors import HostedApplicationError
from codemie.rest_api.security.user import User
from codemie.service.analytics.handlers.hosted_usage_handler import HostedUsageHandler
from codemie.service.analytics.query_pipeline import AnalyticsQueryPipeline
from codemie.service.hosted_applications import usage_service

NOW = datetime(2026, 11, 16, 12, tzinfo=timezone.utc)
DEFAULT_WINDOW = (datetime(2026, 10, 18, tzinfo=timezone.utc), NOW)


class Window:
    """Stands in for ``TimeParser.parse``: returns the chosen window and remembers the arguments."""

    def __init__(self):
        self.value = DEFAULT_WINDOW
        self.calls = []

    def __call__(self, time_period, start_date, end_date):
        self.calls.append((time_period, start_date, end_date))
        return self.value


@pytest.fixture(autouse=True)
def window(monkeypatch):
    fake = Window()
    monkeypatch.setattr(usage_service.TimeParser, "parse", fake)
    return fake


ONE_APP_NOW = datetime(2026, 11, 18, 12, tzinfo=timezone.utc)  # a Wednesday


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(usage_service, "_now", lambda: ONE_APP_NOW)


async def seeded(engine):
    """The persona apps."""
    return await seed(engine)


class FakeEs:
    """Answers the two query shapes from per-app figures; remembers every body and the sessions open at call time."""

    def __init__(self, figures=None, daily=None, on_call=None):
        self.figures = figures or {}  # label -> (opens, users)
        self.daily = daily or {}
        self.labels = {}
        self.bodies = []
        self.on_call = on_call

    async def execute_aggregation_query(self, body, **_):
        self.bodies.append(body)
        if self.on_call:
            self.on_call()
        aggs = body["aggs"]
        if "apps" in aggs:
            terms = aggs["apps"]["terms"]
            by_users = "unique_users" in terms["order"][0]
            hits = [
                (str(app_id), opens, users)
                for app_id, label in self.labels.items()
                for opens, users in [self.figures.get(label, (0, 0))]
                if opens
            ]
            hits.sort(key=lambda hit: (-(hit[2] if by_users else hit[1]), hit[0]))
            buckets = [
                {"key": key, "doc_count": opens, "unique_users": {"value": users}}
                for key, opens, users in hits[: terms["size"]]
            ]
            return {"aggregations": {"apps": {"buckets": buckets}, "total_apps": {"value": len(hits)}}}
        total = sum(opens for opens, _ in self.daily.values())
        return {
            "aggregations": {
                "buckets": {
                    "buckets": [
                        {"key_as_string": d, "doc_count": opens, "unique_users": {"value": users}}
                        for d, (opens, users) in sorted(self.daily.items())
                    ]
                },
                "opens": {"value": total},
                "unique_users": {"value": 2 if total else 0},
            }
        }


class CountingSessions:
    def __init__(self, engine):
        self.engine, self.checkouts, self.open = engine, 0, 0

    def __call__(self):
        self.checkouts += 1
        return self._Session(self)

    class _Session(AsyncSession):
        def __init__(self, owner):
            super().__init__(owner.engine)
            self.owner = owner

        async def __aenter__(self):
            self.owner.open += 1
            return await super().__aenter__()

        async def __aexit__(self, *exc):
            try:
                return await super().__aexit__(*exc)
            finally:
                self.owner.open -= 1


async def add_interactions(engine, names, rows):
    """rows: {label: [(user_id, last_opened_at)]}."""
    by_label = {label: app_id for app_id, label in names.items()}
    async with engine.begin() as connection:
        for label, entries in rows.items():
            for user_id, when in entries:
                await connection.execute(
                    text(
                        "INSERT INTO hosted_application_user_interactions (app_id, user_id, last_opened_at) "
                        "VALUES (:a, :u, :t)"
                    ),
                    {"a": by_label[label], "u": user_id, "t": when},
                )


def setup(engine, names, figures=None, daily=None):
    sessions = CountingSessions(engine)
    es = FakeEs(figures, daily, on_call=lambda: es_open.append(sessions.open))
    es_open = []
    es.labels = dict(names)
    es.open_sessions = es_open
    return sessions, HostedUsageHandler(es), es, sessions


@pytest.fixture
def known_users(monkeypatch):
    """The users filter is expanded through the platform's user table (own tests); here every identifier is known."""

    async def expand(users):
        return list(users)

    monkeypatch.setattr(AnalyticsQueryPipeline, "_resolve_expanded_user_filters", staticmethod(expand))


def make_user(persona):
    flags, _ = PERSONAS[persona]
    return User(id=persona, is_auditor=bool(flags.get("is_auditor")))


def labels(page):
    return [item["name"] for item in page["items"]]


def timestamp_range(body):
    """The @timestamp range of a captured ES body, found by key so filter order does not matter."""
    return next(clause["range"]["@timestamp"] for clause in body["query"]["bool"]["filter"] if "range" in clause)


def test_list_columns_use_the_shared_column_types():
    types = {column["id"]: column["type"] for column in usage_service.LIST_COLUMNS}
    assert types["manageable"] == "boolean"  # like the other Insights tables' boolean columns
    assert types["opens"] == types["unique_users"] == "number"


COLUMN_IDS = ["app_id", "name", "project", "owner", "opens", "unique_users", "manageable"]


def rows_by_name(result):
    return {row["name"]: row for row in result["data"]["rows"]}


def names_of(result):
    return [row["name"] for row in result["data"]["rows"]]


def filter_clauses(body):
    return body["query"]["bool"]["filter"]


@pytest.mark.asyncio
async def test_list_is_a_tabular_response_with_the_filters_echoed(database, known_users):  # noqa: F811
    engine, _ = database
    names = await seeded(engine)
    repository, handler, _, _ = setup(engine, names, {"a1": (4, 1), "b1": (2, 2)})

    result = await usage_service.list_usage(
        repository, handler, make_user("admin"), time_period="last_7_days", users=["u1"], projects=["a"], per_page=2
    )

    assert [column["id"] for column in result["data"]["columns"]] == COLUMN_IDS
    applied = result["metadata"]["filters_applied"]
    assert (applied["time_period"], applied["users"], applied["projects"]) == ("last_7_days", ["u1"], ["a"])
    assert (result["pagination"]["page"], result["pagination"]["per_page"]) == (0, 2)
    assert result["pagination"]["total_count"] == 2


@pytest.mark.asyncio
async def test_list_rows_carry_the_figures_the_owner_name_and_manageable_and_no_all_time_columns(database):  # noqa: F811
    engine, _ = database
    names = await seeded(engine)
    await add_interactions(engine, names, {"a1": [("u1", NOW), ("u2", NOW)]})
    repository, handler, _, _ = setup(engine, names, {"a1": (4, 1)})

    result = await usage_service.list_usage(repository, handler, make_user("owner_a"))

    (row,) = result["data"]["rows"]
    assert row == {
        "app_id": row["app_id"],
        "name": "a1",
        "project": "a",
        "owner": row["owner"],
        "opens": 4,
        "unique_users": 1,
        "manageable": True,
    }
    assert UUID(row["app_id"]) and row["owner"]
    assert "all_time_unique_users" not in row and "last_opened_at" not in row
    assert {column["id"] for column in result["data"]["columns"]}.isdisjoint(
        {"all_time_unique_users", "last_opened_at"}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("persona", "manageable"),
    [
        ("admin", {"a1": True, "a2": True, "b1": True}),
        ("auditor", {"a1": False, "a2": False, "b1": False}),
        ("padmin_a", {"a1": True, "a2": True, "b1": False}),
        ("owner_a", {"a1": True, "a2": False, "b1": False}),
        ("member_a", {"a1": False, "a2": False, "b1": False}),
    ],
)
async def test_list_flags_the_apps_the_viewer_manages(database, persona, manageable):  # noqa: F811
    engine, _ = database
    names = await seeded(engine)
    repository, handler, _, _ = setup(engine, names, {"a1": (3, 1), "a2": (2, 1), "b1": (1, 1)})

    result = await usage_service.list_usage(repository, handler, make_user(persona))

    assert {name: row["manageable"] for name, row in rows_by_name(result).items()} == manageable


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("persona", "shown"),
    [
        ("admin", True),
        ("auditor", True),  # reads every open by role, so the app's identity too
        ("padmin_a", True),  # manages it
        ("member_a", False),  # opened it through the analytics scope but may neither read nor manage it
    ],
)
async def test_list_keeps_the_figures_but_hides_the_identity_of_an_app_the_viewer_may_neither_read_nor_manage(
    database,  # noqa: F811
    persona,
    shown,
):
    engine, _ = database
    names = await seeded(engine)
    async with engine.begin() as connection:  # a2 stops being shared
        await connection.execute(
            text("UPDATE hosted_applications SET shared = false, is_global = false WHERE name = 'a2'")
        )
    repository, handler, _, _ = setup(engine, names, {"a1": (3, 1), "a2": (2, 1)})

    result = await usage_service.list_usage(repository, handler, make_user(persona))

    by_figures = {row["opens"]: row for row in result["data"]["rows"]}
    assert set(by_figures) == {3, 2}  # the row stays, so totals and paging do not change
    assert result["pagination"]["total_count"] == 2
    private = by_figures[2]
    assert UUID(private["app_id"]) and private["unique_users"] == 1
    if shown:
        assert (private["name"], private["project"]) == ("a2", "a") and private["owner"]
    else:
        assert (private["name"], private["project"], private["owner"]) == (None, None, None)
        assert private["manageable"] is False
    assert by_figures[3]["name"] == "a1"  # a shared app stays visible to the same viewer


@pytest.mark.asyncio
async def test_list_reaches_elasticsearch_through_the_secure_query_with_the_common_filters(database, known_users):  # noqa: F811
    engine, _ = database
    names = await seeded(engine)
    repository, handler, es, _ = setup(engine, names, {"a1": (1, 1)})

    await usage_service.list_usage(
        repository, handler, make_user("admin"), users=["u-filter"], projects=["proj-filter"]
    )

    (body,) = es.bodies
    clauses = json.dumps(body["query"])  # the secure query puts the project filter in `must`
    assert "hosted_application_open_total" in clauses
    assert "published_view" in clauses
    assert "u-filter" in clauses and "proj-filter" in clauses
    assert body["aggs"]["apps"]["terms"]["field"] == "attributes.hosted_app_id.keyword"


@pytest.mark.asyncio
async def test_list_sorts_by_opens_or_unique_users(database):  # noqa: F811
    engine, _ = database
    names = await seeded(engine)
    figures = {"a1": (5, 1), "a2": (6, 3), "b1": (2, 9)}
    repository, handler, es, _ = setup(engine, names, figures)
    admin = make_user("admin")

    by_opens = await usage_service.list_usage(repository, handler, admin, sort="opens")
    by_users = await usage_service.list_usage(repository, handler, admin, sort="unique_users")
    unknown = await usage_service.list_usage(repository, handler, admin, sort="name")

    assert names_of(by_opens) == ["a2", "a1", "b1"]
    assert names_of(by_users) == ["b1", "a2", "a1"]
    assert names_of(unknown) == names_of(by_opens)
    assert es.bodies[1]["aggs"]["apps"]["terms"]["order"] == [{"unique_users": "desc"}, {"_key": "asc"}]


@pytest.mark.asyncio
async def test_list_pages_from_the_ranking(database):  # noqa: F811
    engine, _ = database
    names = await seeded(engine)
    repository, handler, es, _ = setup(engine, names, {"a1": (5, 1), "a2": (4, 1), "b1": (3, 1)})
    admin = make_user("admin")

    pages = [await usage_service.list_usage(repository, handler, admin, page=page, per_page=2) for page in (0, 1, 2)]

    assert [names_of(page) for page in pages] == [["a1", "a2"], ["b1"], []]
    assert [body["aggs"]["apps"]["terms"]["size"] for body in es.bodies] == [2, 4, 6]
    assert {page["pagination"]["total_count"] for page in pages} == {3}


@pytest.mark.asyncio
async def test_list_leaves_out_apps_that_are_gone_or_not_active_and_does_not_list_apps_without_opens(database):  # noqa: F811
    engine, _ = database
    names = await seeded(engine)
    names[uuid4()] = "ghost"  # opened in the metrics store, absent from PostgreSQL (purged and removed)
    repository, handler, es, _ = setup(engine, names, {"a1": (5, 1), "a3": (9, 9), "ghost": (7, 7)})

    result = await usage_service.list_usage(repository, handler, make_user("admin"))

    assert names_of(result) == ["a1"]  # a3 is purging, ghost is unknown, a2 and b1 have no opens
    assert result["pagination"]["total_count"] == 3  # the total is the metrics store's own count


@pytest.mark.asyncio
async def test_list_deep_page_past_the_bucket_cap_is_an_empty_page_not_an_error(database):  # noqa: F811
    from codemie.service.analytics.query_pipeline import BUCKET_SELECTOR_FETCH_SIZE

    engine, _ = database
    names = await seeded(engine)
    repository, handler, es, _ = setup(engine, names, {"a1": (5, 1), "a2": (4, 1)})

    result = await usage_service.list_usage(repository, handler, make_user("admin"), page=100_000, per_page=1000)

    assert result["data"]["rows"] == []
    assert es.bodies[0]["aggs"]["apps"]["terms"]["size"] == BUCKET_SELECTOR_FETCH_SIZE
    assert result["pagination"]["total_count"] == 2  # the total is still the metrics store's own count


@pytest.mark.asyncio
async def test_list_without_opens_is_an_empty_table(database):  # noqa: F811
    engine, _ = database
    names = await seeded(engine)
    repository, handler, _, _ = setup(engine, names)

    result = await usage_service.list_usage(repository, handler, make_user("admin"))

    assert result["data"]["rows"] == []
    assert result["pagination"]["total_count"] == 0


@pytest.mark.asyncio
async def test_list_postgres_is_read_once_after_elasticsearch_and_released_before_it(database):  # noqa: F811
    engine, _ = database
    names = await seeded(engine)
    repository, handler, es, sessions = setup(engine, names, {"a1": (1, 1)})

    await usage_service.list_usage(repository, handler, make_user("admin"))

    assert es.open_sessions == [0]
    assert sessions.checkouts == 1


@pytest.mark.asyncio
async def test_list_follows_the_repository_when_elasticsearch_is_down(database):  # noqa: F811
    from codemie.core.exceptions import ExtendedHTTPException

    engine, _ = database
    names = await seeded(engine)
    sessions, _, _, _ = setup(engine, names)

    with pytest.raises(ExtendedHTTPException) as raised:
        await usage_service.list_usage(sessions, HostedUsageHandler(DownEs()), make_user("admin"))
    assert raised.value.code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("persona", "label", "allowed"),
    [
        ("admin", "b1", True),
        ("auditor", "b1", True),
        ("padmin_a", "a2", True),
        ("padmin_a", "b1", False),
        ("padmin_a_owner_b", "b1", True),
        ("owner_a", "a1", True),
        ("owner_a", "a2", False),
        ("member_a", "a2", False),
        ("external", "a1", False),
        ("admin", "a3", False),  # purging
    ],
)
async def test_one_app_scope_matrix_refused_equals_missing(database, persona, label, allowed):  # noqa: F811
    engine, _ = database
    names = await seeded(engine)
    app_id = next(k for k, v in names.items() if v == label)
    repository, handler, es, _ = setup(engine, names, daily={"2026-11-15": (3, 1)})
    user = make_user(persona)

    if allowed:
        result = await usage_service.app_usage(repository, handler, user, str(app_id))
        assert result["app_id"] == str(app_id)
        return
    with pytest.raises(HostedApplicationError) as refused:
        await usage_service.app_usage(repository, handler, user, str(app_id))
    with pytest.raises(HostedApplicationError) as missing:
        await usage_service.app_usage(repository, handler, user, str(uuid4()))
    with pytest.raises(HostedApplicationError) as garbage:
        await usage_service.app_usage(repository, handler, user, "not-a-uuid")
    signature = lambda error: (error.value.code, error.value.message, error.value.status)  # noqa: E731
    assert signature(refused) == signature(missing) == signature(garbage) == ("NOT_FOUND", "Application not found", 404)
    assert es.bodies == []


def bucket_map(result):
    return {bucket["start"]: (bucket["opens"], bucket["unique_users"]) for bucket in result["buckets"]}


@pytest.mark.asyncio
async def test_one_app_daily_view_zero_fills_30_days_and_keeps_all_time_apart(database):  # noqa: F811
    engine, _ = database
    names = await seeded(engine)
    app_id = next(k for k, v in names.items() if v == "a1")
    old = ONE_APP_NOW - timedelta(days=200)
    await add_interactions(engine, names, {"a1": [("u1", old), ("u2", old), ("u3", old)]})
    repository, handler, es, sessions = setup(engine, names, daily={"2026-10-20": (2, 1), "2026-11-18": (1, 1)})

    result = await usage_service.app_usage(repository, handler, make_user("admin"), app_id)

    starts = [bucket["start"] for bucket in result["buckets"]]
    assert (len(starts), starts[0], starts[-1]) == (30, "2026-10-20", "2026-11-18")
    assert (bucket_map(result)["2026-10-20"], bucket_map(result)["2026-11-01"], bucket_map(result)["2026-11-18"]) == (
        (2, 1),
        (0, 0),
        (1, 1),
    )
    assert (result["view"], result["interval"]) == ("daily_30d", "day")
    assert (result["period_start"], result["period_end"]) == ("2026-10-20T00:00:00+00:00", ONE_APP_NOW.isoformat())
    assert (result["opens"], result["unique_users"]) == (3, 2)
    assert result["all_time_unique_users"] == 3 and result["last_opened_at"] == old.isoformat()
    assert timestamp_range(es.bodies[0])["gte"] == "2026-10-20T00:00:00+00:00"
    assert es.bodies[0]["aggs"]["buckets"]["date_histogram"]["calendar_interval"] == "day"
    assert es.open_sessions == [0] and sessions.checkouts <= 2


@pytest.mark.asyncio
async def test_one_app_weekly_view_has_week_buckets(database):  # noqa: F811
    engine, _ = database
    names = await seeded(engine)
    repository, handler, es, _ = setup(engine, names, daily={"2026-11-09": (5, 3)})

    result = await usage_service.app_usage(repository, handler, make_user("admin"), next(iter(names)), view="weekly_6m")

    starts = [bucket["start"] for bucket in result["buckets"]]
    assert (starts[0], starts[-1], result["interval"]) == ("2026-05-18", "2026-11-16", "week")
    assert result["period_start"] == "2026-05-18T00:00:00+00:00"
    assert bucket_map(result)["2026-11-09"] == (5, 3)
    assert es.bodies[0]["aggs"]["buckets"]["date_histogram"]["calendar_interval"] == "week"


@pytest.mark.asyncio
async def test_one_app_bucket_uniques_do_not_add_up_to_the_period_figure(database):  # noqa: F811
    engine, _ = database
    names = await seeded(engine)
    repository, handler, _, _ = setup(engine, names, daily={"2026-11-10": (2, 2), "2026-11-11": (2, 2)})

    result = await usage_service.app_usage(repository, handler, make_user("admin"), next(iter(names)))

    assert bucket_map(result)["2026-11-10"][1] + bucket_map(result)["2026-11-11"][1] == 4
    assert result["unique_users"] == 2  # the period's own cardinality


@pytest.mark.asyncio
async def test_one_app_does_not_use_the_common_time_parser(database, window):  # noqa: F811
    engine, _ = database
    names = await seeded(engine)
    repository, handler, _, _ = setup(engine, names)

    await usage_service.app_usage(repository, handler, make_user("admin"), next(iter(names)))

    assert window.calls == []


@pytest.mark.asyncio
async def test_one_app_query_has_no_role_based_or_user_or_project_filter(database):  # noqa: F811
    engine, _ = database
    names = await seeded(engine)
    app_id = next(k for k, v in names.items() if v == "a1")
    repository, handler, es, _ = setup(engine, names, daily={"2026-11-16": (2, 1)})

    await usage_service.app_usage(repository, handler, make_user("owner_a"), str(app_id))

    (body,) = es.bodies
    clauses = filter_clauses(body)
    assert len(clauses) == 4  # metric, purpose, time range and the one application: every user who opened it
    assert {"term": {"attributes.hosted_app_id.keyword": str(app_id)}} in clauses
    assert "must" not in body["query"]["bool"]


@pytest.mark.asyncio
async def test_one_app_without_any_data_is_zero_and_last_open_is_null(database):  # noqa: F811
    engine, _ = database
    names = await seeded(engine)
    repository, handler, _, _ = setup(engine, names)

    result = await usage_service.app_usage(repository, handler, make_user("admin"), next(iter(names)))

    assert len(result["buckets"]) == 30 and set(bucket_map(result).values()) == {(0, 0)}
    assert (result["opens"], result["unique_users"], result["all_time_unique_users"]) == (0, 0, 0)
    assert result["last_opened_at"] is None


def walk(value):
    if isinstance(value, dict):
        for key, inner in value.items():
            yield key
            yield from walk(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from walk(inner)
    else:
        yield value


@pytest.mark.asyncio
async def test_responses_carry_no_user_name_email_or_id(database):  # noqa: F811
    engine, _ = database
    names = await seeded(engine)
    await add_interactions(engine, names, {"a1": [("owner_a", NOW), ("viewer_b", NOW)]})
    repository, handler, _, _ = setup(engine, names, {"a1": (2, 2)}, daily={"2026-11-16": (2, 1)})
    admin = make_user("admin")

    listing = await usage_service.list_usage(repository, handler, admin)
    detail = await usage_service.app_usage(repository, handler, admin, next(iter(names)))

    for payload in (listing, detail):
        flat = [str(item) for item in walk(payload)]
        for key in ("user_id", "email", "user_name", "username", "viewer_b", "viewer_b@example.com"):
            assert key not in flat
        assert not any("@example.com" in item for item in flat)
    for item in listing["data"]["rows"]:
        assert set(item) == set(COLUMN_IDS)
    assert json.dumps(detail)  # JSON-serialisable as is
    assert UUID(detail["app_id"])


class DownEs:
    async def execute_aggregation_query(self, body, **_):
        from fastapi import status

        from codemie.core.exceptions import ExtendedHTTPException

        raise ExtendedHTTPException(code=status.HTTP_503_SERVICE_UNAVAILABLE, message="down")


@pytest.mark.asyncio
async def test_an_unavailable_elasticsearch_keeps_the_postgres_figures_of_one_app_and_marks_the_period(database):  # noqa: F811
    engine, _ = database
    names = await seeded(engine)
    app_id = next(k for k, v in names.items() if v == "a1")
    await add_interactions(engine, names, {"a1": [("u1", ONE_APP_NOW - timedelta(days=3))]})
    sessions, _, _, _ = setup(engine, names)

    detail = await usage_service.app_usage(sessions, HostedUsageHandler(DownEs()), make_user("admin"), app_id)

    assert detail["period_available"] is False
    assert detail["opens"] is None and detail["buckets"] == []
    assert detail["all_time_unique_users"] == 1


@pytest.mark.asyncio
async def test_list_window_comes_from_time_parser(database, window):  # noqa: F811
    engine, _ = database
    names = await seeded(engine)
    repository, handler, es, _ = setup(engine, names)
    start, end = datetime(2026, 11, 1, tzinfo=timezone.utc), datetime(2026, 11, 10, tzinfo=timezone.utc)
    window.value = (start, end)

    page = await usage_service.list_usage(
        repository, handler, make_user("admin"), time_period="last_7_days", start_date=start, end_date=end
    )

    assert window.calls == [("last_7_days", start, end)]
    assert page["metadata"]["filters_applied"]["time_period"] == "last_7_days"
    assert all(timestamp_range(b)["gte"] == start.isoformat() for b in es.bodies)
