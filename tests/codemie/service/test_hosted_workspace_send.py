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

"""The send orchestrator against an in-memory catalog that keeps hosted's replay and limit behavior."""

from __future__ import annotations

import hashlib
from uuid import uuid4

import pytest

from codemie.core.hosted_applications.errors import HostedApplicationError
from codemie.rest_api.models.hosted_application_requests import AppCreate, VersionCreate
from codemie.service.hosted_applications.workspace_send import (
    MAX_ATTEMPTS,
    ExistingApp,
    NewApp,
    send_ref,
    send_snapshot,
    step_key,
)
from codemie.service.workspace_send.snapshot import WorkspaceSnapshot

DATA = b"<html>hi</html>"
SNAPSHOT = WorkspaceSnapshot("page.html", "html", DATA, hashlib.sha256(DATA).hexdigest(), [])
NEW = NewApp(AppCreate(name="Demo", description="A demo", project="demo"))
KEY = "send-key-0123456789"
CHANGED_DATA = b"<html>edited</html>"
CHANGED = WorkspaceSnapshot("page.html", "html", CHANGED_DATA, hashlib.sha256(CHANGED_DATA).hexdigest(), [])


async def seed(catalog, app, *, attempt, data=DATA, state="receiving", ref=None, validation_state=None):
    """A version an earlier try of the send left behind, tagged with the send's reference."""
    current = await catalog.get_app(None, app["id"])
    started = await catalog.begin_version(
        None,
        app["id"],
        VersionCreate(
            filename="page.html", artifact_kind="html", byte_size=len(data), sha256=hashlib.sha256(data).hexdigest()
        ),
        current["etag"],
        step_key(KEY, f"begin:{hashlib.sha256(data).hexdigest()}:{attempt}"),
        send_ref=ref or send_ref(KEY),
    )
    version = catalog.versions[started["version_id"]]
    version["upload_state"] = state
    if validation_state:
        version["validation_state"] = validation_state
    return started["version_id"]


class FakeCatalog:
    """Replays by (action, key, payload) as the real catalog does; records every cancel and delete."""

    def __init__(self, *, open_uploads=0, apps=0, managers=True, fail_transfer=False, fail_delete=False):
        self.apps: dict[str, dict] = {}
        self.versions: dict[str, dict] = {}
        self.recorded: dict[tuple, object] = {}
        self.open_uploads, self.app_count = open_uploads, apps
        self.managers, self.fail_transfer, self.fail_delete = managers, fail_transfer, fail_delete
        self.deleted: list[str] = []
        self.canceled: list[str] = []
        self.transfers = 0
        self.send_log: list[dict] = []

    def _replay(self, action, key, payload):
        found = self.recorded.get((action, key))
        if found is None:
            return None
        if found[0] != payload:
            raise HostedApplicationError("IDEMPOTENCY_CONFLICT", "different change", 409)
        return found[1]

    def _etag(self, app):
        return f'"app:{app["id"]}:{app["revision"]}"'

    def _app_view(self, app):
        return {"id": app["id"], "name": app["name"], "etag": self._etag(app), "active_version_id": app["live"]}

    async def create_app(self, identity, request, key):
        payload = request.model_dump(mode="json")
        replay = self._replay("create", key, payload)
        if replay:
            return replay
        if self.app_count >= 500:
            raise HostedApplicationError("APPLICATION_LIMIT", "limit", 409)
        app = {"id": str(uuid4()), "name": request.name, "revision": 1, "live": None}
        self.apps[app["id"]] = app
        view = self._app_view(app)
        self.recorded[("create", key)] = (payload, view)
        return view

    async def get_app(self, identity, app_id, *, states=("active",)):
        app = self.apps.get(str(app_id))
        if app is None or not self.managers:
            raise HostedApplicationError("NOT_FOUND", "Application not found", 404)
        return self._app_view(app)

    async def begin_version(self, identity, app_id, request, if_match, key, *, send_ref=None):
        app = self.apps.get(str(app_id))
        if app is None or not self.managers:
            raise HostedApplicationError("NOT_FOUND", "Application not found", 404)
        payload = {"request": request.model_dump(mode="json"), "if_match": if_match}
        replay = self._replay("begin", key, payload)
        if replay:
            return replay
        if if_match != self._etag(app):
            raise HostedApplicationError("PRECONDITION_FAILED", "stale", 412)
        open_now = self.open_uploads + sum(v["validation_state"] == "uploading" for v in self.versions.values())
        if open_now >= 4:
            raise HostedApplicationError("UPLOAD_CONCURRENCY_LIMIT", "limit", 409)
        version = {
            "id": str(uuid4()),
            "app": app["id"],
            "validation_state": "uploading",
            "upload_state": "created",
            "revision": 1,
            "upload_id": str(uuid4()),
            "sha256": None,
            "bytes": b"",
        }
        self.versions[version["id"]] = version
        if send_ref:
            self.send_log.append(
                {"app": app["id"], "ref": send_ref, "version_id": version["id"], "sha256": request.sha256}
            )
        app["revision"] += 1
        result = {"version_id": version["id"], "upload_id": version["upload_id"], "generation": 1, "upload_etag": "u"}
        self.recorded[("begin", key)] = (payload, result)
        return result

    async def send_versions(self, identity, app_id, send_ref):
        if self.apps.get(str(app_id)) is None or not self.managers:
            raise HostedApplicationError("NOT_FOUND", "Application not found", 404)
        return [
            {"version_id": row["version_id"], "sha256": row["sha256"]}
            for row in reversed(self.send_log)
            if row["app"] == str(app_id) and row["ref"] == send_ref
        ]

    async def get_version(self, identity, app_id, version_id):
        version = self.versions[str(version_id)]
        return {
            "id": version["id"],
            "validation_state": version["validation_state"],
            "etag": f'"version:{version["id"]}:{version["revision"]}"',
            "upload": {"state": version["upload_state"], "sha256": version["sha256"]},
        }

    async def transfer(self, identity, app_id, version_id, generation, if_match, stream):
        self.transfers += 1
        version = self.versions[str(version_id)]
        if self.fail_transfer:
            version["upload_state"] = "receiving"
            raise HostedApplicationError("UPLOAD_TIMEOUT", "timeout", 408)
        body = b"".join([part async for part in stream])
        version.update(upload_state="stored", bytes=body, sha256=hashlib.sha256(body).hexdigest())
        return {"sha256": version["sha256"], "version_etag": "v"}

    async def complete_version(self, identity, app_id, version_id, request, if_match, key):
        version = self.versions[str(version_id)]
        replay = self._replay("complete", key, request.sha256)
        if replay:
            return replay
        version.update(validation_state="queued", upload_state="completed")
        result = {"state": "queued"}
        self.recorded[("complete", key)] = (request.sha256, result)
        return result

    async def version_action(self, identity, app_id, version_id, action, if_match, key):
        assert action == "cancel"
        self.versions[str(version_id)]["validation_state"] = "canceled"
        self.canceled.append(str(version_id))
        return {}

    async def delete(self, identity, app_id, if_match, key):
        if self.fail_delete:
            raise HostedApplicationError("STORAGE_UNAVAILABLE", "down", 503)
        self.deleted.append(str(app_id))
        self.apps.pop(str(app_id), None)
        return {}


@pytest.mark.asyncio
async def test_new_app_gets_one_version_with_the_sent_bytes_and_complete_is_queued():
    catalog = FakeCatalog()
    result = await send_snapshot(catalog, None, SNAPSHOT, NEW, KEY)
    assert result.validation_state == "queued" and result.name == "Demo"
    version = catalog.versions[result.version_id]
    assert version["bytes"] == DATA and version["validation_state"] == "queued"


@pytest.mark.asyncio
async def test_existing_app_gains_a_version_and_live_version_is_unchanged():
    catalog = FakeCatalog()
    app = await catalog.create_app(None, NEW.request, "other-create-key-123")
    catalog.apps[app["id"]]["live"] = "live-version"
    result = await send_snapshot(catalog, None, SNAPSHOT, ExistingApp(app["id"]), KEY)
    assert result.app_id == app["id"] and len(catalog.versions) == 1
    assert catalog.apps[app["id"]]["live"] == "live-version"


@pytest.mark.asyncio
async def test_non_manager_is_refused_and_nothing_is_created():
    catalog = FakeCatalog(managers=False)
    app = await catalog.create_app(None, NEW.request, "other-create-key-123")
    with pytest.raises(HostedApplicationError) as error:
        await send_snapshot(catalog, None, SNAPSHOT, ExistingApp(app["id"]), KEY)
    assert error.value.status == 404 and catalog.versions == {} and catalog.transfers == 0


@pytest.mark.asyncio
async def test_four_open_uploads_give_the_hosted_error_and_remove_the_new_app():
    catalog = FakeCatalog(open_uploads=4)
    with pytest.raises(HostedApplicationError) as error:
        await send_snapshot(catalog, None, SNAPSHOT, NEW, KEY)
    assert error.value.code == "UPLOAD_CONCURRENCY_LIMIT"
    assert catalog.apps == {} and len(catalog.deleted) == 1 and catalog.transfers == 0


@pytest.mark.asyncio
async def test_five_hundred_apps_give_the_hosted_error():
    catalog = FakeCatalog(apps=500)
    with pytest.raises(HostedApplicationError) as error:
        await send_snapshot(catalog, None, SNAPSHOT, NEW, KEY)
    assert error.value.code == "APPLICATION_LIMIT" and catalog.versions == {}


@pytest.mark.asyncio
async def test_same_key_twice_gives_one_app_and_one_version():
    catalog = FakeCatalog()
    first = await send_snapshot(catalog, None, SNAPSHOT, NEW, KEY)
    second = await send_snapshot(catalog, None, SNAPSHOT, NEW, KEY)
    assert (first.app_id, first.version_id) == (second.app_id, second.version_id)
    assert len(catalog.apps) == 1 and len(catalog.versions) == 1 and catalog.transfers == 1


@pytest.mark.asyncio
async def test_same_key_with_a_different_body_is_an_idempotency_conflict():
    catalog = FakeCatalog()
    await send_snapshot(catalog, None, SNAPSHOT, NEW, KEY)
    other = NewApp(AppCreate(name="Other", description="Another", project="demo"))
    with pytest.raises(HostedApplicationError) as error:
        await send_snapshot(catalog, None, SNAPSHOT, other, KEY)
    assert error.value.code == "IDEMPOTENCY_CONFLICT" and len(catalog.apps) == 1


@pytest.mark.asyncio
async def test_failed_transfer_cancels_the_version_and_deletes_the_new_app():
    catalog = FakeCatalog(fail_transfer=True)
    with pytest.raises(HostedApplicationError) as error:
        await send_snapshot(catalog, None, SNAPSHOT, NEW, KEY)
    assert error.value.code == "UPLOAD_TIMEOUT"
    assert len(catalog.canceled) == 1 and len(catalog.deleted) == 1 and catalog.apps == {}


@pytest.mark.asyncio
async def test_failed_delete_names_the_app():
    catalog = FakeCatalog(fail_transfer=True, fail_delete=True)
    with pytest.raises(HostedApplicationError) as error:
        await send_snapshot(catalog, None, SNAPSHOT, NEW, KEY)
    app_id = next(iter(catalog.apps))
    assert error.value.code == "SEND_CLEANUP_FAILED" and app_id in error.value.message


@pytest.mark.asyncio
async def test_failure_on_an_existing_app_cancels_the_version_and_keeps_the_app():
    catalog = FakeCatalog(fail_transfer=True)
    app = await catalog.create_app(None, NEW.request, "other-create-key-123")
    with pytest.raises(HostedApplicationError):
        await send_snapshot(catalog, None, SNAPSHOT, ExistingApp(app["id"]), KEY)
    assert len(catalog.canceled) == 1 and catalog.deleted == [] and app["id"] in catalog.apps


@pytest.mark.asyncio
async def test_retry_after_an_interrupted_send_cancels_the_stale_version_then_completes():
    catalog = FakeCatalog()
    app = await catalog.create_app(None, NEW.request, "other-create-key-123")
    # a send that died mid-transfer: the version exists and is receiving, nothing cleaned it up
    started = {"version_id": await seed(catalog, app, attempt=0)}
    result = await send_snapshot(catalog, None, SNAPSHOT, ExistingApp(app["id"]), KEY)
    assert started["version_id"] in catalog.canceled
    assert result.version_id != started["version_id"] and result.validation_state == "queued"
    assert catalog.versions[result.version_id]["bytes"] == DATA


@pytest.mark.asyncio
async def test_a_retry_of_a_finished_send_returns_it_even_when_the_bytes_changed_and_says_so():
    catalog = FakeCatalog()
    first = await send_snapshot(catalog, None, SNAPSHOT, NEW, KEY)
    second = await send_snapshot(catalog, None, CHANGED, NEW, KEY)
    assert (second.app_id, second.version_id) == (first.app_id, first.version_id)
    assert second.content_changed is True and first.content_changed is False
    assert len(catalog.apps) == 1 and len(catalog.versions) == 1 and catalog.transfers == 1
    assert catalog.versions[first.version_id]["bytes"] == DATA
    assert catalog.deleted == [] and catalog.canceled == []


@pytest.mark.asyncio
async def test_a_retry_of_a_finished_send_with_the_same_bytes_does_not_flag_a_change():
    catalog = FakeCatalog()
    first = await send_snapshot(catalog, None, SNAPSHOT, NEW, KEY)
    again = await send_snapshot(catalog, None, SNAPSHOT, NEW, KEY)
    assert again.version_id == first.version_id and again.content_changed is False and catalog.transfers == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["queued", "validating", "awaiting_configuration", "accepted"])
async def test_every_state_after_the_bytes_got_in_counts_as_a_finished_send(state):
    catalog = FakeCatalog()
    first = await send_snapshot(catalog, None, SNAPSHOT, NEW, KEY)
    catalog.versions[first.version_id]["validation_state"] = state
    second = await send_snapshot(catalog, None, CHANGED, NEW, KEY)
    assert second.version_id == first.version_id and second.validation_state == state


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["rejected", "failed"])
async def test_an_edit_after_a_rejected_or_failed_send_is_sent_as_a_new_version(state):
    catalog = FakeCatalog()
    first = await send_snapshot(catalog, None, SNAPSHOT, NEW, KEY)
    catalog.versions[first.version_id]["validation_state"] = state
    second = await send_snapshot(catalog, None, CHANGED, NEW, KEY)
    assert second.version_id != first.version_id and second.content_changed is False
    assert catalog.versions[second.version_id]["bytes"] == CHANGED_DATA and len(catalog.apps) == 1


@pytest.mark.asyncio
async def test_replay_finds_the_begin_recorded_four_revisions_ago():
    catalog = FakeCatalog()
    app = await catalog.create_app(None, NEW.request, "other-create-key-123")
    first = await send_snapshot(catalog, None, SNAPSHOT, ExistingApp(app["id"]), KEY)
    catalog.apps[app["id"]]["revision"] += 3  # edits and other sends since: four revisions past the begin's etag
    second = await send_snapshot(catalog, None, SNAPSHOT, ExistingApp(app["id"]), KEY)
    assert second.version_id == first.version_id and len(catalog.versions) == 1


@pytest.mark.asyncio
async def test_a_filename_hosted_refuses_is_a_422_and_creates_nothing():
    catalog = FakeCatalog()
    bad = WorkspaceSnapshot("x" * 300 + ".html", "html", DATA, SNAPSHOT.sha256, [])
    with pytest.raises(HostedApplicationError) as error:
        await send_snapshot(catalog, None, bad, NEW, KEY)
    assert error.value.status == 422 and catalog.apps == {} and catalog.versions == {}


@pytest.mark.asyncio
async def test_cancellation_still_cancels_the_version_and_deletes_the_new_app():
    import asyncio

    started = asyncio.Event()

    class Hanging(FakeCatalog):
        async def transfer(self, identity, app_id, version_id, generation, if_match, stream):
            started.set()
            await asyncio.sleep(3600)

    catalog = Hanging()
    task = asyncio.ensure_future(send_snapshot(catalog, None, SNAPSHOT, NEW, KEY))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)
    assert len(catalog.canceled) == 1 and len(catalog.deleted) == 1 and catalog.apps == {}


@pytest.mark.asyncio
async def test_a_retry_after_an_interruption_and_an_edit_cancels_the_stale_version_by_its_recorded_id():
    catalog = FakeCatalog()
    app = await catalog.create_app(None, NEW.request, "other-create-key-123")
    stale = await seed(catalog, app, attempt=0, data=DATA)
    result = await send_snapshot(catalog, None, CHANGED, ExistingApp(app["id"]), KEY)
    assert catalog.canceled == [stale]
    assert result.version_id != stale and catalog.versions[result.version_id]["bytes"] == CHANGED_DATA
    assert catalog.versions[result.version_id]["validation_state"] == "queued"


@pytest.mark.asyncio
async def test_interruptions_in_a_row_do_not_stick_the_key():
    catalog = FakeCatalog()
    app = await catalog.create_app(None, NEW.request, "other-create-key-123")
    old = [await seed(catalog, app, attempt=n, validation_state="canceled") for n in range(2)]
    result = await send_snapshot(catalog, None, SNAPSHOT, ExistingApp(app["id"]), KEY)
    assert result.version_id not in old and result.validation_state == "queued"
    assert catalog.versions[result.version_id]["bytes"] == DATA


@pytest.mark.asyncio
async def test_too_many_cancelled_tries_stop_with_a_clear_error_and_leave_the_app():
    catalog = FakeCatalog()
    app = await catalog.create_app(None, NEW.request, "other-create-key-123")
    for n in range(MAX_ATTEMPTS):
        await seed(catalog, app, attempt=n, validation_state="canceled")
    with pytest.raises(HostedApplicationError) as error:
        await send_snapshot(catalog, None, SNAPSHOT, ExistingApp(app["id"]), KEY)
    assert error.value.code == "SEND_RECOVERY_EXHAUSTED"
    assert catalog.deleted == [] and app["id"] in catalog.apps and catalog.transfers == 0


@pytest.mark.asyncio
async def test_an_unfinished_version_of_another_send_is_left_alone():
    catalog = FakeCatalog()
    app = await catalog.create_app(None, NEW.request, "other-create-key-123")
    other = await seed(catalog, app, attempt=0, data=DATA, ref=send_ref("some-other-send-key"))
    await send_snapshot(catalog, None, CHANGED, ExistingApp(app["id"]), KEY)
    assert catalog.canceled == [] and catalog.versions[other]["validation_state"] == "uploading"


@pytest.mark.asyncio
async def test_a_version_begun_without_the_send_tag_is_left_alone():
    catalog = FakeCatalog()
    app = await catalog.create_app(None, NEW.request, "other-create-key-123")
    current = await catalog.get_app(None, app["id"])
    browser = await catalog.begin_version(
        None,
        app["id"],
        VersionCreate(filename="page.html", artifact_kind="html", byte_size=3, sha256="0" * 64),
        current["etag"],
        "browser-upload-key-0123",
    )
    await send_snapshot(catalog, None, SNAPSHOT, ExistingApp(app["id"]), KEY)
    assert catalog.versions[browser["version_id"]]["validation_state"] == "uploading"


@pytest.mark.asyncio
async def test_the_tag_does_not_contain_the_send_key():
    assert KEY not in send_ref(KEY) and send_ref(KEY) == send_ref(KEY) and send_ref(KEY) != send_ref(KEY + "x")


@pytest.mark.asyncio
async def test_a_send_that_loses_the_upload_to_a_running_one_cleans_nothing_up():
    class Busy(FakeCatalog):
        async def transfer(self, identity, app_id, version_id, generation, if_match, stream):
            raise HostedApplicationError("UPLOAD_IN_PROGRESS", "already started", 409)

    catalog = Busy()
    with pytest.raises(HostedApplicationError) as error:
        await send_snapshot(catalog, None, SNAPSHOT, NEW, KEY)
    assert error.value.code == "SEND_IN_PROGRESS"
    assert catalog.canceled == [] and catalog.deleted == [] and len(catalog.apps) == 1


@pytest.mark.asyncio
async def test_a_send_that_loses_the_upload_to_a_finished_one_returns_its_result():
    class Finished(FakeCatalog):
        async def transfer(self, identity, app_id, version_id, generation, if_match, stream):
            self.versions[str(version_id)].update(validation_state="queued", upload_state="completed")
            raise HostedApplicationError("UPLOAD_IMMUTABLE", "already stored", 409)

    catalog = Finished()
    result = await send_snapshot(catalog, None, SNAPSHOT, NEW, KEY)
    assert result.validation_state == "queued"
    assert catalog.canceled == [] and catalog.deleted == [] and len(catalog.apps) == 1


@pytest.mark.asyncio
async def test_a_lost_upload_whose_version_was_cancelled_is_a_failure_and_removes_the_new_app():
    class Canceled(FakeCatalog):
        async def transfer(self, identity, app_id, version_id, generation, if_match, stream):
            self.versions[str(version_id)]["validation_state"] = "canceled"
            raise HostedApplicationError("UPLOAD_IN_PROGRESS", "already started", 409)

    catalog = Canceled()
    with pytest.raises(HostedApplicationError) as error:
        await send_snapshot(catalog, None, SNAPSHOT, NEW, KEY)
    assert error.value.code == "UPLOAD_IN_PROGRESS" and len(catalog.deleted) == 1 and catalog.apps == {}


@pytest.mark.asyncio
async def test_a_lookup_failure_right_after_create_names_the_new_app():
    class NoLookup(FakeCatalog):
        calls = 0

        async def get_app(self, identity, app_id, *, states=("active",)):
            NoLookup.calls += 1
            raise RuntimeError("database down")

    catalog = NoLookup()
    with pytest.raises(HostedApplicationError) as error:
        await send_snapshot(catalog, None, SNAPSHOT, NEW, KEY)
    app_id = next(iter(catalog.apps))
    assert error.value.code == "SEND_CLEANUP_FAILED" and app_id in error.value.message


async def _app_an_earlier_attempt_created(catalog):
    """The app of a send whose server stopped after it began a version: it is past its first revision."""
    app = await catalog.create_app(None, NEW.request, step_key(KEY, "app"))
    await seed(catalog, app, attempt=0)
    return app


@pytest.mark.asyncio
async def test_a_failed_retry_names_the_app_an_earlier_attempt_created_and_does_not_delete_it():
    catalog = FakeCatalog(fail_transfer=True)
    app = await _app_an_earlier_attempt_created(catalog)
    with pytest.raises(HostedApplicationError) as error:
        await send_snapshot(catalog, None, SNAPSHOT, NEW, KEY)
    assert error.value.code == "UPLOAD_TIMEOUT" and error.value.status == 408
    assert app["id"] in error.value.message and "earlier attempt" in error.value.message
    assert catalog.deleted == [] and app["id"] in catalog.apps
    assert all(v["validation_state"] == "canceled" for v in catalog.versions.values())


@pytest.mark.asyncio
async def test_an_app_this_send_created_just_now_is_removed_not_named():
    catalog = FakeCatalog(fail_transfer=True)
    with pytest.raises(HostedApplicationError) as error:
        await send_snapshot(catalog, None, SNAPSHOT, NEW, KEY)
    assert "earlier attempt" not in error.value.message and catalog.apps == {}


@pytest.mark.asyncio
async def test_a_retry_that_succeeds_on_the_replayed_app_says_nothing_about_it():
    catalog = FakeCatalog()
    app = await _app_an_earlier_attempt_created(catalog)
    result = await send_snapshot(catalog, None, SNAPSHOT, NEW, KEY)
    assert result.app_id == app["id"] and result.validation_state == "queued"


@pytest.mark.asyncio
async def test_an_error_that_is_not_a_hosted_error_passes_through_unchanged():
    class Broken(FakeCatalog):
        async def transfer(self, identity, app_id, version_id, generation, if_match, stream):
            raise RuntimeError("storage exploded")

    catalog = Broken()
    await _app_an_earlier_attempt_created(catalog)
    with pytest.raises(RuntimeError, match="storage exploded"):
        await send_snapshot(catalog, None, SNAPSHOT, NEW, KEY)
