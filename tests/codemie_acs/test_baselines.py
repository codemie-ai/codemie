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
from httpx import AsyncClient

from codemie.rest_api.security import authentication
from codemie_acs.service.context import AcsChannel, SubjectType
from tests.codemie_acs.capture import statements
from tests.codemie_acs.login import as_user, idp_headers, load_user, signed_headers, teams_headers
from tests.codemie_acs.parity_cases import ALL_ABILITIES
from tests.codemie_acs.seed import TEAMS_BOT


async def _detail(client: AsyncClient, assistant_id: str, headers: dict[str, str]):
    return await client.get(f"/v1/assistants/id/{assistant_id}", headers=headers)


def _assert_request_context(
    contexts,
    request_id: str,
    channel: AcsChannel = AcsChannel.USER_TOKEN,
    credential_subject_empty: bool = False,
) -> None:
    assert len(contexts) == 1
    context = contexts[0]
    assert context.subject_type is SubjectType.USER
    assert context.correlation_id == request_id
    assert context.credential_subject is (None if credential_subject_empty else context.effective_subject)
    assert context.delegation_source is None
    assert context.channel is channel


@pytest.mark.asyncio
async def test_owner_reads_p_through_idp_login(monkeypatch, seeded, async_client, contexts):
    request_id = str(uuid4())
    headers = {**idp_headers(monkeypatch, seeded.users["O"]), "X-Request-ID": request_id}

    response = await _detail(async_client, seeded.assistant_id("P"), headers)

    assert response.status_code == 200
    assert response.json()["user_abilities"] == ALL_ABILITIES
    _assert_request_context(contexts, request_id)
    assert contexts[0].caller.id == seeded.users["O"].id
    assert contexts[0].effective_subject.id == seeded.users["O"].id


@pytest.mark.asyncio
async def test_owner_reads_p_through_teams_impersonation(monkeypatch, seeded, async_client, contexts):
    request_id = str(uuid4())
    headers = {**teams_headers(monkeypatch, seeded.users[TEAMS_BOT], seeded.users["O"]), "X-Request-ID": request_id}

    response = await _detail(async_client, seeded.assistant_id("P"), headers)

    assert response.status_code == 200
    assert response.json()["user_abilities"] == ALL_ABILITIES
    _assert_request_context(contexts, request_id, channel=AcsChannel.TEAMS)
    assert contexts[0].caller.id == seeded.users[TEAMS_BOT].id
    assert contexts[0].effective_subject.id == seeded.users["O"].id
    assert contexts[0].credential_subject.id == seeded.users["O"].id


@pytest.mark.asyncio
async def test_owner_reads_p_through_signed_internal_call(seeded, async_client, contexts):
    request_id = str(uuid4())
    headers = {**signed_headers(seeded.users["O"]), "X-Request-ID": request_id}

    response = await _detail(async_client, seeded.assistant_id("P"), headers)

    assert response.status_code == 200
    assert response.json()["user_abilities"] == ALL_ABILITIES
    _assert_request_context(contexts, request_id, channel=AcsChannel.SIGNED_LOOPBACK, credential_subject_empty=True)
    assert contexts[0].caller.id == seeded.users["O"].id
    assert contexts[0].effective_subject.id == seeded.users["O"].id


def _identity(context) -> tuple:
    return (
        context.caller.id,
        context.effective_subject.id,
        context.credential_subject.id,
        context.delegation_source,
        context.subject_type,
        context.channel,
    )


@pytest.mark.asyncio
async def test_authenticate_as_gives_the_context_of_a_token_login(monkeypatch, seeded, async_client, contexts):
    request_id = str(uuid4())
    owner = load_user(seeded.users["O"])

    token_response = await _detail(
        async_client,
        seeded.assistant_id("P"),
        {**idp_headers(monkeypatch, seeded.users["O"]), "X-Request-ID": request_id},
    )
    with as_user(owner):
        seam_response = await _detail(async_client, seeded.assistant_id("P"), {"X-Request-ID": request_id})

    assert token_response.status_code == seam_response.status_code == 200
    assert len(contexts) == 2
    assert _identity(contexts[0]) == _identity(contexts[1])
    assert contexts[0].correlation_id == contexts[1].correlation_id == request_id
    assert contexts[1].channel is AcsChannel.USER_TOKEN


@pytest.mark.asyncio
async def test_deactivated_grantee_fails_at_authentication(monkeypatch, seeded, async_client, contexts):
    response = await _detail(async_client, seeded.assistant_id("P"), idp_headers(monkeypatch, seeded.users["D"]))

    assert response.status_code == 401
    assert contexts == []
    assert response.json() == {"error": {"message": "Account is deactivated", "details": None, "help": None}}


async def _user_route_statements(client: AsyncClient, headers: dict[str, str]) -> list[str]:
    with statements() as executed:
        response = await client.get("/v1/user", headers=headers)
    assert response.status_code == 200
    return executed


def _login_headers(login: str, monkeypatch, seeded) -> dict[str, str]:
    if login == "teams":
        return teams_headers(monkeypatch, seeded.users[TEAMS_BOT], seeded.users["O"])
    if login == "signed":
        return signed_headers(seeded.users["O"])
    return idp_headers(monkeypatch, seeded.users["O"])


@pytest.mark.parametrize("login", ["idp", "teams", "signed"])
@pytest.mark.asyncio
async def test_the_context_step_adds_no_statement_to_an_authenticated_route_that_only_reads(
    login, monkeypatch, seeded, async_client, contexts
):
    warm = await async_client.get("/v1/user", headers=_login_headers(login, monkeypatch, seeded))
    assert warm.status_code == 200
    contexts.clear()

    with_context = await _user_route_statements(async_client, _login_headers(login, monkeypatch, seeded))
    with monkeypatch.context() as patched:
        patched.setattr(authentication, "attach_request_context", lambda *args, **kwargs: None)
        without_context = await _user_route_statements(async_client, _login_headers(login, monkeypatch, seeded))

    assert len(contexts) == 1
    assert without_context
    assert with_context == without_context
