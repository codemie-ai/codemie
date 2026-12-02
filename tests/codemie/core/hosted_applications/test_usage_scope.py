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

"""One scope function: who sees usage of which hosted applications, as a shape and as the SQL that selects them."""

import json
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests.codemie.service.hosted_applications.conftest import database  # noqa: F401
from codemie.core.hosted_applications.usage_scope import UsageScope, scope_condition, usage_scope
from codemie.rest_api.models.hosted_application import HostedApplications as App
from codemie.rest_api.models.user_management import UserDB, UserProject
from codemie.rest_api.security.user import User

# persona -> (users flags, {project: is_project_admin})
PERSONAS = {
    "admin": ({"is_admin": True}, {}),
    "maintainer": ({"is_maintainer": True}, {}),
    "auditor": ({"is_auditor": True}, {}),
    "padmin_a": ({}, {"a": True}),
    "padmin_a_owner_b": ({}, {"a": True}),
    "owner_a": ({}, {"a": False}),
    "member_a": ({}, {"a": False}),
    "viewer_b": ({}, {"b": False}),
    "external": ({"user_type": "external", "is_auditor": True}, {"a": True}),
    "inactive": ({"is_active": False, "is_admin": True}, {}),
}
EXPECTED = {
    "admin": ("all", {"a1", "a2", "b1"}),
    "maintainer": ("all", {"a1", "a2", "b1"}),
    "auditor": ("all", {"a1", "a2", "b1"}),
    "padmin_a": ("managed", {"a1", "a2"}),
    "padmin_a_owner_b": ("managed", {"a1", "a2", "b1"}),  # administers a and created b1: both count
    "owner_a": ("managed", {"a1"}),
    "member_a": ("managed", set()),
    "viewer_b": ("managed", set()),
    "external": ("managed", set()),
    "inactive": ("managed", set()),
}
INSERT_APP = text(
    "INSERT INTO hosted_applications (id, project, created_by, name, description, shared, is_global, created_at, "
    "updated_at, lifecycle_state, deleted_at) VALUES (:id, :project, CAST(:by AS jsonb), :name, 'd', true, true, "
    "now(), now(), :state, CASE WHEN :state = 'active' THEN NULL ELSE now() END)"
)


async def seed(engine):
    names = {}
    async with engine.begin() as connection:
        for name, (flags, projects) in PERSONAS.items():
            row = {
                "id": name, "username": name, "email": f"{name}@example.com", "user_type": "regular",
                "is_active": True, "is_admin": False, "is_maintainer": False, "is_auditor": False,
                "auth_source": "local", "email_verified": False,
            }  # fmt: skip
            await connection.execute(UserDB.__table__.insert().values(**{**row, **flags}))
            for project, admin in projects.items():
                await connection.execute(
                    UserProject.__table__.insert().values(
                        id=uuid4().hex, user_id=name, project_name=project, is_project_admin=admin, is_default=False
                    )
                )
        for label, project, creator, state in (
            ("a1", "a", "owner_a", "active"),
            ("a2", "a", "someone-else", "active"),
            ("b1", "b", "padmin_a_owner_b", "active"),
            ("a3", "a", "owner_a", "purging"),
        ):
            app_id = uuid4()
            names[app_id] = label
            await connection.execute(
                INSERT_APP,
                {"id": app_id, "project": project, "by": json.dumps({"id": creator}), "name": label, "state": state},
            )
    return names


@pytest.mark.asyncio
@pytest.mark.parametrize("persona", sorted(PERSONAS))
async def test_role_matrix_gives_the_shape_and_selects_exactly_the_expected_apps(database, persona):  # noqa: F811
    engine, _ = database
    names = await seed(engine)
    flags, _projects = PERSONAS[persona]
    user = User(id=persona, is_auditor=bool(flags.get("is_auditor")))
    apps = App.__table__
    async with AsyncSession(engine) as session:
        scope = await usage_scope(session, user)
        selected = (await session.execute(sa.select(apps.c.id).where(scope_condition(scope, apps, user.id)))).all()
    kind, expected = EXPECTED[persona]
    assert scope.kind == kind
    assert {names[row.id] for row in selected} == expected


@pytest.mark.asyncio
async def test_a_viewer_who_can_launch_an_app_but_does_not_own_it_is_out_of_scope(database):  # noqa: F811
    engine, _ = database
    names = await seed(engine)
    apps = App.__table__
    async with AsyncSession(engine) as session:
        user = User(id="member_a")
        scope = await usage_scope(session, user)
        # member_a is in project "a" and a2 is shared with it, so it may open the app; that gives no usage view.
        selected = (await session.execute(sa.select(apps.c.id).where(scope_condition(scope, apps, user.id)))).all()
    assert scope == UsageScope("managed")
    assert selected == []
    assert "a2" in names.values()
