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

"""Tests for EPMCDME-10682 schedulers REST API."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from codemie.repository.scheduler_run_repository import SchedulerRunRepository
from codemie.rest_api.models.scheduler_run import SchedulerRun, SchedulerFilterOptions
from codemie.service.scheduler_run_service import SchedulerRunService


# ── Helpers ───────────────────────────────────────────────────────────────────


def _make_run(scheduler_id: str = "sched-1", status: str = "completed") -> SchedulerRun:
    return SchedulerRun(
        id="run-1",
        scheduler_id=scheduler_id,
        status=status,
        trigger="scheduled",
        started_at=datetime(2026, 9, 9, 9, 0, 0, tzinfo=timezone.utc),
        finished_at=datetime(2026, 9, 9, 9, 0, 18, tzinfo=timezone.utc),
        duration_ms=18000,
    )


# ── Task 2: Repository ────────────────────────────────────────────────────────


def test_repository_get_by_id_returns_run():
    repo = SchedulerRunRepository()
    run = _make_run()
    mock_session = MagicMock()
    mock_session.__enter__ = MagicMock(return_value=mock_session)
    mock_session.__exit__ = MagicMock(return_value=False)
    mock_session.get.return_value = run
    with patch("codemie.repository.scheduler_run_repository.Session", return_value=mock_session):
        result = repo.get_by_id("run-1")
    assert result.id == "run-1"
    assert result.status == "completed"


def test_repository_get_by_id_returns_none_for_missing():
    repo = SchedulerRunRepository()
    mock_session = MagicMock()
    mock_session.__enter__ = MagicMock(return_value=mock_session)
    mock_session.__exit__ = MagicMock(return_value=False)
    mock_session.get.return_value = None
    with patch("codemie.repository.scheduler_run_repository.Session", return_value=mock_session):
        result = repo.get_by_id("nonexistent")
    assert result is None


# ── Task 3: SchedulerRunService ───────────────────────────────────────────────


def test_service_get_run_raises_not_found_for_missing():
    with patch("codemie.service.scheduler_run_service.SchedulerRunRepository") as mock_repo:
        mock_repo.return_value.get_by_id.return_value = None
        from codemie.core.exceptions import ExtendedHTTPException

        with pytest.raises(ExtendedHTTPException):
            SchedulerRunService().get_run("nonexistent-id")


def test_service_get_stats_returns_stats_model():
    with patch("codemie.service.scheduler_run_service.SchedulerRunRepository") as mock_repo:
        mock_repo.return_value.get_stats.return_value = {
            "total": 10,
            "completed": 8,
            "failed": 2,
            "running": 0,
            "cancelled": 0,
            "successRate": 80.0,
            "averageDurationMs": 5000.0,
        }
        stats = SchedulerRunService().get_stats({})
    assert stats.total == 10
    assert stats.successRate == 80.0


# ── Multi-status filtering ────────────────────────────────────────────────────


def test_repository_list_runs_multi_status_builds_in_clause():
    """list_runs with multiple statuses must use IN(...) not = :status."""
    repo = SchedulerRunRepository()
    captured: dict = {}

    def fake_connect():
        conn = MagicMock()
        conn.__enter__ = MagicMock(return_value=conn)
        conn.__exit__ = MagicMock(return_value=False)

        def fake_execute(stmt, *args, **kwargs):
            captured["sql"] = str(stmt)
            result = MagicMock()
            result.scalar_one.return_value = 0
            result.mappings.return_value.all.return_value = []
            return result

        conn.execute = fake_execute
        return conn

    mock_engine = MagicMock()
    mock_engine.connect.return_value = fake_connect()

    with patch.object(repo, "_get_engine", return_value=mock_engine):
        repo.list_runs(status=["completed", "failed"])

    sql = captured.get("sql", "")
    assert "IN (:status_0, :status_1)" in sql
    assert "= :status" not in sql


def test_repository_list_runs_single_status_uses_in_clause():
    """Even a single status value uses the IN(...) path."""
    repo = SchedulerRunRepository()
    captured: dict = {}

    def fake_connect():
        conn = MagicMock()
        conn.__enter__ = MagicMock(return_value=conn)
        conn.__exit__ = MagicMock(return_value=False)

        def fake_execute(stmt, *args, **kwargs):
            captured["sql"] = str(stmt)
            result = MagicMock()
            result.scalar_one.return_value = 0
            result.mappings.return_value.all.return_value = []
            return result

        conn.execute = fake_execute
        return conn

    mock_engine = MagicMock()
    mock_engine.connect.return_value = fake_connect()

    with patch.object(repo, "_get_engine", return_value=mock_engine):
        repo.list_runs(status=["completed"])

    sql = captured.get("sql", "")
    assert "IN (:status_0)" in sql


def test_router_parses_comma_separated_status():
    """Comma-separated status query param is split before reaching the service."""
    with patch("codemie.rest_api.routers.schedulers.SchedulerRunService") as mock_svc_cls:
        mock_svc = MagicMock()
        mock_svc_cls.return_value = mock_svc
        mock_svc.list_runs.return_value = ([], 0)

        from codemie.rest_api.routers.schedulers import list_scheduler_runs

        list_scheduler_runs(
            scheduler_id=None,
            status="completed,failed",
            resource_type=None,
            resource_id=None,
            date_from=None,
            date_to=None,
            sort_direction="desc",
            page=0,
            per_page=10,
        )

        _, kwargs = mock_svc.list_runs.call_args
        assert kwargs["status"] == ["completed", "failed"]


def test_router_passes_none_status_when_omitted():
    """Omitting status passes None to the service (no filter applied)."""
    with patch("codemie.rest_api.routers.schedulers.SchedulerRunService") as mock_svc_cls:
        mock_svc = MagicMock()
        mock_svc_cls.return_value = mock_svc
        mock_svc.list_runs.return_value = ([], 0)

        from codemie.rest_api.routers.schedulers import list_scheduler_runs

        list_scheduler_runs(
            scheduler_id=None,
            status=None,
            resource_type=None,
            resource_id=None,
            date_from=None,
            date_to=None,
            sort_direction="desc",
            page=0,
            per_page=10,
        )

        _, kwargs = mock_svc.list_runs.call_args
        assert kwargs["status"] is None


# ── Task 4: SchedulerSettingsService extensions ───────────────────────────────


def _scheduler_row(
    *,
    credential_type=None,
    setting_type=None,
    user_id: str = "u1",
    project_name: str = "p1",
):
    from codemie.rest_api.models.settings import CredentialValues
    from codemie_tools.base.models import CredentialTypes

    row = MagicMock()
    row.id = "sched-1"
    row.alias = "Daily Report"
    row.project_name = project_name
    row.user_id = user_id
    row.credential_type = CredentialTypes.SCHEDULER if credential_type is None else credential_type
    row.setting_type = setting_type
    row.credential_values = [CredentialValues(key="is_enabled", value=True)]
    return row


def _caller(user_id: str = "u1", *, admin: bool = False, admin_projects=(), projects=()):
    return MagicMock(
        id=user_id,
        is_admin_or_maintainer=admin,
        admin_project_names=list(admin_projects),
        project_names=list(projects),
    )


def _patch_enabled(row, caller, is_enabled: bool = False):
    from codemie.service.settings.scheduler_settings_service import SchedulerSettingsService

    with (
        patch("codemie.service.settings.scheduler_settings_service.Settings") as mock_settings,
        patch("codemie.service.settings.scheduler_settings_service.flag_modified") as mock_flag,
        patch.object(SchedulerSettingsService, "_build_scheduler_item", return_value="item"),
    ):
        mock_settings.find_by_id.return_value = row
        mock_settings.get_by_id.side_effect = KeyError("No settings found with id sched-1")
        try:
            return SchedulerSettingsService.patch_is_enabled("sched-1", is_enabled, caller), mock_flag
        except Exception:
            mock_flag.assert_not_called()
            raise


def test_patch_is_enabled_calls_flag_modified():
    from codemie.rest_api.models.settings import SettingType

    row = _scheduler_row(setting_type=SettingType.USER)
    result, mock_flag = _patch_enabled(row, _caller("u1"))

    assert result == "item"
    mock_flag.assert_called_once_with(row, "credential_values")
    row.update.assert_called_once()
    assert row.credential_values[0].value is False


def test_patch_is_enabled_raises_not_found():
    from codemie.service.settings.scheduler_settings_service import SchedulerSettingsService
    from codemie.core.exceptions import ExtendedHTTPException

    with patch("codemie.service.settings.scheduler_settings_service.Settings") as mock_settings:
        mock_settings.find_by_id.return_value = None
        mock_settings.get_by_id.side_effect = KeyError("No settings found with id missing")
        with pytest.raises(ExtendedHTTPException) as exc_info:
            SchedulerSettingsService.patch_is_enabled("missing", True, _caller())

    assert exc_info.value.code == 404


def test_patch_is_enabled_denies_non_owner_of_user_row():
    from codemie.core.exceptions import ExtendedHTTPException
    from codemie.rest_api.models.settings import SettingType

    row = _scheduler_row(setting_type=SettingType.USER, user_id="someone-else")
    with pytest.raises(ExtendedHTTPException) as exc_info:
        _patch_enabled(row, _caller("u1"))

    assert exc_info.value.code == 403
    row.update.assert_not_called()
    assert row.credential_values[0].value is True


def test_patch_is_enabled_treats_missing_setting_type_as_user_row():
    from codemie.core.exceptions import ExtendedHTTPException

    row = _scheduler_row(setting_type=None, user_id="someone-else")
    with pytest.raises(ExtendedHTTPException) as exc_info:
        _patch_enabled(row, _caller("u1", projects=["p1"]))

    assert exc_info.value.code == 403
    row.update.assert_not_called()


@pytest.mark.parametrize("credential_type", ["JIRA", "jira"])
def test_patch_is_enabled_hides_non_scheduler_rows_as_not_found(credential_type):
    from codemie.core.exceptions import ExtendedHTTPException
    from codemie.rest_api.models.settings import SettingType

    row = _scheduler_row(credential_type=credential_type, setting_type=SettingType.USER, user_id="u1")
    with pytest.raises(ExtendedHTTPException) as exc_info:
        _patch_enabled(row, _caller("admin", admin=True))

    assert exc_info.value.code == 404
    row.update.assert_not_called()


def test_patch_is_enabled_hides_enum_typed_non_scheduler_rows_as_not_found():
    from codemie.core.exceptions import ExtendedHTTPException
    from codemie.rest_api.models.settings import SettingType
    from codemie_tools.base.models import CredentialTypes

    row = _scheduler_row(credential_type=CredentialTypes.JIRA, setting_type=SettingType.USER)
    with pytest.raises(ExtendedHTTPException) as exc_info:
        _patch_enabled(row, _caller("u1"))

    assert exc_info.value.code == 404
    row.update.assert_not_called()


def test_patch_is_enabled_accepts_string_scheduler_credential_type():
    from codemie.rest_api.models.settings import SettingType

    row = _scheduler_row(credential_type="SCHEDULER", setting_type=SettingType.USER)
    result, _ = _patch_enabled(row, _caller("u1"))

    assert result == "item"
    row.update.assert_called_once()


@pytest.mark.parametrize("setting_type_name", ["USER", "PROJECT"])
def test_patch_is_enabled_allows_admin_and_maintainer_on_any_row(setting_type_name):
    from codemie.rest_api.models.settings import SettingType

    row = _scheduler_row(setting_type=SettingType[setting_type_name], user_id="someone-else")
    result, _ = _patch_enabled(row, _caller("admin", admin=True))

    assert result == "item"
    row.update.assert_called_once()


def test_patch_is_enabled_allows_project_admin_on_project_row():
    from codemie.rest_api.models.settings import SettingType

    row = _scheduler_row(setting_type=SettingType.PROJECT, user_id="someone-else", project_name="p1")
    result, _ = _patch_enabled(row, _caller("u1", admin_projects=["p1"], projects=["p1"]))

    assert result == "item"
    row.update.assert_called_once()


def test_patch_is_enabled_denies_project_admin_of_another_project():
    from codemie.core.exceptions import ExtendedHTTPException
    from codemie.rest_api.models.settings import SettingType

    row = _scheduler_row(setting_type=SettingType.PROJECT, user_id="someone-else", project_name="p1")
    with pytest.raises(ExtendedHTTPException) as exc_info:
        _patch_enabled(row, _caller("u1", admin_projects=["p2"], projects=["p2"]))

    assert exc_info.value.code == 403
    row.update.assert_not_called()


def test_patch_is_enabled_denies_plain_project_member_on_project_row():
    from codemie.core.exceptions import ExtendedHTTPException
    from codemie.rest_api.models.settings import SettingType

    row = _scheduler_row(setting_type=SettingType.PROJECT, user_id="someone-else", project_name="p1")
    with pytest.raises(ExtendedHTTPException) as exc_info:
        _patch_enabled(row, _caller("u1", projects=["p1"]))

    assert exc_info.value.code == 403
    row.update.assert_not_called()


# ── filter-options ────────────────────────────────────────────────────────────


def test_scheduler_filter_options_model_serializes_correctly():
    """SchedulerFilterOptions round-trips resources and projects lists."""
    from codemie.rest_api.models.scheduler_run import ProjectRef, ResourceRef

    opts = SchedulerFilterOptions(
        resources=[ResourceRef(id="r-1", name="Zebra", type="Assistant")],
        projects=[ProjectRef(id="p-1", name="Alpha Squad")],
    )
    data = opts.model_dump()
    assert data["resources"] == [{"id": "r-1", "name": "Zebra", "type": "Assistant"}]
    assert data["projects"] == [{"id": "p-1", "name": "Alpha Squad"}]


def _make_scheduler_setting(
    resource_id: str,
    resource_name: str,
    resource_type: str,
    project_name: str,
    alias: str = "",
):
    from codemie.rest_api.models.settings import CredentialValues

    cv = [
        CredentialValues(key="resource_id", value=resource_id),
        CredentialValues(key="resource_name", value=resource_name),
        CredentialValues(key="resource_type", value=resource_type),
    ]
    setting = MagicMock()
    setting.id = f"sched-{resource_id}"
    setting.alias = alias or resource_name
    setting.project_name = project_name
    setting.credential_values = cv
    return setting


def test_get_filter_options_deduplicates_and_sorts():
    """get_filter_options() deduplicates by resource_id and project_name, sorted case-insensitively."""
    from codemie.service.settings.scheduler_settings_service import SchedulerSettingsService

    settings_rows = [
        _make_scheduler_setting("r-b", "Beta Tool", "Workflow", "gamma-project"),
        _make_scheduler_setting("r-a", "Alpha Tool", "Assistant", "alpha-project"),
        _make_scheduler_setting("r-b", "Beta Tool", "Workflow", "gamma-project"),  # duplicate
        _make_scheduler_setting("r-c", "zebra Tool", "Datasource", "alpha-project"),
    ]

    with patch(
        "codemie.service.settings.scheduler_settings_service.SchedulerSettingsService._fetch_all_scheduler_settings",
        return_value=settings_rows,
    ):
        result = SchedulerSettingsService.get_filter_options()

    resource_ids = [r.id for r in result.resources]
    assert resource_ids == sorted(resource_ids, key=str.lower)
    assert len(resource_ids) == 3
    assert resource_ids.count("r-b") == 1

    project_names = [p.name for p in result.projects]
    assert project_names == sorted(project_names, key=str.lower)
    assert len(project_names) == 2


def test_get_filter_options_skips_empty_resource_name():
    """CR-001: resources[].name must never be empty; entries with a blank name are skipped."""
    from codemie.service.settings.scheduler_settings_service import SchedulerSettingsService

    settings_rows = [
        _make_scheduler_setting("r-a", "Alpha Tool", "Assistant", "alpha-project"),
        _make_scheduler_setting("r-blank", "", "Workflow", "alpha-project"),  # no resource_name
    ]

    with patch(
        "codemie.service.settings.scheduler_settings_service.SchedulerSettingsService._fetch_all_scheduler_settings",
        return_value=settings_rows,
    ):
        result = SchedulerSettingsService.get_filter_options()

    resource_ids = [r.id for r in result.resources]
    assert "r-blank" not in resource_ids
    assert "r-a" in resource_ids
    assert all(r.name for r in result.resources)


def test_get_filter_options_router_endpoint():
    """GET /v1/schedulers/filter-options returns 200 with resources and projects."""
    from fastapi.testclient import TestClient
    from fastapi import FastAPI
    from codemie.rest_api.routers.schedulers import router
    from codemie.rest_api.models.scheduler_run import ProjectRef, ResourceRef
    import codemie.rest_api.security.authentication as auth_module

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[auth_module.authenticate] = lambda: None

    mock_result = SchedulerFilterOptions(
        resources=[ResourceRef(id="r-1", name="Alpha", type="Assistant")],
        projects=[ProjectRef(id="p-1", name="Team A")],
    )

    with patch(
        "codemie.service.settings.scheduler_settings_service.SchedulerSettingsService.get_filter_options",
        return_value=mock_result,
    ):
        client = TestClient(app, raise_server_exceptions=True)
        response = client.get("/v1/schedulers/filter-options")

    assert response.status_code == 200
    body = response.json()
    assert "resources" in body
    assert "projects" in body
    assert body["resources"][0]["id"] == "r-1"
    assert body["projects"][0]["id"] == "p-1"


# ── T4: Router DELETE /scheduler-runs/{run_id} ────────────────────────────────


def _make_delete_client(user=None):
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse
    from fastapi.testclient import TestClient
    import codemie.rest_api.security.authentication as auth_module
    from codemie.core.exceptions import ExtendedHTTPException
    from codemie.rest_api.routers.schedulers import router

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[auth_module.authenticate] = lambda: user

    @app.exception_handler(ExtendedHTTPException)
    async def _handle(request: Request, exc: ExtendedHTTPException):
        return JSONResponse(status_code=exc.code, content={"error": exc.message, "details": exc.details})

    return TestClient(app, raise_server_exceptions=False)


def test_delete_scheduler_run_returns_204():
    client = _make_delete_client()
    with patch("codemie.rest_api.routers.schedulers.SchedulerRunService") as mock_cls:
        mock_svc = MagicMock()
        mock_cls.return_value = mock_svc
        response = client.delete("/v1/scheduler-runs/run-1")
    assert response.status_code == 204
    mock_svc.delete_run.assert_called_once_with("run-1")


def test_delete_scheduler_run_404_propagates():
    from codemie.core.exceptions import ExtendedHTTPException

    client = _make_delete_client()
    with patch("codemie.rest_api.routers.schedulers.SchedulerRunService") as mock_cls:
        mock_svc = MagicMock()
        mock_cls.return_value = mock_svc
        mock_svc.delete_run.side_effect = ExtendedHTTPException(code=404, message="not found")
        response = client.delete("/v1/scheduler-runs/missing")
    assert response.status_code == 404


def test_delete_scheduler_run_409_propagates():
    from codemie.core.exceptions import ExtendedHTTPException

    client = _make_delete_client()
    with patch("codemie.rest_api.routers.schedulers.SchedulerRunService") as mock_cls:
        mock_svc = MagicMock()
        mock_cls.return_value = mock_svc
        mock_svc.delete_run.side_effect = ExtendedHTTPException(code=409, message="conflict")
        response = client.delete("/v1/scheduler-runs/run-1")
    assert response.status_code == 409


# ── EPMCDME-17681: PATCH /schedulers/{scheduler_id} authorization ─────────────


def _make_patch_client(caller):
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse
    from fastapi.testclient import TestClient
    import codemie.rest_api.security.authentication as auth_module
    from codemie.core.exceptions import ExtendedHTTPException
    from codemie.rest_api.routers.schedulers import router

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[auth_module.authenticate] = lambda: caller

    @app.exception_handler(ExtendedHTTPException)
    async def _handle(request: Request, exc: ExtendedHTTPException):
        return JSONResponse(status_code=exc.code, content={"error": exc.message})

    return TestClient(app, raise_server_exceptions=False)


def _patch_through_service(row, caller):
    from codemie.service.settings.scheduler_settings_service import SchedulerSettingsService

    client = _make_patch_client(caller)
    with (
        patch("codemie.service.settings.scheduler_settings_service.Settings") as mock_settings,
        patch("codemie.service.settings.scheduler_settings_service.flag_modified"),
        patch.object(SchedulerSettingsService, "_build_scheduler_item", return_value=_SCHEDULER_ITEM),
    ):
        mock_settings.find_by_id.return_value = row
        mock_settings.get_by_id.side_effect = KeyError("No settings found with id sched-1")
        return client.patch("/v1/schedulers/sched-1", json={"isEnabled": False})


_SCHEDULER_ITEM = {
    "id": "sched-1",
    "name": "Daily Report",
    "resource": {"id": "r-1", "name": "Alpha", "type": "Assistant"},
    "project": {"id": "p1", "name": "p1"},
    "schedule": {"cron": "0 2 * * *", "description": "Daily", "timezone": "UTC"},
    "isEnabled": False,
    "scope": "project",
}


def test_patch_scheduler_forwards_authenticated_user_to_service():
    caller = MagicMock()
    client = _make_patch_client(caller)
    with patch("codemie.rest_api.routers.schedulers.SchedulerSettingsService") as mock_svc_cls:
        mock_svc_cls.patch_is_enabled.return_value = _SCHEDULER_ITEM
        response = client.patch("/v1/schedulers/sched-1", json={"isEnabled": False})

    assert response.status_code == 200
    mock_svc_cls.patch_is_enabled.assert_called_once_with("sched-1", False, caller)


def test_patch_scheduler_returns_403_for_non_owner_and_leaves_row_untouched():
    from codemie.rest_api.models.settings import SettingType

    row = _scheduler_row(setting_type=SettingType.USER, user_id="someone-else")
    response = _patch_through_service(row, _caller("u1"))

    assert response.status_code == 403
    row.update.assert_not_called()
    assert row.credential_values[0].value is True


def test_patch_scheduler_returns_404_for_non_scheduler_row_and_leaves_row_untouched():
    from codemie.rest_api.models.settings import SettingType
    from codemie_tools.base.models import CredentialTypes

    row = _scheduler_row(credential_type=CredentialTypes.JIRA, setting_type=SettingType.USER, user_id="u1")
    response = _patch_through_service(row, _caller("u1"))

    assert response.status_code == 404
    row.update.assert_not_called()
    assert row.credential_values[0].value is True


def test_patch_scheduler_returns_404_for_unknown_id():
    response = _patch_through_service(None, _caller("u1"))

    assert response.status_code == 404
    assert response.json() == {"error": "Scheduler not found"}


def test_patch_scheduler_returns_200_for_owner():
    from codemie.rest_api.models.settings import SettingType

    row = _scheduler_row(setting_type=SettingType.USER, user_id="u1")
    response = _patch_through_service(row, _caller("u1"))

    assert response.status_code == 200
    row.update.assert_called_once()
    assert row.credential_values[0].value is False


# ── T3: Service delete_run ────────────────────────────────────────────────────


def test_service_delete_run_raises_404_when_not_found():
    from codemie.core.exceptions import ExtendedHTTPException

    svc = SchedulerRunService()
    with patch.object(svc._repo, "delete_run", return_value="not_found"):
        with pytest.raises(ExtendedHTTPException) as exc_info:
            svc.delete_run("missing-id")
    assert exc_info.value.code == 404


def test_service_delete_run_raises_409_when_running():
    from codemie.core.exceptions import ExtendedHTTPException

    svc = SchedulerRunService()
    with patch.object(svc._repo, "delete_run", return_value="running"):
        with pytest.raises(ExtendedHTTPException) as exc_info:
            svc.delete_run("run-1")
    assert exc_info.value.code == 409


def test_service_delete_run_succeeds():
    svc = SchedulerRunService()
    run = _make_run(status="completed")
    with patch.object(svc._repo, "get_by_id", return_value=run):
        with patch.object(svc._repo, "delete_run") as mock_delete:
            svc.delete_run("run-1")
    mock_delete.assert_called_once_with("run-1")


# ── T2: Repository delete_run ─────────────────────────────────────────────────


def test_repository_delete_run_removes_record():
    repo = SchedulerRunRepository()

    mock_delete_result = MagicMock()
    mock_delete_result.rowcount = 1

    mock_conn = MagicMock()
    mock_conn.__enter__ = MagicMock(return_value=mock_conn)
    mock_conn.__exit__ = MagicMock(return_value=False)
    mock_conn.execute.return_value = mock_delete_result

    mock_engine = MagicMock()
    mock_engine.connect.return_value = mock_conn

    with patch.object(repo, "_get_engine", return_value=mock_engine):
        result = repo.delete_run("run-1")

    mock_conn.commit.assert_called_once()
    assert result is None


def test_repository_delete_run_noop_when_missing():
    repo = SchedulerRunRepository()
    mock_session = MagicMock()
    mock_session.__enter__ = MagicMock(return_value=mock_session)
    mock_session.__exit__ = MagicMock(return_value=False)
    mock_session.get.return_value = None
    with patch("codemie.repository.scheduler_run_repository.Session", return_value=mock_session):
        repo.delete_run("missing-id")
    mock_session.delete.assert_not_called()


# ── T1: raise_conflict ────────────────────────────────────────────────────────


# ── EPMCDME-14805: ownerType filter ──────────────────────────────────────────


def test_router_forwards_owner_type_to_service():
    """ownerType query param is forwarded as owner_type to SchedulerSettingsService."""
    with patch("codemie.rest_api.routers.schedulers.SchedulerSettingsService") as mock_svc_cls:
        mock_svc_cls.list_schedulers.return_value = MagicMock(items=[], total=0, page=0, pageSize=10, totalPages=0)

        from codemie.rest_api.routers.schedulers import list_schedulers

        list_schedulers(
            page=0,
            page_size=10,
            search=None,
            resource_type=None,
            project_ids=None,
            resource_ids=None,
            status=None,
            last_run_status=None,
            owner_type="Project",
            user=MagicMock(),
        )

        _, kwargs = mock_svc_cls.list_schedulers.call_args
        assert kwargs["owner_type"] == "Project"


def test_router_forwards_authenticated_user_to_service():
    with patch("codemie.rest_api.routers.schedulers.SchedulerSettingsService") as mock_svc_cls:
        mock_svc_cls.list_schedulers.return_value = MagicMock(items=[], total=0, page=0, pageSize=10, totalPages=0)
        caller = MagicMock()

        from codemie.rest_api.routers.schedulers import list_schedulers

        list_schedulers(
            page=0,
            page_size=10,
            search=None,
            resource_type=None,
            project_ids=None,
            resource_ids=None,
            status=None,
            last_run_status=None,
            owner_type=None,
            user=caller,
        )

        _, kwargs = mock_svc_cls.list_schedulers.call_args
        assert kwargs["user"] is caller


@pytest.mark.parametrize(
    "query, expected_projects, expected_resources",
    [
        ("projectId=a&projectId=b&resourceId=r1", ["a", "b"], ["r1"]),
        ("projectId=a", ["a"], None),
        ("", None, None),
    ],
)
def test_router_list_schedulers_binds_repeated_params_as_lists(query, expected_projects, expected_resources):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from codemie.rest_api.routers.schedulers import router
    from codemie.rest_api.security.authentication import authenticate

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[authenticate] = lambda: MagicMock()

    with patch("codemie.rest_api.routers.schedulers.SchedulerSettingsService") as mock_svc_cls:
        mock_svc_cls.list_schedulers.return_value = {
            "items": [],
            "pagination": {"page": 0, "per_page": 10, "total": 0, "pages": 0},
        }
        TestClient(app).get(f"/v1/schedulers?{query}")

    _, kwargs = mock_svc_cls.list_schedulers.call_args
    assert kwargs["project_ids"] == expected_projects
    assert kwargs["resource_ids"] == expected_resources


def test_build_list_filters_appends_setting_type_when_owner_type_provided():
    from codemie.service.settings.scheduler_settings_service import SchedulerSettingsService

    conditions, params = SchedulerSettingsService._build_list_filters(
        project_ids=None,
        resource_type=None,
        resource_ids=None,
        search=None,
        status=None,
        last_run_status=None,
        owner_type="User",
        user=MagicMock(id="u1", is_admin_or_maintainer=True, admin_project_names=[]),
    )

    assert any("s.user_id = :caller_id" in c and "s.setting_type" in c for c in conditions)
    assert params["caller_id"] == "u1"


def test_build_list_filters_omits_setting_type_when_owner_type_is_none():
    from codemie.service.settings.scheduler_settings_service import SchedulerSettingsService

    conditions, params = SchedulerSettingsService._build_list_filters(
        project_ids=None,
        resource_type=None,
        resource_ids=None,
        search=None,
        status=None,
        last_run_status=None,
        owner_type=None,
    )

    assert not any("s.setting_type" in c for c in conditions)
    assert "owner_type" not in params


def test_raise_conflict_raises_409():
    from codemie.core.exceptions import ExtendedHTTPException
    from codemie.rest_api.routers.utils import raise_conflict

    with pytest.raises(ExtendedHTTPException) as exc_info:
        raise_conflict("Cannot delete a running run")
    assert exc_info.value.code == 409


# ── EPMCDME-13429: run cost carries its money flags ───────────────────────────


def _run(**fields) -> SchedulerRun:
    """A finished run with no scheduler id, so building its detail needs no settings lookup."""
    run = _make_run(scheduler_id=None)
    for name, value in fields.items():
        setattr(run, name, value)
    return run


def _run_detail(run: SchedulerRun):
    with patch("codemie.service.scheduler_run_service.SchedulerRunRepository") as mock_repo:
        mock_repo.return_value.get_by_id.return_value = run
        return SchedulerRunService().get_run_detail(run.id)


def _money(detail) -> tuple:
    return detail.metrics.cost, detail.metrics.moneySpentPending, detail.metrics.moneySpentUnavailable


def _usage(money_spent: float, *, pending: bool = False, unavailable: bool = False):
    from codemie.core.models import TokensUsage

    return TokensUsage(
        input_tokens=100,
        output_tokens=20,
        money_spent=money_spent,
        money_spent_pending=pending,
        money_spent_unavailable=unavailable,
    )


def _conversation_row(total_money_spent, *, pending: bool = False, unavailable: bool = False):
    from codemie.rest_api.models.conversation import ConversationMetrics

    return ConversationMetrics(
        conversation_id="conv-1",
        total_input_tokens=100,
        total_output_tokens=20,
        total_money_spent=total_money_spent,
        money_spent_pending=pending,
        money_spent_unavailable=unavailable,
    )


def _timed_out(coro, **_kwargs):
    coro.close()
    return None


# The end-of-run snapshot froze the pending placeholder; a live source must win over it.
_PLACEHOLDER_SNAPSHOT = {"inputTokens": 100, "outputTokens": 20, "cost": 0.0}


@pytest.fixture
def workflow_run():
    """A workflow run whose execution's stored usage the test sets on the yielded execution."""
    execution = MagicMock(execution_id="exec-1")
    with patch(
        "codemie.core.workflow_models.workflow_execution.WorkflowExecution.get_by_execution_id",
        return_value=[execution],
    ):
        yield _run(resource_execution_id="exec-1", metrics=_PLACEHOLDER_SNAPSHOT), execution


@pytest.fixture
def conversation_run():
    """An assistant run whose stored metrics row the test sets on the yielded lookup mock."""
    with (
        patch("codemie.rest_api.models.conversation.ConversationMetrics.get_by_conversation_id") as get_row,
        patch("codemie.rest_api.models.conversation.Conversation.find_by_id", return_value=MagicMock()),
    ):
        yield _run(conversation_id="conv-1"), get_row


@pytest.mark.parametrize(
    ("hydrated", "expected"),
    [
        (_usage(0.42), (0.42, False, False)),
        # The ledger cannot answer: the placeholder zero is no figure, and the reader is told why.
        (_usage(0.0, unavailable=True), (None, False, True)),
    ],
)
def test_run_detail_serves_the_hydrated_workflow_cost_with_its_flags(workflow_run, hydrated, expected):
    run, execution = workflow_run
    execution.tokens_usage = _usage(0.0, pending=True)
    with patch(
        "codemie.service.workflow_service.WorkflowService.hydrate_execution_cost",
        new=AsyncMock(return_value=hydrated),
    ):
        detail = _run_detail(run)

    assert _money(detail) == expected
    assert detail.executionCost == expected[0]


def test_run_detail_serves_a_pending_conversation_total_as_no_figure(conversation_run):
    run, get_row = conversation_run
    get_row.return_value = _conversation_row(None, pending=True)
    with patch(
        "codemie.service.conversation_service.ConversationService.hydrate_conversation_metrics",
        new=AsyncMock(side_effect=lambda _conversation, row: row),
    ):
        detail = _run_detail(run)

    assert _money(detail) == (None, True, False)
    assert detail.executionCost is None


def test_run_detail_serves_the_hydrated_conversation_cost_over_the_stored_pending_row(conversation_run):
    """The stored row still holds the pending placeholder; the ledger's settled figure must win over it."""
    run, get_row = conversation_run
    get_row.return_value = _conversation_row(0.0, pending=True)
    with patch(
        "codemie.service.conversation_service.ConversationService.hydrate_conversation_metrics",
        new=AsyncMock(return_value=_conversation_row(0.7)),
    ):
        detail = _run_detail(run)

    assert _money(detail) == (0.7, False, False)
    assert detail.executionCost == 0.7


def test_run_detail_falls_back_to_the_stored_workflow_usage_with_its_flags_on_timeout(workflow_run):
    run, execution = workflow_run
    execution.tokens_usage = _usage(0.25, pending=True)
    with patch("codemie.service.scheduler_run_service.run_coroutine_blocking", side_effect=_timed_out):
        detail = _run_detail(run)

    assert _money(detail) == (0.25, True, False)


def test_run_detail_falls_back_to_the_stored_conversation_total_with_its_flags_on_timeout(conversation_run):
    run, get_row = conversation_run
    get_row.return_value = _conversation_row(0.5, unavailable=True)
    with patch("codemie.service.scheduler_run_service.run_coroutine_blocking", side_effect=_timed_out):
        detail = _run_detail(run)

    assert _money(detail) == (0.5, False, True)


@pytest.mark.parametrize(
    ("snapshot", "expected"),
    [
        # Written before the flags were stored: read as unflagged, its cost as it was.
        ({"inputTokens": 100, "outputTokens": 20, "cost": 0.3}, (0.3, False, False)),
        ({"inputTokens": 100, "outputTokens": 20, "cost": None, "moneySpentPending": True}, (None, True, False)),
    ],
)
def test_run_detail_reads_a_snapshot_with_its_stored_flags(snapshot, expected):
    assert _money(_run_detail(_run(metrics=snapshot))) == expected


# ── EPMCDME-15438: manual run guarded create / list / claim ──────────────────


def _manual_run() -> SchedulerRun:
    return SchedulerRun(
        id="run-m1",
        scheduler_id="sched-1",
        status="running",
        trigger="manual",
        started_at=datetime(2026, 10, 5, 9, 0, 0, tzinfo=timezone.utc),
    )


def _begin_engine(running_exists: bool = False):
    """Engine whose begin() yields a connection recording executed statements in order."""
    executed: list = []
    conn = MagicMock()

    def _execute(stmt, params=None):
        executed.append(stmt)
        result = MagicMock()
        result.scalar.return_value = 1 if running_exists else None
        return result

    conn.execute.side_effect = _execute
    engine = MagicMock()
    engine.begin.return_value.__enter__.return_value = conn
    engine.begin.return_value.__exit__.return_value = False
    engine.conn = conn
    return engine, executed


def _compiled(stmt):
    """The statement as PostgreSQL would receive it, with its bound values (assertions stay off exact SQL text)."""
    from sqlalchemy.dialects import postgresql

    compiled = stmt.compile(dialect=postgresql.dialect())
    return str(compiled), compiled.params


def test_create_run_guarded_locks_then_checks_then_inserts():
    from sqlalchemy.sql.dml import Insert

    repo = SchedulerRunRepository()
    engine, executed = _begin_engine()

    with patch.object(repo, "_get_engine", return_value=engine):
        conflict = repo.create_run_guarded(_manual_run())

    assert conflict is None
    assert len(executed) == 3
    assert "pg_advisory_xact_lock" in _compiled(executed[0])[0]
    check_sql, check_params = _compiled(executed[1])
    assert "scheduler_runs.status" in check_sql
    assert "running" in check_params.values()
    assert isinstance(executed[2], Insert)


def test_create_run_guarded_lock_params_use_namespace_and_scheduler_hash():
    from codemie.repository.scheduler_run_repository import SCHEDULER_RUN_LOCK_NS, _scheduler_lock_hash

    repo = SchedulerRunRepository()
    engine, _ = _begin_engine()

    with patch.object(repo, "_get_engine", return_value=engine):
        repo.create_run_guarded(_manual_run())

    lock_call, running_call, _insert = engine.conn.execute.call_args_list
    lock_params = _compiled(lock_call.args[0])[1]
    assert sorted(lock_params.values()) == sorted([SCHEDULER_RUN_LOCK_NS, _scheduler_lock_hash("sched-1")])
    assert "sched-1" in _compiled(running_call.args[0])[1].values()


def test_scheduler_lock_hash_is_stable_per_scheduler_and_pinned():
    from codemie.repository.scheduler_run_repository import SCHEDULER_RUN_LOCK_NS, _scheduler_lock_hash

    # Literals pin blake2b: the built-in hash() is salted per process, so pods would lock different keys.
    assert SCHEDULER_RUN_LOCK_NS == 1_357_924_681
    assert _scheduler_lock_hash("sched-1") == -833325667
    assert _scheduler_lock_hash("sched-2") == 696832000
    assert _scheduler_lock_hash("sched-1") == _scheduler_lock_hash("sched-1")


def test_create_run_guarded_returns_conflict_when_running_without_insert():
    repo = SchedulerRunRepository()
    engine, executed = _begin_engine(running_exists=True)

    with patch.object(repo, "_get_engine", return_value=engine):
        conflict = repo.create_run_guarded(_manual_run())

    assert conflict == "Scheduler is already running"
    assert len(executed) == 2
    assert "pg_advisory_xact_lock" in _compiled(executed[0])[0]


def test_create_run_guarded_returns_extra_conflict_without_insert():
    repo = SchedulerRunRepository()
    engine, executed = _begin_engine()

    with patch.object(repo, "_get_engine", return_value=engine):
        conflict = repo.create_run_guarded(_manual_run(), extra_conflict=lambda: "Datasource busy")

    assert conflict == "Datasource busy"
    assert len(executed) == 2


def test_create_run_guarded_inserts_when_extra_conflict_returns_none():
    repo = SchedulerRunRepository()
    engine, executed = _begin_engine()

    with patch.object(repo, "_get_engine", return_value=engine):
        conflict = repo.create_run_guarded(_manual_run(), extra_conflict=lambda: None)

    assert conflict is None
    assert len(executed) == 3


def test_list_unclaimed_manual_runs_filters_and_orders():
    repo = SchedulerRunRepository()
    row = {
        "id": "run-m1",
        "scheduler_id": "sched-1",
        "status": "running",
        "trigger": "manual",
        "started_at": datetime(2026, 10, 5, 9, 0, 0, tzinfo=timezone.utc),
    }
    conn = MagicMock()
    conn.execute.return_value.mappings.return_value.all.return_value = [row]
    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value = conn

    with patch.object(repo, "_get_engine", return_value=engine):
        runs = repo.list_unclaimed_manual_runs()

    sql, params = _compiled(conn.execute.call_args.args[0])
    assert "FROM codemie.scheduler_runs" in sql
    assert "NOT" in sql and "claimedAt" in params.values()
    assert {"running", "manual"} <= set(params.values())
    assert sql.rstrip().endswith("ORDER BY codemie.scheduler_runs.started_at")
    assert [r.id for r in runs] == ["run-m1"]


@pytest.mark.parametrize("rowcount, expected", [(1, True), (0, False)])
def test_claim_manual_run_returns_rowcount_equals_one(rowcount, expected):
    repo = SchedulerRunRepository()
    conn = MagicMock()
    conn.execute.return_value.rowcount = rowcount
    engine = MagicMock()
    engine.begin.return_value.__enter__.return_value = conn

    with patch.object(repo, "_get_engine", return_value=engine):
        claimed = repo.claim_manual_run("run-m1", datetime(2026, 10, 5, 9, 1, 0, tzinfo=timezone.utc))

    sql, params = _compiled(conn.execute.call_args.args[0])
    assert sql.startswith("UPDATE codemie.scheduler_runs SET") and "jsonb_set(" in sql
    assert "scheduler_runs.id =" in sql and "scheduler_runs.status =" in sql and "NOT" in sql
    assert {"run-m1", "running", "claimedAt"} <= set(params.values())
    assert datetime(2026, 10, 5, 9, 1, 0, tzinfo=timezone.utc) in params.values()
    assert "2026-10-05T09:01:00+00:00" in params.values()
    assert claimed is expected


def _update_engine(rowcount: int = 2):
    conn = MagicMock()
    conn.execute.return_value.rowcount = rowcount
    engine = MagicMock()
    engine.begin.return_value.__enter__.return_value = conn
    return engine, conn


@pytest.mark.parametrize(
    "method, args, message",
    [
        ("fail_interrupted_runs", (), "Interrupted by trigger engine restart"),
        ("fail_stale_unclaimed", (900,), "not picked up by trigger engine"),
        ("fail_overlong", (21600,), "exceeded max run duration"),
    ],
)
def test_stale_sweeps_fail_only_running_rows_with_stale_error(method, args, message):
    repo = SchedulerRunRepository()
    engine, conn = _update_engine(rowcount=2)

    with patch.object(repo, "_get_engine", return_value=engine):
        count = getattr(repo, method)(*args)

    sql, params = _compiled(conn.execute.call_args.args[0])
    assert count == 2
    assert sql.startswith("UPDATE codemie.scheduler_runs SET status=")
    assert "finished_at=" in sql and "duration_ms=" in sql
    assert "failed" in params.values() and "cancelled" not in params.values()
    assert {"type": "Stale", "message": message} in params.values()
    assert "running" in params.values()


def test_fail_interrupted_runs_leaves_unclaimed_manual_rows():
    repo = SchedulerRunRepository()
    engine, conn = _update_engine()

    with patch.object(repo, "_get_engine", return_value=engine):
        repo.fail_interrupted_runs()

    sql, params = _compiled(conn.execute.call_args.args[0])
    assert "scheduler_runs.trigger =" in sql and " OR " in sql and "claimedAt" in params.values()
    assert "scheduled" in params.values() and "manual" not in params.values()


def test_fail_interrupted_runs_excludes_the_given_in_flight_ids():
    repo = SchedulerRunRepository()
    engine, conn = _update_engine()

    with patch.object(repo, "_get_engine", return_value=engine):
        repo.fail_interrupted_runs({"run-alive"})

    sql, params = _compiled(conn.execute.call_args.args[0])
    assert "NOT IN" in sql and ["run-alive"] in params.values()


def test_fail_stale_unclaimed_targets_unclaimed_manual_rows_older_than_threshold():
    repo = SchedulerRunRepository()
    engine, conn = _update_engine()
    now = datetime(2026, 10, 5, 12, 0, 0, tzinfo=timezone.utc)

    with patch.object(repo, "_get_engine", return_value=engine):
        repo.fail_stale_unclaimed(900, now=now)

    sql, params = _compiled(conn.execute.call_args.args[0])
    assert "manual" in params.values() and "claimedAt" in params.values()
    assert "NOT" in sql and "scheduler_runs.started_at <" in sql
    assert datetime(2026, 10, 5, 11, 45, 0, tzinfo=timezone.utc) in params.values()


def test_fail_overlong_cutoff_applies_to_any_running_row():
    repo = SchedulerRunRepository()
    engine, conn = _update_engine()
    now = datetime(2026, 10, 5, 12, 0, 0, tzinfo=timezone.utc)

    with patch.object(repo, "_get_engine", return_value=engine):
        repo.fail_overlong(21600, now=now)

    sql, params = _compiled(conn.execute.call_args.args[0])
    assert "scheduler_runs.trigger" not in sql.split("WHERE", 1)[1]
    assert datetime(2026, 10, 5, 6, 0, 0, tzinfo=timezone.utc) in params.values()


# ── Run now: POST /schedulers/{id}/run ────────────────────────────────────────


def _run_now_user(project_names=("proj-a",), admin=False):
    from codemie.rest_api.security.user import User

    user = User(id="user-1", name="Jane Doe", project_names=list(project_names))
    # resolve_is_admin depends on environment config; pin the flags this test cares about.
    user.is_admin = admin
    user.is_maintainer = False
    return user


def _run_now_setting(resource_type="assistant", enabled=True, project="proj-a", prompt=None, resource_id="res-1"):
    from codemie_tools.base.models import CredentialTypes

    from codemie.rest_api.models.settings import CredentialValues

    cv = [
        CredentialValues(key="resource_type", value=resource_type),
        CredentialValues(key="resource_id", value=resource_id),
    ]
    if enabled is not None:
        cv.append(CredentialValues(key="is_enabled", value=enabled))
    if prompt:
        cv.append(CredentialValues(key="prompt", value=prompt))
    setting = MagicMock()
    setting.id = "sched-1"
    setting.credential_type = CredentialTypes.SCHEDULER
    setting.project_name = project
    setting.credential_values = cv
    return setting


def _post_run_now(user, setting, index_info=None, conflict=None):
    """POST /v1/schedulers/sched-1/run with the settings lookup, IndexInfo lookup and guarded insert patched."""
    client = _make_delete_client(user)
    with (
        patch("codemie.service.settings.scheduler_settings_service.Settings.find_by_id", return_value=setting),
        patch("codemie.rest_api.models.index.IndexInfo.find_by_id", return_value=index_info),
        patch("codemie.service.scheduler_run_service.SchedulerRunRepository") as repo_cls,
    ):
        repo = repo_cls.return_value
        repo.create_run_guarded.return_value = conflict
        response = client.post("/v1/schedulers/sched-1/run")
    return response, repo


def test_run_now_not_visible_and_missing_return_identical_404():
    other_project = _run_now_setting(project="proj-b")
    not_visible, _ = _post_run_now(_run_now_user(), other_project)
    missing, _ = _post_run_now(_run_now_user(), None)
    assert not_visible.status_code == 404
    assert not_visible.content == missing.content


def test_run_now_non_scheduler_setting_returns_404():
    from codemie_tools.base.models import CredentialTypes

    setting = _run_now_setting()
    setting.credential_type = CredentialTypes.JIRA
    response, repo = _post_run_now(_run_now_user(), setting)
    assert response.status_code == 404
    repo.create_run_guarded.assert_not_called()


def test_run_now_member_gets_202_with_manual_run():
    response, repo = _post_run_now(_run_now_user(), _run_now_setting())
    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "running"
    assert body["trigger"] == "manual"
    assert body["id"]
    assert body["startedAt"]
    run = repo.create_run_guarded.call_args.args[0]
    assert run.scheduler_id == "sched-1"
    assert run.status == "running"
    assert run.trigger == "manual"


def test_run_now_records_the_prompt_the_actor_runs():
    """History shows what executes: a whitespace-only prompt is recorded as the default, like a scheduled run."""
    _, repo = _post_run_now(_run_now_user(), _run_now_setting(prompt="   "))
    assert repo.create_run_guarded.call_args.args[0].input_data["task"] == "Do it"

    _, repo = _post_run_now(_run_now_user(), _run_now_setting(prompt="  report  "))
    assert repo.create_run_guarded.call_args.args[0].input_data["task"] == "report"


def test_run_now_admin_not_in_project_gets_202():
    response, _ = _post_run_now(_run_now_user(project_names=(), admin=True), _run_now_setting(project="proj-b"))
    assert response.status_code == 202


@pytest.mark.parametrize("enabled", [False, None])
def test_run_now_disabled_or_absent_is_enabled_returns_409(enabled):
    response, repo = _post_run_now(_run_now_user(), _run_now_setting(enabled=enabled))
    assert response.status_code == 409
    assert response.json()["error"] == "Scheduler is disabled"
    repo.create_run_guarded.assert_not_called()


def test_run_now_git_faq_datasource_is_accepted():
    index_info = MagicMock(index_type="knowledge_base_git_faq", completed=True, error=False)
    response, repo = _post_run_now(_run_now_user(), _run_now_setting("datasource"), index_info=index_info)
    assert response.status_code == 202
    repo.create_run_guarded.assert_called_once()


def test_run_now_guarded_conflict_becomes_409():
    response, _ = _post_run_now(_run_now_user(), _run_now_setting(), conflict="Scheduler is already running")
    assert response.status_code == 409
    assert response.json()["error"] == "Scheduler is already running"


@pytest.mark.parametrize(
    ("completed", "error", "expected"),
    [(False, False, "Datasource is being indexed"), (True, False, None), (False, True, None)],
)
def test_run_now_datasource_extra_conflict_reflects_index_state(completed, error, expected):
    index_info = MagicMock(index_type="code", completed=completed, error=error)
    client = _make_delete_client(_run_now_user())
    with (
        patch(
            "codemie.service.settings.scheduler_settings_service.Settings.find_by_id",
            return_value=_run_now_setting("datasource"),
        ),
        patch("codemie.rest_api.models.index.IndexInfo.find_by_id", return_value=index_info),
        patch("codemie.service.scheduler_run_service.SchedulerRunRepository") as repo_cls,
    ):
        repo_cls.return_value.create_run_guarded.return_value = None
        client.post("/v1/schedulers/sched-1/run")
        extra_conflict = repo_cls.return_value.create_run_guarded.call_args.args[1]
        # evaluated while IndexInfo.find_by_id is still patched, as it runs inside the repository lock
        assert extra_conflict() == expected


def test_run_now_assistant_has_no_extra_conflict():
    _, repo = _post_run_now(_run_now_user(), _run_now_setting())
    assert repo.create_run_guarded.call_args.args[1] is None


@pytest.mark.parametrize(
    ("resource_type", "prompt", "expected"),
    [
        ("assistant", "Summarize", {"task": "Summarize", "assistantId": "res-1"}),
        ("assistant", None, {"task": "Do it", "assistantId": "res-1"}),
        ("workflow", "Go", {"task": "Go", "workflowId": "res-1"}),
        ("datasource", None, {"resourceId": "sched-1"}),
    ],
)
def test_run_now_persists_cron_style_input_data_with_triggered_by(resource_type, prompt, expected):
    index_info = MagicMock(index_type="code", completed=True, error=False)
    _, repo = _post_run_now(_run_now_user(), _run_now_setting(resource_type, prompt=prompt), index_info=index_info)
    run = repo.create_run_guarded.call_args.args[0]
    assert run.input_data == {**expected, "triggeredBy": {"id": "user-1", "name": "Jane Doe"}}


# ── EPMCDME-15438 review fix: a late actor update must not overwrite a swept run ──


def _update_session(run):
    session = MagicMock()
    session.__enter__ = MagicMock(return_value=session)
    session.__exit__ = MagicMock(return_value=False)
    session.get.return_value = run
    return session


@pytest.mark.parametrize("terminal", ["completed", "failed", "skipped"])
def test_update_ignores_late_terminal_status_for_non_running_row(terminal):
    repo = SchedulerRunRepository()
    run = _make_run(status="failed")
    session = _update_session(run)

    with patch("codemie.repository.scheduler_run_repository.Session", return_value=session):
        repo.update("run-1", {"status": terminal, "duration_ms": 5})

    assert run.status == "failed"
    assert run.duration_ms == 18000
    session.commit.assert_not_called()


def test_update_applies_terminal_status_to_running_row():
    repo = SchedulerRunRepository()
    run = _make_run(status="running")
    session = _update_session(run)

    with patch("codemie.repository.scheduler_run_repository.Session", return_value=session):
        repo.update("run-1", {"status": "completed", "duration_ms": 5})

    assert run.status == "completed"
    session.commit.assert_called_once()
    # row lock, so a concurrent sweep UPDATE cannot interleave between the status check and the write
    assert session.get.call_args.kwargs == {"with_for_update": True}


# ── EPMCDME-15438 review: a manual run is visible in Run History and Run Details ──


def _finished_manual_run() -> SchedulerRun:
    """A manual assistant run as the tracked wrapper leaves it: lifecycle logs and a conversation link."""
    return SchedulerRun(
        id="run-m1",
        scheduler_id="sched-1",
        status="completed",
        trigger="manual",
        started_at=datetime(2026, 10, 5, 9, 0, 0, tzinfo=timezone.utc),
        finished_at=datetime(2026, 10, 5, 9, 0, 7, tzinfo=timezone.utc),
        duration_ms=7000,
        execution_id="exec-1",
        conversation_id="conv-1",
        input_data={"resourceId": "res-1", "triggeredBy": {"id": "user-1", "name": "Jane Doe"}},
        logs=[
            {"timestamp": "2026-10-05T09:00:00+00:00", "level": "INFO", "message": "Run started"},
            {"timestamp": "2026-10-05T09:00:07+00:00", "level": "INFO", "message": "Run completed"},
        ],
    )


def _scheduler_setting():
    setting = _run_now_setting()
    setting.alias = "Nightly"
    return setting


def test_run_history_lists_a_manual_run_with_its_details():
    run = _finished_manual_run()
    session = MagicMock()
    session.__enter__ = MagicMock(return_value=session)
    session.__exit__ = MagicMock(return_value=False)
    session.exec.return_value.all.return_value = [_scheduler_setting()]
    with (
        patch("codemie.service.scheduler_run_service.SchedulerRunRepository") as repo_cls,
        patch("codemie.rest_api.models.settings.Settings.get_engine"),
        patch("sqlmodel.Session", return_value=session),
    ):
        repo_cls.return_value.list_runs.return_value = ([run], 1)
        response = _make_delete_client().get("/v1/scheduler-runs", params={"schedulerId": "sched-1"})

    assert response.status_code == 200
    body = response.json()
    assert body["pagination"]["total"] == 1
    (item,) = body["items"]
    assert item["id"] == "run-m1"
    assert item["trigger"] == "manual"
    assert item["status"] == "completed"
    assert item["startedAt"] == "2026-10-05T09:00:00+00:00"
    assert item["finishedAt"] == "2026-10-05T09:00:07+00:00"
    assert item["durationMs"] == 7000
    assert item["executionId"] == "exec-1"
    assert item["scheduler"] == {"id": "sched-1", "name": "Nightly"}


def test_run_details_show_a_manual_run_with_logs_and_result_link():
    run = _finished_manual_run()
    with (
        patch("codemie.service.scheduler_run_service.SchedulerRunRepository") as repo_cls,
        patch("codemie.rest_api.models.settings.Settings.get_by_id", return_value=_scheduler_setting()),
        patch.object(SchedulerRunService, "_conversation_metrics", return_value=None),
    ):
        repo_cls.return_value.get_by_id.return_value = run
        response = _make_delete_client().get("/v1/scheduler-runs/run-m1")

    assert response.status_code == 200
    body = response.json()
    assert body["trigger"] == "manual"
    assert body["status"] == "completed"
    assert body["startedAt"] == "2026-10-05T09:00:00+00:00"
    assert body["finishedAt"] == "2026-10-05T09:00:07+00:00"
    assert body["durationMs"] == 7000
    assert [entry["message"] for entry in body["logs"]] == ["Run started", "Run completed"]
    assert body["conversationId"] == "conv-1"
    assert body["executionId"] == "exec-1"
    assert body["input"]["triggeredBy"] == {"id": "user-1", "name": "Jane Doe"}


def test_run_details_show_a_failed_manual_run_reason_as_an_error_log():
    run = _finished_manual_run()
    run.status = "failed"
    run.conversation_id = None
    run.error_data = {"type": "ActorInvocationError", "message": "Failed to invoke assistant: HTTP 401"}
    with (
        patch("codemie.service.scheduler_run_service.SchedulerRunRepository") as repo_cls,
        patch("codemie.rest_api.models.settings.Settings.get_by_id", return_value=_scheduler_setting()),
    ):
        repo_cls.return_value.get_by_id.return_value = run
        response = _make_delete_client().get("/v1/scheduler-runs/run-m1")

    body = response.json()
    assert body["status"] == "failed"
    assert body["error"]["message"] == "Failed to invoke assistant: HTTP 401"
    assert body["logs"][-1]["level"] == "ERROR"
    assert body["logs"][-1]["message"] == "Failed to invoke assistant: HTTP 401"


def test_run_details_error_log_is_utc_when_the_database_returns_naive_datetimes():
    run = _finished_manual_run()
    run.status = "failed"
    run.finished_at = datetime(2026, 10, 5, 9, 0, 7)  # the timestamp column has no timezone
    run.error_data = {"type": "WorkflowExecutionError", "message": "boom"}
    with (
        patch("codemie.service.scheduler_run_service.SchedulerRunRepository") as repo_cls,
        patch("codemie.rest_api.models.settings.Settings.get_by_id", return_value=_scheduler_setting()),
    ):
        repo_cls.return_value.get_by_id.return_value = run
        response = _make_delete_client().get("/v1/scheduler-runs/run-m1")

    assert response.json()["logs"][-1]["timestamp"] == "2026-10-05T09:00:07+00:00"


def test_patch_scheduler_response_carries_scope():
    client = _make_patch_client(MagicMock())
    with patch("codemie.rest_api.routers.schedulers.SchedulerSettingsService") as mock_svc_cls:
        mock_svc_cls.patch_is_enabled.return_value = _SCHEDULER_ITEM
        response = client.patch("/v1/schedulers/sched-1", json={"isEnabled": False})

    assert response.status_code == 200
    assert response.json()["scope"] == "project"


def test_filter_options_router_forwards_owner_type():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from codemie.rest_api.routers.schedulers import router
    from codemie.rest_api.security.authentication import authenticate

    caller = MagicMock()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[authenticate] = lambda: caller

    with patch("codemie.rest_api.routers.schedulers.SchedulerSettingsService") as mock_svc_cls:
        mock_svc_cls.get_filter_options.return_value = SchedulerFilterOptions(resources=[], projects=[])
        response = TestClient(app).get("/v1/schedulers/filter-options?ownerType=all")

    assert response.status_code == 200
    mock_svc_cls.get_filter_options.assert_called_once_with(user=caller, owner_type="all")
