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

"""Original-upload download: eligibility, the service method and the header builder."""

from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from codemie.core.content_disposition import safe_disposition
from codemie.core.hosted_applications.errors import RETRY_DEFAULT, HostedApplicationError
from codemie.hosted_apps_gateway.admission import ContentCapacity, ContentLimits
from codemie.rest_api.models.hosted_application_requests import (
    AppCreate,
    UploadComplete,
    VersionCreate,
    VersionSelection,
)
from codemie.service.hosted_applications.downloads import (
    _stored_size,
    download_eligible,
    stored_original,
)

DIGEST = b"d" * 32


def version(**changes):
    values = {
        "validation_state": "accepted",
        "security_state": "clear",
        "upload_state": "completed",
        "artifact_digest": DIGEST,
        "expected_bytes": 10,
    }
    return SimpleNamespace(**(values | changes))


def attempt(**changes):
    values = {"kind": "upload", "state": "stored", "receipt_digest": DIGEST, "confirmed_bytes": 10}
    return SimpleNamespace(**(values | changes))


def test_stored_original_true_for_accepted_clear_completed_stored_source():
    assert stored_original(version(), attempt()) is True


@pytest.mark.parametrize(
    "state", ["rejected", "failed", "canceled", "uploading", "queued", "validating", "awaiting_configuration"]
)
def test_stored_original_false_for_unaccepted_validation_state(state):
    assert stored_original(version(validation_state=state), attempt()) is False


@pytest.mark.parametrize(
    "changed_version, changed_attempt",
    [
        ({"security_state": "blocked"}, {}),
        ({"upload_state": "stored"}, {}),
        ({}, {"state": "planned"}),
        ({}, {"receipt_digest": b"x" * 32}),
        ({}, {"receipt_digest": None}),
        ({}, {"confirmed_bytes": 9}),
        ({}, {"kind": "validation"}),
    ],
)
def test_stored_original_false_for_each_broken_condition(changed_version, changed_attempt):
    assert stored_original(version(**changed_version), attempt(**changed_attempt)) is False


def test_stored_original_false_without_attempt():
    assert stored_original(version(), None) is False


class Volume:
    provider = "local"

    def __init__(self, owns=True, provider="local"):
        self.owns, self.provider = owns, provider

    def owns_namespace(self, namespace):
        return self.owns


def test_download_eligible_requires_the_current_storage_volume():
    held = attempt(provider="local", namespace="n")
    assert download_eligible(version(), held, Volume()) is True
    assert download_eligible(version(), held, Volume(owns=False)) is False
    assert download_eligible(version(), held, Volume(provider="aws")) is False
    assert download_eligible(version(), held, None) is False
    assert download_eligible(version(), None, Volume()) is False


def test_stored_size_reads_the_size_of_object_and_file_fingerprints():
    assert _stored_size(("k", 10, datetime.now())) == 10
    assert _stored_size((1, 2, 10, 0, 0)) == 10


async def upload_version(processing, owner, app, body, filename="visual.html"):
    """Upload and validate ``body`` as an HTML version of ``app``; returns the app as it stands and the version id."""
    service, _, _, worker, _ = processing
    current = await service.get_app(owner, app["id"])
    staged = await service.begin_version(
        owner,
        app["id"],
        VersionCreate(filename=filename, artifact_kind="html", byte_size=len(body)),
        current["etag"],
        str(uuid4()),
    )

    async def stream():
        yield body

    receipt = await service.transfer(owner, app["id"], staged["version_id"], 1, staged["upload_etag"], stream())
    await service.complete_version(
        owner,
        app["id"],
        staged["version_id"],
        UploadComplete(upload_id=staged["upload_id"], generation=1, sha256=receipt["sha256"]),
        receipt["version_etag"],
        str(uuid4()),
    )
    assert await worker.run_one()
    return await service.get_app(owner, app["id"]), staged["version_id"]


async def accepted_upload(processing, identity, body=b"<html><h1>original</h1></html>", filename="visual.html"):
    """Upload and validate ``body`` as an HTML version; returns the service, owner, app and the version id."""
    service = processing[0]
    owner = identity()
    app = await service.create_app(owner, AppCreate(name="Download app", description="d", project="demo"), str(uuid4()))
    shown, version_id = await upload_version(processing, owner, app, body, filename)
    return service, owner, shown, version_id


@pytest.mark.asyncio
async def test_can_download_in_get_and_list_versions(processing, identity):
    service, owner, app, version_id = await accepted_upload(processing, identity)
    shown = await service.get_version(owner, app["id"], version_id)
    listed = (await service.list_versions(owner, app["id"], limit=10, cursor=None))["items"]
    assert shown["can_download"] is True and shown["can_preview"] is True
    assert [item["can_download"] for item in listed] == [True]


@pytest.mark.asyncio
async def test_can_download_stays_true_when_the_validation_policy_no_longer_permits_it(processing, identity):
    from sqlalchemy import update

    from codemie.rest_api.models.hosted_application import HostedApplicationJobs as Job

    service, owner, app, version_id = await accepted_upload(processing, identity)
    async with processing[1].sessions() as session, session.begin():
        await session.execute(
            update(Job).where(Job.version_id == UUID(str(version_id))).values(policy_definition_digest=b"x" * 32)
        )
    shown = await service.get_version(owner, app["id"], version_id)
    assert shown["can_download"] is True and shown["can_preview"] is False


@pytest.mark.asyncio
async def test_every_previewable_version_is_downloadable(processing, identity):
    service, owner, app, version_id = await accepted_upload(processing, identity)
    async with service.repository.transaction(*owner) as tx:
        record = await service._eligible_version(tx, await tx.managed_app(app["id"], owner.user), UUID(str(version_id)))
        source = await service._attempt(tx, record)
        assert record is not None and download_eligible(record, source, service.storage)


@pytest.mark.parametrize(
    "name", ['a"b.html', "a\r\nSet-Cookie: x.html", "../etc/pass.zip", "naïve ünï.zip", "x" * 251 + ".zip", '\r\n"', ""]
)
def test_download_disposition_is_a_safe_attachment(name):
    header = safe_disposition(name)
    header.encode("latin-1")
    assert header.startswith("attachment")
    assert "\r" not in header and "\n" not in header


def test_download_disposition_percent_encodes_the_utf8_name():
    assert safe_disposition("naïve.zip").endswith("filename*=UTF-8''na%C3%AFve.zip")


async def _drain(body):
    return b"".join([part async for part in body])


async def opened(service, owner, app, version_id):
    result = await service.open_original(owner, app["id"], version_id)
    return result, await _drain(result.body)


@pytest.mark.asyncio
async def test_open_original_named_and_live(processing, identity):
    body = b"<html><h1>original</h1></html>"
    service, owner, app, version_id = await accepted_upload(processing, identity, body)
    named, data = await opened(service, owner, app, UUID(str(version_id)))
    assert data == body and named.size == len(body) and named.kind == "html" and named.filename == "visual.html"
    await service.activate_version(
        owner, app["id"], VersionSelection(version_id=UUID(str(version_id))), app["etag"], str(uuid4())
    )
    live, data = await opened(service, owner, app, None)
    assert data == body and live.size == len(body)


@pytest.mark.asyncio
async def test_open_original_refusals(processing, identity):
    service, owner, app, version_id = await accepted_upload(processing, identity)
    version_id = UUID(str(version_id))
    with pytest.raises(HostedApplicationError) as reader:
        await service.open_original(identity("viewer"), app["id"], version_id)
    with pytest.raises(HostedApplicationError) as unknown:
        await service.open_original(owner, app["id"], uuid4())
    with pytest.raises(HostedApplicationError) as no_live:
        await service.open_original(owner, app["id"], None)
    assert [e.value.code for e in (reader, unknown, no_live)] == ["NOT_FOUND", "NOT_FOUND", "NO_LIVE_VERSION"]
    assert [e.value.status for e in (reader, unknown, no_live)] == [404] * 3


@pytest.mark.asyncio
async def test_open_original_refuses_ineligible_and_no_longer_eligible_live_version(processing, identity):
    from sqlalchemy import update

    from codemie.rest_api.models.hosted_application import HostedApplicationVersions as Version

    service, owner, app, version_id = await accepted_upload(processing, identity)
    version_id = UUID(str(version_id))
    await service.activate_version(owner, app["id"], VersionSelection(version_id=version_id), app["etag"], str(uuid4()))
    async with processing[1].sessions() as session, session.begin():
        await session.execute(update(Version).where(Version.id == version_id).values(security_state="blocked"))
    for target in (version_id, None):
        with pytest.raises(HostedApplicationError) as refused:
            await service.open_original(owner, app["id"], target)
        assert (refused.value.code, refused.value.status) == ("VERSION_NOT_DOWNLOADABLE", 404)


@pytest.mark.asyncio
async def test_open_original_refuses_a_purging_app(processing, identity):
    service, owner, app, version_id = await accepted_upload(processing, identity)
    await service.delete(owner, app["id"], app["etag"], str(uuid4()))
    with pytest.raises(HostedApplicationError) as refused:
        await service.open_original(owner, app["id"], UUID(str(version_id)))
    assert refused.value.code == "NOT_FOUND"


@pytest.mark.asyncio
async def test_open_original_503_on_another_storage_volume(processing, identity, monkeypatch):
    service, owner, app, version_id = await accepted_upload(processing, identity)
    monkeypatch.setattr(type(service.storage), "owns_namespace", lambda self, namespace: False, raising=False)
    with pytest.raises(HostedApplicationError) as refused:
        await service.open_original(owner, app["id"], UUID(str(version_id)))
    assert (refused.value.code, refused.value.status) == ("STORAGE_UNAVAILABLE", 503)
    assert refused.value.retry_after is None


@pytest.mark.asyncio
async def test_open_original_503_without_retry_when_the_object_is_resized_or_missing(processing, identity):
    service, owner, app, version_id = await accepted_upload(processing, identity)
    original = next(p for p in service.storage.base.rglob("original") if p.is_file())
    original.write_bytes(original.read_bytes() + b"extra")
    with pytest.raises(HostedApplicationError) as resized:
        await service.open_original(owner, app["id"], UUID(str(version_id)))
    original.unlink()
    with pytest.raises(HostedApplicationError) as missing:
        await service.open_original(owner, app["id"], UUID(str(version_id)))
    assert [e.value.code for e in (resized, missing)] == ["CONTENT_UNAVAILABLE", "ORIGINAL_MISSING"]
    assert [e.value.status for e in (resized, missing)] == [503, 503]
    assert [e.value.retry_after for e in (resized, missing)] == [None, None]


@pytest.mark.asyncio
async def test_open_original_storage_io_failure_stays_retryable(processing, identity, monkeypatch):
    service, owner, app, version_id = await accepted_upload(processing, identity)

    async def broken(key):
        raise OSError("disk went away")

    monkeypatch.setattr(service.storage, "fingerprint", broken)
    with pytest.raises(HostedApplicationError) as refused:
        await service.open_original(owner, app["id"], UUID(str(version_id)))
    assert (refused.value.code, refused.value.status) == ("CONTENT_UNAVAILABLE", 503)
    assert refused.value.retry_after is RETRY_DEFAULT


@pytest.mark.asyncio
async def test_open_original_503_when_the_first_read_fails_and_gives_the_slot_back(processing, identity, monkeypatch):
    from codemie.service.hosted_applications import downloads

    service, owner, app, version_id = await accepted_upload(processing, identity)
    monkeypatch.setattr(downloads, "_capacity", ContentCapacity(1, 1, 0.05))
    read_range = service.storage.read_range

    async def failing(key, start, end):
        raise OSError("first window failed")
        yield b""

    monkeypatch.setattr(service.storage, "read_range", failing)
    with pytest.raises(HostedApplicationError) as refused:
        await service.open_original(owner, app["id"], UUID(str(version_id)))
    assert (refused.value.code, refused.value.status) == ("CONTENT_UNAVAILABLE", 503)
    monkeypatch.setattr(service.storage, "read_range", read_range)
    again = await service.open_original(owner, app["id"], UUID(str(version_id)))
    assert await _drain(again.body)


@pytest.mark.asyncio
async def test_open_original_allowed_on_suspended_app(processing, identity):
    from sqlalchemy import update

    from codemie.rest_api.models.hosted_application import HostedApplications as App

    body = b"<html>suspended</html>"
    service, owner, app, version_id = await accepted_upload(processing, identity, body)
    async with processing[1].sessions() as session, session.begin():
        await session.execute(update(App).where(App.id == UUID(str(app["id"]))).values(security_state="suspended"))
    _, data = await opened(service, owner, app, UUID(str(version_id)))
    assert data == body


@pytest.mark.asyncio
async def test_open_original_releases_transaction_before_storage(processing, identity, monkeypatch):
    service, owner, app, version_id = await accepted_upload(processing, identity)
    inside = []
    real = service.repository.transaction

    class Tracked:
        def __init__(self, context):
            self.context = context

        async def __aenter__(self):
            inside.append(True)
            return await self.context.__aenter__()

        async def __aexit__(self, *exc):
            try:
                return await self.context.__aexit__(*exc)
            finally:
                inside.pop()

    monkeypatch.setattr(service.repository, "transaction", lambda *a, **k: Tracked(real(*a, **k)))
    seen = []
    fingerprint = service.storage.fingerprint

    async def watched(key):
        seen.append(bool(inside))
        return await fingerprint(key)

    monkeypatch.setattr(service.storage, "fingerprint", watched)
    result = await service.open_original(owner, app["id"], UUID(str(version_id)))
    assert seen == [False]
    assert await _drain(result.body)


@pytest.mark.asyncio
async def test_concurrent_downloads_are_bounded(processing, identity, monkeypatch):
    import asyncio

    from codemie.service.hosted_applications import downloads

    service, owner, app, version_id = await accepted_upload(processing, identity)
    monkeypatch.setattr(downloads, "_capacity", ContentCapacity(2, 2, 5.0))
    reading, peak, gate = 0, 0, asyncio.Event()
    read_range = service.storage.read_range

    async def slow(key, start, end):
        nonlocal reading, peak
        reading += 1
        peak = max(peak, reading)
        try:
            await gate.wait()
            async for part in read_range(key, start, end):
                yield part
        finally:
            reading -= 1

    monkeypatch.setattr(service.storage, "read_range", slow)

    async def fetch():
        item = await service.open_original(owner, app["id"], UUID(str(version_id)))
        return await _drain(item.body)

    tasks = [asyncio.create_task(fetch()) for _ in range(3)]
    await asyncio.sleep(0.3)
    assert reading == 2
    gate.set()
    assert len({len(data) for data in await asyncio.gather(*tasks)}) == 1
    assert peak == 2


@pytest.mark.asyncio
async def test_open_original_downloads_busy_when_no_slot_frees_in_time(processing, identity, monkeypatch):
    from codemie.service.hosted_applications import downloads

    service, owner, app, version_id = await accepted_upload(processing, identity)
    monkeypatch.setattr(downloads, "_capacity", ContentCapacity(1, 1, 0.05))
    first = await service.open_original(owner, app["id"], UUID(str(version_id)))
    with pytest.raises(HostedApplicationError) as refused:
        await service.open_original(owner, app["id"], UUID(str(version_id)))
    assert (refused.value.code, refused.value.status) == ("DOWNLOADS_BUSY", 503)
    assert refused.value.retry_after is RETRY_DEFAULT
    assert await _drain(first.body)
    again = await service.open_original(owner, app["id"], UUID(str(version_id)))
    assert await _drain(again.body)


@pytest.mark.asyncio
async def test_one_user_cannot_take_every_download_slot(processing, identity, monkeypatch):
    from codemie.service.hosted_applications import downloads

    service, owner, app, version_id = await accepted_upload(processing, identity)
    monkeypatch.setattr(downloads, "_capacity", ContentCapacity(8, 2, 0.05))
    held = [await service.open_original(owner, app["id"], UUID(str(version_id))) for _ in range(2)]
    with pytest.raises(HostedApplicationError) as refused:
        await service.open_original(owner, app["id"], UUID(str(version_id)))
    assert refused.value.code == "DOWNLOADS_BUSY"
    for item in held:
        assert await _drain(item.body)


@pytest.mark.asyncio
async def test_a_stalled_download_is_stopped_at_its_deadline_and_frees_its_slot(processing, identity, monkeypatch):
    import asyncio

    from codemie.service.hosted_applications import downloads

    service, owner, app, version_id = await accepted_upload(processing, identity)
    monkeypatch.setattr(downloads, "_capacity", ContentCapacity(1, 1, 0.05))
    monkeypatch.setattr(downloads, "_LIMITS", ContentLimits(download_seconds=0.2))
    read_range = service.storage.read_range

    async def stalls(key, start, end):
        async for part in read_range(key, start, end):
            yield part[:1]
            await asyncio.sleep(5)

    monkeypatch.setattr(service.storage, "read_range", stalls)
    item = await service.open_original(owner, app["id"], UUID(str(version_id)))
    with pytest.raises(TimeoutError):
        await _drain(item.body)
    monkeypatch.setattr(service.storage, "read_range", read_range)
    assert await _drain((await service.open_original(owner, app["id"], UUID(str(version_id)))).body)


@pytest.mark.asyncio
async def test_can_download_false_when_another_storage_volume_holds_the_version(processing, identity, monkeypatch):
    service, owner, app, version_id = await accepted_upload(processing, identity)
    monkeypatch.setattr(type(service.storage), "owns_namespace", lambda self, namespace: False, raising=False)
    listed = (await service.list_versions(owner, app["id"], limit=10, cursor=None))["items"]
    assert [item["can_download"] for item in listed] == [False]


@pytest.mark.asyncio
async def test_open_original_from_object_storage_and_resized_object(processing, identity):
    from codemie.service.hosted_applications.downloads import DownloadServiceMixin
    from tests.codemie.service.hosted_applications.storage_fakes import FakeS3, object_adapter

    body = b"<html>object</html>"
    ops = FakeS3()
    storage = object_adapter(ops, "aws")
    key = "app/original"
    ops.objects[key] = (body, datetime.now(timezone.utc))

    class Service(DownloadServiceMixin):
        pass

    service = Service()
    service.storage = storage
    assert _stored_size(await storage.fingerprint(key)) == len(body)
    assert b"".join([part async for part in service._stream(key, len(body))]) == body
    ops.objects[key] = (body + b"x", datetime.now(timezone.utc))
    assert _stored_size(await storage.fingerprint(key)) != len(body)


# The tests below need no database: they exercise the storage checks, the slot stream and admission directly.


def _mixin(**storage):
    from codemie.service.hosted_applications.downloads import DownloadServiceMixin

    service = DownloadServiceMixin()
    service.storage = SimpleNamespace(**storage)
    return service


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fingerprint, code, retryable",
    [
        (lambda key: (_ for _ in ()).throw(FileNotFoundError(key)), "ORIGINAL_MISSING", False),
        (lambda key: (_ for _ in ()).throw(OSError("io")), "CONTENT_UNAVAILABLE", True),
        (lambda key: ("k", 11, datetime.now()), "CONTENT_UNAVAILABLE", False),
    ],
)
async def test_check_stored_separates_permanent_from_transient_refusals(fingerprint, code, retryable):
    async def stat(key):
        return fingerprint(key)

    with pytest.raises(HostedApplicationError) as refused:
        await _mixin(fingerprint=stat)._check_stored("k", 10)
    assert (refused.value.code, refused.value.status) == (code, 503)
    assert (refused.value.retry_after is RETRY_DEFAULT) is retryable
    assert retryable or refused.value.retry_after is None


@pytest.mark.asyncio
async def test_check_stored_accepts_the_recorded_size():
    async def stat(key):
        return ("k", 10, datetime.now())

    await _mixin(fingerprint=stat)._check_stored("k", 10)


async def _parts(*items):
    for item in items:
        if isinstance(item, Exception):
            raise item
        yield item


@pytest.mark.asyncio
async def test_slot_stream_reads_the_first_chunk_before_it_is_returned():
    from codemie.service.hosted_applications.downloads import _SlotStream

    capacity = ContentCapacity(1, 1, 0.05)
    slot = capacity.slot()
    await slot.admit()
    stream = _SlotStream(_parts(b"ab", b"cd"), slot, 5.0)
    await stream.prime()
    assert [part async for part in stream] == [b"ab", b"cd"]
    assert await capacity.slot().admit()


@pytest.mark.asyncio
async def test_slot_stream_first_read_failure_is_a_503_and_frees_the_slot():
    from codemie.service.hosted_applications.downloads import _SlotStream

    capacity = ContentCapacity(1, 1, 0.05)
    slot = capacity.slot()
    await slot.admit()
    with pytest.raises(HostedApplicationError) as refused:
        await _SlotStream(_parts(OSError("gone")), slot, 5.0).prime()
    assert (refused.value.code, refused.value.status) == ("CONTENT_UNAVAILABLE", 503)
    assert await capacity.slot().admit()


@pytest.mark.asyncio
async def test_slot_stream_later_failure_truncates_and_frees_the_slot():
    from codemie.service.hosted_applications.downloads import _SlotStream

    capacity = ContentCapacity(1, 1, 0.05)
    slot = capacity.slot()
    await slot.admit()
    stream = _SlotStream(_parts(b"ab", OSError("gone")), slot, 5.0)
    await stream.prime()
    with pytest.raises(OSError):
        [part async for part in stream]
    assert await capacity.slot().admit()


@pytest.mark.asyncio
async def test_slot_stream_stops_a_stalled_reader_at_its_deadline():
    import asyncio

    from codemie.service.hosted_applications.downloads import _SlotStream

    async def stalls():
        yield b"a"
        await asyncio.sleep(5)
        yield b"b"

    capacity = ContentCapacity(1, 1, 0.05)
    slot = capacity.slot()
    await slot.admit()
    stream = _SlotStream(stalls(), slot, 0.2)
    await stream.prime()
    with pytest.raises(TimeoutError):
        [part async for part in stream]
    assert await capacity.slot().admit()


@pytest.mark.asyncio
async def test_slot_stream_close_gives_the_slot_back_once():
    from codemie.service.hosted_applications.downloads import _SlotStream

    capacity = ContentCapacity(1, 1, 0.05)
    slot = capacity.slot()
    await slot.admit()
    stream = _SlotStream(_parts(b"ab"), slot, 5.0)
    await stream.aclose()
    await stream.aclose()
    first = capacity.slot()
    assert await first.admit()
    assert not await capacity.slot().admit()


@pytest.mark.asyncio
async def test_admit_refuses_a_full_process_and_a_users_second_extra_slot_as_downloads_busy():
    from codemie.service.hosted_applications.downloads import _admit

    capacity = ContentCapacity(8, 2, 0.05)
    held = []
    for _ in range(2):
        slot = capacity.slot()
        await _admit(slot, "user-1")
        held.append(slot)
    with pytest.raises(HostedApplicationError) as per_user:
        await _admit(capacity.slot(), "user-1")
    other = capacity.slot()
    await _admit(other, "user-2")
    small = ContentCapacity(1, 1, 0.05)
    await _admit(small.slot(), "user-1")
    with pytest.raises(HostedApplicationError) as total:
        await _admit(small.slot(), "user-2")
    assert [e.value.code for e in (per_user, total)] == ["DOWNLOADS_BUSY"] * 2
    assert [e.value.status for e in (per_user, total)] == [503, 503]
    assert [e.value.retry_after for e in (per_user, total)] == [RETRY_DEFAULT] * 2


def test_download_capacity_matches_the_agreed_limits_and_the_executor_counts_it():
    from codemie.repository.hosted_applications.object_storage import OBJECT_THREADS

    limits = ContentLimits()
    assert (limits.download_concurrency, limits.download_per_user, limits.download_queue_seconds) == (8, 2, 5.0)
    assert limits.total_concurrency + limits.download_concurrency <= OBJECT_THREADS


# ---- per-person download grant: the grantee reads the live original only ----


async def flag_download(processing, app, principal, flag=True):
    """A by-name READ grant for ``principal`` carrying the per-person download flag."""
    from codemie.core.ability import Action
    from codemie.rest_api.models.permission import Permission, PrincipalType, ResourceType

    async with processing[1].sessions() as session, session.begin():
        await session.execute(
            Permission.__table__.insert().values(
                id=str(uuid4()),
                resource_type=ResourceType.HOSTED_APPLICATION,
                resource_id=UUID(str(app["id"])),
                principal_type=PrincipalType.USER,
                principal_id=principal,
                permission_level=Action.READ,
                grant_source="name",
                can_download=flag,
            )
        )


async def live_app(processing, identity, body=b"<html>grantee</html>", filename="deck.html"):
    service, owner, app, version_id = await accepted_upload(processing, identity, body, filename)
    await service.activate_version(
        owner, app["id"], VersionSelection(version_id=UUID(str(version_id))), app["etag"], str(uuid4())
    )
    return service, owner, await service.get_app(owner, app["id"]), UUID(str(version_id))


@pytest.mark.asyncio
async def test_a_flagged_grantee_downloads_the_live_original_with_its_file_name(processing, identity):
    body = b"<html>grantee</html>"
    service, _, app, _ = await live_app(processing, identity, body, "deck.html")
    await flag_download(processing, app, "viewer")
    result, data = await opened(service, identity("viewer"), app, None)
    assert data == body and result.filename == "deck.html" and result.kind == "html"


@pytest.mark.asyncio
async def test_a_flagged_grantee_gets_the_new_live_version_after_a_version_change(processing, identity):
    service, owner, app, _ = await live_app(processing, identity, b"<html>one</html>")
    await flag_download(processing, app, "viewer")
    grantee = identity("viewer")
    assert (await opened(service, grantee, app, None))[1] == b"<html>one</html>"
    shown, second = await upload_version(processing, owner, app, b"<html>two</html>", "deck-2.html")
    await service.activate_version(
        owner, app["id"], VersionSelection(version_id=UUID(str(second))), shown["etag"], str(uuid4())
    )
    result, data = await opened(service, grantee, app, None)
    assert data == b"<html>two</html>" and result.filename == "deck-2.html"


@pytest.mark.asyncio
async def test_a_grantee_is_refused_a_named_version_even_the_live_one(processing, identity):
    service, _, app, live_id = await live_app(processing, identity)
    await flag_download(processing, app, "viewer")
    for target in (live_id, uuid4()):
        with pytest.raises(HostedApplicationError) as refused:
            await service.open_original(identity("viewer"), app["id"], target)
        assert (refused.value.code, refused.value.status) == ("NOT_FOUND", 404)


@pytest.mark.asyncio
async def test_a_grantee_without_the_flag_is_refused(processing, identity):
    service, _, app, _ = await live_app(processing, identity)
    await flag_download(processing, app, "viewer", flag=False)
    with pytest.raises(HostedApplicationError) as refused:
        await service.open_original(identity("viewer"), app["id"], None)
    assert (refused.value.code, refused.value.status) == ("NOT_FOUND", 404)


@pytest.mark.asyncio
async def test_a_grantee_is_refused_while_the_app_is_suspended(processing, identity):
    from sqlalchemy import update

    from codemie.rest_api.models.hosted_application import HostedApplications as App

    service, _, app, _ = await live_app(processing, identity)
    await flag_download(processing, app, "viewer")
    async with processing[1].sessions() as session, session.begin():
        await session.execute(update(App).where(App.id == UUID(str(app["id"]))).values(security_state="suspended"))
    with pytest.raises(HostedApplicationError) as refused:
        await service.open_original(identity("viewer"), app["id"], None)
    assert (refused.value.code, refused.value.status) == ("NOT_FOUND", 404)


@pytest.mark.asyncio
async def test_a_grantee_gets_the_same_refusals_as_a_manager_once_the_app_resolves(processing, identity):
    from sqlalchemy import update

    from codemie.rest_api.models.hosted_application import HostedApplicationVersions as Version

    service, owner, app, live_id = await live_app(processing, identity)
    await flag_download(processing, app, "viewer")
    async with processing[1].sessions() as session, session.begin():
        await session.execute(update(Version).where(Version.id == live_id).values(security_state="blocked"))
    codes = []
    for who in (owner, identity("viewer")):
        with pytest.raises(HostedApplicationError) as refused:
            await service.open_original(who, app["id"], None)
        codes.append((refused.value.code, refused.value.status))
    assert codes == [("VERSION_NOT_DOWNLOADABLE", 404)] * 2


@pytest.mark.asyncio
async def test_a_grantee_of_an_app_with_no_live_version_gets_no_live_version(processing, identity):
    service, _, app, _ = await accepted_upload(processing, identity)
    await flag_download(processing, app, "viewer")
    with pytest.raises(HostedApplicationError) as refused:
        await service.open_original(identity("viewer"), app["id"], None)
    assert (refused.value.code, refused.value.status) == ("NO_LIVE_VERSION", 404)
