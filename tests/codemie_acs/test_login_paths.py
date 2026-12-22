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

from __future__ import annotations

from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient

from codemie.rest_api.main import app
from codemie.rest_api.security.authentication import authenticate
from codemie.service.security.principal_token_resolver import PrincipalType, resolve_current_bearer_token
from codemie.service.user.authentication_service import clear_auth_token_cache
from codemie_acs import api
from codemie_acs.service.context import AcsChannel, SubjectType
from tests.codemie_acs.capture import statements
from tests.codemie_acs.login import (
    CLIENT_TOKEN_HEADER,
    as_user,
    bff_headers,
    both_tokens_headers,
    external_idp_headers,
    idp_headers,
    load_user,
    signed_headers,
    teams_headers,
)
from tests.codemie_acs.parity_cases import DETAIL_CASES, LIST_CASES
from tests.codemie_acs.seed import TEAMS_BOT, seed

NEW_LOGINS = {
    "external-idp": external_idp_headers,
    "bff": bff_headers,
    "both-tokens": both_tokens_headers,
}


@pytest.fixture
def seeded(sync_engine):
    return seed(sync_engine)


@pytest_asyncio.fixture
async def client():
    clear_auth_token_cache()
    assert authenticate not in app.dependency_overrides
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://acs.test") as http:
        yield http
    clear_auth_token_cache()


def _assert_one_user_context(contexts, user_id: str, channel: AcsChannel, request_id: str) -> None:
    assert len(contexts) == 1
    context = contexts[0]
    assert context.caller.id == user_id
    assert context.effective_subject.id == user_id
    assert context.credential_subject.id == user_id
    assert context.channel is channel
    assert context.subject_type is SubjectType.USER
    assert context.correlation_id == request_id
    assert context.delegation_source is None


@pytest.mark.parametrize(
    ("login", "channel"),
    [
        (external_idp_headers, AcsChannel.USER_TOKEN),
        (bff_headers, AcsChannel.CLIENT_TOKEN),
        (both_tokens_headers, AcsChannel.CLIENT_TOKEN),
    ],
    ids=["external-idp", "bff", "both-tokens"],
)
@pytest.mark.asyncio
async def test_an_idp_login_gets_the_channel_of_its_tokens(login, channel, monkeypatch, seeded, client, contexts):
    request_id = str(uuid4())
    headers = {**login(monkeypatch, seeded.users["O"]), "X-Request-ID": request_id}

    response = await client.get(f"/v1/assistants/id/{seeded.assistant_id('P')}", headers=headers)

    assert response.status_code == 200
    _assert_one_user_context(contexts, seeded.users["O"].id, channel, request_id)


@pytest.mark.asyncio
async def test_a_service_account_login_is_a_user_token(monkeypatch, seeded, client, contexts):
    request_id = str(uuid4())
    headers = {**idp_headers(monkeypatch, seeded.users[TEAMS_BOT]), "X-Request-ID": request_id}

    response = await client.get("/v1/user", headers=headers)

    assert response.status_code == 200
    _assert_one_user_context(contexts, seeded.users[TEAMS_BOT].id, AcsChannel.USER_TOKEN, request_id)


def _bearer_app() -> FastAPI:
    bearer_app = FastAPI()

    @bearer_app.get("/bearer")
    async def bearer(_user=Depends(authenticate)):
        return list(resolve_current_bearer_token())

    return bearer_app


@pytest.mark.parametrize(
    ("login", "header", "principal_type"),
    [
        (bff_headers, CLIENT_TOKEN_HEADER, PrincipalType.CLIENT),
        (both_tokens_headers, "Authorization", PrincipalType.USER),
    ],
    ids=["bff-sends-the-client-token", "both-tokens-send-the-user-token"],
)
@pytest.mark.asyncio
async def test_the_outbound_token_choice_is_unchanged(login, header, principal_type, monkeypatch, seeded):
    clear_auth_token_cache()
    headers = login(monkeypatch, seeded.users["O"])
    sent = headers[header].removeprefix("Bearer ")

    async with AsyncClient(transport=ASGITransport(app=_bearer_app()), base_url="http://acs.test") as http:
        response = await http.get("/bearer", headers=headers)

    assert response.status_code == 200
    assert response.json() == [sent, principal_type]


async def _route_response(client: AsyncClient, route: str, headers: dict[str, str]):
    response = await client.get(route, headers=headers)
    return response.status_code, response.json()


def _assert_recorded_response(response, route: str, user: str, seeded) -> None:
    status, body = response
    if route == "detail":
        case = next(c for c in DETAIL_CASES if c.user == user and c.assistant == "P" and not c.via_login)
        assert status == case.legacy_status
        if status == 200:
            assert body["user_abilities"] == case.user_abilities
        return
    case = next(c for c in LIST_CASES if c.user == user and c.scope is None and c.project is None and c.per_page == 100)
    assert status == 200
    assert {seeded.assistant_key(entry["id"]) for entry in body["data"]} == case.assistants
    assert body["pagination"]["total"] == case.total
    for entry in body["data"]:
        assert entry["user_abilities"] == case.abilities[seeded.assistant_key(entry["id"])]


@pytest.mark.parametrize("login", NEW_LOGINS.values(), ids=NEW_LOGINS.keys())
@pytest.mark.parametrize("user", ["O", "X"])
@pytest.mark.parametrize("route", ["detail", "list"])
@pytest.mark.asyncio
async def test_a_new_login_gets_the_legacy_response_of_the_local_login(login, user, route, monkeypatch, seeded, client):
    path = f"/v1/assistants/id/{seeded.assistant_id('P')}" if route == "detail" else "/v1/assistants"

    local = await _route_response(client, path, idp_headers(monkeypatch, seeded.users[user]))
    new = await _route_response(client, path, login(monkeypatch, seeded.users[user]))

    assert new == local
    _assert_recorded_response(new, route, user, seeded)


def _route_path(route: str, seeded) -> str:
    return f"/v1/assistants/id/{seeded.assistant_id('P')}" if route == "detail" else "/v1/assistants"


def _forwarded_login_headers(login: str, monkeypatch, seeded, user: str) -> dict[str, str]:
    if login == "teams":
        return teams_headers(monkeypatch, seeded.users[TEAMS_BOT], seeded.users[user])
    return signed_headers(seeded.users[user])


@pytest.mark.parametrize("login", ["teams", "signed"])
@pytest.mark.parametrize("user", ["O", "X"])
@pytest.mark.parametrize("route", ["detail", "list"])
@pytest.mark.asyncio
async def test_a_teams_or_signed_request_gets_the_legacy_response_of_the_local_login(
    login, user, route, monkeypatch, seeded, client
):
    path = _route_path(route, seeded)

    local = await _route_response(client, path, idp_headers(monkeypatch, seeded.users[user]))
    forwarded = await _route_response(client, path, _forwarded_login_headers(login, monkeypatch, seeded, user))

    assert forwarded == local
    _assert_recorded_response(forwarded, route, user, seeded)


@pytest.mark.parametrize("route", ["detail", "list"])
@pytest.mark.asyncio
async def test_a_service_account_token_gets_the_legacy_response_of_the_account(route, monkeypatch, seeded, client):
    path = _route_path(route, seeded)

    token = await _route_response(client, path, idp_headers(monkeypatch, seeded.users[TEAMS_BOT]))
    with as_user(load_user(seeded.users[TEAMS_BOT])):
        seam = await _route_response(client, path, {})

    assert token == seam
    assert token[0] == (200 if route == "list" else 401)


async def _user_route_statements(client: AsyncClient, headers: dict[str, str]) -> list[str]:
    with statements() as executed:
        response = await client.get("/v1/user", headers=headers)
    assert response.status_code == 200
    return executed


@pytest.mark.parametrize("login", NEW_LOGINS.values(), ids=NEW_LOGINS.keys())
@pytest.mark.asyncio
async def test_the_context_step_adds_no_statement_to_a_new_login(login, monkeypatch, seeded, client, contexts):
    warm = await client.get("/v1/user", headers=login(monkeypatch, seeded.users["O"]))
    assert warm.status_code == 200
    contexts.clear()

    with_context = await _user_route_statements(client, login(monkeypatch, seeded.users["O"]))
    with monkeypatch.context() as patched:
        patched.setattr(api, "attach_request_context", lambda *args, **kwargs: None)
        without_context = await _user_route_statements(client, login(monkeypatch, seeded.users["O"]))

    assert len(contexts) == 1
    assert with_context
    assert with_context == without_context
    assert [statement for statement in with_context if "acs_mode" in statement] == []
