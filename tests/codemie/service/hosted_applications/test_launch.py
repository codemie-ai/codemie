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

import io
import zipfile
from uuid import UUID, uuid4

import pytest

from codemie.core.hosted_applications.errors import HostedApplicationError
from codemie.rest_api.models.hosted_application_requests import AppCreate, UploadComplete, VersionCreate
from tests.codemie.service.hosted_applications.test_worker import queued


async def queued_site(service, context, files, routing_mode="static"):
    """Upload a zip of ``files`` as a new application and queue it for validation; returns ``(app, version)``."""
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name, body in files.items():
            archive.writestr(name, body)
    original = stream.getvalue()
    app = await service.create_app(context, AppCreate(name="Site", description="Sample", project="demo"), str(uuid4()))
    version = await service.begin_version(
        context,
        app["id"],
        VersionCreate(filename="site.zip", artifact_kind="zip", byte_size=len(original), routing_mode=routing_mode),
        app["etag"],
        str(uuid4()),
    )

    async def data():
        yield original

    receipt = await service.transfer(context, app["id"], version["version_id"], 1, version["upload_etag"], data())
    await service.complete_version(
        context,
        app["id"],
        version["version_id"],
        UploadComplete(upload_id=version["upload_id"], generation=1, sha256=receipt["sha256"]),
        receipt["version_etag"],
        str(uuid4()),
    )
    return app, version


@pytest.mark.asyncio
async def test_ticket_is_one_use_bound_to_version_host_and_normal_login(launch, identity):
    handoff, service, worker, _ = launch
    context = identity()
    app, queued_version = await queued(service, context)
    await worker.run_one()
    ticket = await handoff.issue(context, app["id"], purpose="owner_preview")
    host = "v-" + UUID(queued_version["version_id"]).hex + ".apps.localhost:8081"
    assert ticket["action"] == "http://" + host + "/_platform/launch"
    with pytest.raises(HostedApplicationError):
        await handoff.consume(ticket["ticket"], "v-" + "0" * 32 + ".apps.localhost:8081")
    cookie, target = await handoff.consume(ticket["ticket"], host)
    assert target == "/" and len(cookie) == 43
    with pytest.raises(HostedApplicationError):
        await handoff.consume(ticket["ticket"], host)
    allowed = await handoff.authorize(cookie, UUID(queued_version["version_id"]))
    assert allowed["version"]["id"] == UUID(queued_version["version_id"])
    with pytest.raises(HostedApplicationError):
        await handoff.authorize(ticket["ticket"], UUID(queued_version["version_id"]))


@pytest.mark.asyncio
async def test_launch_path_travels_from_ticket_to_view_session(launch, identity):
    handoff, service, worker, _ = launch
    context = identity()
    app, queued_version = await queued_site(
        service, context, {"index.html": b"<html>Home</html>", "deck.html": b"<html>Deck</html>"}
    )
    await worker.run_one()
    version_id = UUID(queued_version["version_id"])
    ticket = await handoff.issue(context, app["id"], purpose="owner_preview", path="/deck.html?presenter=1#/3")
    cookie, target = await handoff.consume(ticket["ticket"], handoff.host(version_id))
    assert target == "/deck.html?presenter=1#/3"
    assert (await handoff.authorize(cookie, version_id))["target"] == "/deck.html?presenter=1#/3"
    plain = await handoff.issue(context, app["id"], purpose="owner_preview")
    cookie, target = await handoff.consume(plain["ticket"], handoff.host(version_id))
    assert target == "/" and (await handoff.authorize(cookie, version_id))["target"] == "/"


@pytest.mark.asyncio
async def test_require_served_refuses_a_version_without_an_accepted_attempt():
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from codemie.service.hosted_applications.launch import HostedApplicationLaunchService

    session = MagicMock()
    session.get.side_effect = AssertionError("the attempt must not be fetched without an id")
    service = HostedApplicationLaunchService.__new__(HostedApplicationLaunchService)
    with pytest.raises(HostedApplicationError) as raised:
        await service._require_served(
            SimpleNamespace(session=session), SimpleNamespace(accepted_attempt_id=None), "/deck.html"
        )
    assert raised.value.code == "INVALID_LAUNCH"


async def credential_count(service):
    from sqlalchemy import func, select

    from codemie.rest_api.models.hosted_application import HostedApplicationViewSessions as Credential

    async with service.repository.sessions() as session:
        return (await session.execute(select(func.count()).select_from(Credential))).scalar_one()


@pytest.mark.asyncio
async def test_launch_refuses_a_page_the_version_does_not_serve(launch, identity):
    handoff, service, worker, _ = launch
    context = identity()
    app, _ = await queued_site(service, context, {"index.html": b"<html>Home</html>"})
    await worker.run_one()
    before = await credential_count(service)
    for path in ("/missing.html", "/missing.html?x=1#/2"):
        with pytest.raises(HostedApplicationError) as raised:
            await handoff.issue(context, app["id"], purpose="owner_preview", path=path)
        assert (raised.value.code, raised.value.status) == ("INVALID_LAUNCH", 422)
    assert await credential_count(service) == before


@pytest.mark.asyncio
async def test_launch_opens_a_page_the_version_serves(launch, identity):
    handoff, service, worker, _ = launch
    context = identity()
    app, staged = await queued_site(
        service, context, {"index.html": b"<html>Home</html>", "deck.html": b"<html>Deck</html>"}
    )
    await worker.run_one()
    ticket = await handoff.issue(context, app["id"], purpose="owner_preview", path="/deck.html?presenter=1#/3")
    _, target = await handoff.consume(ticket["ticket"], handoff.host(UUID(staged["version_id"])))
    assert target == "/deck.html?presenter=1#/3"


@pytest.mark.asyncio
async def test_spa_route_launch_is_accepted_only_in_spa_history_mode(launch, identity):
    handoff, service, worker, _ = launch
    context = identity()
    site = {"index.html": b"<html>App</html>"}
    spa, _ = await queued_site(service, context, site, routing_mode="spa_history")
    await worker.run_one()
    static, _ = await queued_site(service, context, site, routing_mode="static")
    await worker.run_one()
    assert (await handoff.issue(context, spa["id"], purpose="owner_preview", path="/reports/42"))["ticket"]
    for app_id, path in ((spa["id"], "/reports/42.json"), (static["id"], "/reports/42")):
        with pytest.raises(HostedApplicationError) as raised:
            await handoff.issue(context, app_id, purpose="owner_preview", path=path)
        assert raised.value.code == "INVALID_LAUNCH"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [None, "/"])
async def test_launch_without_a_path_or_with_root_opens_root(launch, identity, path):
    handoff, service, worker, _ = launch
    context = identity()
    app, staged = await queued_site(service, context, {"index.html": b"<html>Home</html>"})
    await worker.run_one()
    kwargs = {} if path is None else {"path": path}
    ticket = await handoff.issue(context, app["id"], purpose="owner_preview", **kwargs)
    _, target = await handoff.consume(ticket["ticket"], handoff.host(UUID(staged["version_id"])))
    assert target == "/"


@pytest.mark.asyncio
async def test_delete_denies_existing_cookie(launch, identity):
    handoff, service, worker, _ = launch
    context = identity()
    app, queued_version = await queued(service, context)
    await worker.run_one()
    ticket = await handoff.issue(context, app["id"], purpose="owner_preview")
    host = "v-" + UUID(queued_version["version_id"]).hex + ".apps.localhost:8081"
    cookie, _ = await handoff.consume(ticket["ticket"], host)
    assert await handoff.authorize(cookie, UUID(queued_version["version_id"]))
    latest = await service.get_app(context, app["id"])
    await service.delete(context, app["id"], latest["etag"], str(__import__("uuid").uuid4()))
    with pytest.raises(HostedApplicationError):
        await handoff.authorize(cookie, UUID(queued_version["version_id"]))


@pytest.mark.asyncio
async def test_logout_revokes_ticket_cookie_and_future_second_old_credentials(launch, identity):
    handoff, service, worker, _ = launch
    context = identity()
    app, queued_version = await queued(service, context)
    await worker.run_one()
    ticket = await handoff.issue(context, app["id"], purpose="owner_preview")
    host = "v-" + UUID(queued_version["version_id"]).hex + ".apps.localhost:8081"
    cookie, _ = await handoff.consume(ticket["ticket"], host)
    await handoff.logout(context.identity)
    for credential in (cookie, ticket["ticket"]):
        with pytest.raises(HostedApplicationError):
            await handoff.authorize(credential, UUID(queued_version["version_id"]))
    with pytest.raises(HostedApplicationError):
        await handoff.issue(context, app["id"], purpose="owner_preview")


async def preview_cookie(handoff, service, worker, context):
    app, queued_version = await queued(service, context)
    await worker.run_one()
    ticket = await handoff.issue(context, app["id"], purpose="owner_preview")
    host = "v-" + UUID(queued_version["version_id"]).hex + ".apps.localhost:8081"
    cookie, _ = await handoff.consume(ticket["ticket"], host)
    return cookie, UUID(queued_version["version_id"])


@pytest.mark.asyncio
async def test_view_session_is_bound_to_the_principal_that_launched_it(launch, identity):
    handoff, service, worker, directory = launch
    cookie, version_id = await preview_cookie(handoff, service, worker, identity())
    await handoff.logout(identity("viewer").identity)
    allowed = await handoff.authorize(cookie, version_id)
    assert allowed["viewer_subject"] == "owner"
    await handoff.logout(identity().identity)
    with pytest.raises(HostedApplicationError):
        await handoff.authorize(cookie, version_id)


@pytest.mark.asyncio
async def test_view_session_is_bound_to_the_sign_in_session_id(launch, identity):
    handoff, service, worker, _ = launch
    cookie, version_id = await preview_cookie(handoff, service, worker, identity(sid="sid-a"))
    await handoff.logout(identity(sid="sid-b").identity)
    assert (await handoff.authorize(cookie, version_id))["viewer_subject"] == "owner"
    await handoff.logout(identity(sid="sid-a").identity)
    with pytest.raises(HostedApplicationError):
        await handoff.authorize(cookie, version_id)


@pytest.mark.asyncio
async def test_a_sign_in_with_another_sid_cannot_reuse_a_revoked_sign_in(launch, identity):
    handoff, service, worker, _ = launch
    first = identity(sid="sid-a")
    app, _ = await queued(service, first)
    await worker.run_one()
    await handoff.logout(first.identity)
    with pytest.raises(HostedApplicationError):
        await handoff.issue(first, app["id"], purpose="owner_preview")
    assert (await handoff.issue(identity(sid="sid-b"), app["id"], purpose="owner_preview"))["ticket"]


@pytest.mark.asyncio
async def test_viewer_launch_never_waits_for_an_owner_transaction_on_the_app_row(launch, identity):
    import asyncio

    from sqlalchemy import select

    from codemie.rest_api.models.hosted_application import HostedApplications as App

    handoff, service, worker, _ = launch
    app, _ = await queued(service, identity())
    await worker.run_one()
    # An edit that keeps the row's key (FOR NO KEY UPDATE) must not delay launches: the launch takes no
    # exclusive row lock, and its audit/ticket foreign-key checks only take FOR KEY SHARE.
    async with service.repository.sessions() as owner_edit, owner_edit.begin():
        await owner_edit.execute(select(App).where(App.id == UUID(app["id"])).with_for_update(key_share=True))
        tickets = await asyncio.wait_for(
            asyncio.gather(*(handoff.issue(identity(), app["id"], purpose="owner_preview") for _ in range(3))), 5
        )
    assert all(len(ticket["ticket"]) == 43 for ticket in tickets)


@pytest.mark.asyncio
async def test_ticket_issued_before_a_delete_cannot_be_consumed(launch, identity):
    from uuid import uuid4

    handoff, service, worker, _ = launch
    app, queued_version = await queued(service, identity())
    await worker.run_one()
    version = UUID(queued_version["version_id"])
    ticket = await handoff.issue(identity(), app["id"], purpose="owner_preview")
    # The ticket carries the access revision it was issued under; only delete and purge bump it.
    current = await service.get_app(identity(), app["id"])
    await service.delete(identity(), app["id"], current["etag"], str(uuid4()))
    with pytest.raises(HostedApplicationError):
        await handoff.consume(ticket["ticket"], handoff.host(version))


def days_ago(days):
    from datetime import datetime, timedelta, timezone

    return datetime.now(timezone.utc) - timedelta(days=days)


async def launch_and_view(handoff, context, app, queued_version):
    ticket = await handoff.issue(context, app["id"], purpose="owner_preview")
    cookie, _ = await handoff.consume(ticket["ticket"], handoff.host(UUID(queued_version["version_id"])))
    return await handoff.authorize(cookie, UUID(queued_version["version_id"]))


@pytest.mark.asyncio
async def test_sign_in_with_unchecked_expiry_launches_long_after_login(launch, identity):
    handoff, service, worker, _ = launch
    context = identity(auth_time=days_ago(3), expiry_verified=False)
    app, queued_version = await queued(service, context)
    await worker.run_one()
    allowed = await launch_and_view(handoff, context, app, queued_version)
    assert allowed["version"]["id"] == UUID(queued_version["version_id"])


@pytest.mark.asyncio
async def test_sign_in_with_checked_expiry_keeps_the_limit_since_login(launch, identity):
    handoff, service, worker, _ = launch
    context = identity(auth_time=days_ago(3))
    app, queued_version = await queued(service, context)
    await worker.run_one()
    with pytest.raises(HostedApplicationError):
        await handoff.issue(context, app["id"], purpose="owner_preview")


@pytest.mark.asyncio
@pytest.mark.parametrize("expiry_verified", [False, True], ids=["unchecked", "checked"])
async def test_only_unchecked_expiry_renews_an_ended_launch_context(launch, identity, expiry_verified):
    from sqlalchemy import update

    from codemie.rest_api.models.hosted_application import HostedApplicationViewSessions as Credential

    handoff, service, worker, _ = launch
    context = identity(expiry_verified=expiry_verified)
    app, queued_version = await queued(service, context)
    await worker.run_one()
    await launch_and_view(handoff, context, app, queued_version)
    ended = days_ago(1)
    async with service.repository.sessions() as session, session.begin():
        await session.execute(
            update(Credential)
            .where(Credential.kind == "auth_context")
            .values(created_at=days_ago(2), binding_valid_until=ended, expires_at=ended)
        )
    if expiry_verified:
        with pytest.raises(HostedApplicationError):
            await handoff.issue(context, app["id"], purpose="owner_preview")
    else:
        allowed = await launch_and_view(handoff, context, app, queued_version)
        assert allowed["version"]["id"] == UUID(queued_version["version_id"])


# --- Published opens (EPMCDME-17242) ---------------------------------------------------------------------

LAUNCH = "codemie.service.hosted_applications.launch"


async def published_app(launch, identity):
    from tests.codemie.service.hosted_applications.test_activation import published_versions

    handoff, service, app, _, old_id, _ = await published_versions(launch, identity)
    return handoff, service, app, old_id


async def open_rows(service, app):
    from sqlalchemy import select

    from codemie.rest_api.models.hosted_application import HostedApplicationUserInteractions as Interactions

    async with service.repository.sessions() as session:
        return (
            (await session.execute(select(Interactions).where(Interactions.app_id == UUID(app["id"])))).scalars().all()
        )


async def launch_operations(service, app):
    from sqlalchemy import select

    from codemie.rest_api.models.hosted_application import HostedApplicationOperations as Operation

    async with service.repository.sessions() as session:
        return (
            (
                await session.execute(
                    select(Operation).where(Operation.app_id == UUID(app["id"]), Operation.action == "app.launch")
                )
            )
            .scalars()
            .all()
        )


@pytest.mark.asyncio
async def test_published_open_creates_the_row_and_emits_once(launch, identity):
    from unittest.mock import patch

    handoff, service, app, version_id = await published_app(launch, identity)
    viewer = identity("viewer")
    with patch(LAUNCH + ".usage_events.emit_open") as emit:
        ticket = await handoff.issue(viewer, app["id"], purpose="published_view")
    assert ticket["ticket"]
    rows = await open_rows(service, app)
    assert [(row.user_id) for row in rows] == ["viewer"]
    emit.assert_called_once()
    user, hosted_app, emitted_version, purpose = emit.call_args.args
    assert (user, hosted_app.id, hosted_app.project, hosted_app.is_global, emitted_version, purpose) == (
        viewer.user,
        UUID(app["id"]),
        app["project"],
        True,  # the helper publishes to the marketplace: a global app, attributed to the viewer's default project
        version_id,
        "published_view",
    )


@pytest.mark.asyncio
async def test_open_hands_the_app_project_and_global_flag_to_the_event(launch, identity):
    from unittest.mock import patch

    handoff, service, app, _ = await published_app(launch, identity)
    with patch(LAUNCH + ".usage_events.emit_open") as emit:
        await handoff.issue(identity("viewer"), app["id"], purpose="published_view")
    hosted_app = emit.call_args.args[1]
    assert (hosted_app.project, hosted_app.is_global) == (app["project"], True)


@pytest.mark.asyncio
async def test_preview_records_and_emits_nothing(launch, identity):
    from unittest.mock import patch

    handoff, service, app, _ = await published_app(launch, identity)
    with patch(LAUNCH + ".usage_events.emit_open") as emit:
        await handoff.issue(identity(), app["id"], purpose="owner_preview")
    emit.assert_not_called()
    assert await open_rows(service, app) == []


@pytest.mark.asyncio
async def test_refused_launches_record_and_emit_nothing(launch, identity):
    import dataclasses
    from unittest.mock import patch

    handoff, service, worker, _ = launch
    unpublished, _ = await queued(service, identity())
    await worker.run_one()
    published_handoff, _, published, old_id = await published_app(launch, identity)
    with patch(LAUNCH + ".usage_events.emit_open") as emit:
        # No access: the viewer cannot read an unpublished application.
        with pytest.raises(HostedApplicationError):
            await handoff.issue(identity("viewer"), unpublished["id"], purpose="published_view")
        # No active version for a reader's published view of an application that has none.
        with pytest.raises(HostedApplicationError):
            await handoff.issue(identity("viewer"), unpublished["id"], purpose="published_view", version_id=str(old_id))
        # A version that is not the active one.
        with pytest.raises(HostedApplicationError):
            await handoff.issue(
                identity("viewer"),
                published["id"],
                purpose="published_view",
                version_id=str(__import__("uuid").uuid4()),
            )
        # Expired sign-in.
        viewer = identity("viewer")
        expired = viewer._replace(identity=dataclasses.replace(viewer.identity, expires_at=days_ago(1)))
        with pytest.raises(HostedApplicationError):
            await handoff.issue(expired, published["id"], purpose="published_view")
    emit.assert_not_called()
    assert await open_rows(service, published) == []
    assert await open_rows(service, unpublished) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["plain", "lock_timeout"])
async def test_a_failing_record_still_returns_the_ticket_writes_the_audit_row_and_logs(launch, identity, failure):
    from unittest.mock import AsyncMock, patch

    from sqlalchemy.exc import DBAPIError

    handoff, service, app, _ = await published_app(launch, identity)
    error = RuntimeError("boom") if failure == "plain" else DBAPIError("INSERT", {}, Exception("lock timeout"))
    before = len(await launch_operations(service, app))
    with (
        patch(LAUNCH + ".usage_repository.record_open", AsyncMock(side_effect=error)),
        patch(LAUNCH + ".usage_events.emit_open") as emit,
        patch(LAUNCH + ".logger") as log,
    ):
        ticket = await handoff.issue(identity("viewer"), app["id"], purpose="published_view")
    assert len(ticket["ticket"]) == 43
    assert len(await launch_operations(service, app)) == before + 1
    assert await open_rows(service, app) == []
    log.warning.assert_called_once()
    assert app["id"] in str(log.warning.call_args)
    emit.assert_called_once()


@pytest.mark.asyncio
async def test_the_event_does_not_fire_when_the_launch_rolls_back(launch, identity):
    from unittest.mock import patch

    handoff, service, app, _ = await published_app(launch, identity)
    real_host = handoff.host
    calls = []

    def host_then_fail(version_id):
        calls.append(version_id)
        if len(calls) > 1:
            raise RuntimeError("fail after the open was written")
        return real_host(version_id)

    with patch.object(handoff, "host", host_then_fail), patch(LAUNCH + ".usage_events.emit_open") as emit:
        with pytest.raises(RuntimeError):
            await handoff.issue(identity("viewer"), app["id"], purpose="published_view")
    emit.assert_not_called()
    assert await open_rows(service, app) == []
