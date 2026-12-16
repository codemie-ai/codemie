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


"""Versions a workspace send began are tagged in the hosted ledger and found again by the send's reference."""

from uuid import uuid4

import pytest

from codemie.core.hosted_applications.errors import HostedApplicationError
from codemie.rest_api.models.hosted_application_requests import AppCreate, VersionCreate
from codemie.rest_api.models.user_management import UserDB
from tests.codemie.service.hosted_applications.storage_fakes import FakeS3, object_adapter

SHA_A = "a" * 64
SHA_B = "b" * 64


@pytest.fixture
def service(catalog):
    service, repo, _ = catalog
    service.storage = object_adapter(FakeS3(), "aws")
    return service, repo


async def create(service, owner):
    return await service.create_app(owner, AppCreate(name="Page", description="A page", project="demo"), str(uuid4()))


async def begin(service, owner, app_id, sha, *, ref=None, key=None):
    app = await service.get_app(owner, app_id)
    return await service.begin_version(
        owner,
        app_id,
        VersionCreate(filename="p.html", artifact_kind="html", byte_size=10, sha256=sha),
        app["etag"],
        key or str(uuid4()),
        send_ref=ref,
    )


@pytest.mark.asyncio
async def test_tagged_versions_come_back_newest_first_with_their_checksums(service, identity):
    service, _ = service
    owner = identity()
    app = await create(service, owner)
    first = await begin(service, owner, app["id"], SHA_A, ref="ref-1")
    second = await begin(service, owner, app["id"], SHA_B, ref="ref-1")
    assert await service.send_versions(owner, app["id"], "ref-1") == [
        {"version_id": second["version_id"], "sha256": SHA_B},
        {"version_id": first["version_id"], "sha256": SHA_A},
    ]


@pytest.mark.asyncio
async def test_other_sends_and_browser_uploads_are_not_returned(service, identity):
    service, _ = service
    owner = identity()
    app = await create(service, owner)
    await begin(service, owner, app["id"], SHA_A, ref="ref-1")
    await begin(service, owner, app["id"], SHA_A, ref="ref-2")
    await begin(service, owner, app["id"], SHA_A)
    assert [row["sha256"] for row in await service.send_versions(owner, app["id"], "ref-1")] == [SHA_A]
    assert await service.send_versions(owner, app["id"], "ref-unknown") == []


@pytest.mark.asyncio
async def test_versions_of_another_app_are_not_returned(service, identity):
    service, _ = service
    owner = identity()
    first, second = await create(service, owner), await create(service, owner)
    await begin(service, owner, first["id"], SHA_A, ref="ref-1")
    assert await service.send_versions(owner, second["id"], "ref-1") == []


@pytest.mark.asyncio
async def test_the_tag_does_not_change_how_a_begin_replays(service, identity):
    service, _ = service
    owner = identity()
    app = await create(service, owner)
    key = str(uuid4())
    app_view = await service.get_app(owner, app["id"])
    request = VersionCreate(filename="p.html", artifact_kind="html", byte_size=10, sha256=SHA_A)
    first = await service.begin_version(owner, app["id"], request, app_view["etag"], key, send_ref="ref-1")
    again = await service.begin_version(owner, app["id"], request, app_view["etag"], key)
    assert first == again
    assert len(await service.send_versions(owner, app["id"], "ref-1")) == 1


@pytest.mark.asyncio
async def test_someone_who_does_not_manage_the_app_gets_the_not_found_of_the_upload(service, identity):
    service, _ = service
    owner = identity()
    app = await create(service, owner)
    with pytest.raises(HostedApplicationError) as error:
        await service.send_versions(identity("viewer"), app["id"], "ref-1")
    assert (error.value.status, error.value.code) == (404, "NOT_FOUND")


@pytest.mark.asyncio
async def test_a_manager_sees_only_the_versions_of_their_own_sends(service, identity):
    service, repo = service
    owner = identity()
    app = await create(service, owner)
    async with repo.sessions() as session, session.begin():
        await session.execute(UserDB.__table__.update().where(UserDB.id == "viewer").values(is_admin=True))
    manager = identity("viewer")
    await begin(service, owner, app["id"], SHA_A, ref="ref-1")
    mine = await begin(service, manager, app["id"], SHA_B, ref="ref-1")
    assert await service.send_versions(manager, app["id"], "ref-1") == [
        {"version_id": mine["version_id"], "sha256": SHA_B}
    ]
