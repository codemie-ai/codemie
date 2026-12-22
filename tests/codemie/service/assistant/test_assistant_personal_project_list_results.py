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

"""Assistants shared by name are returned for the personal project in both list scopes, whatever the email casing (SQLite)."""

from datetime import datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from codemie.configs import config
from codemie.core.ability import Action
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.models.permission import Permission, PrincipalType, ResourceType
from codemie.rest_api.models.user_management import UserDB
from codemie.rest_api.security.user import User
from codemie.service.assistant.assistant_repository import AssistantRepository, AssistantScope
from codemie.service.assistant.list_access import default_list_access

SHARED_ID = "000000000000000000000000000000c1"
UNRELATED_ID = "000000000000000000000000000000c2"
STORED_EMAIL = "Recipient@Example.com"


@compiles(JSONB, "sqlite")
def _jsonb_as_json(type_, compiler, **kw):
    return "JSON"


PERMISSIONS = sa.Table(
    Permission.__table__.name,
    sa.MetaData(),
    *[sa.Column(c.name, c.type, primary_key=c.primary_key, nullable=c.nullable) for c in Permission.__table__.columns],
)


def _create_assistants_table(engine):
    sa.Table(
        Assistant.__table__.name,
        sa.MetaData(),
        *[
            sa.Column(c.name, c.type, primary_key=c.primary_key, nullable=c.nullable)
            for c in Assistant.__table__.columns
        ],
    ).create(engine)


@pytest.fixture
def session():
    engine = sa.create_engine("sqlite://")
    UserDB.__table__.create(engine)
    PERMISSIONS.create(engine)
    _create_assistants_table(engine)
    with engine.begin() as connection:
        connection.execute(
            UserDB.__table__.insert().values(
                id="recipient-id",
                username="recipient",
                email=STORED_EMAIL,
                user_type="regular",
                is_active=True,
                is_admin=False,
                is_maintainer=False,
                is_auditor=False,
                auth_source="local",
                email_verified=False,
            )
        )
        connection.execute(
            PERMISSIONS.insert().values(
                id=str(uuid4()),
                date=datetime.now(),
                update_date=datetime.now(),
                resource_type=ResourceType.ASSISTANT,
                resource_id=UUID(SHARED_ID),
                principal_type=PrincipalType.USER,
                principal_id="recipient-id",
                permission_level=Action.READ,
                grant_source="name",
            )
        )
    with Session(engine) as session:
        for assistant_id, project in ((SHARED_ID, "colleague-project"), (UNRELATED_ID, "colleague-project")):
            session.add(
                Assistant(
                    id=assistant_id,
                    name=f"assistant-{assistant_id[-2:]}",
                    description="d",
                    system_prompt="s",
                    project=project,
                    shared=False,
                    is_global=False,
                    creator="colleague-id",
                )
            )
        session.commit()
        yield session
    engine.dispose()


@pytest.fixture
def recipient(monkeypatch):
    monkeypatch.setattr(config, "ENV", "development")
    return User(
        id="recipient-id", username="recipient", email=STORED_EMAIL, project_names=[STORED_EMAIL], is_admin=False
    )


def _marketplace_ids(session, user, project):
    access = default_list_access(user)
    condition = AssistantRepository()._project_with_marketplace_condition(user, {"project": project}, access)
    query = sa.select(Assistant.id).where(condition, access.arms[0])
    return {str(row) for row in session.execute(query).scalars()}


PERSONAL_VARIANTS = [
    STORED_EMAIL,
    STORED_EMAIL.lower(),
    STORED_EMAIL.upper(),
    [STORED_EMAIL.lower()],
    [STORED_EMAIL.upper(), "DEMO_PROJECT"],
]


@pytest.mark.parametrize("project", PERSONAL_VARIANTS)
def test_marketplace_scope_returns_the_named_share_under_the_personal_project(session, recipient, project):
    assert _marketplace_ids(session, recipient, project) == {SHARED_ID}


@pytest.mark.parametrize("project", ["other@example.com", "OTHER@EXAMPLE.COM", ["other@example.com"], "UNRELATED"])
def test_marketplace_scope_hides_the_named_share_under_other_projects(session, recipient, project):
    assert SHARED_ID not in _marketplace_ids(session, recipient, project)


def _visible_ids(session, user, project):
    repo = AssistantRepository()
    access = default_list_access(user)
    query = repo._apply_scope_and_access(
        sa.select(Assistant.id), user, AssistantScope.VISIBLE_TO_USER, access.arms[0], access
    )
    query = repo._apply_custom_filters(query, user, AssistantScope.VISIBLE_TO_USER, {"project": project}, access)
    return {str(row) for row in session.execute(query).scalars()}


@pytest.mark.parametrize("project", PERSONAL_VARIANTS)
def test_visible_scope_returns_the_named_share_under_the_personal_project(session, recipient, project):
    assert _visible_ids(session, recipient, project) == {SHARED_ID}


@pytest.mark.parametrize("project", ["other@example.com", "OTHER@EXAMPLE.COM", ["other@example.com"], "UNRELATED"])
def test_visible_scope_hides_the_named_share_under_other_projects(session, recipient, project):
    assert SHARED_ID not in _visible_ids(session, recipient, project)
