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

import json
import logging

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, text, update
from sqlalchemy.exc import OperationalError

from codemie.clients.postgres import PostgresClient, get_session
from codemie.configs.logger import logger
from codemie.rest_api.main import app
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.security.user import User
from codemie_acs.models import acs_member, acs_object, acs_subject
from codemie_acs.repository.relation import VERBS_LABEL
from codemie_acs.rest_api.schemas import AcsMode
from codemie_acs.service import facade, native
from codemie_acs.service.context import make_context
from codemie_acs.service.decision import Target, user_abilities
from codemie_acs.service.native import NativeImplementation
from codemie_acs.vocabulary import Grade, PrincipalKind, Verb
from tests.codemie.rest_api.models.mcp_rows_pg_support import Statements
from tests.codemie_acs.acs_rows import add_grant, add_lifetime, end_lifetime, write_acs_rows
from tests.codemie_acs.login import as_user, load_user
from tests.codemie_acs.parity_cases import ALL_ABILITIES, DETAIL_CASES, READ
from tests.codemie_acs.seed import ALPHA, BETA, NAME_GRANTS, SeedUser, seed

SITE = "/v1/assistants/id/{assistant_id}"
MODES = [("enforce", "native")]
IMPLEMENTATIONS = {"native": NativeImplementation}
NO_EXTERNAL_USER_LIMIT = "native ACS has no external-user limit yet"
NO_ADMIN_SCOPE_ACCESS = "native ACS has no admin-scope access yet"
LEFT_OUT = {
    "E-on-P": NO_EXTERNAL_USER_LIMIT,
    "E-on-GL": NO_EXTERNAL_USER_LIMIT,
    "AD-on-P": NO_ADMIN_SCOPE_ACCESS,
    "PA-on-P": NO_ADMIN_SCOPE_ACCESS,
}
HTTP_CASES = [case for case in DETAIL_CASES if not case.via_login and case.id not in LEFT_OUT]
LOGIN_CASES = [case for case in DETAIL_CASES if case.via_login and case.id not in LEFT_OUT]
DETAIL_BY_ID = {case.id: case for case in DETAIL_CASES}
READER = "X"
EXTERNAL = "E"
USE_ONLY = [("X", PrincipalKind.USER), ("M", PrincipalKind.PROJECT)]
USE_ONLY_IDS = ["named-user", "project"]
DISPLAY_NAME = "ACS Alpha"
SERVERS = [
    {"name": "first", "enabled": True, "use_custom_config": False, "mcp_config_id": None, "command": "npx"},
    {"name": "second", "enabled": False, "use_custom_config": False, "mcp_config_id": None, "command": "uvx"},
]


CHECK_FAILED = {"error": {"message": "Access check failed", "details": None, "help": None}}
ACCESS_DENIED = {
    "error": {
        "message": "Access denied",
        "details": {"acs_code": "access_denied"},
        "help": "Please ensure you have the correct role or permissions assigned to your account. "
        "If you believe this is an error, contact your system administrator.",
    }
}


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


@pytest.fixture
def check_failures():
    handler = _Capture()
    logger.handlers.insert(0, handler)
    try:
        yield lambda: [message for message in handler.messages if message.startswith("acs_check_failed:")]
    finally:
        logger.removeHandler(handler)


@pytest.fixture
def seeded(sync_engine):
    return seed(sync_engine)


@pytest.fixture
def lifetimes(sync_engine, seeded):
    return write_acs_rows(sync_engine, seeded)


@pytest.fixture
def client():
    return TestClient(app)


def _set_mode(sync_engine, mode: str) -> None:
    with sync_engine.begin() as conn:
        conn.execute(text("UPDATE acs_mode SET mode = :mode"), {"mode": mode})


def _detail(client: TestClient, seeded, reader: str, assistant_id: str):
    with as_user(load_user(seeded.users[reader])):
        return client.get(f"/v1/assistants/id/{assistant_id}")


def _headers_without_date(response) -> dict[str, str]:
    return {name: value for name, value in response.headers.items() if name != "date"}


def _check(user: User, assistant_id: str, model=Assistant):
    return facade.check(
        make_context(user, "corr"), "assistant.read", Target("assistant", assistant_id), SITE, model=model
    )


def _login_user(seed_user: SeedUser) -> User:
    return User(
        id=seed_user.id,
        username=seed_user.username,
        name=seed_user.username,
        email=seed_user.email,
        project_names=list(seed_user.projects),
    )


def _set_subject(sync_engine, subject_id: str, **values) -> None:
    with sync_engine.begin() as conn:
        conn.execute(update(acs_subject).where(acs_subject.c.id == subject_id).values(**values))


def _drop_subject(sync_engine, subject_id: str) -> None:
    with sync_engine.begin() as conn:
        conn.execute(delete(acs_member).where(acs_member.c.subject_id == subject_id))
        conn.execute(delete(acs_subject).where(acs_subject.c.id == subject_id))


def _move_object(sync_engine, object_id: str, project_key: int) -> None:
    with sync_engine.begin() as conn:
        conn.execute(update(acs_object).where(acs_object.c.id == object_id).values(project_key=project_key))


def _set_owner(sync_engine, object_id: str, owner_id: str) -> None:
    with sync_engine.begin() as conn:
        conn.execute(update(acs_object).where(acs_object.c.id == object_id).values(owner_id=owner_id))


def _alpha_members(seeded) -> list[str]:
    return [user.id for user in seeded.users.values() if ALPHA in (*user.projects, *user.admin_projects)]


def _grant_the_reader_p(sync_engine, seeded) -> None:
    add_grant(sync_engine, seeded.assistant_id("P"), PrincipalKind.USER, seeded.user_id(READER))


def _grant_use_only_on_p(sync_engine, seeded, reader: str, kind: PrincipalKind) -> None:
    principal_id = seeded.user_id(reader) if kind is PrincipalKind.USER else None
    add_grant(sync_engine, seeded.assistant_id("P"), kind, principal_id, Grade.USE)


@pytest.mark.parametrize("case", HTTP_CASES, ids=[case.id for case in HTTP_CASES])
@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_native_detail_parity(mode, implementation, case, seeded, lifetimes, client, sync_engine):
    _set_mode(sync_engine, mode)

    response = _detail(client, seeded, case.user, seeded.assistant_id(case.assistant))

    assert response.status_code == (200 if case.verdict else 404)
    assert isinstance(facade.implementation(AcsMode(mode)), IMPLEMENTATIONS[implementation])
    if response.status_code == 200:
        assert response.json()["id"] == seeded.assistant_id(case.assistant)
        assert response.json()["user_abilities"] == case.user_abilities


@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_no_verb_answers_with_the_headers_and_body_of_a_missing_id(
    mode, implementation, seeded, lifetimes, client, sync_engine
):
    _set_mode(sync_engine, mode)
    stored_id = seeded.assistant_id("P")
    missing_id = seeded.missing_assistant_id

    refused = _detail(client, seeded, READER, stored_id)
    missing = _detail(client, seeded, READER, missing_id)

    assert len(missing_id) == len(stored_id)
    assert refused.status_code == 404
    assert missing.status_code == 404
    assert refused.json() == json.loads(missing.text.replace(missing_id, stored_id))
    assert _headers_without_date(refused) == _headers_without_date(missing)
    assert "acs_code" not in refused.text


def test_the_native_lookup_finds_the_object_by_the_id_column_of_the_target(seeded):
    assistant = Assistant.get_by_id(seeded.assistant_id("P"))
    context = make_context(load_user(seeded.users["O"]), "corr")

    by_name = NativeImplementation().check_object(
        context, "assistant.read", Target("assistant", assistant.name, id_column="name"), Assistant
    )
    by_id = NativeImplementation().check_object(
        context, "assistant.read", Target("assistant", assistant.name), Assistant
    )

    assert by_name.found is True
    assert by_name.verbs == frozenset()
    assert by_id.found is False


@pytest.mark.parametrize("case", LOGIN_CASES, ids=[case.id for case in LOGIN_CASES])
@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_native_detail_parity_at_implementation_level(mode, implementation, case, seeded, lifetimes, sync_engine):
    _set_mode(sync_engine, mode)

    decision = _check(_login_user(seeded.users[case.user]), seeded.assistant_id(case.assistant))

    assert isinstance(facade.implementation(AcsMode(mode)), IMPLEMENTATIONS[implementation])
    assert decision.found is True
    assert decision.allowed is case.verdict
    assert user_abilities(decision) == case.user_abilities


def test_each_detail_case_runs_natively_or_is_left_out_with_its_reason():
    run = {case.id for case in (*HTTP_CASES, *LOGIN_CASES)}

    assert run.isdisjoint(LEFT_OUT)
    assert run | set(LEFT_OUT) == set(DETAIL_BY_ID)
    assert set(LEFT_OUT.values()) == {NO_EXTERNAL_USER_LIMIT, NO_ADMIN_SCOPE_ACCESS}


@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_e_on_gl_is_allowed_natively_where_legacy_refuses_without_the_external_user_limit(
    mode, implementation, seeded, lifetimes, client, sync_engine
):
    case = DETAIL_BY_ID["E-on-GL"]
    _set_mode(sync_engine, mode)

    response = _detail(client, seeded, case.user, seeded.assistant_id(case.assistant))

    assert LEFT_OUT[case.id] == NO_EXTERNAL_USER_LIMIT
    assert case.legacy_status == 401
    assert response.status_code == 200
    assert response.json()["user_abilities"] == [READ]


@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_a_native_only_named_grant_opens_the_detail(mode, implementation, seeded, lifetimes, client, sync_engine):
    _set_mode(sync_engine, mode)
    _grant_the_reader_p(sync_engine, seeded)

    response = _detail(client, seeded, READER, seeded.assistant_id("P"))

    assert DETAIL_BY_ID[f"{READER}-on-P"].legacy_status == 401
    assert response.status_code == 200
    assert response.json()["user_abilities"] == [READ]


@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_a_named_grant_to_an_external_subject_gives_nothing(
    mode, implementation, seeded, lifetimes, client, sync_engine
):
    _set_mode(sync_engine, mode)
    _grant_the_reader_p(sync_engine, seeded)
    _set_subject(sync_engine, seeded.user_id(READER), external=True)

    response = _detail(client, seeded, READER, seeded.assistant_id("P"))

    assert response.status_code == 404


@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_a_named_grant_to_a_missing_subject_gives_nothing(mode, implementation, seeded, lifetimes, client, sync_engine):
    _set_mode(sync_engine, mode)
    _grant_the_reader_p(sync_engine, seeded)
    _drop_subject(sync_engine, seeded.user_id(READER))

    response = _detail(client, seeded, READER, seeded.assistant_id("P"))

    assert response.status_code == 404


@pytest.mark.parametrize("assistant", ["P", "GL"])
@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_an_inactive_subject_gets_nothing(mode, implementation, assistant, seeded, lifetimes, client, sync_engine):
    _set_mode(sync_engine, mode)
    _grant_the_reader_p(sync_engine, seeded)
    _set_subject(sync_engine, seeded.user_id(READER), active=False)

    response = _detail(client, seeded, READER, seeded.assistant_id(assistant))

    assert response.status_code == 404


@pytest.mark.parametrize(("reader", "assistant"), [("O", "P"), ("G", "P"), ("M", "S"), ("X", "GL")])
@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_an_ended_lifetime_gives_nothing_beside_a_new_lifetime_of_the_same_project(
    mode, implementation, reader, assistant, seeded, lifetimes, client, sync_engine
):
    _set_mode(sync_engine, mode)
    end_lifetime(sync_engine, lifetimes[ALPHA])
    add_lifetime(sync_engine, _alpha_members(seeded))

    response = _detail(client, seeded, reader, seeded.assistant_id(assistant))

    assert response.status_code == 404


@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_a_member_of_only_the_new_lifetime_reads_a_shared_object_on_it_through_the_project_branch(
    mode, implementation, seeded, lifetimes, client, sync_engine
):
    _set_mode(sync_engine, mode)
    before = _detail(client, seeded, READER, seeded.assistant_id("S"))
    end_lifetime(sync_engine, lifetimes[ALPHA])
    renewed = add_lifetime(sync_engine, [seeded.user_id(READER)])
    _move_object(sync_engine, seeded.assistant_id("S"), renewed)

    response = _detail(client, seeded, READER, seeded.assistant_id("S"))

    assert seeded.assistants["S"].shared
    assert READER not in NAME_GRANTS["S"]
    assert before.status_code == 404
    assert response.status_code == 200
    assert response.json()["user_abilities"] == [READ]


@pytest.mark.parametrize(("reader", "kind"), USE_ONLY, ids=USE_ONLY_IDS)
@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_a_use_only_grant_does_not_open_the_detail(
    mode, implementation, reader, kind, seeded, lifetimes, client, sync_engine
):
    _set_mode(sync_engine, mode)
    _grant_use_only_on_p(sync_engine, seeded, reader, kind)

    response = _detail(client, seeded, reader, seeded.assistant_id("P"))
    decision = _check(load_user(seeded.users[reader]), seeded.assistant_id("P"))

    assert DETAIL_BY_ID[f"{reader}-on-P"].verdict is False
    assert decision.found is True
    assert decision.verbs == frozenset({Verb.USE})
    assert decision.allowed is False
    assert response.status_code == 403
    assert response.json() == ACCESS_DENIED


@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_an_external_owner_gets_every_verb(mode, implementation, seeded, lifetimes, client, sync_engine):
    _set_mode(sync_engine, mode)
    before = _detail(client, seeded, EXTERNAL, seeded.assistant_id("W"))
    _set_owner(sync_engine, seeded.assistant_id("W"), seeded.user_id(EXTERNAL))

    response = _detail(client, seeded, EXTERNAL, seeded.assistant_id("W"))

    assert load_user(seeded.users[EXTERNAL]).is_external_user
    assert before.status_code == 404
    assert response.status_code == 200
    assert response.json()["user_abilities"] == ALL_ABILITIES


@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_an_external_member_of_the_live_lifetime_reads_a_shared_object_through_the_project_branch(
    mode, implementation, seeded, lifetimes, client, sync_engine
):
    _set_mode(sync_engine, mode)
    before = _detail(client, seeded, EXTERNAL, seeded.assistant_id("S"))
    _move_object(sync_engine, seeded.assistant_id("S"), lifetimes[BETA])

    response = _detail(client, seeded, EXTERNAL, seeded.assistant_id("S"))

    assert seeded.users[EXTERNAL].projects == (BETA,)
    assert EXTERNAL not in NAME_GRANTS["S"]
    assert before.status_code == 404
    assert response.status_code == 200
    assert response.json()["user_abilities"] == [READ]


@pytest.mark.parametrize(
    ("reader", "assistant", "after_the_mode_read"),
    [("O", "P", 2), ("X", "P", 1), ("O", None, 1)],
    ids=["allowed", "refused", "missing"],
)
@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_the_lookup_is_one_statement_and_only_an_allowed_row_costs_one_more(
    mode, implementation, reader, assistant, after_the_mode_read, seeded, lifetimes, sync_engine
):
    _set_mode(sync_engine, mode)
    user = load_user(seeded.users[reader])
    assistant_id = seeded.missing_assistant_id if assistant is None else seeded.assistant_id(assistant)

    with Statements(PostgresClient.get_engine()) as statements:
        decision = _check(user, assistant_id)

    mode_read, lookup, *row_step = statements.sql
    assert "FROM acs_mode" in mode_read
    assert len(statements.sql) == 1 + after_the_mode_read
    assert "FROM assistants" in lookup
    assert VERBS_LABEL in lookup
    assert [sql for sql in row_step if "FROM assistant_mcp_servers" in sql] == row_step
    assert decision.allowed is (after_the_mode_read == 2)


@pytest.mark.parametrize(
    ("reader", "assistant", "found", "steps"),
    [("O", "P", True, 1), ("X", "P", True, 0), ("O", None, False, 0)],
    ids=["allowed", "refused", "missing"],
)
@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_the_row_step_runs_only_for_an_allowed_row_without_the_verbs_column(
    mode, implementation, reader, assistant, found, steps, seeded, lifetimes, sync_engine
):
    stepped: list[tuple] = []

    class RecordingModel:
        find_by_id = Assistant.find_by_id
        lookup_select = Assistant.lookup_select

        @staticmethod
        def lookup_row(row):
            stepped.append(tuple(row))
            return Assistant.lookup_row(row)

    _set_mode(sync_engine, mode)
    assistant_id = seeded.missing_assistant_id if assistant is None else seeded.assistant_id(assistant)

    decision = _check(load_user(seeded.users[reader]), assistant_id, model=RecordingModel)

    assert decision.found is found
    assert len(stepped) == steps
    assert all(len(row) == 2 for row in stepped)
    assert (decision.object is not None) is bool(steps)
    if steps:
        assert decision.object.id == assistant_id


@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_the_native_detail_response_has_the_mcp_servers_and_the_display_name(
    mode, implementation, seeded, lifetimes, client, sync_engine
):
    _set_mode(sync_engine, mode)
    with sync_engine.begin() as conn:
        conn.execute(
            text("UPDATE applications SET display_name = :display_name WHERE name = :name"),
            {"display_name": DISPLAY_NAME, "name": ALPHA},
        )
    with get_session() as session:
        stored = session.get(Assistant, seeded.assistant_id("P"))
        stored.mcp_servers = SERVERS
        session.add(stored)
        session.commit()

    response = _detail(client, seeded, "O", seeded.assistant_id("P"))

    assert response.status_code == 200
    assert response.json()["display_name"] == DISPLAY_NAME
    assert [server["name"] for server in response.json()["mcp_servers"]] == ["first", "second"]


def _failing_session():
    raise OperationalError("SELECT 1", {}, Exception("connection lost"))


def _failing_row(row):
    raise OperationalError("SELECT 1", {}, Exception("connection lost"))


@pytest.mark.parametrize(
    ("patched", "replacement"),
    [(native, _failing_session), (Assistant, _failing_row)],
    ids=["access-lookup", "object-load"],
)
def test_a_failing_check_in_enforce_gives_the_acs_500(
    patched, replacement, seeded, lifetimes, client, sync_engine, check_failures, monkeypatch
):
    _set_mode(sync_engine, "enforce")
    name = "get_session" if patched is native else "lookup_row"
    monkeypatch.setattr(patched, name, replacement)
    assistant_id = seeded.assistant_id("P")

    response = _detail(client, seeded, "O", assistant_id)

    assert response.status_code == 500
    assert response.json() == CHECK_FAILED
    assert len(check_failures()) == 1
    assert "cause=object check failed" in check_failures()[0]
    assert SITE in check_failures()[0]
    assert assistant_id not in check_failures()[0]
