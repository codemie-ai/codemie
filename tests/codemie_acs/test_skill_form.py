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

from typing import NoReturn
from uuid import uuid4

import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient

from codemie.clients.postgres import PostgresClient
from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.models import CreatedByUser
from codemie.rest_api.main import app as main_app
from codemie.rest_api.models.skill import Skill, SkillVisibility
from codemie.rest_api.security.authentication import authenticate, finish_authentication
from codemie.rest_api.security.user import User
from codemie_acs import bootstrap
from codemie_acs.repository.relation import VERBS_LABEL
from codemie_acs.rest_api.schemas import AcsMode
from codemie_acs.rest_api.security import Authorized
from codemie_acs.service.decision import ObjectDecision
from codemie_acs.vocabulary import Grade, ObjectType, PrincipalKind, Verb
from tests.codemie.rest_api.models.mcp_rows_pg_support import Statements
from tests.codemie_acs.acs_rows import add_grant, add_object, write_acs_rows, write_type_rule
from tests.codemie_acs.capture import set_mode
from tests.codemie_acs.legacy_rows import save_skill
from tests.codemie_acs.login import load_user
from tests.codemie_acs.seed import ALPHA, OWNER, Seeded, seed

READ_ROUTE = "/test-skills/{skill_id}"
UPDATE_ROUTE = "/test-skills/{skill_id}/update"
RENAMED_ROUTE = "/test-skills-by-sid/{sid}"
MEMBER = "M"
OUTSIDER = "X"
ROUTE_NOT_FOUND = "Test skill not found"
ROUTE_DENIED = "Test skill denied"
ALL_VERBS = sorted(Verb)
ACCESS_DENIED_CODE = {"acs_code": "access_denied"}
MODE_TABLE = "FROM acs_mode"
SKILLS_TABLE = "FROM skills"
SKILL_SERVERS_TABLE = "FROM skill_mcp_servers"


def _not_found(skill_id: str) -> NoReturn:
    raise ExtendedHTTPException(code=404, message=ROUTE_NOT_FOUND, details=skill_id)


def _denied() -> NoReturn:
    raise ExtendedHTTPException(code=401, message=ROUTE_DENIED)


READ_FORM = Authorized(Skill, "skill.read", _not_found, _denied)
UPDATE_FORM = Authorized(Skill, "skill.update", _not_found, _denied)
RENAMED_FORM = Authorized(Skill, "skill.read", _not_found, _denied, id_param="sid")


def _answer(decision: ObjectDecision) -> dict[str, object]:
    return {"id": decision.object.id, "verbs": sorted(decision.verbs)}


def _client(user: User) -> TestClient:
    test_app = FastAPI()
    test_app.add_exception_handler(ExtendedHTTPException, main_app.exception_handlers[ExtendedHTTPException])
    bootstrap.install(test_app)

    async def with_ending(request: Request) -> User:
        return finish_authentication(request, user)

    test_app.dependency_overrides[authenticate] = with_ending

    @test_app.get(READ_ROUTE)
    def read(decision: ObjectDecision = Depends(READ_FORM)):
        return _answer(decision)

    @test_app.get(UPDATE_ROUTE)
    def update(decision: ObjectDecision = Depends(UPDATE_FORM)):
        return _answer(decision)

    @test_app.get(RENAMED_ROUTE)
    def renamed(decision: ObjectDecision = Depends(RENAMED_FORM)):
        return _answer(decision)

    return TestClient(test_app)


@pytest.fixture
def seeded(sync_engine) -> Seeded:
    return seed(sync_engine)


@pytest.fixture
def skill(seeded) -> Skill:
    owner = seeded.users[OWNER]
    return save_skill(
        project=ALPHA,
        visibility=SkillVisibility.PROJECT,
        created_by=CreatedByUser(id=owner.id, username=owner.username, name=owner.username),
    )


@pytest.fixture
def acs_skill(sync_engine, seeded, skill) -> Skill:
    lifetimes = write_acs_rows(sync_engine, seeded)
    with sync_engine.begin() as connection:
        write_type_rule(connection, ObjectType.SKILL)
    add_object(sync_engine, ObjectType.SKILL, skill.id, seeded.user_id(OWNER), lifetimes[ALPHA])
    return skill


def _get(seeded: Seeded, reader: str, route: str, skill_id: str):
    client = _client(load_user(seeded.users[reader]))
    return client.get(route.replace("{skill_id}", skill_id).replace("{sid}", skill_id))


def _headers_without_date(response) -> dict[str, str]:
    return {name: value for name, value in response.headers.items() if name != "date"}


def _grant_the_project(sync_engine, skill: Skill, grade: Grade) -> None:
    add_grant(sync_engine, skill.id, PrincipalKind.PROJECT, None, grade, ObjectType.SKILL)


@pytest.mark.parametrize(
    ("reader", "verbs"),
    [(OWNER, ALL_VERBS), (MEMBER, sorted([Verb.VIEW, Verb.USE]))],
    ids=["owner", "project-member"],
)
def test_legacy_lets_the_owner_and_a_project_member_read_a_project_skill(reader, verbs, seeded, skill, sync_engine):
    set_mode(sync_engine, AcsMode.LEGACY)

    response = _get(seeded, reader, READ_ROUTE, skill.id)

    assert response.status_code == 200
    assert response.json() == {"id": skill.id, "verbs": verbs}


def test_legacy_lets_the_owner_update_and_answers_a_project_member_with_the_route_denial(seeded, skill, sync_engine):
    set_mode(sync_engine, AcsMode.LEGACY)

    owner = _get(seeded, OWNER, UPDATE_ROUTE, skill.id)
    member = _get(seeded, MEMBER, UPDATE_ROUTE, skill.id)

    assert owner.status_code == 200
    assert owner.json() == {"id": skill.id, "verbs": ALL_VERBS}
    assert member.status_code == 401
    assert member.json()["error"]["message"] == ROUTE_DENIED


def test_legacy_answers_a_user_of_another_project_with_the_route_denial(seeded, skill, sync_engine):
    set_mode(sync_engine, AcsMode.LEGACY)

    response = _get(seeded, OUTSIDER, READ_ROUTE, skill.id)

    assert response.status_code == 401
    assert response.json()["error"]["message"] == ROUTE_DENIED


@pytest.mark.parametrize("mode", [AcsMode.LEGACY, AcsMode.ENFORCE])
def test_a_missing_skill_gets_the_route_not_found(mode, seeded, acs_skill, sync_engine):
    set_mode(sync_engine, mode)
    missing_id = str(uuid4())

    response = _get(seeded, OWNER, READ_ROUTE, missing_id)

    assert response.status_code == 404
    assert response.json()["error"]["message"] == ROUTE_NOT_FOUND
    assert response.json()["error"]["details"] == missing_id


def test_enforce_gives_the_owner_every_verb(seeded, acs_skill, sync_engine):
    set_mode(sync_engine, AcsMode.ENFORCE)

    response = _get(seeded, OWNER, READ_ROUTE, acs_skill.id)

    assert response.status_code == 200
    assert response.json() == {"id": acs_skill.id, "verbs": ALL_VERBS}


def test_enforce_lets_a_member_read_through_a_project_grant(seeded, acs_skill, sync_engine):
    set_mode(sync_engine, AcsMode.ENFORCE)
    _grant_the_project(sync_engine, acs_skill, Grade.VIEW_USE)

    response = _get(seeded, MEMBER, READ_ROUTE, acs_skill.id)

    assert response.status_code == 200
    assert response.json() == {"id": acs_skill.id, "verbs": sorted([Verb.VIEW, Verb.USE])}


@pytest.mark.parametrize("reader", [MEMBER, OUTSIDER], ids=["member-without-grant", "other-project"])
def test_enforce_answers_a_user_with_no_verb_as_for_a_missing_skill(reader, seeded, acs_skill, sync_engine):
    set_mode(sync_engine, AcsMode.ENFORCE)

    refused = _get(seeded, reader, READ_ROUTE, acs_skill.id)
    missing = _get(seeded, reader, READ_ROUTE, str(uuid4()))

    expected = missing.json()
    expected["error"]["details"] = acs_skill.id
    assert refused.status_code == missing.status_code == 404
    assert refused.json() == expected
    assert _headers_without_date(refused) == _headers_without_date(missing)


@pytest.mark.parametrize(
    ("reader", "granted", "missing", "status", "server_loads"),
    [
        (OWNER, False, False, 200, 1),
        (OUTSIDER, False, False, 404, 1),
        (OWNER, False, True, 404, 0),
    ],
    ids=["owner", "no-verb", "missing"],
)
def test_enforce_reads_the_skill_row_and_its_verbs_in_one_statement(
    reader, granted, missing, status, server_loads, seeded, acs_skill, sync_engine
):
    set_mode(sync_engine, AcsMode.ENFORCE)
    if granted:
        _grant_the_project(sync_engine, acs_skill, Grade.VIEW_USE)
    client = _client(load_user(seeded.users[reader]))
    skill_id = str(uuid4()) if missing else acs_skill.id

    with Statements(PostgresClient.get_engine()) as statements:
        response = client.get(READ_ROUTE.replace("{skill_id}", skill_id))

    mode_read, lookup, *loads = statements.sql
    assert response.status_code == status
    assert MODE_TABLE in mode_read
    assert SKILLS_TABLE in lookup
    assert VERBS_LABEL in lookup
    assert len(loads) == server_loads
    assert all(SKILL_SERVERS_TABLE in sql for sql in loads)


def test_enforce_refuses_an_update_to_a_view_only_holder_with_access_denied(seeded, acs_skill, sync_engine):
    set_mode(sync_engine, AcsMode.ENFORCE)
    _grant_the_project(sync_engine, acs_skill, Grade.VIEW)

    read = _get(seeded, MEMBER, READ_ROUTE, acs_skill.id)
    response = _get(seeded, MEMBER, UPDATE_ROUTE, acs_skill.id)

    assert read.status_code == 200
    assert response.status_code == 403
    assert response.json()["error"]["details"] == ACCESS_DENIED_CODE


@pytest.mark.parametrize("mode", [AcsMode.LEGACY])
def test_a_form_with_its_own_id_parameter_reads_the_id_from_that_path_parameter(mode, seeded, acs_skill, sync_engine):
    set_mode(sync_engine, mode)

    response = _get(seeded, OWNER, RENAMED_ROUTE, acs_skill.id)

    assert response.status_code == 200
    assert response.json() == {"id": acs_skill.id, "verbs": ALL_VERBS}
