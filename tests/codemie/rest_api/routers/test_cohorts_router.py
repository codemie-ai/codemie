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

"""HTTP tests for the platform-admin cohort router (EPMCDME-19240)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, Request
from fastapi.routing import APIRoute
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from codemie.configs import config
from codemie.core.exceptions import ExtendedHTTPException
from codemie.repository.user_enrichment_repository import CohortUserSearch
from codemie.rest_api.models.user_management import UserEnrichment
from codemie.rest_api.routers import cohorts as cohorts_module
from codemie.rest_api.security.authentication import admin_access_only, authenticate
from codemie.rest_api.security.user import User

ROLES = {
    "admin": {"is_admin": True, "is_maintainer": False},
    "maintainer": {"is_admin": False, "is_maintainer": True},
    "user": {"is_admin": False, "is_maintainer": False},
}


def _make_user(role: str) -> User:
    return User(id=f"{role}-1", username=role, email=f"{role}@example.com", **ROLES[role])


async def _http_exception_handler(_: Request, exc: ExtendedHTTPException) -> JSONResponse:
    # rest_api.main owns the real handler but imports the whole app; only the status matters here.
    return JSONResponse(status_code=exc.code, content={"error": {"message": exc.message}})


@pytest.fixture(autouse=True)
def _cohorts_on():
    """Cohorts switched on unless a test says otherwise; the tests never depend on customer-config.yaml."""
    with patch.object(cohorts_module, "customer_config") as cfg:
        cfg.is_feature_enabled.return_value = True
        yield cfg


@pytest.fixture
def http():
    holder: dict[str, User] = {}
    app = FastAPI()
    app.include_router(cohorts_module.router)
    app.add_exception_handler(ExtendedHTTPException, _http_exception_handler)

    async def _identity(request: Request) -> User:
        request.state.user = holder["user"]
        return holder["user"]

    app.dependency_overrides[authenticate] = _identity

    repo = cohorts_module.user_enrichment_repository
    row = UserEnrichment(
        email="a@x.com",
        user_id="u1",
        first_name="Ann",
        last_name="Lee",
        country="PL",
        job_title="Dev",
        primary_skill="Python",
        job_title_group="Eng",
        job_function="secret-function",
        city="Warsaw",
    )
    with (
        patch.object(config, "ENV", "dev"),
        patch.object(cohorts_module, "get_async_session", return_value=MagicMock()),
        patch.object(repo, "search_users", new=AsyncMock(return_value=([row], 1))) as search,
        patch.object(repo, "distinct_values", new=AsyncMock(return_value=["PL", "DE"])) as distinct,
    ):
        client = TestClient(app)

        def call(role: str, url: str):
            holder["user"] = _make_user(role)
            return client.get(url)

        call.search = search
        call.distinct = distinct
        call.client = client
        call.holder = holder
        yield call


def test_non_admin_gets_403_on_user_list(http):
    response = http("user", "/v1/admin/enrichment-users")
    assert response.status_code == 403, response.text


def test_non_admin_gets_403_on_values(http):
    response = http("user", "/v1/admin/enrichment-values?attribute=country")
    assert response.status_code == 403, response.text


@pytest.mark.parametrize("role", ["admin", "maintainer"])
def test_admin_lists_users_with_total_and_minimal_fields(http, role):
    response = http(role, "/v1/admin/enrichment-users?q=an&country=PL&country=DE&page=1&per_page=50")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 1
    assert body["page"] == 1
    assert body["per_page"] == 50
    assert body["items"] == [
        {
            "email": "a@x.com",
            "name": None,
            "first_name": "Ann",
            "last_name": "Lee",
            "country": "PL",
            "job_title": "Dev",
            "primary_skill": "Python",
            "job_title_group": "Eng",
            "in_cohort": False,
        }
    ]
    assert body["in_cohort_total"] == 0
    args = http.search.call_args.args
    assert args[1:] == ("an", {"country": ["PL", "DE"]}, 1, 50)


def test_user_list_for_a_cohort_marks_its_members(http):
    blank = dict.fromkeys(
        ("name", "first_name", "last_name", "country", "job_title", "primary_skill", "job_title_group")
    )
    rows = [
        SimpleNamespace(email="a@x.com", in_cohort=True, **blank),
        SimpleNamespace(email="b@x.com", in_cohort=False, **blank),
    ]
    result = CohortUserSearch(rows=rows, total=40, member_total=12)
    repo = cohorts_module.user_enrichment_repository
    with patch.object(repo, "search_users_for_cohort", new=AsyncMock(return_value=result)) as search:
        response = http("admin", "/v1/admin/enrichment-users?cohort_id=c1&q=an&country=PL&page=1&per_page=50")

    assert response.status_code == 200, response.text
    body = response.json()
    assert [(i["email"], i["in_cohort"]) for i in body["items"]] == [("a@x.com", True), ("b@x.com", False)]
    assert (body["total"], body["in_cohort_total"]) == (40, 12)
    assert search.call_args.args[1:] == ("c1", "an", {"country": ["PL"]}, 1, 50)
    http.search.assert_not_called()


def test_default_page_size_is_20(http):
    response = http("admin", "/v1/admin/enrichment-users")
    assert response.json()["per_page"] == 20
    assert response.json()["page"] == 0


@pytest.mark.parametrize("per_page", [1, 10, 20, 100])
def test_page_size_in_range_is_accepted(http, per_page):
    response = http("admin", f"/v1/admin/enrichment-users?per_page={per_page}")
    assert response.status_code == 200, response.text
    assert response.json()["per_page"] == per_page


@pytest.mark.parametrize("per_page", [0, 101])
def test_page_size_outside_range_is_rejected(http, per_page):
    response = http("admin", f"/v1/admin/enrichment-users?per_page={per_page}")
    assert response.status_code == 422, response.text


def test_distinct_values_returns_values(http):
    response = http("admin", "/v1/admin/enrichment-values?attribute=country&q=p")

    assert response.status_code == 200, response.text
    assert response.json() == {"attribute": "country", "values": ["PL", "DE"]}


def test_distinct_values_rejects_non_allow_listed_attribute(http):
    response = http("admin", "/v1/admin/enrichment-values?attribute=city")
    assert response.status_code == 400, response.text
    http.distinct.assert_not_called()


def test_every_route_carries_the_admin_dependency():
    """Guards routes added later: the router-level dependencies must apply to every route."""
    routes = [r for r in cohorts_module.router.routes if isinstance(r, APIRoute)]
    assert routes
    for route in routes:
        calls = {d.call for d in route.dependant.dependencies}
        assert admin_access_only in calls, f"{route.path} lacks admin_access_only"
        assert authenticate in calls, f"{route.path} lacks authenticate"


# --- creation and polling (EPMCDME-19240 task 5) -----------------------------

from codemie.core.exceptions import NotFoundException  # noqa: E402
from codemie.service.cohort import cohort_service  # noqa: E402

NOTICE = "Cohort model enforcement is disabled on this deployment"

CREATE_BODY = {"name": "Team", "filters": {"country": ["PL"]}, "exceptions": ["x@x.com"], "chosen_ids": ["a@x.com"]}


@pytest.fixture
def cohort_http(http):
    """http fixture plus a client able to POST, with the service layer stubbed."""
    from datetime import datetime

    cohort = MagicMock(id="c1", status="Creating", failure_reason=None, member_count=0)
    cohort.name = "Team"
    detail = cohort_service.CohortListItem(
        "c1", "Team", "custom", {"country": "PL", "job_title": "Mixed"}, 3, ["gpt"], "Ready", None, default_model="gpt"
    )
    with (
        patch.object(cohort_service, "create_cohort", new=AsyncMock(return_value=cohort)) as create,
        patch.object(cohort_service, "run_creation", new=AsyncMock()) as run,
        patch.object(cohort_service, "get_cohort", new=AsyncMock(return_value=detail)) as get_status,
    ):
        app_client = http.client

        def call(role: str, method: str, url: str, **kw):
            http.holder["user"] = _make_user(role)
            return app_client.request(method, url, **kw)

        call.create, call.run, call.get_status = create, run, get_status
        call.now = datetime.utcnow
        yield call


def test_non_admin_gets_403_on_create(cohort_http):
    response = cohort_http("user", "POST", "/v1/admin/cohorts", json=CREATE_BODY)
    assert response.status_code == 403, response.text
    cohort_http.create.assert_not_called()


def test_non_admin_gets_403_on_status_poll(cohort_http):
    response = cohort_http("user", "GET", "/v1/admin/cohorts/c1")
    assert response.status_code == 403, response.text


def test_create_returns_creating_at_once_with_no_user_list_and_schedules_task(cohort_http):
    response = cohort_http("admin", "POST", "/v1/admin/cohorts", json=CREATE_BODY)

    assert response.status_code == 202, response.text
    assert response.json() == {
        "id": "c1",
        "name": "Team",
        "status": "Creating",
        "failure_reason": None,
        "member_count": 0,
        "model_enforcement_enabled": True,
        "model_enforcement_notice": None,
    }
    assert cohort_http.create.call_args.args[1:] == (
        "Team",
        cohort_service.CohortSelection({"country": ["PL"]}, ["x@x.com"], ["a@x.com"]),
    )
    cohort_http.run.assert_awaited_once_with(
        "c1", cohort_service.CohortSelection({"country": ["PL"]}, ["x@x.com"], ["a@x.com"])
    )


def test_create_rejects_a_user_list_in_the_body(cohort_http):
    body = {**CREATE_BODY, "users": [{"email": "a@x.com"}]}
    response = cohort_http("admin", "POST", "/v1/admin/cohorts", json=body)
    assert response.status_code == 422, response.text


@pytest.mark.parametrize(
    "error,code",
    [(cohort_service.CohortValidationError("bad"), 400), (cohort_service.DuplicateCohortNameError("dup"), 409)],
)
def test_create_maps_validation_errors_and_schedules_nothing(cohort_http, error, code):
    cohort_http.create.side_effect = error
    response = cohort_http("admin", "POST", "/v1/admin/cohorts", json=CREATE_BODY)
    assert response.status_code == code, response.text
    cohort_http.run.assert_not_called()


def test_get_returns_the_cohort_in_its_list_shape_with_status(cohort_http):
    response = cohort_http("admin", "GET", "/v1/admin/cohorts/c1")
    assert response.status_code == 200, response.text
    assert response.json() == {
        "id": "c1",
        "name": "Team",
        "type": "custom",
        "attributes": {"country": "PL", "job_title": "Mixed"},
        "member_count": 3,
        "models": ["gpt"],
        "status": "Ready",
        "failure_reason": None,
        "mixed_values": {},
        "default_model": "gpt",
        "model_enforcement_enabled": True,
        "model_enforcement_notice": None,
    }


def test_poll_unknown_cohort_is_404(cohort_http):
    cohort_http.get_status.side_effect = NotFoundException("nope")
    response = cohort_http("admin", "GET", "/v1/admin/cohorts/zzz")
    assert response.status_code == 404, response.text


def test_non_admin_gets_403_on_models_routes_and_by_user(cohort_http):
    for method, url, kw in (
        ("PUT", "/v1/admin/cohorts/c1/models", {"json": {"models": ["m"]}}),
        ("DELETE", "/v1/admin/cohorts/c1/models", {}),
        ("GET", "/v1/admin/cohorts/by-user?email=a@x.com", {}),
    ):
        assert cohort_http("user", method, url, **kw).status_code == 403, url


# --- editing (EPMCDME-19241) ------------------------------------------------


@pytest.fixture
def edit():
    result = cohort_service.CohortStatusResult("c1", "Core", "Ready", None, 7)
    with patch.object(cohort_service, "edit_cohort", new=AsyncMock(return_value=result)) as mock:
        yield mock


def test_non_admin_gets_403_on_edit(cohort_http, edit):
    assert cohort_http("user", "PATCH", "/v1/admin/cohorts/c1", json={"name": "Core"}).status_code == 403
    edit.assert_not_called()


def test_edit_returns_the_saved_cohort_and_schedules_nothing(cohort_http, edit):
    body = {"name": "Core", "filters": {"country": ["PL"]}, "exceptions": ["x@x.com"], "chosen_ids": ["a@x.com"]}

    response = cohort_http("admin", "PATCH", "/v1/admin/cohorts/c1", json=body)

    assert response.status_code == 200, response.text
    assert response.json() == {
        "id": "c1",
        "name": "Core",
        "status": "Ready",
        "failure_reason": None,
        "member_count": 7,
        "model_enforcement_enabled": True,
        "model_enforcement_notice": None,
    }
    selection = cohort_service.CohortSelection({"country": ["PL"]}, ["x@x.com"], ["a@x.com"])
    assert edit.call_args.args[1:] == ("c1", selection)
    assert edit.call_args.kwargs == {"name": "Core"}
    cohort_http.run.assert_not_called()


@pytest.mark.parametrize("body", [{}, {"name": None}])
def test_edit_without_a_name_keeps_it(cohort_http, edit, body):
    response = cohort_http("admin", "PATCH", "/v1/admin/cohorts/c1", json=body)

    assert response.status_code == 200, response.text
    assert edit.call_args.args[2] == cohort_service.CohortSelection({}, [], [])
    assert edit.call_args.kwargs == {"name": None}


@pytest.mark.parametrize(
    "error,code,message",
    [
        (cohort_service.CohortValidationError("bad"), 400, "Invalid cohort request"),
        (cohort_service.DuplicateCohortNameError("dup"), 409, "Cohort name already in use"),
        (NotFoundException("nope"), 404, "Cohort not found"),
    ],
)
def test_edit_maps_errors(cohort_http, edit, error, code, message):
    edit.side_effect = error

    response = cohort_http("admin", "PATCH", "/v1/admin/cohorts/c1", json={"name": "Core"})

    assert response.status_code == code, response.text
    assert response.json()["error"]["message"] == message


@pytest.mark.parametrize(
    "body",
    [
        {"users": ["a@x.com"]},
        {"name": ""},
        {"exceptions": ["a@x.com"] * (config.COHORT_MAX_SELECTION + 1)},
        {"chosen_ids": ["a@x.com"] * (config.COHORT_MAX_SELECTION + 1)},
        {"filters": {"country": ["PL"] * (config.COHORT_MAX_SELECTION + 1)}},
    ],
    ids=["unknown-field", "empty-name", "exceptions", "chosen-ids", "filter-values"],
)
def test_edit_rejects_a_malformed_body_before_the_service(cohort_http, edit, body):
    response = cohort_http("admin", "PATCH", "/v1/admin/cohorts/c1", json=body)

    assert response.status_code == 422, response.text
    edit.assert_not_called()


# --- admin success paths for by-user and models routes (review CR-005) ------


def test_admin_by_user_returns_cohorts(cohort_http):
    item = cohort_service.UserCohortItem("c1", "Team", "custom", ["m1"], "m1")
    with patch.object(cohort_service, "cohorts_for_user", new=AsyncMock(return_value=[item])) as lookup:
        response = cohort_http("admin", "GET", "/v1/admin/cohorts/by-user?email=a@x.com")

    assert response.status_code == 200, response.text
    assert response.json() == {
        "items": [{"id": "c1", "name": "Team", "type": "custom", "models": ["m1"], "default_model": "m1"}],
        "model_enforcement_enabled": True,
        "model_enforcement_notice": None,
    }
    assert lookup.call_args.args[1] == "a@x.com"


def test_admin_set_models_returns_saved_deployment_names(cohort_http):
    saved = cohort_service.SavedModels(["dep-1"], "dep-1")
    with patch.object(cohort_service, "set_models", new=AsyncMock(return_value=saved)) as save:
        response = cohort_http(
            "admin", "PUT", "/v1/admin/cohorts/c1/models", json={"models": ["m1"], "default_model": "m1"}
        )

    assert response.status_code == 200, response.text
    assert response.json() == {
        "id": "c1",
        "models": ["dep-1"],
        "default_model": "dep-1",
        "model_enforcement_enabled": True,
        "model_enforcement_notice": None,
    }
    assert save.call_args.args[1:] == ("c1", ["m1"], "m1")


def test_admin_set_models_without_a_default_reaches_the_service_for_its_400(cohort_http):
    error = cohort_service.CohortValidationError("A default model is required")
    with patch.object(cohort_service, "set_models", new=AsyncMock(side_effect=error)) as save:
        response = cohort_http("admin", "PUT", "/v1/admin/cohorts/c1/models", json={"models": ["m1"]})

    assert response.status_code == 400, response.text
    assert save.call_args.args[1:] == ("c1", ["m1"], None)


def test_admin_list_returns_the_defaults_of_cohorts_and_orphaned_assignments(cohort_http):
    item = cohort_service.CohortListItem("c1", "Team", "custom", {}, 3, ["dep-1"], "Ready", None, default_model="dep-1")
    orphan = cohort_service.OrphanedAssignment("predefined:x", "country", "FR", ["dep-2"], "dep-2")
    result = cohort_service.CohortListResult(items=[item], total=1, orphaned=[orphan])
    with patch.object(cohort_service, "list_cohorts", new=AsyncMock(return_value=result)):
        body = cohort_http("admin", "GET", "/v1/admin/cohorts").json()

    assert [i["default_model"] for i in body["items"]] == ["dep-1"]
    assert [o["default_model"] for o in body["orphaned"]] == ["dep-2"]


@pytest.mark.parametrize(
    "error,code",
    [(cohort_service.CohortValidationError("bad"), 400), (NotFoundException("nope"), 404)],
)
def test_admin_set_models_maps_errors(cohort_http, error, code):
    with patch.object(cohort_service, "set_models", new=AsyncMock(side_effect=error)):
        response = cohort_http("admin", "PUT", "/v1/admin/cohorts/c1/models", json={"models": ["m1"]})
    assert response.status_code == code, response.text


def test_admin_clear_models_is_204_and_404_for_unknown(cohort_http):
    with patch.object(cohort_service, "clear_models", new=AsyncMock()) as clear:
        assert cohort_http("admin", "DELETE", "/v1/admin/cohorts/c1/models").status_code == 204
    clear.assert_awaited_once()
    with patch.object(cohort_service, "clear_models", new=AsyncMock(side_effect=NotFoundException("nope"))):
        assert cohort_http("admin", "DELETE", "/v1/admin/cohorts/zzz/models").status_code == 404


# --- request bounds (review CR-002) -----------------------------------------


def test_create_rejects_oversized_selection_lists_before_the_service(cohort_http):
    limit = cohorts_module.config.COHORT_MAX_SELECTION
    body = {**CREATE_BODY, "chosen_ids": [f"u{i}@x.com" for i in range(limit + 1)]}
    response = cohort_http("admin", "POST", "/v1/admin/cohorts", json=body)
    assert response.status_code == 422, response.text
    cohort_http.create.assert_not_called()


def test_create_with_a_real_session_reads_the_cohort_before_the_session_closes(http):
    """Regression: the default AsyncSession expires objects on commit, so reading the created cohort after
    the session block closed raised DetachedInstanceError and every POST /cohorts returned 500."""
    from contextlib import asynccontextmanager

    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.pool import StaticPool

    from codemie.repository.cohort_repository import cohort_repository
    from codemie.rest_api.models.cohort import Cohort

    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)

    @event.listens_for(engine.sync_engine, "connect")
    def _attach(dbapi_connection, _record):
        dbapi_connection.execute("ATTACH DATABASE ':memory:' AS codemie")

    @asynccontextmanager
    async def real_session():
        async with engine.begin() as conn:
            await conn.run_sync(lambda c: Cohort.__table__.create(c, checkfirst=True))
        async with AsyncSession(engine) as session:  # expire_on_commit=True, as in get_async_session
            yield session

    async def create_through_repository(session, name, *_args, **_kwargs):
        return await cohort_repository.create(session, name)

    with (
        patch.object(cohorts_module, "get_async_session", new=real_session),
        patch.object(cohort_service, "create_cohort", new=create_through_repository),
        patch.object(cohort_service, "run_creation", new=AsyncMock()) as run,
    ):
        http.holder["user"] = _make_user("admin")
        response = http.client.post("/v1/admin/cohorts", json=CREATE_BODY)

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["name"] == "Team"
    assert body["status"] == "Creating"
    assert body["failure_reason"] is None
    assert body["member_count"] == 0
    run.assert_awaited_once_with(
        body["id"], cohort_service.CohortSelection({"country": ["PL"]}, ["x@x.com"], ["a@x.com"])
    )


# --- enforcement-disabled indication (EPMCDME-19241 AC13) -------------------


def _flag(enabled: bool):
    return patch.object(
        cohorts_module, "customer_config", MagicMock(is_feature_enabled=MagicMock(return_value=enabled))
    )


def _responses(cohort_http, enabled: bool) -> dict[str, dict]:
    list_result = cohort_service.CohortListResult(items=[], total=0, orphaned=[])
    item = cohort_service.UserCohortItem("c1", "Team", "custom", ["m1"])
    members_result = cohort_service.CohortMembersResult(items=[], total=0)
    out = {}
    with (
        _flag(enabled),
        patch.object(cohort_service, "list_cohorts", new=AsyncMock(return_value=list_result)),
        patch.object(cohort_service, "cohorts_for_user", new=AsyncMock(return_value=[item])),
        patch.object(
            cohort_service, "set_models", new=AsyncMock(return_value=cohort_service.SavedModels(["dep-1"], "dep-1"))
        ),
        patch.object(cohort_service, "list_members", new=AsyncMock(return_value=members_result)),
    ):
        out["list"] = cohort_http("admin", "GET", "/v1/admin/cohorts")
        out["get"] = cohort_http("admin", "GET", "/v1/admin/cohorts/c1")
        out["by_user"] = cohort_http("admin", "GET", "/v1/admin/cohorts/by-user?email=a@x.com")
        out["put_models"] = cohort_http("admin", "PUT", "/v1/admin/cohorts/c1/models", json={"models": ["m1"]})
        out["members"] = cohort_http("admin", "GET", "/v1/admin/cohorts/c1/members")
    for response in out.values():
        assert response.status_code == 200, response.text
    return {k: v.json() for k, v in out.items()}


def test_flag_off_writes_are_refused_before_any_read(cohort_http):
    writes = {
        "edit_cohort": AsyncMock(),
        "set_models": AsyncMock(),
        "clear_models": AsyncMock(),
        "delete_cohort": AsyncMock(),
    }
    with (
        _flag(False),
        patch.object(cohorts_module, "get_async_session") as session,
        patch.multiple(cohort_service, **writes),
    ):
        responses = {
            "create": cohort_http("admin", "POST", "/v1/admin/cohorts", json=CREATE_BODY),
            "edit": cohort_http("admin", "PATCH", "/v1/admin/cohorts/c1", json={"name": "Core"}),
            "put_models": cohort_http("admin", "PUT", "/v1/admin/cohorts/c1/models", json={"models": ["m1"]}),
            "clear_models": cohort_http("admin", "DELETE", "/v1/admin/cohorts/c1/models"),
            "delete": cohort_http("admin", "DELETE", "/v1/admin/cohorts/c1"),
        }

    session.assert_not_called()
    for mock in (*writes.values(), cohort_http.create, cohort_http.run):
        mock.assert_not_called()
    for label, response in responses.items():
        assert response.status_code == 501, (label, response.text)
        assert response.json()["error"]["message"] == "Cohorts are switched off on this deployment", label


def test_flag_off_reads_return_nothing_and_read_nothing(cohort_http):
    reads = {
        "list_cohorts": AsyncMock(),
        "cohorts_for_user": AsyncMock(),
        "list_members": AsyncMock(),
    }
    with (
        _flag(False),
        patch.object(cohorts_module, "get_async_session") as session,
        patch.multiple(cohort_service, **reads),
    ):
        listed = cohort_http("admin", "GET", "/v1/admin/cohorts")
        by_user = cohort_http("admin", "GET", "/v1/admin/cohorts/by-user?email=a@x.com")
        members = cohort_http("admin", "GET", "/v1/admin/cohorts/c1/members")
        detail = cohort_http("admin", "GET", "/v1/admin/cohorts/c1")

    session.assert_not_called()
    for mock in (*reads.values(), cohort_http.get_status):
        mock.assert_not_called()
    disabled = {"model_enforcement_enabled": False, "model_enforcement_notice": NOTICE}
    assert listed.json() == {"items": [], "total": 0, "page": 0, "per_page": 20, "orphaned": [], **disabled}
    assert by_user.json() == {"items": [], **disabled}
    assert members.json() == {"items": [], "total": 0, "page": 0, "per_page": 20, **disabled}
    assert detail.status_code == 404, detail.text
    assert detail.json()["error"]["message"] == "Cohorts are switched off on this deployment"


def test_flag_on_responses_say_enforcement_is_enabled_without_notice(cohort_http):
    for label, body in _responses(cohort_http, True).items():
        assert body["model_enforcement_enabled"] is True, label
        assert body["model_enforcement_notice"] is None, label


@pytest.mark.parametrize(
    "path,expected",
    [
        ("/v1/admin/enrichment-users", {"items": [], "total": 0, "in_cohort_total": 0, "page": 0, "per_page": 20}),
        (
            "/v1/admin/enrichment-users?cohort_id=c1",
            {"items": [], "total": 0, "in_cohort_total": 0, "page": 0, "per_page": 20},
        ),
        ("/v1/admin/enrichment-values?attribute=country", {"attribute": "country", "values": []}),
    ],
)
def test_people_data_is_not_returned_while_cohorts_is_off(http, _cohorts_on, path, expected):
    _cohorts_on.is_feature_enabled.return_value = False

    response = http("admin", path)

    assert response.status_code == 200
    assert response.json() == expected
