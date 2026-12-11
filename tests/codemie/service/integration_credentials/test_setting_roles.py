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

"""`Ability` READ on a setting runs in memory: its roles hold no named grant (`Role.GRANTED` reads the database).

The gateway decides a resolved request on one read (S1-23a), so `setting_access_cause` with a loaded user must not
reach a role that queries. A new READ role on settings that reads the database breaks that and fails here.
"""

from __future__ import annotations

import pytest

from codemie.configs import config
from codemie.core.ability import Ability, Action, Role
from codemie.rest_api.models.settings import ProjectSetting, Settings, SettingType, UserSetting
from codemie.rest_api.security.user import User
from codemie.service.integration_credentials import setting_access
from codemie.service.integration_gateway.callers import Principal
from codemie_tools.base.models import CredentialTypes


@pytest.mark.parametrize("owned", [UserSetting, ProjectSetting])
def test_setting_read_roles_hold_no_named_grant(owned: type) -> None:
    assert Role.GRANTED not in Ability.PERMISSIONS[owned.__name__][Action.READ]


@pytest.mark.parametrize(
    ("setting_type", "owned", "user_id", "projects", "expected"),
    [
        (SettingType.USER, UserSetting, "u1", [], True),
        (SettingType.USER, UserSetting, "u2", ["p1"], False),
        (SettingType.PROJECT, ProjectSetting, "u2", ["p1"], True),
        (SettingType.PROJECT, ProjectSetting, "u2", ["other"], False),
    ],
)
def test_setting_read_is_decided_without_a_database(
    monkeypatch, setting_type: SettingType, owned: type, user_id: str, projects: list[str], expected: bool
) -> None:
    def no_database(*_args, **_kwargs):
        raise AssertionError("Ability READ on a setting read the database")

    monkeypatch.setattr(Ability, "granted", no_database)
    # ENV=local makes every user an admin; user management mode takes `is_admin` as given (False).
    monkeypatch.setattr(config, "ENV", "dev")
    setting = Settings(
        id="s1",
        user_id="u1",
        project_name="p1",
        setting_type=setting_type,
        credential_type=CredentialTypes.GIT,
        credential_values=[],
    )
    user = User(id=user_id, username=user_id, project_names=projects)

    assert Ability(user).can(Action.READ, owned(setting)) is expected


# --- setting_access_cause on a loaded user: no session, no read ---------------------------------------------------


def _loaded(setting_type: SettingType = SettingType.USER, user_id: str = "u1", project: str = "p1") -> Settings:
    return Settings(
        id="s1",
        user_id=user_id,
        project_name=project,
        setting_type=setting_type,
        credential_type=CredentialTypes.GIT,
        credential_values=[],
    )


@pytest.fixture
def no_reads(monkeypatch):
    monkeypatch.setattr(config, "ENV", "dev")

    def refuse(*_args, **_kwargs):
        raise AssertionError("setting_access_cause read the database")

    monkeypatch.setattr(setting_access, "load_user_by_id", refuse)
    monkeypatch.setattr(Ability, "granted", refuse)


@pytest.mark.parametrize(
    ("setting", "principal", "projects", "cause"),
    [
        (_loaded(), Principal("u1", "p1"), [], None),
        (_loaded(user_id="u2"), Principal("u1", "p1"), ["p1"], "out_of_scope"),
        (_loaded(SettingType.PROJECT, user_id="u2"), Principal("u1", "p1"), ["p1"], None),
        (_loaded(SettingType.PROJECT, user_id="u2"), Principal("u1", "p1"), ["other"], "no_access"),
        (_loaded(SettingType.PROJECT, project="p2"), Principal("u1", "p1"), ["p1", "p2"], "out_of_scope"),
        (_loaded(SettingType.PROJECT), Principal("u1", None), ["p1"], "out_of_scope"),
    ],
)
def test_access_cause_with_a_loaded_user_takes_no_session(no_reads, setting, principal, projects, cause) -> None:
    user = User(id="u1", username="u1", project_names=projects)

    assert setting_access.setting_access_cause(None, setting, principal, user) == cause


def test_access_cause_without_a_session_or_a_user_is_no_user(no_reads) -> None:
    assert setting_access.setting_access_cause(None, _loaded(), Principal("u1", "p1")) == "no_user"
