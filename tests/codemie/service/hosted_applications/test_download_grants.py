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

"""Allowing and stopping per-person download of a hosted app's live original, on real PostgreSQL.

Skipped, through the ``database`` fixture, unless HOSTED_TEST_DATABASE_URL points at an isolated PostgreSQL
database. The real catalog, grant statements, row locks and access rules run; only the activity insert is replaced
by a recorder, because the activity table is not part of the hosted test schema.
"""

from uuid import UUID

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy import update

from codemie.core.hosted_applications.errors import HostedApplicationError
from codemie.rest_api.models.hosted_application import HostedApplications as App
from codemie.rest_api.models.permission import Permission
from codemie.rest_api.models.user_management import UserDB, UserProject
from codemie.service.activity.activity_repository import activity_event_repository
from tests.codemie.service.hosted_applications.test_downloads import live_app, opened

ALLOWED = "hosted_application.download.allowed"
STOPPED = "hosted_application.download.stopped"
GRANTED = "hosted_application.grant.added"
BODY = b"<html>for the grantee</html>"
GRANTEE = "outsider"


@pytest.fixture
def events(monkeypatch):
    recorded = []

    async def record(batch, session):
        recorded.extend(batch)
        return []

    monkeypatch.setattr(activity_event_repository, "async_insert_many_strict", record)
    return recorded


@pytest_asyncio.fixture
async def world(processing, events):
    _, repository, _, _, _ = processing
    async with repository.sessions() as session, session.begin():
        await session.execute(sa.text("CREATE SCHEMA IF NOT EXISTS codemie"))
        await session.execute(
            UserDB.__table__.insert().values(
                id=GRANTEE,
                username=GRANTEE,
                email=f"{GRANTEE}@example.com",
                user_type="regular",
                is_active=True,
                is_admin=False,
                is_maintainer=False,
                is_auditor=False,
                auth_source="local",
                email_verified=False,
            )
        )
    return processing


async def make_admin(world, principal, *, platform):
    users, members = UserDB.__table__, UserProject.__table__
    async with world[1].sessions() as session, session.begin():
        if platform:
            await session.execute(users.update().where(users.c.id == principal).values(is_admin=True))
        else:
            await session.execute(members.update().where(members.c.user_id == principal).values(is_project_admin=True))


async def flags(world, app_id):
    table = Permission.__table__
    async with world[1].sessions() as session:
        found = await session.execute(
            sa.select(table.c.principal_id, table.c.can_download).where(table.c.resource_id == UUID(str(app_id)))
        )
        return dict(found.all())


async def refused(call):
    with pytest.raises(HostedApplicationError) as error:
        await call
    return error.value


def types(events):
    return [event.event_type for event in events]


@pytest.mark.asyncio
@pytest.mark.parametrize("manager", ["owner", "project_admin", "platform_admin"])
async def test_a_manager_allows_download_to_a_new_a_shared_and_a_project_member_person(world, identity, manager):
    service, _, app, _ = await live_app(world, identity, BODY)
    if manager == "project_admin":
        await make_admin(world, "other-owner", platform=False)
    if manager == "platform_admin":
        await make_admin(world, "other-owner", platform=True)
    who = identity("owner" if manager == "owner" else "other-owner")
    await service.share(identity(), app["id"], ["viewer"])
    for person in (GRANTEE, "viewer"):
        await service.allow_download(who, app["id"], [person])
        _, data = await opened(service, identity(person), app, None)
        assert data == BODY, person
    assert await flags(world, app["id"]) == {GRANTEE: True, "viewer": True}


@pytest.mark.asyncio
async def test_stopping_applies_at_once_and_keeps_the_view_access(world, identity):
    service, _, app, _ = await live_app(world, identity, BODY)
    await service.allow_download(identity(), app["id"], [GRANTEE])
    await service.stop_download(identity(), app["id"], [GRANTEE])
    assert (await refused(service.open_original(identity(GRANTEE), app["id"], None))).status == 404
    assert await flags(world, app["id"]) == {GRANTEE: False}
    assert (await service.get_app(identity(GRANTEE), app["id"]))["id"] == app["id"]


@pytest.mark.asyncio
async def test_removing_the_person_ends_their_download(world, identity):
    service, _, app, _ = await live_app(world, identity, BODY)
    await service.allow_download(identity(), app["id"], [GRANTEE])
    await service.unshare(identity(), app["id"], [GRANTEE])
    assert (await refused(service.open_original(identity(GRANTEE), app["id"], None))).status == 404
    assert await flags(world, app["id"]) == {}


@pytest.mark.asyncio
async def test_a_suspended_app_refuses_allow_but_not_stop_or_unshare(world, identity):
    service, _, app, _ = await live_app(world, identity, BODY)
    await service.allow_download(identity(), app["id"], [GRANTEE])
    async with world[1].sessions() as session, session.begin():
        await session.execute(update(App).where(App.id == UUID(str(app["id"]))).values(security_state="suspended"))
    error = await refused(service.allow_download(identity(), app["id"], ["viewer"]))
    assert (error.code, error.status) == ("APP_SUSPENDED", 409)
    await service.stop_download(identity(), app["id"], [GRANTEE])
    assert await flags(world, app["id"]) == {GRANTEE: False}
    await service.unshare(identity(), app["id"], [GRANTEE])
    assert await flags(world, app["id"]) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["allow_download", "stop_download"])
async def test_a_grantee_cannot_change_who_may_download(world, identity, operation):
    service, _, app, _ = await live_app(world, identity, BODY)
    await service.allow_download(identity(), app["id"], [GRANTEE])
    error = await refused(getattr(service, operation)(identity(GRANTEE), app["id"], ["viewer"]))
    assert error.status == 403
    assert await flags(world, app["id"]) == {GRANTEE: True}


@pytest.mark.asyncio
async def test_each_change_writes_one_event_and_a_repeat_writes_none(world, identity, events):
    service, _, app, _ = await live_app(world, identity, BODY)
    await service.allow_download(identity(), app["id"], [GRANTEE])
    assert types(events) == [GRANTED, ALLOWED]
    allowed = events[-1]
    assert allowed.actor_id == "owner" and allowed.entity_id == str(app["id"])
    assert allowed.attributes["principal_id"] == GRANTEE
    assert (allowed.attributes["before"], allowed.attributes["after"]) == (False, True)
    assert allowed.attributes["occurred_at"]
    events.clear()
    await service.allow_download(identity(), app["id"], [GRANTEE])
    assert ALLOWED not in types(events)
    events.clear()
    await service.stop_download(identity(), app["id"], [GRANTEE])
    assert types(events) == [STOPPED]
    assert (events[0].attributes["before"], events[0].attributes["after"]) == (True, False)
    events.clear()
    await service.stop_download(identity(), app["id"], [GRANTEE, "nobody"])
    assert events == []


@pytest.mark.asyncio
async def test_a_re_share_keeps_the_download_flag(world, identity):
    service, _, app, _ = await live_app(world, identity, BODY)
    await service.allow_download(identity(), app["id"], [GRANTEE])
    await service.share(identity(), app["id"], [GRANTEE])
    assert await flags(world, app["id"]) == {GRANTEE: True}


@pytest.mark.asyncio
async def test_a_manager_cannot_allow_download_to_the_creator(world, identity):
    service, _, app, _ = await live_app(world, identity, BODY)
    await make_admin(world, "other-owner", platform=True)
    error = await refused(service.allow_download(identity("other-owner"), app["id"], ["owner"]))
    assert error.code == "CREATOR_ALREADY_HAS_ACCESS"


@pytest.mark.asyncio
async def test_shared_with_shows_the_flag_for_each_person(world, identity):
    service, _, app, _ = await live_app(world, identity, BODY)
    await service.share(identity(), app["id"], ["viewer"])
    await service.allow_download(identity(), app["id"], [GRANTEE])
    listed = (await service.shared_with(identity(), app["id"]))["shared_with"]
    assert {person["id"]: person["can_download"] for person in listed} == {"viewer": False, GRANTEE: True}
    stopped = (await service.stop_download(identity(), app["id"], [GRANTEE]))["shared_with"]
    assert {person["id"]: person["can_download"] for person in stopped} == {"viewer": False, GRANTEE: False}


@pytest.mark.asyncio
async def test_the_grantee_sees_can_download_live_and_a_plain_viewer_does_not(world, identity):
    service, _, app, _ = await live_app(world, identity, BODY)
    await service.share(identity(), app["id"], [GRANTEE, "viewer"])
    await service.allow_download(identity(), app["id"], [GRANTEE])
    shown = await service.get_app(identity(GRANTEE), app["id"])
    assert shown["can_download_live"] is True and "etag" not in shown
    assert "can_download_live" not in await service.get_app(identity("viewer"), app["id"])
    listed = (await service.list_apps(identity(GRANTEE), scope="shared"))["items"]
    assert [(item["id"], item["can_download_live"]) for item in listed] == [(app["id"], True)]
    await service.stop_download(identity(), app["id"], [GRANTEE])
    assert "can_download_live" not in await service.get_app(identity(GRANTEE), app["id"])


@pytest.mark.asyncio
async def test_the_grantee_flag_is_false_when_the_live_version_has_no_stored_original(world, identity):
    from tests.codemie.service.hosted_applications.test_downloads import accepted_upload
    from codemie.rest_api.models.hosted_application_requests import VersionSelection
    from uuid import uuid4

    service, owner, app, version_id = await accepted_upload(world, identity, BODY)
    await service.activate_version(
        owner, app["id"], VersionSelection(version_id=UUID(str(version_id))), app["etag"], str(uuid4())
    )
    await service.allow_download(owner, app["id"], [GRANTEE])
    from codemie.rest_api.models.hosted_application import HostedApplicationVersions as Version

    async with world[1].sessions() as session, session.begin():
        await session.execute(
            update(Version).where(Version.id == UUID(str(version_id))).values(security_state="blocked")
        )
    assert (await service.get_app(identity(GRANTEE), app["id"]))["can_download_live"] is False
