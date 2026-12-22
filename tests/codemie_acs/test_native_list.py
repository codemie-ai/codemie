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
from sqlalchemy import Engine, Text, and_, delete, event, literal_column, select, true

from codemie.core.workflow_models.workflow_config import WorkflowConfig
from codemie.rest_api.main import app
from codemie.rest_api.models.assistant import Assistant, AssistantSortBy
from codemie.rest_api.models.index import SortOrder
from codemie.rest_api.security.user import User
from codemie.service.assistant.assistant_repository import AssistantRepository, AssistantScope
from codemie_acs.models import acs_assignment
from codemie_acs.repository import relation
from codemie_acs.rest_api.schemas import AcsMode
from codemie_acs.service import facade, statements
from codemie_acs.service.context import make_context
from codemie_acs.api import PAGE_ALIAS, AcsVerbs, ListAccess, PageReader, PageRow
from codemie_acs.service.errors import AcsError
from codemie_acs.service.native import NativeImplementation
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
    write_acs_rows,
    write_admin_assignments,
    write_member_assignments,
)
from tests.codemie_acs.login import as_user, load_user
from tests.codemie_acs.parity_cases import GRANTED_TO_G, LIST_CASES, PERSONAL, DetailCase
from tests.codemie_acs.seed import ALPHA, BETA, Seeded, seed
from tests.codemie_acs.test_list_page_shape import POSITION, ROW_NUMBER, _assistant_statements, _count_and_page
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

MODES = [("enforce", "native")]
IMPLEMENTATIONS = {"native": NativeImplementation}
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
HELD_CTE = "acs_held"
VERBS_HELD_CTE = "acs_held_verbs"
FILTER_UNIONS = 6
HELD_READS_OF_THE_PATH_ARM = 4
PAGE_KEYS = "page_k"
ASSISTANT_SLICE = (("class", "ADMIN_SCOPE"), ("type", "ASSISTANT"))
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


@pytest.fixture
def seeded(sync_engine):
    return seed(sync_engine)


@pytest.fixture
def lifetimes(sync_engine, seeded):
    written = write_acs_rows(sync_engine, seeded)
    write_admin_assignments(sync_engine, seeded, written[ALPHA])
    write_member_assignments(sync_engine, seeded)
    return written


@pytest.fixture
def client():
    return TestClient(app)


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


def _one_line(sql: str) -> str:
    return " ".join(sql.split())


def _where_of(sql: str) -> str:
    return _one_line(sql).partition(" FROM assistants WHERE ")[2]


@pytest.mark.parametrize("case", NATIVE_CASES, ids=[case.id for case in NATIVE_CASES])
@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_native_list_parity(mode, implementation, case, seeded, lifetimes, client, sync_engine):
    _set_mode(sync_engine, mode)

    with as_user(load_user(seeded.users[case.user])):
        pages, entries = _all_pages(client, _params(case, seeded))

    ids = [entry["id"] for entry in entries]
    keys = {seeded.assistant_key(assistant_id) for assistant_id in ids}
    abilities = {seeded.assistant_key(entry["id"]): entry["user_abilities"] for entry in entries}

    assert isinstance(facade.implementation(AcsMode(mode)), IMPLEMENTATIONS[implementation])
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


@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_an_external_user_sees_each_global_assistant_in_the_marketplace_scopes_without_the_limit(
    mode, implementation, seeded, lifetimes, client, sync_engine
):
    case = LIST_BY_ID["E-project-with-marketplace"]
    _set_mode(sync_engine, mode)

    with as_user(load_user(seeded.users[case.user])):
        _, entries = _all_pages(client, _params(case, seeded))

    assert LEFT_OUT[case.id] == NO_EXTERNAL_USER_LIMIT
    assert case.assistants == frozenset()
    assert {seeded.assistant_key(entry["id"]) for entry in entries} == {"GL"}


@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_the_page_and_the_count_compose_the_scope_once_per_arm_under_union_all(
    mode, implementation, seeded, lifetimes, sync_engine
):
    _set_mode(sync_engine, mode)
    reader = load_user(seeded.users[GRANTEE])
    access = _native_access(reader)
    direct, paths = (_where_of(relation.arm_text(arm, Assistant.__table__.c.id)) for arm in access.arms)
    verbs = _one_line(relation.sql_text(access.verbs))

    with _assistant_statements() as executed:
        result, seen = _query(reader, access, page=1, per_page=2)

    count, page = _count_and_page(executed)
    selected, opened, rest = page.partition(f", {verbs} AS anon_1 FROM (SELECT ")
    inner, closed, tail = rest.rpartition(f") AS {PAGE_ALIAS}")
    full_rows, keyed, keys = inner.partition(f" FROM (SELECT {Assistant.__tablename__}.id AS id, ")
    narrow, _, joined = keys.rpartition(f") AS {PAGE_KEYS} JOIN ")
    arms, _, paging = narrow.rpartition(" ORDER BY ")
    assert opened and closed and keyed
    assert direct.startswith("(WITH acs_held AS MATERIALIZED (SELECT acs_r.permission_code ")
    assert direct.endswith(
        " AND assistants.id IN (SELECT o.id AS object_id FROM acs_object AS o JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL WHERE o.type = 'ASSISTANT')"
    )
    assert paths.startswith("NOT (WITH acs_held AS MATERIALIZED (SELECT acs_r.permission_code ")
    assert paths.count(" UNION ALL ") == FILTER_UNIONS - 1 + HELD_READS_OF_THE_PATH_ARM
    assert f"acs_p.object_id = {PAGE_ALIAS}.id" in verbs
    assert selected.startswith(f"SELECT {PAGE_ALIAS}.id")
    assert full_rows.endswith(f"{ROW_NUMBER}assistants.update_date DESC NULLS LAST, assistants.id ASC) AS {POSITION}")
    assert arms.count(direct) == 1
    assert arms.count(paths) == 1
    assert (
        arms.count(
            f"{direct} UNION ALL SELECT assistants.id AS id, assistants.update_date AS update_date FROM assistants WHERE "
        )
        == 1
    )
    assert count.count(direct) == 1
    assert count.count(paths) == 1
    assert count.startswith("SELECT count(*) AS count_1 FROM (SELECT assistants.id AS id FROM assistants WHERE ")
    assert not count.endswith(" ASC) AS anon_1")
    assert "array_agg" not in inner
    assert "array_agg" not in count
    assert paging.startswith("update_date DESC NULLS LAST, id ASC LIMIT ")
    assert " OFFSET " in paging
    assert joined == f"assistants ON assistants.id = {PAGE_KEYS}.id"
    assert tail == f" ORDER BY {PAGE_ALIAS}.{POSITION}"
    assert result["pagination"]["total"] == len(GRANTED_TO_G)
    assert len(result["data"]) == 2
    assert len(seen) == 2
    assert all(held == ["VIEW", "USE"] for held in seen.values())


@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_each_list_expression_reads_its_own_assistant_slice_of_the_held_rows_in_a_nested_materialized_cte(
    mode, implementation, seeded, lifetimes, sync_engine
):
    _set_mode(sync_engine, mode)
    reader = load_user(seeded.users[PROJECT_ADMIN])
    access = _native_access(reader)
    verbs = _one_line(relation.sql_text(access.verbs))
    sliced = _one_line(relation.sql_text(relation.held_rows(ASSISTANT_SLICE)))
    sliced_from = sliced[sliced.index(" FROM (") :]
    operation = statements.operation_ref(LIST_OPERATION, ObjectType.ASSISTANT)
    operation_rows = _one_line(relation.sql_text(relation.held_rows_of_list_operation(operation)))
    operation_from = operation_rows[operation_rows.index(" FROM (") :]

    with _assistant_statements() as executed:
        AssistantRepository().query(reader, page=1, per_page=2, access=access)

    count, page = _count_and_page(executed)
    _, opened, rest = page.partition(f", {verbs} AS anon_1 FROM (SELECT ")
    inner, closed, _ = rest.rpartition(f") AS {PAGE_ALIAS}")
    assert opened and closed
    assert not count.startswith("WITH")
    assert not page.startswith("WITH")
    for statement in (count, inner):
        assert statement.count("MATERIALIZED") == 6
        assert statement.count(f"(WITH {HELD_CTE} AS MATERIALIZED (SELECT ") == 3
        assert statement.count(f" IN (WITH {HELD_CTE} AS MATERIALIZED (SELECT ") == 1
        assert statement.count(f"{sliced_from})") == 3
        assert statement.count(f"(WITH {LIST_OPERATION_HELD_CTE} AS MATERIALIZED (SELECT ") == 2
        assert statement.count(f", {LIST_OPERATION_HELD_CTE} AS MATERIALIZED (SELECT ") == 1
        assert statement.count(f"{operation_from})") == 3
    assert f"FROM {HELD_CTE} JOIN acs_object AS o " in inner
    assert verbs.count("MATERIALIZED") == 1
    assert verbs.startswith(f"(WITH {VERBS_HELD_CTE} AS MATERIALIZED (SELECT ")
    assert verbs.count(f"{sliced_from})") == 1
    assert "pm.class = 'ADMIN_SCOPE' AND pm.type = 'ASSISTANT'" in sliced
    assert f"FROM {VERBS_HELD_CTE} JOIN acs_object AS o " in verbs
    assert PAGE_ALIAS not in sliced


@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_the_project_admin_lists_a_private_assistant_of_its_project_with_every_verb_and_not_one_of_another_project(
    mode, implementation, seeded, lifetimes, client, sync_engine
):
    _set_mode(sync_engine, mode)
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


@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_the_native_access_binds_the_subject_its_type_and_the_decision_time_and_has_no_marketplace_limit(
    mode, implementation, seeded, lifetimes, sync_engine
):
    _set_mode(sync_engine, mode)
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
@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_the_row_verbs_equal_the_detail_verbs_and_the_row_keeps_the_user_abilities_of_today(
    mode, implementation, case, seeded, lifetimes, sync_engine
):
    _set_mode(sync_engine, mode)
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


@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_a_native_only_named_grant_is_listed(mode, implementation, seeded, lifetimes, client, sync_engine):
    _set_mode(sync_engine, mode)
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
@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_an_ended_lifetime_lists_nothing_beside_a_new_lifetime_of_the_same_project(
    mode, implementation, reader, project, seeded, lifetimes, client, sync_engine
):
    _set_mode(sync_engine, mode)
    project = seeded.personal_project(reader) if project.startswith(PERSONAL) else project
    before, _ = _listed(client, seeded, reader, scope=PROJECT_WITH_MARKETPLACE, project=project)
    end_lifetime(sync_engine, lifetimes[ALPHA])
    add_lifetime(sync_engine, _alpha_members(seeded))

    keys, total = _listed(client, seeded, reader, scope=PROJECT_WITH_MARKETPLACE, project=project)

    assert "GL" in before
    assert keys == set()
    assert total == 0


@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_a_member_of_only_the_new_lifetime_lists_a_shared_object_on_it(
    mode, implementation, seeded, lifetimes, client, sync_engine
):
    _set_mode(sync_engine, mode)
    before, _ = _listed(client, seeded, READER)
    end_lifetime(sync_engine, lifetimes[ALPHA])
    renewed = add_lifetime(sync_engine, [seeded.user_id(READER)])
    _move_object(sync_engine, seeded.assistant_id("S"), renewed)

    keys, total = _listed(client, seeded, READER)

    assert before == set()
    assert keys == {"S"}
    assert total == 1


@pytest.mark.parametrize(("reader", "kind"), USE_ONLY, ids=USE_ONLY_IDS)
@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_a_use_only_grant_lists_the_assistant_with_only_the_use_verb(
    mode, implementation, reader, kind, seeded, lifetimes, client, sync_engine
):
    _set_mode(sync_engine, mode)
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


@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_an_external_user_lists_what_it_owns_and_what_its_live_lifetime_shares(
    mode, implementation, seeded, lifetimes, client, sync_engine
):
    _set_mode(sync_engine, mode)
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
DENIED_SUBJECTS = {
    "platform-admin": (PLATFORM_ADMIN, ()),
    "platform-admin-denied-manage-any": (PLATFORM_ADMIN, (MANAGE_ANY,)),
    "platform-admin-denied-every-assistant-any": (PLATFORM_ADMIN, ASSISTANT_ANY),
    "project-admin-denied-manage-any": (PROJECT_ADMIN, (MANAGE_ANY,)),
    "ordinary-user": (GRANTEE, ()),
}
LIST_CALLS: dict[str, dict[str, Any]] = {
    "default": {},
    "search-by-name": {
        "scope": AssistantScope.ALL,
        "filters": {"search": "a"},
        "sort_by": AssistantSortBy.NAME,
        "sort_order": SortOrder.ASC,
    },
}


def _one_arm_access(access: ListAccess) -> ListAccess:
    target_type, id_column = ObjectType.ASSISTANT, Assistant.__table__.c.id
    facts, operation = statements.type_facts(target_type), statements.operation_ref(LIST_OPERATION, target_type)
    held = relation._held_cte(relation.LIST_HELD_CTE)
    operation_held = relation._held_list_operation_cte(operation)
    paths = relation._paths(
        facts, True, relation._operation_verb(operation), held, relation._PathFilter(None, operation_held)
    )
    paths = paths.add_cte(held, nest_here=True).add_cte(operation_held, nest_here=True)
    held_verbs = relation._held_cte(relation.LIST_VERBS_HELD_CTE)
    verb_paths = relation._paths(facts, False, None, held_verbs, relation._PathFilter(None))
    verbs = relation._verbs_of(verb_paths, literal_column(f"{PAGE_ALIAS}.id", Text))
    return dataclasses.replace(
        access,
        arms=(and_(relation._list_operation_not_denied(operation), id_column.in_(paths)),),
        verbs=verbs.add_cte(held_verbs, nest_here=True).scalar_subquery(),
    )


def _every_page(user: User, access: ListAccess, call: dict[str, Any]) -> list[tuple[list, dict]]:
    pages, page = [], 0
    while True:
        result, held = _query(user, access, page=page, per_page=2, **call)
        pages.append(([(row.id, held[row.id]) for row in result["data"]], result["pagination"]))
        if page + 1 >= result["pagination"]["pages"]:
            return pages
        page += 1


@pytest.mark.parametrize("call", LIST_CALLS.values(), ids=LIST_CALLS.keys())
@pytest.mark.parametrize(("reader", "denied"), DENIED_SUBJECTS.values(), ids=DENIED_SUBJECTS.keys())
@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_the_two_arm_list_gives_the_ids_verbs_pages_and_count_of_the_one_filter_list(
    mode, implementation, reader, denied, call, seeded, lifetimes, sync_engine
):
    _set_mode(sync_engine, mode)
    for code in denied:
        add_override(sync_engine, seeded.user_id(reader), code, OverrideEffect.DENY)
    user = load_user(seeded.users[reader])
    access = _native_access(user)

    two_arms = _every_page(user, access, call)
    one_filter = _every_page(user, _one_arm_access(access), call)

    assert len(access.arms) == 2
    assert two_arms == one_filter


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


@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_a_deny_on_the_list_permission_empties_the_direct_arm_of_a_platform_any_holder(
    mode, implementation, seeded, lifetimes, sync_engine
):
    _set_mode(sync_engine, mode)
    user = load_user(seeded.users[PLATFORM_ADMIN])
    direct_only = dataclasses.replace(_native_access(user), arms=_native_access(user).arms[:1])
    before = _keys_of(seeded, user, direct_only)
    add_override(sync_engine, user.id, LIST_PERMISSION, OverrideEffect.DENY)

    assert before == set(seeded.assistants)
    assert _keys_of(seeded, user, direct_only) == set()
    assert _listed_natively(seeded, PLATFORM_ADMIN) == set()


@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_a_deny_on_the_list_permission_empties_the_page_of_an_owner(
    mode, implementation, seeded, lifetimes, sync_engine
):
    _set_mode(sync_engine, mode)
    before = _listed_natively(seeded, OWNER_READER)
    add_override(sync_engine, seeded.user_id(OWNER_READER), LIST_PERMISSION, OverrideEffect.DENY)

    assert before == set(seeded.assistants)
    assert _listed_natively(seeded, OWNER_READER) == set()


@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_a_subject_without_the_list_permission_sees_only_its_any_rows(
    mode, implementation, seeded, lifetimes, sync_engine
):
    _set_mode(sync_engine, mode)
    _project_admin_named_on_an_assistant_outside_its_project(sync_engine, seeded, lifetimes)
    before = _listed_natively(seeded, PROJECT_ADMIN)
    _remove_assignments(sync_engine, seeded.user_id(PROJECT_ADMIN), DEFAULT_MEMBER)

    assert before == set(seeded.assistants)
    assert _listed_natively(seeded, PROJECT_ADMIN) == _of_alpha(seeded)


@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_the_verb_of_the_list_operation_is_read_from_the_table(mode, implementation, seeded, lifetimes, sync_engine):
    _set_mode(sync_engine, mode)
    before = _listed_natively(seeded, GRANTEE)
    set_operation(sync_engine, LIST_OPERATION, ObjectType.ASSISTANT, verb=OperationVerb.EDIT)

    assert before == {*GRANTED_TO_G, "GL"}
    assert _listed_natively(seeded, GRANTEE) == set()
    assert _listed_natively(seeded, OWNER_READER) == set(seeded.assistants)


@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_the_row_verbs_stay_the_object_verbs_when_the_list_operation_takes_another_verb(
    mode, implementation, seeded, lifetimes, sync_engine
):
    _set_mode(sync_engine, mode)
    set_operation(sync_engine, LIST_OPERATION, ObjectType.ASSISTANT, verb=OperationVerb.EDIT)
    reader = load_user(seeded.users[OWNER_READER])

    page, seen = _query(reader, _native_access(reader), scope=AssistantScope.ALL, per_page=100)

    assert page["data"]
    assert set(seen) == {row.id for row in page["data"]}
    for row_id, verbs in seen.items():
        held = frozenset(Verb[name] for name in verbs or ())
        assert held == _check(reader, row_id).verbs
        assert Verb.MANAGE in held


@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_the_permission_of_the_list_operation_is_read_from_the_table(
    mode, implementation, seeded, lifetimes, sync_engine
):
    _set_mode(sync_engine, mode)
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
        return connection.execute(select(decision.allowed), binds).scalar_one()


@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_the_list_keeps_exactly_the_assistants_the_object_statement_of_the_list_operation_allows(
    mode, implementation, seeded, lifetimes, sync_engine
):
    _set_mode(sync_engine, mode)
    _project_admin_named_on_an_assistant_outside_its_project(sync_engine, seeded, lifetimes)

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
@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_the_page_reads_the_platform_holding_of_the_list_permission_as_an_init_plan(
    mode, implementation, project_scoped, seeded, lifetimes, sync_engine
):
    _set_mode(sync_engine, mode)
    if project_scoped:
        _remove_assignments(sync_engine, seeded.user_id(MEMBER_READER), DEFAULT_MEMBER)
        add_assignment(sync_engine, seeded.user_id(MEMBER_READER), DEFAULT_MEMBER, lifetimes[ALPHA])

    relationships = _gate_relationships(_page_plan(sync_engine, seeded, MEMBER_READER))

    assert _listed_natively(seeded, MEMBER_READER) == {"S", "GL"}
    assert relationships
    assert set(relationships) == {"InitPlan"}
