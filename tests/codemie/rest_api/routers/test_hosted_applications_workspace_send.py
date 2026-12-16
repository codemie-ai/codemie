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

"""POST /v1/hosted-applications/workspace-sends inside the real application: the hosted guards apply unchanged."""

from types import SimpleNamespace
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from codemie.core.exceptions import ValidationException
from codemie.core.hosted_applications.errors import HostedApplicationError
from codemie.rest_api.security.hosted_applications import HostedActor, hosted_actor
from codemie.rest_api.security.user import User
from codemie.service.hosted_applications.workspace_send import ExistingApp, NewApp, SendResult
from codemie.service.workspace_send.snapshot import PreparedSend, WorkspaceSnapshot
from tests.codemie.rest_api.routers.test_hosted_applications_router import (  # noqa: F401 - fixtures and helpers
    APP,
    client,
    hosted,
    runtime,
    signed_in,
)

PATH = "/v1/hosted-applications/workspace-sends"
BODY = (
    b'{"conversation_id": "c1", "mode": "file", "paths": ["a.html"],'
    b' "new_app": {"name": "App", "description": "Text", "project": "demo"}}'
)
JSON = {"Content-Type": "application/json", "Authorization": "Bearer token"}


def _runtime(**services):
    services.setdefault("directory", SimpleNamespace(require=AsyncMock()))
    services.setdefault("catalog", SimpleNamespace(send_preflight=AsyncMock()))
    return runtime(**services)


def _post(http, headers=None, body=BODY, key=True):
    headers = {**(headers or JSON)}
    if key:
        headers["Idempotency-Key"] = str(uuid4()).replace("-", "") + "ab"
    return http.post(PATH, content=body, headers=headers)


@pytest.fixture
def actor():
    """A signed-in actor; ``hosted_actor`` reads the verified sign-in from the request, so it is replaced whole."""
    from tests.codemie.rest_api.routers.test_hosted_applications_router import identity

    APP.dependency_overrides[hosted_actor] = lambda: HostedActor(
        User(id="user-1", username="user-1", name="U"), identity()
    )


@pytest.fixture
def snapshot(actor):
    value = WorkspaceSnapshot("a.html", "html", b"<p>", "0" * 64, [".DS_Store"])
    with (
        patch("codemie.rest_api.routers.hosted_applications.AgentWorkspaceService") as service,
        patch(
            "codemie.rest_api.routers.hosted_applications.send_snapshot",
            new=AsyncMock(return_value=SendResult("app-1", "App", "ver-1", "queued")),
        ) as send,
    ):
        prepared = PreparedSend("html", 3, MagicMock(return_value=value))
        service.return_value.prepare_send.return_value = prepared
        service.return_value.prepared = prepared
        yield service.return_value, send


def test_success_returns_the_app_and_the_excluded_files(client, signed_in, snapshot):  # noqa: F811
    APP.state.hosted_applications = _runtime()
    response = _post(client)
    assert response.status_code == 201
    assert response.json() == {
        "app_id": "app-1",
        "name": "App",
        "version_id": "ver-1",
        "validation_state": "queued",
        "excluded": [".DS_Store"],
        "content_changed": False,
    }


def test_new_app_body_reaches_the_orchestrator_with_the_key_and_the_selection(client, signed_in, snapshot):  # noqa: F811
    APP.state.hosted_applications = _runtime()
    response = _post(client)
    assert response.status_code == 201
    service, send = snapshot
    selection = service.prepare_send.call_args.args[-1]
    assert (selection.conversation_id, selection.mode, selection.folder, selection.paths) == (
        "c1",
        "file",
        "",
        ["a.html"],
    )
    _catalog, _identity, sent, target, key = send.await_args.args
    assert isinstance(target, NewApp) and target.request.name == "App"
    assert sent.filename == "a.html" and len(key) == 34


def test_app_id_body_sends_a_new_version_to_that_app(client, signed_in, snapshot):  # noqa: F811
    APP.state.hosted_applications = _runtime()
    app_id = uuid4()
    body = (
        b'{"conversation_id": "c2", "mode": "folder", "folder": "site", "paths": ["site/a.html"], "app_id": "%s"}'
        % (str(app_id).encode())
    )
    response = _post(client, body=body)
    assert response.status_code == 201
    service, send = snapshot
    selection = service.prepare_send.call_args.args[-1]
    assert (selection.conversation_id, selection.mode, selection.folder, selection.paths) == (
        "c2",
        "folder",
        "site",
        ["site/a.html"],
    )
    target = send.await_args.args[3]
    assert isinstance(target, ExistingApp) and target.app_id == app_id


def test_feature_off_is_refused_like_hosted_upload(client, signed_in, snapshot):  # noqa: F811
    APP.state.hosted_applications = None
    response = _post(client)
    assert response.status_code == 403 and hosted(response)["code"] == "FEATURE_DISABLED"
    snapshot[0].prepare_send.assert_not_called()


def test_wrong_content_type_is_415(client, signed_in, snapshot):  # noqa: F811
    APP.state.hosted_applications = _runtime()
    response = _post(client, headers={"Content-Type": "text/plain", "Authorization": "Bearer token"})
    assert response.status_code == 415 and hosted(response)["code"] == "UNSUPPORTED_MEDIA_TYPE"
    snapshot[1].assert_not_awaited()


def test_cross_site_origin_is_rejected(client, signed_in, snapshot):  # noqa: F811
    APP.state.hosted_applications = _runtime()
    headers = {
        "Content-Type": "application/json",
        "Cookie": "codemie_access_token=t",
        "Origin": "https://attacker.example",
        "Sec-Fetch-Site": "cross-site",
        "Sec-Fetch-Mode": "cors",
    }
    response = _post(client, headers=headers)
    assert response.status_code == 403 and hosted(response)["code"] == "CSRF_REJECTED"
    snapshot[1].assert_not_awaited()


def test_missing_idempotency_key_is_refused(client, signed_in, snapshot):  # noqa: F811
    APP.state.hosted_applications = _runtime()
    response = _post(client, key=False)
    assert response.status_code == 422
    snapshot[1].assert_not_awaited()


def test_both_targets_are_refused(client, signed_in, snapshot):  # noqa: F811
    APP.state.hosted_applications = _runtime()
    body = (
        b'{"conversation_id": "c1", "mode": "file", "paths": ["a.html"], "app_id": "%s",'
        b' "new_app": {"name": "App", "description": "Text", "project": "demo"}}' % str(uuid4()).encode()
    )
    response = _post(client, body=body)
    assert response.status_code == 422
    snapshot[1].assert_not_awaited()


def test_workspace_refusal_is_a_hosted_error_and_nothing_is_created(client, signed_in, snapshot):  # noqa: F811
    APP.state.hosted_applications = _runtime()
    snapshot[0].prepare_send.side_effect = ValidationException("File 'a.html' exceeds the limit of 20 MiB")
    response = _post(client)
    assert response.status_code == 422
    assert hosted(response)["code"] == "WORKSPACE_SEND_INVALID" and "20 MiB" in response.text
    snapshot[1].assert_not_awaited()


def test_non_owner_conversation_is_refused(client, signed_in, snapshot):  # noqa: F811
    APP.state.hosted_applications = _runtime()
    snapshot[0].prepare_send.side_effect = ValidationException("Workspace for conversation 'c1' not found")
    response = _post(client)
    assert response.status_code == 422 and "not found" in response.text
    snapshot[1].assert_not_awaited()


def test_missing_verified_sign_in_is_401(client, signed_in, snapshot):  # noqa: F811
    APP.state.hosted_applications = _runtime()
    APP.dependency_overrides[hosted_actor] = lambda: HostedActor(User(id="user-1", username="user-1", name="U"), None)
    response = _post(client)
    assert response.status_code == 401 and hosted(response)["code"] == "AUTHENTICATION_REQUIRED"
    snapshot[1].assert_not_awaited()


def test_preflight_gets_the_target_and_the_known_artifact(client, signed_in, snapshot):  # noqa: F811
    preflight = AsyncMock()
    APP.state.hosted_applications = _runtime(catalog=SimpleNamespace(send_preflight=preflight))
    assert _post(client).status_code == 201
    assert preflight.await_args.kwargs == {"app_id": None, "artifact_kind": "html", "min_bytes": 3}


def test_existing_app_target_is_passed_to_the_preflight(client, signed_in, snapshot):  # noqa: F811
    preflight = AsyncMock()
    APP.state.hosted_applications = _runtime(catalog=SimpleNamespace(send_preflight=preflight))
    app_id = uuid4()
    body = b'{"conversation_id": "c1", "mode": "file", "paths": ["a.html"], "app_id": "%s"}' % str(app_id).encode()
    assert _post(client, body=body).status_code == 201
    assert preflight.await_args.kwargs["app_id"] == app_id


def test_preflight_refusal_reads_no_file_and_creates_nothing(client, signed_in, snapshot):  # noqa: F811
    refusal = HostedApplicationError("QUOTA_EXCEEDED", "Not enough application storage is available", 409)
    APP.state.hosted_applications = _runtime(catalog=SimpleNamespace(send_preflight=AsyncMock(side_effect=refusal)))
    response = _post(client)
    assert response.status_code == 409 and hosted(response)["code"] == "QUOTA_EXCEEDED"
    snapshot[0].prepared.read.assert_not_called()
    snapshot[1].assert_not_awaited()


def test_a_file_that_fails_the_real_size_check_is_a_workspace_refusal(client, signed_in, snapshot):  # noqa: F811
    APP.state.hosted_applications = _runtime()
    snapshot[0].prepared.read.side_effect = ValidationException("File 'a.html' exceeds the limit of 20 MiB")
    response = _post(client)
    assert response.status_code == 422 and hosted(response)["code"] == "WORKSPACE_SEND_INVALID"
    snapshot[1].assert_not_awaited()


def test_a_busy_process_refuses_before_any_file_is_read(client, signed_in, snapshot):  # noqa: F811
    APP.state.hosted_applications = _runtime()

    @asynccontextmanager
    async def busy():
        raise HostedApplicationError("SEND_BUSY", "Too many workspace sends are running; retry in a moment", 429)
        yield

    with patch("codemie.rest_api.routers.hosted_applications.admitted", new=busy):
        response = _post(client)
    assert response.status_code == 429 and hosted(response)["code"] == "SEND_BUSY"
    snapshot[0].prepared.read.assert_not_called()
    snapshot[1].assert_not_awaited()


def test_a_retry_of_a_finished_send_reports_that_the_new_bytes_were_not_sent(client, signed_in, snapshot):  # noqa: F811
    APP.state.hosted_applications = _runtime()
    result = SendResult("app-1", "App", "ver-1", "queued", content_changed=True)
    snapshot[1].return_value = result
    response = _post(client)
    assert response.status_code == 201 and response.json()["content_changed"] is True
