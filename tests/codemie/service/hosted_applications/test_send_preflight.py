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


"""The workspace send's preflight refuses certain failures before any file is read, and changes nothing."""

from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select, update

from codemie.core.hosted_applications.errors import HostedApplicationError
from codemie.rest_api.models.hosted_application import HostedApplicationUserState
from codemie.rest_api.models.hosted_application_requests import AppCreate, VersionCreate
from codemie.rest_api.models.user_management import UserDB
from codemie.service.hosted_applications import catalog as catalog_module
from codemie.service.hosted_applications.uploads import MAX_OPEN_UPLOADS, REPORT_HEADROOM, ZIP_EXPANSION_BYTES
from tests.codemie.service.hosted_applications.storage_fakes import FakeS3, object_adapter

MIB = 1024 * 1024
ZIP_MINIMUM = 1 + ZIP_EXPANSION_BYTES + REPORT_HEADROOM


async def create(service, context, name="Page"):
    return await service.create_app(context, AppCreate(name=name, description="A page", project="demo"), str(uuid4()))


async def begin(service, context, app_id):
    app = await service.get_app(context, app_id)
    return await service.begin_version(
        context,
        app_id,
        VersionCreate(filename="p.html", artifact_kind="html", byte_size=10),
        app["etag"],
        str(uuid4()),
    )


async def leave_free(repo, free, principal="owner"):
    async with repo.sessions() as session, session.begin():
        await session.execute(
            update(HostedApplicationUserState)
            .where(HostedApplicationUserState.principal_id == principal)
            .values(stored_bytes=HostedApplicationUserState.byte_limit - free)
        )


async def make_platform_admin(repo, principal):
    async with repo.sessions() as session, session.begin():
        await session.execute(UserDB.__table__.update().where(UserDB.id == principal).values(is_admin=True))


async def quota_row(repo):
    async with repo.sessions() as session:
        row = (
            await session.execute(
                select(HostedApplicationUserState).where(HostedApplicationUserState.principal_id == "owner")
            )
        ).scalar_one()
        return row.stored_bytes, row.reserved_bytes


@pytest_asyncio.fixture
async def send(catalog, identity):
    service, repo, _ = catalog
    service.storage = object_adapter(FakeS3(), "aws")
    owner = identity()

    async def preflight(*, app_id=None, artifact_kind="html", min_bytes=None, actor=None):
        await service.send_preflight(actor or owner, app_id=app_id, artifact_kind=artifact_kind, min_bytes=min_bytes)

    await preflight()  # creates the owner's quota row, which the tests then charge
    return service, repo, owner, preflight


@pytest.mark.asyncio
async def test_a_fresh_account_passes_for_every_artifact(send):
    service, _, owner, preflight = send
    await preflight(artifact_kind="html", min_bytes=3 * MIB)
    await preflight(artifact_kind="html")
    await preflight(artifact_kind="zip")
    app = await create(service, owner)
    await preflight(app_id=app["id"], artifact_kind="zip")


@pytest.mark.asyncio
async def test_a_full_quota_refuses_every_artifact_with_the_upload_message(send):
    service, repo, owner, preflight = send
    await leave_free(repo, 0)
    for kind, size in (("html", 5), ("html", None), ("zip", None)):
        with pytest.raises(HostedApplicationError) as error:
            await preflight(artifact_kind=kind, min_bytes=size)
        assert (error.value.status, error.value.code, error.value.message) == (
            409,
            "QUOTA_EXCEEDED",
            "Not enough application storage is available",
        )
    app = await create(service, owner)
    with pytest.raises(HostedApplicationError) as upload:
        await begin(service, owner, app["id"])
    assert (upload.value.code, upload.value.message) == (error.value.code, error.value.message)


@pytest.mark.asyncio
async def test_a_zip_needs_the_expansion_headroom_a_single_page_does_not(send):
    _, repo, _, preflight = send
    await leave_free(repo, ZIP_MINIMUM - 1)
    with pytest.raises(HostedApplicationError) as error:
        await preflight(artifact_kind="zip")
    assert error.value.code == "QUOTA_EXCEEDED"
    await preflight(artifact_kind="html", min_bytes=1 * MIB)
    await leave_free(repo, ZIP_MINIMUM)
    await preflight(artifact_kind="zip")


@pytest.mark.asyncio
async def test_a_known_page_size_is_charged_twice_plus_the_report_headroom(send):
    _, repo, _, preflight = send
    size = 4 * MIB
    needed = 2 * size + REPORT_HEADROOM
    await leave_free(repo, needed - 1)
    with pytest.raises(HostedApplicationError) as error:
        await preflight(artifact_kind="html", min_bytes=size)
    assert error.value.code == "QUOTA_EXCEEDED"
    await leave_free(repo, needed)
    await preflight(artifact_kind="html", min_bytes=size)


@pytest.mark.asyncio
async def test_the_application_cap_stops_a_new_app_but_not_a_new_version(send, monkeypatch):
    service, _, owner, preflight = send
    monkeypatch.setattr(catalog_module, "MAX_APPLICATIONS_PER_OWNER", 1)
    app = await create(service, owner)
    with pytest.raises(HostedApplicationError) as error:
        await preflight()
    assert (error.value.status, error.value.code) == (409, "APPLICATION_LIMIT")
    with pytest.raises(HostedApplicationError) as create_error:
        await create(service, owner, name="Second")
    assert create_error.value.message == error.value.message
    await preflight(app_id=app["id"])


@pytest.mark.asyncio
async def test_open_uploads_at_the_cap_stop_both_targets(send):
    service, _, owner, preflight = send
    app = await create(service, owner)
    for _ in range(MAX_OPEN_UPLOADS):
        await begin(service, owner, app["id"])
    for target in (None, app["id"]):
        with pytest.raises(HostedApplicationError) as error:
            await preflight(app_id=target)
        assert (error.value.status, error.value.code) == (409, "UPLOAD_CONCURRENCY_LIMIT")
    with pytest.raises(HostedApplicationError) as upload:
        await begin(service, owner, app["id"])
    assert upload.value.message == error.value.message


@pytest.mark.asyncio
async def test_the_preflight_reserves_nothing(send):
    service, repo, owner, preflight = send
    app = await create(service, owner)
    before = await quota_row(repo)
    await preflight(artifact_kind="zip")
    await preflight(app_id=app["id"], artifact_kind="html", min_bytes=MIB)
    assert await quota_row(repo) == before


@pytest.mark.asyncio
async def test_a_manager_is_checked_against_the_quota_of_the_apps_creator(send, identity):
    service, repo, owner, preflight = send
    app = await create(service, owner)
    manager = identity("viewer")
    await make_platform_admin(repo, "viewer")
    await preflight(actor=manager)  # creates the manager's own quota row
    await leave_free(repo, 0, principal="viewer")
    await preflight(app_id=app["id"], artifact_kind="zip", actor=manager)
    with pytest.raises(HostedApplicationError) as error:
        await preflight(actor=manager)  # a new app is charged to its creator, here the manager
    assert error.value.code == "QUOTA_EXCEEDED"


@pytest.mark.asyncio
async def test_a_manager_with_room_is_refused_when_the_creator_has_none(send, identity):
    service, repo, owner, preflight = send
    app = await create(service, owner)
    manager = identity("viewer")
    await make_platform_admin(repo, "viewer")
    await leave_free(repo, 0)
    await preflight(actor=manager)
    with pytest.raises(HostedApplicationError) as error:
        await preflight(app_id=app["id"], actor=manager)
    assert error.value.code == "QUOTA_EXCEEDED"
    with pytest.raises(HostedApplicationError) as upload:
        await begin(service, manager, app["id"])
    assert (upload.value.code, upload.value.message) == (error.value.code, error.value.message)


@pytest.mark.asyncio
async def test_the_creators_open_uploads_count_for_a_manager(send, identity):
    service, repo, owner, preflight = send
    app = await create(service, owner)
    for _ in range(MAX_OPEN_UPLOADS):
        await begin(service, owner, app["id"])
    manager = identity("viewer")
    await make_platform_admin(repo, "viewer")
    with pytest.raises(HostedApplicationError) as error:
        await preflight(app_id=app["id"], actor=manager)
    assert error.value.code == "UPLOAD_CONCURRENCY_LIMIT"
    await preflight(actor=manager)


@pytest.mark.asyncio
async def test_someone_who_does_not_manage_the_app_gets_the_not_found_of_the_upload(send, identity):
    service, _, owner, preflight = send
    app = await create(service, owner)
    with pytest.raises(HostedApplicationError) as error:
        await preflight(app_id=app["id"], actor=identity("viewer"))
    assert (error.value.status, error.value.code) == (404, "NOT_FOUND")


@pytest.mark.asyncio
async def test_an_app_at_the_version_cap_is_refused_before_any_read_with_the_upload_message(send, monkeypatch):
    from codemie.service.hosted_applications import uploads as uploads_module

    service, _, owner, preflight = send
    app = await create(service, owner)
    await begin(service, owner, app["id"])
    monkeypatch.setattr(uploads_module, "MAX_RETAINED_VERSIONS", 1)
    monkeypatch.setattr(catalog_module, "MAX_RETAINED_VERSIONS", 1)
    with pytest.raises(HostedApplicationError) as error:
        await preflight(app_id=app["id"])
    assert (error.value.status, error.value.code) == (409, "VERSION_LIMIT")
    with pytest.raises(HostedApplicationError) as upload:
        await begin(service, owner, app["id"])
    assert upload.value.message == error.value.message
    await preflight()  # a new app has no versions yet


@pytest.mark.asyncio
async def test_a_zip_lower_bound_counts_its_headers_in_the_smallest_reservation(send):
    _, repo, _, preflight = send
    entries = 1 + 76 * 40 + 22  # a ZIP of 40 named entries is at least this big
    await leave_free(repo, ZIP_MINIMUM + entries - 2)
    with pytest.raises(HostedApplicationError) as error:
        await preflight(artifact_kind="zip", min_bytes=entries)
    assert error.value.code == "QUOTA_EXCEEDED"
    await leave_free(repo, ZIP_EXPANSION_BYTES + REPORT_HEADROOM + entries)
    await preflight(artifact_kind="zip", min_bytes=entries)
