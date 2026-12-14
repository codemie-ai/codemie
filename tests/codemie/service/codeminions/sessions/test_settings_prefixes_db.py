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

"""``check_session_prefixes`` on a real SQL engine: the settings query and the user load of ``_read`` run unpatched.

The resolver's access check needs the session user with its project memberships, so a regression in the user load
(no user, wrong id, no memberships) would hide a conflict or raise one wrongly; these tests pin it (EPMCDME-18543).
"""

from __future__ import annotations

import contextlib

import pytest
from sqlalchemy import MetaData

from codemie.clients.postgres import get_session
from codemie.configs import config
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.settings import CredentialValues, Settings, SettingType
from codemie.rest_api.models.user_management import UserDB, UserKnowledgeBase, UserProject
from codemie.service.codeminions.sessions import settings_prefixes
from codemie.service.codeminions.sessions.settings_prefixes import check_session_prefixes
from codemie_tools.base.models import CredentialTypes
from tests.codemie.sqlite_harness import constrained_sqlite_engine


def _settings_row(sid: str, url: str, user_id: str, project: str | None = None, alias: str | None = None) -> Settings:
    return Settings(
        id=sid,
        alias=alias,
        user_id=user_id,
        project_name=project or "",
        setting_type=SettingType.PROJECT if project else SettingType.USER,
        credential_type=CredentialTypes.GIT,
        credential_values=[CredentialValues(key="url", value=url), CredentialValues(key="token", value="stored")],
    )


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(config, "ENV", "dev")  # ENV=local makes every user an admin
    engine = constrained_sqlite_engine()
    metadata = MetaData()
    for model in (UserDB, UserProject, UserKnowledgeBase, Settings):
        table = model.__table__.to_metadata(metadata)
        table.indexes.clear()
    metadata.create_all(engine)
    with get_session(engine) as db:
        db.add(UserDB(id="u1", username="u1", email="u1@example.com"))
        db.add(UserDB(id="u2", username="u2", email="u2@example.com"))
        db.add(UserProject(user_id="u1", project_name="p1"))
        db.add(_settings_row("setup-only", "https://gitlab.example.com", "u1", alias="gitlab-a"))
        db.add(_settings_row("work-only", "https://gitlab.example.com/", "u1", alias="gitlab-b"))
        db.add(_settings_row("proj", "https://gitlab.proj.example", "u2", project="p1"))
        db.commit()

    @contextlib.contextmanager
    def session():
        with get_session(engine) as db:
            yield db

    monkeypatch.setattr(settings_prefixes, "get_session", session)
    yield engine
    engine.dispose()


def test_two_settings_of_one_address_in_different_phases_are_refused_on_a_real_engine(engine) -> None:
    with pytest.raises(ExtendedHTTPException) as exc_info:
        check_session_prefixes("u1", "p1", {"setup": ["setup-only"], "work": ["work-only"]})

    assert exc_info.value.code == 422
    assert exc_info.value.message == (
        "Integration settings 'gitlab-a' and 'gitlab-b' share the gateway address 'gitlab.example.com/'"
    )


def test_settings_at_distinct_addresses_pass_on_a_real_engine(engine) -> None:
    check_session_prefixes("u1", "p1", {"setup": ["setup-only"], "work": ["proj"]})


def test_a_session_whose_user_is_not_found_has_no_conflict(engine) -> None:
    check_session_prefixes("ghost", "p1", {"setup": ["setup-only"], "work": ["work-only"]})
