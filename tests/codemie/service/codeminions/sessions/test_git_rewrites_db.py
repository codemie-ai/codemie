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

"""``session_git_integrations`` on a real SQL engine: the settings query and the user load of ``_read`` run unpatched.

The resolver's access check needs the session user with its project memberships, so a regression in the user load
(no user, wrong id, no memberships) turns every rewrite off; these tests pin it.
"""

from __future__ import annotations

import contextlib

import pytest
from sqlalchemy import MetaData

from codemie.clients.postgres import get_session
from codemie.configs import config
from codemie.rest_api.models.settings import CredentialValues, Settings, SettingType
from codemie.rest_api.models.user_management import UserDB, UserKnowledgeBase, UserProject
from codemie.service.codeminions.sessions import git_integrations
from codemie.service.codeminions.sessions.egress import GitIntegration
from codemie.service.codeminions.sessions.git_integrations import session_git_integrations
from codemie_tools.base.models import CredentialTypes
from tests.codemie.sqlite_harness import constrained_sqlite_engine


def _settings_row(sid: str, url: str, user_id: str, project: str | None = None) -> Settings:
    return Settings(
        id=sid,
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
        db.add(_settings_row("own", "https://gitlab.own.example", "u1"))
        db.add(_settings_row("proj", "https://gitlab.proj.example", "u2", project="p1"))
        db.commit()

    @contextlib.contextmanager
    def session():
        with get_session(engine) as db:
            yield db

    monkeypatch.setattr(git_integrations, "get_session", session)
    yield engine
    engine.dispose()


def test_the_session_user_is_loaded_and_both_own_and_project_settings_are_rewritten(engine) -> None:
    found = session_git_integrations("u1", "p1", {"setup": ["own"], "work": ["proj"]})

    assert found == [
        GitIntegration("own", "https", "gitlab.own.example", 443),
        GitIntegration("proj", "https", "gitlab.proj.example", 443),
    ]


def test_a_session_whose_user_is_not_found_gets_no_rewrite(engine) -> None:
    assert session_git_integrations("ghost", "p1", {"setup": ["own"], "work": ["proj"]}) == []
