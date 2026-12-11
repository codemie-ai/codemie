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

"""Tests for SchedulerSettingsService class methods."""

from contextlib import nullcontext
import pytest
from datetime import datetime
from unittest.mock import Mock, patch

from codemie.configs.config import config
from codemie.rest_api.models.settings import Settings, SettingType
from codemie.service.settings.scheduler_settings_service import (
    SchedulerSettingsService,
    RESOURCE_TYPE_DATASOURCE,
    DATASOURCE_SCHEDULE_ALIAS_PREFIX,
    datasource_schedule_type,
)
from codemie_tools.base.models import CredentialTypes


# ===================== handle_schedule tests =====================


@pytest.fixture(autouse=True)
def _no_database_lock():
    """Skip the advisory lock; the datasource counts as not stored, so passed ownership applies."""
    module = "codemie.service.settings.scheduler_settings_service"
    with (
        patch(f"{module}._datasource_schedule_lock", lambda resource_id: nullcontext()),
        patch(f"{module}._find_persisted_datasource", return_value=None),
    ):
        yield


@pytest.mark.parametrize(
    "cron_expression,should_create",
    [("0 9 * * *", True), (None, False), ("", False)],
)
@patch.object(SchedulerSettingsService, "create_or_update_schedule")
@patch.object(SchedulerSettingsService, "delete_schedule")
def test_handle_schedule_routes_correctly(mock_delete, mock_create_update, cron_expression, should_create):
    """Test that handle_schedule routes to correct method based on cron_expression."""
    SchedulerSettingsService.handle_schedule(
        user_id="user123",
        project_name="test-project",
        resource_id="res123",
        resource_name="test-resource",
        cron_expression=cron_expression,
    )

    if should_create:
        mock_create_update.assert_called_once()
        mock_delete.assert_not_called()
    else:
        mock_delete.assert_called_once()
        mock_create_update.assert_not_called()


# ===================== create_or_update_schedule tests =====================


def _existing_schedule(project_name="project", setting_type=SettingType.USER, user_id="owner"):
    existing = Mock(spec=Settings)
    existing.project_name = project_name
    existing.setting_type = setting_type
    existing.user_id = user_id
    return existing


def _create_or_update(setting_type=SettingType.USER, project_name="project", user_id="user123"):
    return SchedulerSettingsService.create_or_update_schedule(
        user_id=user_id,
        project_name=project_name,
        resource_type=RESOURCE_TYPE_DATASOURCE,
        resource_id="res123",
        resource_name="test-resource",
        cron_expression="0 9 * * *",
        is_enabled=True,
        setting_type=setting_type,
    )


@patch.object(SchedulerSettingsService, "_find_datasource_schedules", return_value=[])
def test_create_or_update_creates_project_schedule_when_shared(mock_find):
    saved = []
    with patch.object(Settings, "save", lambda self, *a, **k: saved.append(self)):
        result = _create_or_update(setting_type=SettingType.PROJECT, project_name="p1")

    assert saved == [result]
    assert result.setting_type == SettingType.PROJECT
    assert result.project_name == "p1"
    assert result.user_id == "user123"
    assert result.is_global is False


@patch.object(SchedulerSettingsService, "_find_datasource_schedules", return_value=[])
def test_create_or_update_creates_user_schedule_by_default(mock_find):
    with patch.object(Settings, "save"):
        result = _create_or_update()

    assert result.setting_type == SettingType.USER


@patch("codemie.service.settings.scheduler_settings_service.flag_modified")
@patch.object(SchedulerSettingsService, "_replace_schedules")
@patch.object(SchedulerSettingsService, "_update_schedule_values")
@patch.object(SchedulerSettingsService, "_find_datasource_schedules")
def test_create_or_update_updates_in_place_when_matching(mock_find, mock_update_values, mock_replace, mock_flag):
    existing = _existing_schedule(project_name="p1", setting_type=SettingType.USER)
    mock_find.return_value = [existing]

    result = _create_or_update(setting_type=SettingType.USER, project_name="p1")

    mock_update_values.assert_called_once()
    existing.update.assert_called_once()
    mock_replace.assert_not_called()
    assert result == existing


@patch.object(SchedulerSettingsService, "_replace_schedules", side_effect=lambda old, new: new)
@patch.object(SchedulerSettingsService, "_find_datasource_schedules")
def test_create_or_update_replaces_when_type_differs(mock_find, mock_replace):
    existing = _existing_schedule(project_name="p1", setting_type=SettingType.USER, user_id="owner")
    mock_find.return_value = [existing]

    result = _create_or_update(setting_type=SettingType.PROJECT, project_name="p1", user_id="editor")

    old, new = mock_replace.call_args.args
    assert old == [existing]
    assert new is result
    assert new.user_id == "owner"
    assert new.setting_type == SettingType.PROJECT


@patch.object(SchedulerSettingsService, "_replace_schedules", side_effect=lambda old, new: new)
@patch.object(SchedulerSettingsService, "_find_datasource_schedules")
def test_create_or_update_replaces_when_project_differs(mock_find, mock_replace):
    existing = _existing_schedule(project_name="old-p", setting_type=SettingType.PROJECT)
    mock_find.return_value = [existing]

    result = _create_or_update(setting_type=SettingType.PROJECT, project_name="new-p")

    assert mock_replace.call_args.args[0] == [existing]
    assert result.project_name == "new-p"


@patch.object(SchedulerSettingsService, "create_or_update_schedule")
def test_handle_schedule_forwards_setting_type(mock_create_update):
    SchedulerSettingsService.handle_schedule(
        user_id="user123",
        project_name="p1",
        resource_id="res123",
        resource_name="test-resource",
        cron_expression="0 9 * * *",
        setting_type=SettingType.PROJECT,
    )

    assert mock_create_update.call_args.kwargs["setting_type"] == SettingType.PROJECT


@patch("codemie.service.settings.scheduler_settings_service.Session")
@patch.object(Settings, "get_engine")
def test_replace_schedules_updates_newest_in_place_and_deletes_the_rest(mock_engine, mock_session_cls):
    session = mock_session_cls.return_value.__enter__.return_value
    kept, extra = Mock(spec=Settings), Mock(spec=Settings)
    new = SchedulerSettingsService._create_new_schedule(
        user_id="u",
        project_name="p",
        resource_type=RESOURCE_TYPE_DATASOURCE,
        resource_id="res1",
        resource_name="n",
        cron_expression="0 9 * * *",
        is_enabled=True,
        setting_type=SettingType.PROJECT,
    )

    result = SchedulerSettingsService._replace_schedules([kept, extra], new)

    assert result is kept
    # only the extra duplicate is deleted, so the kept row's id and run history survive
    session.delete.assert_called_once_with(session.merge.return_value)
    session.merge.assert_called_once_with(extra)
    session.commit.assert_called_once()
    assert kept.setting_type == SettingType.PROJECT
    assert kept.project_name == "p"
    assert kept.user_id == "u"
    assert kept.alias == new.alias
    assert kept.credential_values == new.credential_values
    kept.update.assert_called_once_with(validate=False)


# ===================== _find_datasource_schedules / datasource_schedule_type tests =====================


@patch.object(Settings, "find_all_by_resource_id")
def test_find_datasource_schedules_filters_prefix_and_sorts_newest_first(mock_find_all):
    older = Mock(spec=Settings, alias=f"{DATASOURCE_SCHEDULE_ALIAS_PREFIX}a", update_date=datetime(2026, 1, 1))
    other = Mock(spec=Settings, alias="Other", update_date=datetime(2026, 3, 1))
    newer = Mock(spec=Settings, alias=f"{DATASOURCE_SCHEDULE_ALIAS_PREFIX}b", update_date=datetime(2026, 2, 1))
    mock_find_all.return_value = [older, other, newer]

    result = SchedulerSettingsService._find_datasource_schedules("res1")

    assert result == [newer, older]
    mock_find_all.assert_called_once_with(CredentialTypes.SCHEDULER, "res1")


@pytest.mark.parametrize(
    "visible,expected",
    [(True, SettingType.PROJECT), (False, SettingType.USER), (None, SettingType.USER)],
)
def test_datasource_schedule_type(visible, expected):
    assert datasource_schedule_type(visible) == expected


# ===================== _create_new_schedule tests =====================


def test_create_new_schedule_structure():
    """Test that new schedule is created with correct structure."""
    result = SchedulerSettingsService._create_new_schedule(
        user_id="user123",
        project_name="test-project",
        resource_type=RESOURCE_TYPE_DATASOURCE,
        resource_id="res123",
        resource_name="test-resource",
        cron_expression="0 9 * * *",
        is_enabled=True,
    )

    assert isinstance(result, Settings)
    assert result.user_id == "user123"
    assert result.project_name == "test-project"
    assert result.alias == f"{DATASOURCE_SCHEDULE_ALIAS_PREFIX}test-resource"
    assert result.credential_type == CredentialTypes.SCHEDULER
    assert len(result.credential_values) == 4

    creds_dict = {cred.key: cred.value for cred in result.credential_values}
    assert creds_dict["schedule"] == "0 9 * * *"
    assert creds_dict["resource_id"] == "res123"
    assert creds_dict["is_enabled"] is True


# ===================== get_scheduler_settings_for_datasources tests =====================


def _schedule_mock(resource_id="res1", cron="0 9 * * *", enabled=True, timezone=None, user_id="creator"):
    values = {"resource_id": resource_id, "schedule": cron, "is_enabled": enabled, "timezone": timezone}
    mock_schedule = Mock(spec=Settings)
    mock_schedule.credential = Mock(side_effect=values.get)
    mock_schedule.alias = f"{DATASOURCE_SCHEDULE_ALIAS_PREFIX}resource1"
    mock_schedule.user_id = user_id
    return mock_schedule


@patch.object(SchedulerSettingsService, "_find_datasource_schedules")
def test_get_scheduler_settings_returns_matching(mock_find):
    mock_find.side_effect = lambda rid: [_schedule_mock(resource_id=rid)] if rid == "res1" else []

    result = SchedulerSettingsService.get_scheduler_settings_for_datasources(datasource_ids=["res1", "res2"])

    assert result == {"res1": {"cron_expression": "0 9 * * *", "timezone": config.TIMEZONE}}


@patch.object(SchedulerSettingsService, "_find_datasource_schedules")
def test_get_scheduler_settings_ignores_disabled(mock_find):
    mock_find.return_value = [_schedule_mock(enabled=False)]

    assert SchedulerSettingsService.get_scheduler_settings_for_datasources(datasource_ids=["res1"]) == {}


@patch.object(SchedulerSettingsService, "_find_datasource_schedules")
def test_get_scheduler_settings_returns_schedule_owned_by_other_user(mock_find):
    mock_find.return_value = [_schedule_mock(user_id="someone-else", timezone="Europe/Warsaw")]

    result = SchedulerSettingsService.get_scheduler_settings_for_datasources(datasource_ids=["res1"])

    assert result == {"res1": {"cron_expression": "0 9 * * *", "timezone": "Europe/Warsaw"}}


def test_get_scheduler_settings_empty_ids_returns_empty():
    assert SchedulerSettingsService.get_scheduler_settings_for_datasources(datasource_ids=[]) == {}


# ===================== delete_schedule tests =====================


@patch.object(SchedulerSettingsService, "_find_datasource_schedules")
def test_delete_schedule_deletes_all_matches_regardless_of_owner(mock_find):
    project_row = Mock(spec=Settings, user_id="creator", setting_type=SettingType.PROJECT)
    user_row = Mock(spec=Settings, user_id="other", setting_type=SettingType.USER)
    mock_find.return_value = [project_row, user_row]

    result = SchedulerSettingsService.delete_schedule(resource_id="res123")

    project_row.delete.assert_called_once()
    user_row.delete.assert_called_once()
    assert result is True


@patch.object(SchedulerSettingsService, "_find_datasource_schedules", return_value=[])
def test_delete_schedule_returns_false_when_not_found(mock_find):
    assert SchedulerSettingsService.delete_schedule(resource_id="res123") is False


# ===================== timezone threading tests =====================


def test_create_new_schedule_stores_timezone_credential():
    result = SchedulerSettingsService._create_new_schedule(
        user_id="u1",
        project_name="p",
        resource_type=RESOURCE_TYPE_DATASOURCE,
        resource_id="r1",
        resource_name="name",
        cron_expression="0 9 * * *",
        is_enabled=True,
        timezone="Europe/Warsaw",
    )
    creds = {c.key: c.value for c in result.credential_values}
    assert creds["timezone"] == "Europe/Warsaw"
    assert len(result.credential_values) == 5


def test_create_new_schedule_without_timezone_has_4_credentials():
    result = SchedulerSettingsService._create_new_schedule(
        user_id="u1",
        project_name="p",
        resource_type=RESOURCE_TYPE_DATASOURCE,
        resource_id="r1",
        resource_name="name",
        cron_expression="0 9 * * *",
        is_enabled=True,
    )
    assert len(result.credential_values) == 4
    keys = {c.key for c in result.credential_values}
    assert "timezone" not in keys


def test_update_schedule_values_updates_existing_timezone():
    creds = [
        Mock(key="schedule", value="0 9 * * *"),
        Mock(key="is_enabled", value=True),
        Mock(key="timezone", value="UTC"),
    ]
    schedule = Mock(spec=Settings)
    schedule.credential_values = creds
    schedule.alias = f"{DATASOURCE_SCHEDULE_ALIAS_PREFIX}name"

    SchedulerSettingsService._update_schedule_values(schedule, "0 10 * * *", True, "name", timezone="Europe/Warsaw")

    tz_cred = next(c for c in creds if c.key == "timezone")
    assert tz_cred.value == "Europe/Warsaw"


def test_update_schedule_values_adds_timezone_when_absent():
    creds = [
        Mock(key="schedule", value="0 9 * * *"),
        Mock(key="is_enabled", value=True),
    ]
    schedule = Mock(spec=Settings)
    schedule.credential_values = creds
    schedule.alias = f"{DATASOURCE_SCHEDULE_ALIAS_PREFIX}name"

    SchedulerSettingsService._update_schedule_values(schedule, "0 9 * * *", True, "name", timezone="America/New_York")

    keys = [c.key for c in schedule.credential_values]
    assert "timezone" in keys
    tz_val = next(c.value for c in schedule.credential_values if c.key == "timezone")
    assert tz_val == "America/New_York"


def test_update_schedule_values_none_timezone_leaves_absent():
    creds = [
        Mock(key="schedule", value="0 9 * * *"),
        Mock(key="is_enabled", value=True),
    ]
    schedule = Mock(spec=Settings)
    schedule.credential_values = creds
    schedule.alias = f"{DATASOURCE_SCHEDULE_ALIAS_PREFIX}name"

    SchedulerSettingsService._update_schedule_values(schedule, "0 9 * * *", True, "name", timezone=None)

    keys = [c.key for c in schedule.credential_values]
    assert "timezone" not in keys


@patch.object(SchedulerSettingsService, "_find_datasource_schedules")
def test_get_scheduler_settings_returns_dict_with_timezone(mock_find):
    mock_find.return_value = [_schedule_mock(timezone="Asia/Tokyo")]

    result = SchedulerSettingsService.get_scheduler_settings_for_datasources(datasource_ids=["res1"])

    assert result == {"res1": {"cron_expression": "0 9 * * *", "timezone": "Asia/Tokyo"}}


# ===================== _build_list_filters user-scoping tests =====================


def _make_user(is_admin=False, project_names=None):
    """Helper to create a mock User for scoping tests."""
    user = Mock()
    user.is_admin_or_maintainer = is_admin
    user.project_names = project_names or []
    return user


def test_build_list_filters_non_admin_adds_project_scope():
    """Non-admin user must see only their own projects."""
    user = _make_user(is_admin=False, project_names=["proj-a", "proj-b"])
    conditions, params = SchedulerSettingsService._build_list_filters(
        project_ids=None,
        resource_type=None,
        resource_ids=None,
        search=None,
        status=None,
        last_run_status=None,
        owner_type=None,
        user=user,
    )
    assert any("project_names" in c for c in conditions), "Expected project_names scope condition"
    assert params.get("project_names") == ["proj-a", "proj-b"]


def test_build_list_filters_admin_skips_project_scope():
    """Admin/maintainer must see all projects — no project_names condition added."""
    user = _make_user(is_admin=True, project_names=["proj-a"])
    conditions, params = SchedulerSettingsService._build_list_filters(
        project_ids=None,
        resource_type=None,
        resource_ids=None,
        search=None,
        status=None,
        last_run_status=None,
        owner_type=None,
        user=user,
    )
    assert not any("project_names" in c for c in conditions), "Admins must not be scoped to project_names"


def _filters(**kw):
    args = {
        "project_ids": None,
        "resource_type": None,
        "resource_ids": None,
        "search": None,
        "status": None,
        "last_run_status": None,
        "owner_type": None,
        **kw,
    }
    return SchedulerSettingsService._build_list_filters(**args)


def test_build_list_filters_explicit_project_ids_adds_alongside_scope():
    """When project_ids is given explicitly it is ANDed with the user's project_names scope."""
    user = _make_user(is_admin=False, project_names=["proj-a"])
    conditions, params = _filters(project_ids=["proj-a"], user=user)
    assert "s.project_name = ANY(:project_ids)" in conditions
    assert params.get("project_ids") == ["proj-a"]
    assert any("project_names" in c for c in conditions), "project_names scope must still be applied"


def test_build_list_filters_several_project_ids():
    conditions, params = _filters(project_ids=["a", "b"])
    assert "s.project_name = ANY(:project_ids)" in conditions
    assert params["project_ids"] == ["a", "b"]


@pytest.mark.parametrize("value", [None, [], ["", " "]])
def test_build_list_filters_blank_project_ids_add_no_condition(value):
    conditions, params = _filters(project_ids=value, resource_ids=value)
    assert not any("project_ids" in c or "resource_ids" in c for c in conditions)
    assert "project_ids" not in params
    assert "resource_ids" not in params


def test_build_list_filters_blank_entries_are_dropped():
    _, params = _filters(project_ids=["a", "", " "])
    assert params["project_ids"] == ["a"]


@pytest.mark.parametrize("ids", [["r1"], ["r1", "r2"]])
def test_build_list_filters_resource_ids(ids):
    conditions, params = _filters(resource_ids=ids)
    assert any("cv->>'value' = ANY(:resource_ids)" in c for c in conditions)
    assert params["resource_ids"] == ids


@pytest.mark.parametrize("ids", [["inaccessible"], ["proj-a", "inaccessible"]])
def test_build_list_filters_non_admin_keeps_scope_with_requested_projects(ids):
    user = _make_user(is_admin=False, project_names=["proj-a"])
    conditions, params = _filters(project_ids=ids, user=user)
    assert "s.project_name = ANY(:project_names)" in conditions
    assert params["project_names"] == ["proj-a"]
    assert "s.project_name = ANY(:project_ids)" in conditions
    assert params["project_ids"] == ids


# ===================== get_filter_options user-scoping tests =====================


@patch.object(SchedulerSettingsService, "_fetch_all_scheduler_settings")
@patch.object(SchedulerSettingsService, "_build_resource_name_map")
def test_get_filter_options_scopes_to_user_projects(mock_name_map, mock_fetch):
    """get_filter_options must pass user to _fetch_all_scheduler_settings."""
    # Clear any cached value
    SchedulerSettingsService._filter_options_cache = {}

    user = _make_user(is_admin=False, project_names=["proj-a"])
    mock_fetch.return_value = []
    mock_name_map.return_value = {}

    SchedulerSettingsService.get_filter_options(user=user)

    mock_fetch.assert_called_once_with(user=user)


def test_build_list_filters_empty_project_names_returns_no_rows_condition():
    """Non-admin with empty project_names must produce a 'never match' condition, not a type error."""
    user = _make_user(is_admin=False, project_names=[])
    conditions, params = SchedulerSettingsService._build_list_filters(
        project_ids=None,
        resource_type=None,
        resource_ids=None,
        search=None,
        status=None,
        last_run_status=None,
        owner_type=None,
        user=user,
    )
    assert any("1=0" in c for c in conditions), "Empty project list must yield a no-match condition"
    assert "project_names" not in params


# ===================== ownerType=User user-scoping tests (EPMCDME-10682 fix) =====================


def _make_user_with_id(user_id="user-42", is_admin=False, project_names=None):
    user = _make_user(is_admin=is_admin, project_names=project_names or ["proj-a"])
    user.id = user_id
    return user


def test_build_list_filters_owner_type_user_adds_caller_id_for_non_admin():
    """ownerType=User must scope results to the caller's user_id for regular users."""
    user = _make_user_with_id(user_id="user-42", is_admin=False)
    conditions, params = SchedulerSettingsService._build_list_filters(
        project_ids=None,
        resource_type=None,
        resource_ids=None,
        search=None,
        status=None,
        last_run_status=None,
        owner_type="User",
        user=user,
    )
    assert any("s.setting_type" in c for c in conditions)
    assert params.get("owner_type") == "USER"
    assert any("s.user_id" in c for c in conditions), "caller_id filter must be present for ownerType=User"
    assert params.get("caller_id") == "user-42"


def test_build_list_filters_owner_type_user_adds_caller_id_for_admin():
    """ownerType=User must scope results to the caller's user_id even for admins — no bypass."""
    user = _make_user_with_id(user_id="admin-99", is_admin=True)
    conditions, params = SchedulerSettingsService._build_list_filters(
        project_ids=None,
        resource_type=None,
        resource_ids=None,
        search=None,
        status=None,
        last_run_status=None,
        owner_type="User",
        user=user,
    )
    assert params.get("owner_type") == "USER"
    assert any("s.user_id" in c for c in conditions), "Admin must also be scoped to own user_id when ownerType=User"
    assert params.get("caller_id") == "admin-99"


def test_build_list_filters_owner_type_project_does_not_add_caller_id():
    """ownerType=Project must NOT add a user_id constraint."""
    user = _make_user_with_id(user_id="user-42", is_admin=False)
    conditions, params = SchedulerSettingsService._build_list_filters(
        project_ids=None,
        resource_type=None,
        resource_ids=None,
        search=None,
        status=None,
        last_run_status=None,
        owner_type="Project",
        user=user,
    )
    assert params.get("owner_type") == "PROJECT"
    assert not any("s.user_id" in c for c in conditions), "user_id must not be added for ownerType=Project"
    assert "caller_id" not in params


def test_build_list_filters_no_owner_type_restricts_non_admin_to_project_or_own_rows():
    user = _make_user_with_id(user_id="user-42", is_admin=False)
    conditions, params = SchedulerSettingsService._build_list_filters(
        project_ids=None,
        resource_type=None,
        resource_ids=None,
        search=None,
        status=None,
        last_run_status=None,
        owner_type=None,
        user=user,
    )
    assert "(s.setting_type = 'PROJECT' OR s.user_id = :caller_id)" in conditions
    assert params["caller_id"] == "user-42"
    assert "owner_type" not in params


def test_build_list_filters_no_owner_type_adds_no_owner_condition_for_admin_or_maintainer():
    user = _make_user_with_id(user_id="admin-99", is_admin=True)
    conditions, params = SchedulerSettingsService._build_list_filters(
        project_ids=None,
        resource_type=None,
        resource_ids=None,
        search=None,
        status=None,
        last_run_status=None,
        owner_type=None,
        user=user,
    )
    assert not any("s.user_id" in c or "s.setting_type" in c for c in conditions)
    assert "caller_id" not in params


def test_list_schedulers_forwards_user_to_build_list_filters():
    user = Mock()
    mock_conn = Mock()
    mock_conn.execute.return_value.scalar_one.return_value = 0
    mock_conn.execute.return_value.mappings.return_value.all.return_value = []
    mock_engine = Mock()
    mock_engine.connect.return_value.__enter__ = Mock(return_value=mock_conn)
    mock_engine.connect.return_value.__exit__ = Mock(return_value=False)

    with (
        patch.object(SchedulerSettingsService, "_build_list_filters", return_value=(["1=1"], {})) as mock_filters,
        patch.object(Settings, "get_engine", return_value=mock_engine),
    ):
        SchedulerSettingsService.list_schedulers(owner_type="User", user=user)

    assert mock_filters.call_args.kwargs["user"] is user


def test_build_list_filters_no_owner_type_without_user_adds_no_owner_condition():
    conditions, params = SchedulerSettingsService._build_list_filters(
        project_ids=None,
        resource_type=None,
        resource_ids=None,
        search=None,
        status=None,
        last_run_status=None,
        owner_type=None,
        user=None,
    )
    assert not any("s.user_id" in c or "s.setting_type" in c for c in conditions)
    assert "caller_id" not in params


# ===================== get_scheduler_for_run follows the list visibility rule =====================


def _scheduler_setting(project_name="proj-a"):
    from codemie_tools.base.models import CredentialTypes

    setting = Mock()
    setting.credential_type = CredentialTypes.SCHEDULER
    setting.project_name = project_name
    return setting


@pytest.mark.parametrize(
    "is_admin, project_names, setting_project, visible",
    [
        (True, [], "proj-a", True),
        (False, ["proj-a"], "proj-a", True),
        (False, ["proj-b"], "proj-a", False),
        (False, [], "proj-a", False),
    ],
)
def test_get_scheduler_for_run_matches_list_filter_scope(is_admin, project_names, setting_project, visible):
    """The run path and the list path must agree for the same user and project."""
    user = _make_user(is_admin=is_admin, project_names=project_names)
    with patch(
        "codemie.service.settings.scheduler_settings_service.Settings.find_by_id",
        return_value=_scheduler_setting(setting_project),
    ):
        result = SchedulerSettingsService.get_scheduler_for_run("s1", user)
    assert (result is not None) is visible

    conditions, params = SchedulerSettingsService._build_list_filters(None, None, None, None, None, None, user=user)
    scope = SchedulerSettingsService._visible_project_names(user)
    if is_admin:
        assert scope is None
        assert not any("project_names" in c for c in conditions)
    else:
        assert scope == project_names
        assert ("1=0" in conditions) if not project_names else (params["project_names"] == project_names)


@pytest.mark.parametrize(
    "is_admin, caller_id, owner_id, visible",
    [
        (False, "u1", "u1", True),
        (False, "u1", "u2", False),  # same project, someone else's personal scheduler
        (True, "u1", "u2", False),  # admins see it in the list but a run uses the owner's identity
    ],
)
def test_get_scheduler_for_run_user_scope_is_owner_only(is_admin, caller_id, owner_id, visible):
    from codemie.rest_api.models.settings import SettingType

    user = _make_user(is_admin=is_admin, project_names=["proj-a"])
    user.id = caller_id
    setting = _scheduler_setting("proj-a")
    setting.setting_type = SettingType.USER
    setting.user_id = owner_id
    with patch("codemie.service.settings.scheduler_settings_service.Settings.find_by_id", return_value=setting):
        assert (SchedulerSettingsService.get_scheduler_for_run("s1", user) is not None) is visible
