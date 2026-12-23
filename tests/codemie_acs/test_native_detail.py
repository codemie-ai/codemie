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
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, text, update
from sqlalchemy.exc import OperationalError

from codemie.clients.postgres import PostgresClient, get_session
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.security.user import User
from codemie_acs.models import acs_assignment, acs_member, acs_object, acs_subject
from codemie_acs.repository import relation
from codemie_acs.repository.relation import VERBS_LABEL
from codemie_acs.service import facade, native, statements
from codemie_acs.service.context import make_context
from codemie_acs.service.decision import Target, user_abilities
from codemie_acs.service.native import NativeImplementation
from codemie_acs.vocabulary import (
    Grade,
    ObjectType,
    OperationVerb,
    OverrideEffect,
    PermissionClass,
    PrincipalKind,
    RolePermissionSource,
    SubjectType,
    Verb,
)
from tests.codemie.rest_api.models.mcp_rows_pg_support import Statements
from tests.codemie_acs.acs_rows import (
    add_assignment,
    add_grant,
    add_lifetime,
    add_object,
    add_override,
    add_permission,
    add_role,
    assign_permissions,
    end_lifetime,
    set_operation,
)
from tests.codemie_acs.login import as_user, load_user
from tests.codemie_acs.parity_cases import ALL_ABILITIES, DETAIL_CASES, READ
from tests.codemie_acs.seed import ALPHA, BETA, NAME_GRANTS, SeedUser

SITE = "/v1/assistants/id/{assistant_id}"
NO_EXTERNAL_USER_LIMIT = "native ACS has no external-user limit yet"
LEFT_OUT = {
    "E-on-P": NO_EXTERNAL_USER_LIMIT,
    "E-on-GL": NO_EXTERNAL_USER_LIMIT,
}
HTTP_CASES = [case for case in DETAIL_CASES if not case.via_login and case.id not in LEFT_OUT]
LOGIN_CASES = [case for case in DETAIL_CASES if case.via_login and case.id not in LEFT_OUT]
DETAIL_BY_ID = {case.id: case for case in DETAIL_CASES}
READER = "X"
EXTERNAL = "E"
USE_ONLY = [("X", PrincipalKind.USER), ("M", PrincipalKind.PROJECT)]
USE_ONLY_IDS = ["named-user", "project"]
DISPLAY_NAME = "ACS Alpha"
PROJECT_ADMIN = "PA"
OWNER_KEY = "O"
PLATFORM_ADMIN = "AD"
ANY_TYPES = [target_type for target_type in ObjectType if target_type is not ObjectType.CONVERSATION]
EVERY_VERB = {verb.name for verb in Verb}
ONLY_ANY_ROLE = "only-any"
MANAGE_ANY = "assistant:manage-any"
EDIT_ANY = "assistant:edit-any"
ASSISTANT_READ = "assistant:read"
PLATFORM_READ = "platform:read-remapped"
VIEW_GRANTEE = "G"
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

pytestmark = pytest.mark.usefixtures("shipped_registry")


@pytest.fixture(autouse=True)
def enforce_mode(sync_engine):
    _set_mode(sync_engine, "enforce")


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
        conn.execute(delete(acs_assignment).where(acs_assignment.c.subject_id == subject_id))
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
def test_native_detail_parity(case, seeded, lifetimes, client):
    response = _detail(client, seeded, case.user, seeded.assistant_id(case.assistant))

    assert response.status_code == (200 if case.verdict else 404)
    if response.status_code == 200:
        assert response.json()["id"] == seeded.assistant_id(case.assistant)
        assert response.json()["user_abilities"] == case.user_abilities


def test_no_verb_answers_with_the_headers_and_body_of_a_missing_id(seeded, lifetimes, client):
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
def test_native_detail_parity_at_implementation_level(case, seeded, lifetimes):
    decision = _check(_login_user(seeded.users[case.user]), seeded.assistant_id(case.assistant))

    assert decision.found is True
    assert decision.allowed is case.verdict
    assert user_abilities(decision) == case.user_abilities


def test_each_detail_case_runs_natively_or_is_left_out_with_its_reason():
    run = {case.id for case in (*HTTP_CASES, *LOGIN_CASES)}

    assert run.isdisjoint(LEFT_OUT)
    assert run | set(LEFT_OUT) == set(DETAIL_BY_ID)
    assert set(LEFT_OUT.values()) == {NO_EXTERNAL_USER_LIMIT}


def test_e_on_gl_is_allowed_natively_where_legacy_refuses_without_the_external_user_limit(seeded, lifetimes, client):
    case = DETAIL_BY_ID["E-on-GL"]

    response = _detail(client, seeded, case.user, seeded.assistant_id(case.assistant))

    assert LEFT_OUT[case.id] == NO_EXTERNAL_USER_LIMIT
    assert case.legacy_status == 401
    assert response.status_code == 200
    assert response.json()["user_abilities"] == [READ]


def test_a_native_only_named_grant_opens_the_detail(seeded, lifetimes, client, sync_engine):
    _grant_the_reader_p(sync_engine, seeded)

    response = _detail(client, seeded, READER, seeded.assistant_id("P"))

    assert DETAIL_BY_ID[f"{READER}-on-P"].legacy_status == 401
    assert response.status_code == 200
    assert response.json()["user_abilities"] == [READ]


def test_a_named_grant_to_an_external_subject_gives_nothing(seeded, lifetimes, client, sync_engine):
    _grant_the_reader_p(sync_engine, seeded)
    _set_subject(sync_engine, seeded.user_id(READER), external=True)

    response = _detail(client, seeded, READER, seeded.assistant_id("P"))

    assert response.status_code == 404


def test_a_named_grant_to_a_missing_subject_gives_nothing(seeded, lifetimes, client, sync_engine):
    _grant_the_reader_p(sync_engine, seeded)
    _drop_subject(sync_engine, seeded.user_id(READER))

    response = _detail(client, seeded, READER, seeded.assistant_id("P"))

    assert response.status_code == 404


@pytest.mark.parametrize("assistant", ["P", "GL"])
def test_an_inactive_subject_gets_nothing(assistant, seeded, lifetimes, client, sync_engine):
    _grant_the_reader_p(sync_engine, seeded)
    _set_subject(sync_engine, seeded.user_id(READER), active=False)

    response = _detail(client, seeded, READER, seeded.assistant_id(assistant))

    assert response.status_code == 404


@pytest.mark.parametrize(("reader", "assistant"), [("O", "P"), ("G", "P"), ("M", "S"), ("X", "GL")])
def test_an_ended_lifetime_gives_nothing_beside_a_new_lifetime_of_the_same_project(
    reader, assistant, seeded, lifetimes, client, sync_engine
):
    end_lifetime(sync_engine, lifetimes[ALPHA])
    add_lifetime(sync_engine, _alpha_members(seeded))

    response = _detail(client, seeded, reader, seeded.assistant_id(assistant))

    assert response.status_code == 404


def test_a_member_of_only_the_new_lifetime_reads_a_shared_object_on_it_through_the_project_branch(
    seeded, lifetimes, client, sync_engine
):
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
def test_a_use_only_grant_does_not_open_the_detail(reader, kind, seeded, lifetimes, client, sync_engine):
    _grant_use_only_on_p(sync_engine, seeded, reader, kind)

    response = _detail(client, seeded, reader, seeded.assistant_id("P"))
    decision = _check(load_user(seeded.users[reader]), seeded.assistant_id("P"))

    assert DETAIL_BY_ID[f"{reader}-on-P"].verdict is False
    assert decision.found is True
    assert decision.verbs == frozenset({Verb.USE})
    assert decision.allowed is False
    assert response.status_code == 403
    assert response.json() == ACCESS_DENIED


def test_an_external_owner_gets_every_verb(seeded, lifetimes, client, sync_engine):
    before = _detail(client, seeded, EXTERNAL, seeded.assistant_id("W"))
    _set_owner(sync_engine, seeded.assistant_id("W"), seeded.user_id(EXTERNAL))

    response = _detail(client, seeded, EXTERNAL, seeded.assistant_id("W"))

    assert load_user(seeded.users[EXTERNAL]).is_external_user
    assert before.status_code == 404
    assert response.status_code == 200
    assert response.json()["user_abilities"] == ALL_ABILITIES


def test_an_external_member_of_the_live_lifetime_reads_a_shared_object_through_the_project_branch(
    seeded, lifetimes, client, sync_engine
):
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
def test_the_lookup_is_one_statement_and_only_an_allowed_row_costs_one_more(
    reader, assistant, after_the_mode_read, seeded, lifetimes
):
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
def test_the_row_step_runs_only_for_an_allowed_row_without_the_verbs_column(
    reader, assistant, found, steps, seeded, lifetimes
):
    stepped: list[tuple] = []

    class RecordingModel:
        find_by_id = Assistant.find_by_id
        lookup_select = Assistant.lookup_select

        @staticmethod
        def lookup_row(row):
            stepped.append(tuple(row))
            return Assistant.lookup_row(row)

    assistant_id = seeded.missing_assistant_id if assistant is None else seeded.assistant_id(assistant)

    decision = _check(load_user(seeded.users[reader]), assistant_id, model=RecordingModel)

    assert decision.found is found
    assert len(stepped) == steps
    assert all(len(row) == 2 for row in stepped)
    assert (decision.object is not None) is bool(steps)
    if steps:
        assert decision.object.id == assistant_id


def test_the_native_detail_response_has_the_mcp_servers_and_the_display_name(seeded, lifetimes, client, sync_engine):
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


def _add_object(sync_engine, seeded, target_type: ObjectType, project_key: int, name: str) -> str:
    object_id = f"{target_type.value}-{name}"
    add_object(sync_engine, target_type, object_id, seeded.user_id("O"), project_key)
    return object_id


def _verbs(sync_engine, target_type: ObjectType, subject_id: str, object_id: str) -> set[str]:
    binds = {
        **relation.subject_binds(subject_id, SubjectType.USER),
        relation.OBJECT_PARAM: object_id,
        relation.TIME_PARAM: datetime.now(UTC),
    }
    with sync_engine.connect() as conn:
        decision = conn.execute(statements.object_statement(target_type, f"{target_type}.read"), binds).one()
    return set(decision.acs_verbs or ())


@pytest.mark.parametrize("target_type", ANY_TYPES, ids=[target_type.value for target_type in ANY_TYPES])
def test_the_admin_roles_give_every_verb_on_the_objects_in_their_scope(target_type, seeded, lifetimes, sync_engine):
    alpha_object = _add_object(sync_engine, seeded, target_type, lifetimes[ALPHA], "alpha")
    beta_object = _add_object(sync_engine, seeded, target_type, lifetimes[BETA], "beta")

    assert _verbs(sync_engine, target_type, seeded.user_id(PROJECT_ADMIN), alpha_object) == EVERY_VERB
    assert _verbs(sync_engine, target_type, seeded.user_id(PROJECT_ADMIN), beta_object) == set()
    assert _verbs(sync_engine, target_type, seeded.user_id(PLATFORM_ADMIN), beta_object) == EVERY_VERB


@pytest.mark.parametrize(
    ("code", "expected"),
    [(MANAGE_ANY, EVERY_VERB), (EDIT_ANY, {"EDIT", "USE", "VIEW"})],
    ids=["manage-any", "edit-any"],
)
def test_a_role_with_one_any_permission_gives_the_verbs_of_its_grade(code, expected, seeded, lifetimes, sync_engine):
    add_role(sync_engine, ONLY_ANY_ROLE, [(code, RolePermissionSource.REGISTRY)])
    add_assignment(sync_engine, seeded.user_id(READER), ONLY_ANY_ROLE)

    verbs = _verbs(sync_engine, ObjectType.ASSISTANT, seeded.user_id(READER), seeded.assistant_id("P"))

    assert DETAIL_BY_ID[f"{READER}-on-P"].verdict is False
    assert verbs == expected


def test_a_granted_any_override_covers_the_objects_of_live_lifetimes_only(seeded, lifetimes, sync_engine):
    ended = add_lifetime(sync_engine, [])
    ended_object = _add_object(sync_engine, seeded, ObjectType.ASSISTANT, ended, "ended")
    end_lifetime(sync_engine, ended)
    add_override(sync_engine, seeded.user_id(READER), MANAGE_ANY, OverrideEffect.GRANT)

    live = _verbs(sync_engine, ObjectType.ASSISTANT, seeded.user_id(READER), seeded.assistant_id("P"))
    gone = _verbs(sync_engine, ObjectType.ASSISTANT, seeded.user_id(READER), ended_object)

    assert live == EVERY_VERB
    assert gone == set()


def test_a_project_admin_of_an_ended_lifetime_gets_nothing_on_the_new_lifetime_of_the_project(
    seeded, lifetimes, sync_engine
):
    end_lifetime(sync_engine, lifetimes[ALPHA])
    renewed = add_lifetime(sync_engine, _alpha_members(seeded))
    renewed_object = _add_object(sync_engine, seeded, ObjectType.ASSISTANT, renewed, "renewed")

    assert _verbs(sync_engine, ObjectType.ASSISTANT, seeded.user_id(PROJECT_ADMIN), renewed_object) == set()


def test_an_any_permission_gives_nothing_on_an_object_of_another_type(seeded, lifetimes, sync_engine):
    assistant_object = _add_object(sync_engine, seeded, ObjectType.ASSISTANT, lifetimes[ALPHA], "shared-id")
    data_source_object = _add_object(sync_engine, seeded, ObjectType.DATA_SOURCE, lifetimes[ALPHA], "shared-id")
    add_override(sync_engine, seeded.user_id(READER), MANAGE_ANY, OverrideEffect.GRANT)

    assistant = _verbs(sync_engine, ObjectType.ASSISTANT, seeded.user_id(READER), assistant_object)
    data_source = _verbs(sync_engine, ObjectType.DATA_SOURCE, seeded.user_id(READER), data_source_object)

    assert assistant == EVERY_VERB
    assert data_source == set()


def test_an_inactive_platform_admin_gets_nothing(seeded, lifetimes, sync_engine):
    beta_object = _add_object(sync_engine, seeded, ObjectType.ASSISTANT, lifetimes[BETA], "beta")
    before = _verbs(sync_engine, ObjectType.ASSISTANT, seeded.user_id(PLATFORM_ADMIN), beta_object)
    _set_subject(sync_engine, seeded.user_id(PLATFORM_ADMIN), active=False)

    after = _verbs(sync_engine, ObjectType.ASSISTANT, seeded.user_id(PLATFORM_ADMIN), beta_object)

    assert before == EVERY_VERB
    assert after == set()


@pytest.mark.parametrize(
    ("expires_in", "expected"),
    [(timedelta(minutes=-1), set()), (timedelta(hours=1), EVERY_VERB)],
    ids=["expired-a-minute-ago", "expires-in-an-hour"],
)
def test_the_native_detail_check_drops_an_any_override_that_expired_before_now(
    expires_in, expected, seeded, lifetimes, sync_engine
):
    expires_at = datetime.now(UTC) + expires_in
    add_override(sync_engine, seeded.user_id(READER), MANAGE_ANY, OverrideEffect.GRANT, expires_at=expires_at)
    context = make_context(load_user(seeded.users[READER]), "corr")

    verdict = NativeImplementation().check_object(
        context, "assistant.read", Target("assistant", seeded.assistant_id("P")), Assistant
    )

    assert verdict.found is True
    assert {verb.name for verb in verdict.verbs} == expected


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
    patched, replacement, seeded, lifetimes, client, check_failures, monkeypatch
):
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


def _drop_assignments(sync_engine, subject_id: str) -> None:
    with sync_engine.begin() as conn:
        conn.execute(delete(acs_assignment).where(acs_assignment.c.subject_id == subject_id))


def _check_natively(seeded, reader: str, assistant: str):
    context = make_context(load_user(seeded.users[reader]), "corr")
    return NativeImplementation().check_object(
        context, "assistant.read", Target("assistant", seeded.assistant_id(assistant)), Assistant
    )


def test_the_owner_with_a_deny_on_the_read_permission_is_refused_with_access_denied(
    seeded, lifetimes, client, sync_engine
):
    add_override(sync_engine, seeded.user_id(OWNER_KEY), ASSISTANT_READ, OverrideEffect.DENY)

    response = _detail(client, seeded, OWNER_KEY, seeded.assistant_id("P"))
    verdict = _check_natively(seeded, OWNER_KEY, "P")

    assert verdict.found is True
    assert verdict.verbs == frozenset(Verb)
    assert verdict.allowed is False
    assert response.status_code == 403
    assert response.json() == ACCESS_DENIED


def test_a_view_grantee_without_the_read_permission_is_refused_with_access_denied(
    seeded, lifetimes, client, sync_engine
):
    _drop_assignments(sync_engine, seeded.user_id(VIEW_GRANTEE))

    response = _detail(client, seeded, VIEW_GRANTEE, seeded.assistant_id("P"))
    verdict = _check_natively(seeded, VIEW_GRANTEE, "P")

    assert VIEW_GRANTEE in NAME_GRANTS["P"]
    assert Verb.VIEW in verdict.verbs
    assert verdict.allowed is False
    assert response.status_code == 403
    assert response.json() == ACCESS_DENIED


def test_a_stranger_holding_the_operation_at_platform_scope_reads_the_object_the_statement_allows(
    seeded, lifetimes, client, sync_engine
):
    add_permission(sync_engine, PLATFORM_READ, PermissionClass.PLATFORM)
    assign_permissions(sync_engine, seeded.user_id(READER), [PLATFORM_READ])
    set_operation(sync_engine, "assistant.read", ObjectType.ASSISTANT, permission_code=PLATFORM_READ)

    response = _detail(client, seeded, READER, seeded.assistant_id("P"))
    verdict = _check_natively(seeded, READER, "P")

    assert verdict.verbs == frozenset()
    assert verdict.allowed is True
    assert verdict.object is not None
    assert response.status_code == 200
    assert response.json()["id"] == seeded.assistant_id("P")


def test_the_verbs_of_the_detail_include_the_verbs_of_an_any_permission(seeded, lifetimes, sync_engine):
    add_role(sync_engine, ONLY_ANY_ROLE, [(EDIT_ANY, RolePermissionSource.REGISTRY)])
    add_assignment(sync_engine, seeded.user_id(READER), ONLY_ANY_ROLE)

    verdict = _check_natively(seeded, READER, "P")

    assert verdict.verbs == frozenset({Verb.EDIT, Verb.USE, Verb.VIEW})
    assert verdict.allowed is True


def test_the_detail_check_takes_the_verb_of_its_operation_from_the_table(seeded, lifetimes, client, sync_engine):
    _grant_use_only_on_p(sync_engine, seeded, READER, PrincipalKind.USER)
    set_operation(sync_engine, "assistant.read", ObjectType.ASSISTANT, verb=OperationVerb.USE)

    response = _detail(client, seeded, READER, seeded.assistant_id("P"))
    verdict = _check_natively(seeded, READER, "P")

    assert verdict.verbs == frozenset({Verb.USE})
    assert verdict.allowed is True
    assert response.status_code == 200
