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

"""Tests for SchedulerSettingsService.sync_datasource_schedule."""

from contextlib import contextmanager
from datetime import datetime
from unittest.mock import Mock, patch

import pytest

from codemie.rest_api.models.settings import CredentialValues, Settings, SettingType
from codemie.service.settings.scheduler_settings_service import (
    DATASOURCE_SCHEDULE_ALIAS_PREFIX,
    SchedulerSettingsService,
)
from codemie_tools.base.models import CredentialTypes


SERVICE = "codemie.service.settings.scheduler_settings_service"

# The datasource rows "in the database"
_STORED: dict = {}


def _index_info(project_name="p1", shared=True, repo_name="repo"):
    datasource = Mock(id="ds1", project_name=project_name, project_space_visible=shared, repo_name=repo_name)
    _STORED["ds1"] = datasource
    return datasource


@pytest.fixture(autouse=True)
def locks():
    """Replace the advisory lock and the datasource lookup; records which datasources are locked right now."""
    _STORED.clear()
    held = []

    @contextmanager
    def lock(resource_id):
        held.append(resource_id)
        try:
            yield
        finally:
            held.remove(resource_id)

    with (
        patch(f"{SERVICE}._datasource_schedule_lock", lock),
        patch(f"{SERVICE}._find_persisted_datasource", side_effect=_STORED.get),
    ):
        yield held


def _row(project_name="p1", setting_type=SettingType.USER, user_id="creator", enabled=True, timezone="UTC"):
    values = [
        CredentialValues(key="schedule", value="0 9 * * *"),
        CredentialValues(key="resource_type", value="datasource"),
        CredentialValues(key="resource_id", value="ds1"),
        CredentialValues(key="is_enabled", value=enabled),
    ]
    if timezone is not None:
        values.append(CredentialValues(key="timezone", value=timezone))
    return Settings(
        user_id=user_id,
        project_name=project_name,
        alias=f"{DATASOURCE_SCHEDULE_ALIAS_PREFIX}repo",
        credential_type=CredentialTypes.SCHEDULER,
        credential_values=values,
        setting_type=setting_type,
        is_global=False,
        update_date=datetime(2026, 1, 1),
    )


@pytest.fixture
def find():
    with patch.object(SchedulerSettingsService, "_find_datasource_schedules") as mock:
        yield mock


@pytest.fixture
def replace():
    with patch.object(SchedulerSettingsService, "_replace_schedules", side_effect=lambda old, new: new) as mock:
        yield mock


def test_sync_noop_without_schedule(find, replace):
    find.return_value = []

    assert SchedulerSettingsService.sync_datasource_schedule(_index_info()) is None
    replace.assert_not_called()


def test_sync_noop_when_already_matching(find, replace):
    find.return_value = [_row(project_name="p1", setting_type=SettingType.PROJECT)]

    assert SchedulerSettingsService.sync_datasource_schedule(_index_info(shared=True)) is None
    replace.assert_not_called()


def test_sync_replaces_user_schedule_with_project_when_shared(find, replace):
    old = _row(setting_type=SettingType.USER, user_id="creator", timezone="Europe/Warsaw")
    find.return_value = [old]

    result = SchedulerSettingsService.sync_datasource_schedule(_index_info(shared=True))

    assert replace.call_args.args[0] == [old]
    assert result.setting_type == SettingType.PROJECT
    assert result.project_name == "p1"
    assert result.user_id == "creator"
    assert result.credential("schedule") == "0 9 * * *"
    assert result.credential("timezone") == "Europe/Warsaw"
    assert result.credential("resource_id") == "ds1"


def test_sync_replaces_project_schedule_with_user_when_unshared(find, replace):
    find.return_value = [_row(setting_type=SettingType.PROJECT)]

    result = SchedulerSettingsService.sync_datasource_schedule(_index_info(shared=False))

    assert result.setting_type == SettingType.USER


def test_sync_moves_schedule_to_new_project(find, replace):
    old = _row(project_name="old-p", setting_type=SettingType.PROJECT)
    find.return_value = [old]

    result = SchedulerSettingsService.sync_datasource_schedule(_index_info(project_name="new-p", shared=True))

    assert replace.call_args.args[0] == [old]
    assert result.project_name == "new-p"
    assert result.setting_type == SettingType.PROJECT


def test_sync_preserves_disabled_state(find, replace):
    find.return_value = [_row(setting_type=SettingType.USER, enabled=False)]

    result = SchedulerSettingsService.sync_datasource_schedule(_index_info(shared=True))

    assert result.credential("is_enabled") is False


def test_sync_uses_current_repo_name_for_alias(find, replace):
    find.return_value = [_row(setting_type=SettingType.USER)]

    result = SchedulerSettingsService.sync_datasource_schedule(_index_info(shared=True, repo_name="renamed"))

    assert result.alias == f"{DATASOURCE_SCHEDULE_ALIAS_PREFIX}renamed"


def test_sync_collapses_duplicates_from_newest(find, replace):
    newest = _row(setting_type=SettingType.PROJECT)
    newest.credential_values[0].value = "0 12 * * *"
    older = _row(setting_type=SettingType.USER)
    find.return_value = [newest, older]

    result = SchedulerSettingsService.sync_datasource_schedule(_index_info(shared=True))

    assert replace.call_args.args[0] == [newest, older]
    assert result.credential("schedule") == "0 12 * * *"


def test_sync_omits_timezone_when_source_has_none(find, replace):
    find.return_value = [_row(setting_type=SettingType.USER, timezone=None)]

    result = SchedulerSettingsService.sync_datasource_schedule(_index_info(shared=True))

    assert result.credential("timezone") is None


def test_sync_reraises_on_failure(find):
    find.return_value = [_row(setting_type=SettingType.USER)]

    with patch.object(SchedulerSettingsService, "_replace_schedules", side_effect=RuntimeError("db down")):
        with pytest.raises(RuntimeError, match="db down"):
            SchedulerSettingsService.sync_datasource_schedule(_index_info(shared=True))


def test_sync_ignores_stale_copy_and_uses_stored_datasource(find, replace):
    stale = Mock(id="ds1", project_name="old-p", project_space_visible=False, repo_name="repo")
    _index_info(project_name="new-p", shared=True)
    find.return_value = [_row(project_name="new-p", setting_type=SettingType.PROJECT)]

    assert SchedulerSettingsService.sync_datasource_schedule(stale) is None
    replace.assert_not_called()


def test_create_with_stale_ownership_uses_stored_datasource_under_lock(locks, find, replace):
    """A reindex that started before a sharing and project change must not restore the former ownership."""
    _index_info(project_name="new-p", shared=True)
    row = _row(project_name="new-p", setting_type=SettingType.PROJECT)

    def find_while_locked(resource_id):
        assert locks == ["ds1"]
        return [row]

    find.side_effect = find_while_locked

    with patch.object(Settings, "update"), patch(f"{SERVICE}.flag_modified"):
        result = SchedulerSettingsService.create_or_update_schedule(
            user_id="runner",
            project_name="old-p",
            resource_type="datasource",
            resource_id="ds1",
            resource_name="repo",
            cron_expression="0 10 * * *",
            setting_type=SettingType.USER,
        )

    assert (result.project_name, result.setting_type) == ("new-p", SettingType.PROJECT)
    assert result.credential("schedule") == "0 10 * * *"
    replace.assert_not_called()
    assert locks == []


def test_sync_noop_when_datasource_is_gone(find, replace):
    datasource = _index_info()
    _STORED.clear()

    assert SchedulerSettingsService.sync_datasource_schedule(datasource) is None
    replace.assert_not_called()
