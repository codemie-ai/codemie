# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

"""POST /v1/internal/integrations/resolve through the real dependency, service, audit event building and error handler."""

import base64
import hashlib
import json
import os
import time
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from codemie_tools.base.models import CredentialTypes
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

from codemie.configs import config
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.main import extended_http_exception_handler
from codemie.rest_api.models.settings import CredentialValues, Settings, SettingType
from codemie.rest_api.routers import project_settings
from codemie.rest_api.routers.internal import integrations as internal_integrations
from codemie.service.internal_requests import integrations as signed_integration_request
from codemie.rest_api.security.authentication import sign_internal_request
from codemie.service.internal_requests.base import ControlPlaneRequestVerifier
from codemie.service.activity.activity_models import IntegrationEvent
from codemie.service.internal_requests.encryption import ApplicationKeyCrypto, SealBinding, SealedFields
from codemie.service.internal_requests import integrations as service_module
from codemie.service.settings.settings_index_service import SettingsIndexService
from tests.codemie.service.encryption.test_application_key_crypto import open_sealed

PATH = "/v1/internal/integrations/resolve"
PROJECT = "demo"
LONG_KEY = "-----BEGIN KEY-----\n" + "A" * 400 + "\n-----END KEY-----"  # well over the 190 bytes of one RSA block
NOT_FOUND_BODY = {"error": {"message": "Not Found", "details": None, "help": None}}
# the users table: u1 in demo, u2 in another project, boss a platform admin and keeper a platform maintainer in none
MEMBERSHIPS = {"u1": [PROJECT], "u2": ["other"], "boss": [], "keeper": []}
ADMINS = {"boss"}
MAINTAINERS = {"keeper"}
# the projects table
PROJECTS = {PROJECT, "other"}


def _denied(reason: str) -> dict:
    return {"error": {"message": "Access denied", "details": reason, "help": None}}


def _public_pem(key) -> bytes:
    return key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)


@pytest.fixture(scope="module")
def cp_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def other_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def configured_key(tmp_path, cp_key, monkeypatch):
    path = tmp_path / "cp.pub.pem"
    path.write_bytes(_public_pem(cp_key))
    monkeypatch.setattr(config, "CONTROL_PLANE_PUBLIC_KEY_PATH", path)
    return path


@pytest.fixture(autouse=True)
def fresh_verifier():
    """A new nonce store for every test."""
    verifier = ControlPlaneRequestVerifier()
    with patch.object(signed_integration_request, "control_plane_verifier", verifier):
        yield verifier


class AuditSink:
    """Stands in for the activity table: the real repository calls land here with the real ActivityEventCreate."""

    def __init__(self) -> None:
        self.events = []
        self.fail_strict = False
        self.fail_all = False
        self.commits = 0

    async def async_insert(self, event, _session):
        if self.fail_all:
            raise RuntimeError("database down")
        self.events.append(event)

    async def async_insert_strict(self, event, _session):
        if self.fail_strict or self.fail_all:
            raise RuntimeError("database down")
        self.events.append(event)

    @property
    def types(self) -> list[str]:
        return [e.event_type for e in self.events]


@pytest.fixture
def audit():
    sink = AuditSink()

    @asynccontextmanager
    async def session():
        yield SimpleNamespace(commit=AsyncMock())

    with (
        patch.object(service_module, "get_async_session", session),
        patch.object(service_module.activity_event_repository, "async_insert", sink.async_insert),
        patch.object(service_module.activity_event_repository, "async_insert_strict", sink.async_insert_strict),
    ):
        yield sink


def _user_row(user_id, active=True):
    return SimpleNamespace(
        id=user_id, username=user_id, name=f"Name {user_id}", email=f"{user_id}@example.com", picture="",
        user_type="regular", is_admin=user_id in ADMINS, is_maintainer=user_id in MAINTAINERS, is_auditor=False, project_limit=None,
    )  # fmt: skip


@pytest.fixture
def users():
    """The users table behind the real loader: MEMBERSHIPS, 'gone' deactivated, others unknown."""
    rows = MEMBERSHIPS
    inactive = {"gone"}

    async def active(_session, user_id):
        return _user_row(user_id) if user_id in rows else None

    async def any_row(_session, user_id):
        return _user_row(user_id) if user_id in rows or user_id in inactive else None

    async def memberships(_session, user_id):
        return [SimpleNamespace(project_name=p, is_project_admin=False, is_default=False) for p in rows[user_id]]

    async def no_kbs(_session, _user_id):
        return []

    with (
        patch("codemie.repository.user_repository.user_repository.aget_active_by_id", active),
        patch("codemie.repository.user_repository.user_repository.aget_by_id", any_row),
        patch("codemie.repository.user_project_repository.user_project_repository.aget_by_user_id", memberships),
        patch("codemie.repository.user_kb_repository.user_kb_repository.aget_by_user_id", no_kbs),
        patch("codemie.rest_api.security.user.config.ENV", "prod"),  # ENV=local makes every user an admin
    ):
        yield


def _setting(alias="gl", url="https://gitlab.example.com", token=LONG_KEY, project=PROJECT, ctype=CredentialTypes.GIT):
    setting = Settings(
        id=f"id-{alias}",
        project_name=project,
        alias=alias,
        credential_type=ctype,
        setting_type=SettingType.PROJECT,
        credential_values=[CredentialValues(key="url", value=url), CredentialValues(key="token", value=token)],
    )
    SettingsIndexService._encrypt_fields(setting.credential_values)
    return setting


def _stored(*settings):
    def query(project_names, credential_type):
        return [
            setting
            for setting in settings
            if setting.project_name in project_names and setting.credential_type == credential_type
        ]

    return patch.object(service_module.Settings, "get_by_project_names", side_effect=query)


@pytest.fixture
def stored():
    with _stored(_setting()) as mock:
        yield mock


@pytest.fixture
def projects():
    """The projects table behind the visibility lookup: case-insensitive like the real one, members or admins only."""

    def visible(_session, name, user_id, is_admin):
        found = next((p for p in PROJECTS if p.lower() == name.lower()), None)
        if found is None or not (is_admin or found in MEMBERSHIPS.get(user_id, [])):
            return None
        return SimpleNamespace(name=found)

    def active_by_name(_session, name):
        return SimpleNamespace(name=name) if name in PROJECTS else None

    with (
        patch.object(service_module.application_repository, "get_visible_project", side_effect=visible) as mock,
        patch.object(service_module.application_repository, "get_active_by_name", side_effect=active_by_name),
    ):
        yield mock


@pytest.fixture
def ready(configured_key, users, audit, projects):
    """Control Plane's key configured, users, projects and the audit table behind the service."""
    return audit


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(internal_integrations.router)
    app.include_router(project_settings.router)
    app.add_exception_handler(ExtendedHTTPException, extended_http_exception_handler)
    return TestClient(app, raise_server_exceptions=False)


def _body(**over) -> bytes:
    body = {
        "project": PROJECT,
        "credential_type": "Git",
        "run": {"id": "run-1", "kind": "harvest"},
    }
    body.update(over)
    return json.dumps(body).encode()


def _sign(key, body: bytes, *, principal="u1", nonce=None, ts=None, method="POST", app="control-plane"):
    nonce = nonce or str(uuid.uuid4())
    ts = ts or str(int(time.time()))
    message = "\n".join([nonce, ts, principal, method, hashlib.sha256(body).hexdigest()]).encode()
    pss = padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32)
    return {
        "X-CP-App": app,
        "X-CP-Nonce": nonce,
        "X-CP-Timestamp": ts,
        "X-CP-Principal": principal,
        "X-CP-Signature": base64.b64encode(key.sign(message, pss, hashes.SHA256())).decode(),
        "Content-Type": "application/json",
    }


def _post(client, key, body=None, **sign_kwargs):
    body = body if body is not None else _body()
    return client.post(PATH, content=body, headers=_sign(key, body, **sign_kwargs))


def _aad(headers: dict, body: dict, setting_id="id-gl", alias="gl") -> bytes:
    return SealBinding(
        nonce=headers["X-CP-Nonce"],
        principal=headers["X-CP-Principal"],
        project=body["project"],
        credential_type=body["credential_type"],
        setting_id=setting_id,
        alias=alias,
    ).aad()


# --- resolving ------------------------------------------------------------------------------------------------------


def test_resolve_round_trips_a_value_over_190_bytes_bound_to_its_request(client, ready, stored, cp_key):
    body = _body()
    headers = _sign(cp_key, body)

    response = client.post(PATH, content=body, headers=headers)

    assert response.status_code == 200, response.text
    (data,) = response.json()
    assert set(data) == {"setting_id", "alias", "credential_type", "project", "public_fields", "sealed_fields"}
    assert data["setting_id"] == "id-gl" and data["alias"] == "gl" and data["credential_type"] == "Git"
    assert data["project"] == PROJECT and data["public_fields"] == {}
    assert data["sealed_fields"]["alg"] == "A256GCM+RSA-OAEP-256+AAD1"
    assert LONG_KEY not in response.text
    values = open_sealed(SealedFields(**data["sealed_fields"]), cp_key, _aad(headers, json.loads(body)))
    assert values["token"] == LONG_KEY and values["url"] == "https://gitlab.example.com"
    assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize(
    "tamper",
    [
        {"X-CP-Nonce": "another-nonce"},
        {"X-CP-Principal": "u2"},
    ],
)
def test_the_answer_does_not_open_for_another_nonce_or_principal(client, ready, stored, cp_key, tamper):
    body = _body()
    headers = _sign(cp_key, body)
    sealed = SealedFields(**client.post(PATH, content=body, headers=headers).json()[0]["sealed_fields"])

    with pytest.raises(InvalidTag):
        open_sealed(sealed, cp_key, _aad(headers | tamper, json.loads(body)))


def test_the_answer_does_not_open_for_another_alias_or_setting(client, ready, stored, cp_key):
    body = _body()
    headers = _sign(cp_key, body)
    sealed = SealedFields(**client.post(PATH, content=body, headers=headers).json()[0]["sealed_fields"])

    with pytest.raises(InvalidTag):
        open_sealed(sealed, cp_key, _aad(headers, json.loads(body), alias="other"))
    with pytest.raises(InvalidTag):
        open_sealed(sealed, cp_key, _aad(headers, json.loads(body), setting_id="id-other"))


def test_a_signed_call_is_served_under_a_root_path(client, ready, stored, cp_key):
    body = _body()
    rooted = TestClient(client.app, root_path="/code-assistant-api", raise_server_exceptions=False)

    response = rooted.post(PATH, content=body, headers=_sign(cp_key, body))

    assert response.status_code == 200, response.text


def test_a_release_is_recorded_with_run_and_never_the_values(client, ready, stored, cp_key):
    with patch.object(service_module.logger, "info") as info:
        assert _post(client, cp_key).status_code == 200

    (event,) = ready.events
    assert event.event_type == IntegrationEvent.RELEASED and event.actor_id == "u1"
    assert event.actor_email == "u1@example.com" and event.entity_id == "id-gl" and event.entity_label == "gl"
    assert event.project_name == PROJECT and event.attributes["run_id"] == "run-1"
    assert event.attributes["credential_type"] == "Git" and event.attributes["application"] == "control-plane"
    assert LONG_KEY not in json.dumps(event.attributes) and LONG_KEY not in str(info.call_args_list)


def test_a_release_does_not_change_what_the_masked_routes_serve(client, ready, cp_key):
    setting = _setting()
    with _stored(setting):
        assert _post(client, cp_key).status_code == 200

    masked = SettingsIndexService.hide_sensitive_fields(setting)
    assert {c.key: c.value for c in masked.credential_values}["token"] == SettingsIndexService.MASKED_VALUE


# --- selection ------------------------------------------------------------------------------------------------------


def test_a_project_with_no_integration_of_the_type_answers_an_empty_list(client, ready, stored, cp_key):
    response = _post(client, cp_key, _body(credential_type="Sonar"))

    assert (response.status_code, response.json()) == (200, [])
    assert ready.types == [IntegrationEvent.NOT_FOUND]


@pytest.mark.parametrize("project", ["nowhere", "other", "DEMO"])
def test_an_unknown_invisible_or_differently_cased_project_gets_one_and_the_same_403(client, ready, cp_key, project):
    with _stored(_setting(project="other")) as query:
        response = _post(client, cp_key, _body(project=project))

    assert (response.status_code, response.json()) == (403, _denied("no_project_access"))
    query.assert_not_called()
    (event,) = ready.events
    assert event.event_type == IntegrationEvent.DENIED and event.actor_id == "u1"


def test_lists_all_integrations_of_the_requested_type_and_project(client, ready, cp_key):
    with _stored(
        _setting("host"),
        _setting("group", url="https://gitlab.example.com/team"),
        _setting("other", project="not-mine"),
        _setting("sonar", ctype=CredentialTypes.SONAR),
    ):
        response = _post(client, cp_key)

    assert response.status_code == 200
    assert {item["alias"] for item in response.json()} == {"host", "group"}
    assert ready.types == [IntegrationEvent.RELEASED, IntegrationEvent.RELEASED]


@pytest.mark.parametrize(
    "body",
    [
        {"project": ""},
        {"project": "p" * 256},
        {"run": {"id": ""}},
        {"run": {"id": "r" * 129}},
        {"run": {"id": "r", "kind": "k" * 65}},
        {"credential_type": "NoSuchType"},
    ],
)
def test_an_invalid_body_is_422(client, ready, stored, cp_key, body):
    response = _post(client, cp_key, _body(**body))

    assert response.status_code == 422 and response.json()["error"]["message"] == "Invalid request"


def test_a_body_that_is_not_json_is_422_after_a_valid_signature(client, ready, stored, cp_key):
    assert _post(client, cp_key, b"not json").status_code == 422


# --- principal ------------------------------------------------------------------------------------------------------


def test_a_principal_outside_the_project_is_403_recorded_as_denied_and_gets_no_values(client, ready, stored, cp_key):
    with patch.object(SettingsIndexService, "_decrypt_fields") as decrypt:
        response = _post(client, cp_key, principal="u2")

    assert (response.status_code, response.json()) == (403, _denied("no_project_access"))
    assert "sealed_fields" not in response.text and LONG_KEY not in response.text
    decrypt.assert_not_called()
    (event,) = ready.events
    assert event.event_type == IntegrationEvent.DENIED and event.actor_id == "u2" and event.entity_id is None


@pytest.mark.parametrize("acting_as", [{"kind": "user"}, {"kind": "creator"}, {"kind": "creator", "project": PROJECT}])
def test_a_person_outside_the_project_is_refused_whatever_project_their_run_names(
    client, ready, stored, cp_key, acting_as
):
    response = _post(client, cp_key, _body(acting_as=acting_as), principal="u2")

    assert (response.status_code, response.json()) == (403, _denied("no_project_access"))
    (event,) = ready.events
    assert event.event_type == IntegrationEvent.DENIED and event.attributes["principal_kind"] == acting_as["kind"]


@pytest.mark.parametrize("acting_as", [{"kind": "service"}, {"kind": "project", "project": PROJECT}])
def test_a_service_token_run_outside_the_project_is_released_and_recorded_with_its_kind(
    client, ready, stored, cp_key, acting_as
):
    response = _post(client, cp_key, _body(acting_as=acting_as), principal="u2")

    assert response.status_code == 200 and [item["setting_id"] for item in response.json()] == ["id-gl"]
    (event,) = ready.events
    assert event.event_type == IntegrationEvent.RELEASED and event.actor_id == "u2"
    assert event.attributes["principal_kind"] == acting_as["kind"]
    assert event.attributes["principal_project"] == acting_as.get("project")


def test_a_project_token_asking_for_another_project_is_refused(client, ready, stored, cp_key):
    response = _post(client, cp_key, _body(acting_as={"kind": "project", "project": "other"}), principal="u2")

    assert (response.status_code, response.json()) == (403, _denied("no_project_access"))
    assert ready.types == [IntegrationEvent.DENIED]


@pytest.mark.parametrize("acting_as", [{"kind": "service"}, {"kind": "project", "project": "nowhere"}])
def test_a_service_token_run_for_an_unknown_project_gets_the_same_403(client, ready, stored, cp_key, acting_as):
    response = _post(client, cp_key, _body(project="nowhere", acting_as=acting_as), principal="u2")

    assert (response.status_code, response.json()) == (403, _denied("no_project_access"))


def test_a_deactivated_principal_is_refused_on_a_service_token_too(client, ready, stored, cp_key):
    response = _post(client, cp_key, _body(acting_as={"kind": "service"}), principal="gone")

    assert (response.status_code, response.json()) == (403, _denied("principal_inactive"))


def test_a_kind_changed_after_signing_is_401_and_releases_nothing(client, ready, stored, cp_key):
    signed = _body(acting_as={"kind": "user"})
    tampered = _body(acting_as={"kind": "service"})

    response = client.post(PATH, content=tampered, headers=_sign(cp_key, signed, principal="u2"))

    assert response.status_code == 401 and ready.events == []


@pytest.mark.parametrize("acting_as", [{"kind": "project"}, {"kind": "robot"}, {"kind": "project", "project": ""}])
def test_an_unusable_kind_is_422(client, ready, stored, cp_key, acting_as):
    assert _post(client, cp_key, _body(acting_as=acting_as)).status_code == 422


def test_a_platform_admin_outside_the_project_gets_every_integration(client, ready, cp_key):
    with _stored(_setting("host"), _setting("group", url="https://gitlab.example.com/team")):
        response = _post(client, cp_key, principal="boss")

    assert response.status_code == 200 and {item["alias"] for item in response.json()} == {"host", "group"}
    assert ready.types == [IntegrationEvent.RELEASED, IntegrationEvent.RELEASED]
    assert {event.actor_id for event in ready.events} == {"boss"}


def test_a_platform_maintainer_outside_the_project_gets_every_integration(client, ready, cp_key):
    with _stored(_setting("host"), _setting("group", url="https://gitlab.example.com/team")):
        response = _post(client, cp_key, principal="keeper")

    assert response.status_code == 200 and {item["alias"] for item in response.json()} == {"host", "group"}
    assert ready.types == [IntegrationEvent.RELEASED, IntegrationEvent.RELEASED]


def test_a_member_gets_only_the_integrations_they_can_read(client, ready, cp_key):
    readable = _setting("gl")
    unreadable = _setting("hidden")
    real_can = service_module.Ability.can

    def can(ability, action, resource):
        return resource._setting is not unreadable and real_can(ability, action, resource)

    with _stored(readable, unreadable), patch.object(service_module.Ability, "can", can):
        response = _post(client, cp_key)

    assert response.status_code == 200 and [item["alias"] for item in response.json()] == ["gl"]
    assert ready.types == [IntegrationEvent.RELEASED]


def test_a_member_who_can_read_none_of_the_stored_integrations_is_403_naming_the_integration(client, ready, cp_key):
    with _stored(_setting()), patch.object(service_module.Ability, "can", return_value=False):
        response = _post(client, cp_key)

    assert (response.status_code, response.json()) == (403, _denied("no_integration_access"))
    assert ready.types == [IntegrationEvent.DENIED]


@pytest.mark.parametrize("principal", ["ghost", "gone"])
def test_unknown_or_deactivated_principal_is_403_with_the_real_audit_event(client, ready, stored, cp_key, principal):
    response = _post(client, cp_key, principal=principal)

    assert (response.status_code, response.json()) == (403, _denied("principal_inactive"))
    (event,) = ready.events
    assert event.event_type == IntegrationEvent.DENIED
    assert event.actor_id is None and event.actor_email is None and event.attributes["principal"] == principal


def test_a_failing_user_lookup_is_503_recorded_as_failed_and_not_403(client, ready, stored, cp_key):
    with (
        patch("codemie.repository.user_repository.user_repository.aget_active_by_id", side_effect=RuntimeError("db")),
        patch.object(service_module.logger, "error") as error,
    ):
        response = _post(client, cp_key)

    assert response.status_code == 503 and ready.types == [IntegrationEvent.FAILED]
    assert "db" not in error.call_args.args[0].replace("principal lookup failed", "")


# --- audit and failures ---------------------------------------------------------------------------------------------


def test_a_release_whose_event_cannot_be_stored_is_503_and_gives_no_values(client, ready, stored, cp_key):
    ready.fail_strict = True

    response = _post(client, cp_key)

    assert response.status_code == 503
    assert "sealed_fields" not in response.text and LONG_KEY not in response.text
    assert response.json()["error"]["details"] is None or "database" not in response.text


def test_a_refusal_whose_event_cannot_be_stored_keeps_its_answer(client, ready, stored, cp_key):
    ready.fail_all = True

    assert _post(client, cp_key, principal="ghost").status_code == 403
    assert _post(client, cp_key, _body(project="nowhere")).status_code == 403
    assert _post(client, cp_key, principal="u2").status_code == 403


def test_a_decrypt_failure_is_a_clean_500_recorded_as_failed_without_the_cause_in_the_log(
    client, ready, stored, cp_key
):
    with (
        patch.object(SettingsIndexService, "_decrypt_fields", side_effect=ValueError("cipher-text-leak")),
        patch.object(service_module.logger, "error") as error,
    ):
        response = _post(client, cp_key)

    assert response.status_code == 500 and "cipher-text-leak" not in response.text
    assert ready.types == [IntegrationEvent.FAILED]
    assert "cipher-text-leak" not in str(error.call_args_list) and "ValueError" in str(error.call_args_list)


def test_a_sealing_failure_is_a_clean_500_recorded_as_failed(client, ready, stored, cp_key):
    with patch("codemie.service.internal_requests.encryption.AESGCM.encrypt", side_effect=ValueError("plain-leak")):
        response = _post(client, cp_key)

    assert response.status_code == 500 and "plain-leak" not in response.text
    assert ready.types == [IntegrationEvent.FAILED]


def test_the_key_file_is_read_once_and_again_only_after_it_changes(client, ready, stored, cp_key, configured_key):
    real = ApplicationKeyCrypto.from_path
    with patch.object(ApplicationKeyCrypto, "from_path", side_effect=real) as read:
        assert _post(client, cp_key).status_code == 200
        assert _post(client, cp_key).status_code == 200
        assert read.call_count == 1

        stat = configured_key.stat()
        os.utime(configured_key, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
        assert _post(client, cp_key).status_code == 200
        assert read.call_count == 2


# --- signature ------------------------------------------------------------------------------------------------------


def test_signed_by_another_key_is_a_bare_401(client, ready, stored, cp_key, other_key):
    response = _post(client, other_key)

    assert response.status_code == 401
    assert response.json() == {"error": {"message": "Authentication failed", "details": None, "help": None}}
    assert ready.events == []


def test_tampered_body_or_principal_is_401(client, ready, stored, cp_key):
    body = _body()
    headers = _sign(cp_key, body)

    assert client.post(PATH, content=_body(project="other"), headers=headers).status_code == 401
    assert client.post(PATH, content=body, headers=headers | {"X-CP-Principal": "u2"}).status_code == 401


def test_expired_timestamp_is_401(client, ready, stored, cp_key):
    assert _post(client, cp_key, ts=str(int(time.time()) - 31)).status_code == 401


def test_replayed_nonce_is_401(client, ready, stored, cp_key):
    body = _body()
    headers = _sign(cp_key, body)

    assert client.post(PATH, content=body, headers=headers).status_code == 200
    assert client.post(PATH, content=body, headers=headers).status_code == 401


def test_a_signature_that_is_not_base64_is_401(client, ready, stored, cp_key):
    body = _body()
    headers = _sign(cp_key, body) | {"X-CP-Signature": "%%% not base64"}

    assert client.post(PATH, content=body, headers=headers).status_code == 401


@pytest.mark.parametrize("header", ["X-CP-Nonce", "X-CP-Timestamp", "X-CP-Principal", "X-CP-Signature"])
def test_missing_header_is_401(client, ready, stored, cp_key, header):
    body = _body()
    headers = _sign(cp_key, body)
    del headers[header]

    assert client.post(PATH, content=body, headers=headers).status_code == 401


def test_a_registered_key_that_cannot_be_used_is_401_and_the_log_names_no_path(
    client, ready, configured_key, stored, cp_key
):
    configured_key.unlink()
    with patch("codemie.service.internal_requests.base.logger") as log:
        response = _post(client, cp_key)

    assert response.status_code == 401 and str(configured_key) not in str(log.mock_calls) + response.text


# --- who can tell what ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("cause", ["no configured key", "unknown application"])
def test_every_reason_the_route_is_unavailable_answers_the_same_404_to_an_unauthenticated_caller(
    client, ready, other_key, cause, monkeypatch
):
    app_name = "control-plane"
    if cause == "no configured key":
        monkeypatch.setattr(config, "CONTROL_PLANE_PUBLIC_KEY_PATH", None)
    else:
        app_name = "somebody-else"

    wrong_key = _post(client, other_key, app=app_name)
    no_headers = client.post(PATH, content=_body(), headers={"Content-Type": "application/json"})

    assert (wrong_key.status_code, wrong_key.json()) == (404, NOT_FOUND_BODY)
    assert (no_headers.status_code, no_headers.json()) == (404, NOT_FOUND_BODY)


def test_a_registered_caller_is_told_401_not_404(client, ready, cp_key, other_key):
    assert _post(client, other_key).status_code == 401


def test_error_bodies_carry_no_internals(client, ready, stored, cp_key):
    texts = [
        _post(client, cp_key, principal="ghost").text,
        _post(client, cp_key, _body(credential_type="Sonar")).text,
    ]

    assert not any(word in text for text in texts for word in ("control-plane", PROJECT, ".pem"))


# --- body size ------------------------------------------------------------------------------------------------------


def test_a_declared_oversize_body_is_413_before_anything_is_checked(client, ready, stored, cp_key):
    with patch.object(signed_integration_request.InternalIntegrationsService, "MAX_BODY_BYTES", 100):
        response = _post(client, cp_key, _body(project="p" * 200))

    assert response.status_code == 413 and ready.events == []


def test_a_streamed_oversize_body_is_413(client, ready, stored, cp_key):
    def chunks():
        for _ in range(10):
            yield b"x" * 50

    with patch.object(signed_integration_request.InternalIntegrationsService, "MAX_BODY_BYTES", 100):
        response = client.post(PATH, content=chunks(), headers=_sign(cp_key, b"x" * 500))

    assert response.status_code == 413


def test_an_oversize_body_from_an_unregistered_application_is_not_read(client, ready, cp_key):
    with patch.object(signed_integration_request.InternalIntegrationsService, "MAX_BODY_BYTES", 10):
        response = _post(client, cp_key, app="somebody-else")

    assert response.status_code == 404


# --- isolation ------------------------------------------------------------------------------------------------------


def test_loopback_bind_key_does_not_open_the_endpoint(client, ready, stored):
    headers = sign_internal_request("u1") | {"Content-Type": "application/json"}

    assert client.post(PATH, content=_body(), headers=headers).status_code == 404


def test_valid_signature_authenticates_no_other_route(client, ready, cp_key):
    path = "/v1/settings/project"

    response = client.get(path, headers=_sign(cp_key, b"", method="GET"))

    assert response.status_code == 401
