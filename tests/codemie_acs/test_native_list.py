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

import dataclasses
import json
from datetime import UTC, datetime, timedelta
from collections.abc import Sequence
from contextlib import contextmanager
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete, event, true

from codemie.core.workflow_models.workflow_config import WorkflowConfig
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.security.user import User
from codemie.service.assistant.assistant_repository import AssistantRepository, AssistantScope
from codemie_acs.models import acs_assignment
from codemie_acs.repository import relation
from codemie_acs.service import facade, statements
from codemie_acs.service.context import make_context
from codemie_acs.api import AcsVerbs, ListAccess, PageReader, PageRow
from codemie_acs.service.errors import AcsError
from codemie_acs.service.registry.roles import DEFAULT_MEMBER
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.vocabulary import (
    ObjectType,
    OperationVerb,
    OverrideEffect,
    PermissionClass,
    PrincipalKind,
    SubjectType,
    Verb,
)
from tests.codemie_acs.acs_rows import (
    add_assignment,
    add_grant,
    add_lifetime,
    add_override,
    end_lifetime,
    set_operation,
)
from tests.codemie_acs.login import as_user, load_user
from tests.codemie_acs.parity_cases import GRANTED_TO_G, LIST_CASES, PERSONAL, DetailCase
from tests.codemie_acs.seed import ALPHA, BETA, Seeded
from tests.codemie_acs.test_list_parity import LIST_SITE, _all_pages, _params, _set_mode
from tests.codemie_acs.test_native_detail import (
    HTTP_CASES,
    LOGIN_CASES,
    USE_ONLY,
    USE_ONLY_IDS,
    _alpha_members,
    _check,
    _grant_use_only_on_p,
    _login_user,
    _move_object,
    _set_owner,
)

NO_EXTERNAL_USER_LIMIT = "native ACS has no external-user limit yet"
LEFT_OUT = {
    "E-default": NO_EXTERNAL_USER_LIMIT,
    "E-scope-all": NO_EXTERNAL_USER_LIMIT,
    "E-project-with-marketplace": NO_EXTERNAL_USER_LIMIT,
}
NATIVE_CASES = [case for case in LIST_CASES if case.id not in LEFT_OUT]
LIST_BY_ID = {case.id: case for case in LIST_CASES}
AC2_CASES = [*HTTP_CASES, *LOGIN_CASES]
PROJECT_WITH_MARKETPLACE = "project_with_marketplace"
READER = "X"
GRANTEE = "G"
EXTERNAL = "E"
PROJECT_ADMIN = "PA"
EVERY_VERB = ["VIEW", "USE", "EDIT", "MANAGE"]
LIST_OPERATION = "assistant.list"
LIST_PERMISSION = "assistant:read"
UNHELD_PERMISSION = "assistant:author-mcp"
OWNER_READER = "O"
MEMBER_READER = "M"
OUTSIDE_ALPHA = "W"
LIST_OPERATION_HELD_CTE = "acs_held_list_operation"
PLATFORM_ROWS = "scope_key IS NULL"
SUB_PLANS = frozenset({"InitPlan", "SubPlan"})

pytestmark = pytest.mark.usefixtures("shipped_registry")


@pytest.fixture(autouse=True)
def enforce_mode(sync_engine):
    _set_mode(sync_engine, "enforce")


def _listed(
    client: TestClient, seeded: Seeded, reader: str, *, scope: str | None = None, project: str | None = None
) -> tuple[set[str | None], int]:
    params: dict[str, str | int] = {"per_page": 100}
    if scope:
        params["scope"] = scope
    if project:
        params["filters"] = json.dumps({"project": project})
    with as_user(load_user(seeded.users[reader])):
        pages, entries = _all_pages(client, params)
    return {seeded.assistant_key(entry["id"]) for entry in entries}, pages[0]["pagination"]["total"]


def _native_access(user: User) -> ListAccess:
    return facade.visible(make_context(user, "corr"), "assistant.list", LIST_SITE, model=Assistant)


class _SeenRows:
    def __init__(self, reader: PageReader) -> None:
        self._reader = reader
        self.seen: dict[str, Sequence[str] | None] = {}

    def user_abilities(self, rows: Sequence[PageRow]) -> list[list[str]]:
        self.seen.update({row.item.id: row.verbs for row in rows})
        return self._reader.user_abilities(rows)

    def verbs(self, rows: Sequence[PageRow]) -> list[AcsVerbs]:
        return self._reader.verbs(rows)


def _query(user: User, access: ListAccess, **arguments: Any) -> tuple[dict[str, Any], dict[str, Sequence[str] | None]]:
    reader = _SeenRows(access.page_reader)
    result = AssistantRepository().query(user, access=dataclasses.replace(access, page_reader=reader), **arguments)
    return result, reader.seen


def _reader_of(case: DetailCase, seeded: Seeded) -> User:
    seed_user = seeded.users[case.user]
    return _login_user(seed_user) if case.via_login else load_user(seed_user)


@pytest.mark.parametrize("case", NATIVE_CASES, ids=[case.id for case in NATIVE_CASES])
def test_native_list_parity(case, seeded, lifetimes, client):
    with as_user(load_user(seeded.users[case.user])):
        pages, entries = _all_pages(client, _params(case, seeded))

    ids = [entry["id"] for entry in entries]
    keys = {seeded.assistant_key(assistant_id) for assistant_id in ids}
    abilities = {seeded.assistant_key(entry["id"]): entry["user_abilities"] for entry in entries}

    assert len(ids) == len(set(ids))
    assert None not in keys
    assert keys == case.assistants
    assert pages[0]["pagination"]["total"] == case.total
    assert pages[0]["pagination"]["pages"] == case.pages
    assert all(len(page["data"]) <= case.per_page for page in pages)
    for key, expected in case.abilities.items():
        assert abilities[key] == expected


def test_each_list_case_runs_natively_or_is_left_out_with_its_reason():
    run = {case.id for case in NATIVE_CASES}

    assert run.isdisjoint(LEFT_OUT)
    assert run | set(LEFT_OUT) == set(LIST_BY_ID)
    assert {LIST_BY_ID[case_id].user for case_id in LEFT_OUT} == {EXTERNAL}
    assert set(LEFT_OUT.values()) == {NO_EXTERNAL_USER_LIMIT}


def test_an_external_user_sees_each_global_assistant_in_the_marketplace_scopes_without_the_limit(
    seeded, lifetimes, client
):
    case = LIST_BY_ID["E-project-with-marketplace"]

    with as_user(load_user(seeded.users[case.user])):
        _, entries = _all_pages(client, _params(case, seeded))

    assert LEFT_OUT[case.id] == NO_EXTERNAL_USER_LIMIT
    assert case.assistants == frozenset()
    assert {seeded.assistant_key(entry["id"]) for entry in entries} == {"GL"}


def test_the_project_admin_lists_a_private_assistant_of_its_project_with_every_verb_and_not_one_of_another_project(
    seeded, lifetimes, client, sync_engine
):
    _move_object(sync_engine, seeded.assistant_id("W"), lifetimes[BETA])
    reader = load_user(seeded.users[PROJECT_ADMIN])

    keys, total = _listed(client, seeded, PROJECT_ADMIN)
    _, seen = _query(reader, _native_access(reader), per_page=100)

    held = {seeded.assistant_key(row_id): verbs for row_id, verbs in seen.items()}
    assert "P" in keys
    assert "W" not in keys
    assert total == len(keys)
    assert set(held) == keys
    assert held["P"] == EVERY_VERB


def test_the_native_access_binds_the_subject_its_type_and_the_decision_time_and_has_no_marketplace_limit(
    seeded, lifetimes
):
    reader = load_user(seeded.users[EXTERNAL])

    access = _native_access(reader)

    assert reader.is_external_user
    assert set(access.params) == {relation.SUBJECT_PARAM, relation.SUBJECT_TYPE_PARAM, relation.TIME_PARAM}
    assert access.params[relation.SUBJECT_PARAM] == reader.id
    assert access.params[relation.SUBJECT_TYPE_PARAM] == SubjectType.USER.name
    assert access.params[relation.TIME_PARAM].tzinfo is not None
    assert access.params[relation.TIME_PARAM].utcoffset() == timedelta(0)
    assert access.marketplace_limit.compare(true())
    pieces = statements.list_statement(ObjectType.ASSISTANT, LIST_OPERATION, Assistant.__table__.c.id)
    assert access.arms == pieces.arms
    assert access.path_term is pieces.named_user
    assert access.verbs is pieces.verbs


def test_the_list_gate_refuses_a_registered_type_with_no_legacy_filter_in_legacy(seeded, sync_engine, captured_logs):
    _set_mode(sync_engine, "legacy")

    with pytest.raises(AcsError):
        facade.visible(
            make_context(load_user(seeded.users["O"]), "corr"), "workflow.list", LIST_SITE, model=WorkflowConfig
        )

    assert len([r for r in captured_logs if r.message.startswith("acs_check_failed:")]) == 1


@pytest.mark.parametrize("case", AC2_CASES, ids=[case.id for case in AC2_CASES])
def test_the_row_verbs_equal_the_detail_verbs_and_the_row_keeps_the_user_abilities_of_today(case, seeded, lifetimes):
    reader = _reader_of(case, seeded)
    assistant_id = seeded.assistant_id(case.assistant)

    detail = _check(reader, assistant_id)
    page, seen = _query(reader, _native_access(reader), apply_scope=False, per_page=100)

    rows = {row.id: row for row in page["data"]}
    held = frozenset(Verb[name] for name in seen[assistant_id] or ())
    assert set(rows) == {item.id for item in seeded.assistants.values()}
    assert held == detail.verbs
    assert bool(held) is case.verdict
    if not case.via_login:
        assert [action.value for action in rows[assistant_id].user_abilities] == case.user_abilities


def test_a_native_only_named_grant_is_listed(seeded, lifetimes, client, sync_engine):
    personal_project = seeded.personal_project(READER)
    before, _ = _listed(client, seeded, READER)
    add_grant(sync_engine, seeded.assistant_id("P"), PrincipalKind.USER, seeded.user_id(READER))

    visible, _ = _listed(client, seeded, READER)
    personal, _ = _listed(client, seeded, READER, project=personal_project)
    with_marketplace, total = _listed(client, seeded, READER, scope=PROJECT_WITH_MARKETPLACE, project=personal_project)

    assert LIST_BY_ID[f"{READER}-default"].assistants == frozenset()
    assert before == set()
    assert visible == {"P"}
    assert personal == {"P"}
    assert with_marketplace == {"P", "GL"}
    assert total == 2


@pytest.mark.parametrize(
    ("reader", "project"),
    [("O", ALPHA), ("M", ALPHA), ("G", f"{PERSONAL}G"), ("X", BETA)],
)
def test_an_ended_lifetime_lists_nothing_beside_a_new_lifetime_of_the_same_project(
    reader, project, seeded, lifetimes, client, sync_engine
):
    project = seeded.personal_project(reader) if project.startswith(PERSONAL) else project
    before, _ = _listed(client, seeded, reader, scope=PROJECT_WITH_MARKETPLACE, project=project)
    end_lifetime(sync_engine, lifetimes[ALPHA])
    add_lifetime(sync_engine, _alpha_members(seeded))

    keys, total = _listed(client, seeded, reader, scope=PROJECT_WITH_MARKETPLACE, project=project)

    assert "GL" in before
    assert keys == set()
    assert total == 0


def test_a_member_of_only_the_new_lifetime_lists_a_shared_object_on_it(seeded, lifetimes, client, sync_engine):
    before, _ = _listed(client, seeded, READER)
    end_lifetime(sync_engine, lifetimes[ALPHA])
    renewed = add_lifetime(sync_engine, [seeded.user_id(READER)])
    _move_object(sync_engine, seeded.assistant_id("S"), renewed)

    keys, total = _listed(client, seeded, READER)

    assert before == set()
    assert keys == {"S"}
    assert total == 1


@pytest.mark.parametrize(("reader", "kind"), USE_ONLY, ids=USE_ONLY_IDS)
def test_a_use_only_grant_lists_the_assistant_with_only_the_use_verb(
    reader, kind, seeded, lifetimes, client, sync_engine
):
    before, _ = _listed(client, seeded, reader)
    _grant_use_only_on_p(sync_engine, seeded, reader, kind)
    user = load_user(seeded.users[reader])

    keys, total = _listed(client, seeded, reader)
    _, seen = _query(user, _native_access(user), per_page=100)

    held = {seeded.assistant_key(row_id): verbs for row_id, verbs in seen.items()}
    assert "P" not in before
    assert keys == before | {"P"}
    assert total == len(keys)
    assert held["P"] == ["USE"]


def test_an_external_user_lists_what_it_owns_and_what_its_live_lifetime_shares(seeded, lifetimes, client, sync_engine):
    before, _ = _listed(client, seeded, EXTERNAL)
    _set_owner(sync_engine, seeded.assistant_id("W"), seeded.user_id(EXTERNAL))
    _move_object(sync_engine, seeded.assistant_id("S"), lifetimes[BETA])
    reader = load_user(seeded.users[EXTERNAL])

    keys, total = _listed(client, seeded, EXTERNAL)
    _, seen = _query(reader, _native_access(reader), per_page=100)

    held = {seeded.assistant_key(row_id): verbs for row_id, verbs in seen.items()}
    assert reader.is_external_user
    assert before == set()
    assert keys == {"S", "W"}
    assert total == 2
    assert held == {"S": ["VIEW", "USE"], "W": ["VIEW", "USE", "EDIT", "MANAGE"]}


PLATFORM_ADMIN = "AD"
ASSISTANT_ANY = tuple(f"assistant:{verb.name.lower()}-any" for verb in Verb)
MANAGE_ANY = "assistant:manage-any"
DENIES: dict[str, dict[str, tuple[str, ...]]] = {
    "no-deny": {},
    "admins-denied-manage-any": {PLATFORM_ADMIN: (MANAGE_ANY,), PROJECT_ADMIN: (MANAGE_ANY,)},
    "platform-admin-denied-every-assistant-any": {PLATFORM_ADMIN: ASSISTANT_ANY},
}


def _keys_of(seeded: Seeded, user: User, access: ListAccess) -> set[str | None]:
    page = AssistantRepository().query(user, scope=AssistantScope.ALL, per_page=100, access=access)
    return {seeded.assistant_key(row.id) for row in page["data"]}


def _listed_natively(seeded: Seeded, reader: str) -> set[str | None]:
    user = load_user(seeded.users[reader])
    return _keys_of(seeded, user, _native_access(user))


def _remove_assignments(sync_engine: Engine, subject_id: str, role_code: str) -> None:
    with sync_engine.begin() as connection:
        connection.execute(
            delete(acs_assignment).where(
                acs_assignment.c.subject_id == subject_id, acs_assignment.c.role_code == role_code
            )
        )


def _project_admin_named_on_an_assistant_outside_its_project(sync_engine, seeded: Seeded, lifetimes) -> None:
    _move_object(sync_engine, seeded.assistant_id(OUTSIDE_ALPHA), lifetimes[BETA])
    add_grant(sync_engine, seeded.assistant_id(OUTSIDE_ALPHA), PrincipalKind.USER, seeded.user_id(PROJECT_ADMIN))


def _of_alpha(seeded: Seeded) -> set[str]:
    return set(seeded.assistants) - {OUTSIDE_ALPHA}


def test_a_deny_on_the_list_permission_empties_the_direct_arm_of_a_platform_any_holder(seeded, lifetimes, sync_engine):
    user = load_user(seeded.users[PLATFORM_ADMIN])
    direct_only = dataclasses.replace(_native_access(user), arms=_native_access(user).arms[:1])
    before = _keys_of(seeded, user, direct_only)
    add_override(sync_engine, user.id, LIST_PERMISSION, OverrideEffect.DENY)

    assert before == set(seeded.assistants)
    assert _keys_of(seeded, user, direct_only) == set()
    assert _listed_natively(seeded, PLATFORM_ADMIN) == set()


def test_a_deny_on_the_list_permission_empties_the_page_of_an_owner(seeded, lifetimes, sync_engine):
    before = _listed_natively(seeded, OWNER_READER)
    add_override(sync_engine, seeded.user_id(OWNER_READER), LIST_PERMISSION, OverrideEffect.DENY)

    assert before == set(seeded.assistants)
    assert _listed_natively(seeded, OWNER_READER) == set()


def test_a_deny_on_the_list_permission_empties_the_page_of_a_project_admin(seeded, lifetimes, sync_engine):
    before = _listed_natively(seeded, PROJECT_ADMIN)
    add_override(sync_engine, seeded.user_id(PROJECT_ADMIN), LIST_PERMISSION, OverrideEffect.DENY)

    assert before == set(seeded.assistants)
    assert _listed_natively(seeded, PROJECT_ADMIN) == set()


def test_a_subject_without_the_list_permission_sees_only_its_any_rows(seeded, lifetimes, sync_engine):
    _project_admin_named_on_an_assistant_outside_its_project(sync_engine, seeded, lifetimes)
    before = _listed_natively(seeded, PROJECT_ADMIN)
    _remove_assignments(sync_engine, seeded.user_id(PROJECT_ADMIN), DEFAULT_MEMBER)

    assert before == set(seeded.assistants)
    assert _listed_natively(seeded, PROJECT_ADMIN) == _of_alpha(seeded)


def test_the_verb_of_the_list_operation_is_read_from_the_table(seeded, lifetimes, sync_engine):
    before = _listed_natively(seeded, GRANTEE)
    set_operation(sync_engine, LIST_OPERATION, ObjectType.ASSISTANT, verb=OperationVerb.EDIT)

    assert before == {*GRANTED_TO_G, "GL"}
    assert _listed_natively(seeded, GRANTEE) == set()
    assert _listed_natively(seeded, OWNER_READER) == set(seeded.assistants)


def test_the_row_verbs_stay_the_object_verbs_when_the_list_operation_takes_another_verb(seeded, lifetimes, sync_engine):
    set_operation(sync_engine, LIST_OPERATION, ObjectType.ASSISTANT, verb=OperationVerb.EDIT)
    reader = load_user(seeded.users[OWNER_READER])

    page, seen = _query(reader, _native_access(reader), scope=AssistantScope.ALL, per_page=100)

    assert page["data"]
    assert set(seen) == {row.id for row in page["data"]}
    for row_id, verbs in seen.items():
        held = frozenset(Verb[name] for name in verbs or ())
        assert held == _check(reader, row_id).verbs
        assert Verb.MANAGE in held


def test_the_permission_of_the_list_operation_is_read_from_the_table(seeded, lifetimes, sync_engine):
    _project_admin_named_on_an_assistant_outside_its_project(sync_engine, seeded, lifetimes)
    before = _listed_natively(seeded, PROJECT_ADMIN)
    set_operation(sync_engine, LIST_OPERATION, ObjectType.ASSISTANT, permission_code=UNHELD_PERMISSION)

    assert before == set(seeded.assistants)
    assert _listed_natively(seeded, PROJECT_ADMIN) == _of_alpha(seeded)
    assert _listed_natively(seeded, OWNER_READER) == set()


def _allowed_the_list_operation(sync_engine: Engine, subject_id: str, object_id: str) -> bool:
    decision = statements.object_statement(ObjectType.ASSISTANT, LIST_OPERATION)
    binds = {
        **relation.subject_binds(subject_id, SubjectType.USER),
        relation.OBJECT_PARAM: object_id,
        relation.TIME_PARAM: datetime.now(UTC),
    }
    with sync_engine.connect() as connection:
        return connection.execute(decision, binds).one().acs_allowed


@pytest.mark.parametrize("denies", DENIES.values(), ids=DENIES.keys())
def test_the_list_keeps_exactly_the_assistants_the_object_statement_of_the_list_operation_allows(
    denies, seeded, lifetimes, sync_engine
):
    _project_admin_named_on_an_assistant_outside_its_project(sync_engine, seeded, lifetimes)
    for reader, codes in denies.items():
        for code in codes:
            add_override(sync_engine, seeded.user_id(reader), code, OverrideEffect.DENY)

    assert SHIPPED_REGISTRY.permission_classes[LIST_PERMISSION] is PermissionClass.OBJECT
    for reader in sorted({case.user for case in NATIVE_CASES}):
        allowed = {
            key
            for key, assistant in seeded.assistants.items()
            if _allowed_the_list_operation(sync_engine, seeded.user_id(reader), assistant.id)
        }
        assert _listed_natively(seeded, reader) == allowed, reader


@contextmanager
def _executed_pages():
    executed: list[tuple[str, Any]] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if "assistants" in statement and not statement.startswith("SELECT count(*)"):
            executed.append((statement, parameters))

    event.listen(Engine, "before_cursor_execute", record)
    try:
        yield executed
    finally:
        event.remove(Engine, "before_cursor_execute", record)


def _gate_relationships(plan: dict) -> list[str]:
    nodes, found = [(plan, None)], []
    while nodes:
        node, relationship = nodes.pop()
        own = node.get("Parent Relationship")
        relationship = own if own in SUB_PLANS else relationship
        nodes.extend((child, relationship) for child in node.get("Plans", []))
        if node.get("CTE Name") == LIST_OPERATION_HELD_CTE and PLATFORM_ROWS in node.get("Filter", ""):
            found.append(relationship)
    return found


def _page_plan(sync_engine: Engine, seeded: Seeded, reader: str) -> dict:
    user = load_user(seeded.users[reader])
    access = _native_access(user)
    with _executed_pages() as executed:
        AssistantRepository().query(user, per_page=2, access=access)
    (statement, parameters), *_ = executed
    with sync_engine.connect() as connection:
        explained = connection.exec_driver_sql(f"EXPLAIN (ANALYZE, FORMAT JSON) {statement}", parameters)
        return explained.scalar_one()[0]["Plan"]


@pytest.mark.parametrize("project_scoped", [False, True], ids=["platform-member", "project-scoped-member"])
def test_the_page_reads_the_platform_holding_of_the_list_permission_as_an_init_plan(
    project_scoped, seeded, lifetimes, sync_engine
):
    if project_scoped:
        _remove_assignments(sync_engine, seeded.user_id(MEMBER_READER), DEFAULT_MEMBER)
        add_assignment(sync_engine, seeded.user_id(MEMBER_READER), DEFAULT_MEMBER, lifetimes[ALPHA])

    relationships = _gate_relationships(_page_plan(sync_engine, seeded, MEMBER_READER))

    assert _listed_natively(seeded, MEMBER_READER) == {"S", "GL"}
    assert relationships
    assert set(relationships) == {"InitPlan"}
