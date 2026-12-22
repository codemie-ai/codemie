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

import pytest
from fastapi.testclient import TestClient

from codemie.core.workflow_models.workflow_config import WorkflowConfig
from codemie.rest_api.main import app
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.security.user import User
from codemie.service.assistant.assistant_repository import AssistantRepository
from codemie_acs.repository import relation
from codemie_acs.rest_api.schemas import AcsMode
from codemie_acs.service import facade
from codemie_acs.service.context import make_context
from codemie_acs.service.decision import PAGE_ALIAS, ROW_ATTRIBUTE, ListAccess
from codemie_acs.service.errors import AcsError
from codemie_acs.service.native import NativeImplementation
from codemie_acs.vocabulary import ObjectType, PrincipalKind, Verb
from tests.codemie_acs.acs_rows import add_grant, add_lifetime, end_lifetime, write_acs_rows
from tests.codemie_acs.login import as_user, load_user
from tests.codemie_acs.parity_cases import GRANTED_TO_G, LIST_CASES, PERSONAL, DetailCase
from tests.codemie_acs.seed import ALPHA, BETA, Seeded, seed
from tests.codemie_acs.test_list_page_shape import POSITION, _assistant_statements, _count_and_page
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


@pytest.fixture
def seeded(sync_engine):
    return seed(sync_engine)


@pytest.fixture
def lifetimes(sync_engine, seeded):
    return write_acs_rows(sync_engine, seeded)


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


def _reader_of(case: DetailCase, seeded: Seeded) -> User:
    seed_user = seeded.users[case.user]
    return _login_user(seed_user) if case.via_login else load_user(seed_user)


def _one_line(sql: str) -> str:
    return " ".join(sql.split())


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
def test_the_page_and_the_count_share_one_filter_an_in_over_union_all(
    mode, implementation, seeded, lifetimes, sync_engine
):
    _set_mode(sync_engine, mode)
    reader = load_user(seeded.users[GRANTEE])
    access = _native_access(reader)
    list_filter = _one_line(relation.sql_text(access.filter))
    verbs = _one_line(relation.sql_text(access.verbs))

    with _assistant_statements() as executed:
        result = AssistantRepository().query(reader, page=1, per_page=2, access=access)

    count, page = _count_and_page(executed)
    selected, opened, rest = page.partition(f", {verbs} AS anon_1 FROM (SELECT ")
    inner, closed, tail = rest.rpartition(f") AS {PAGE_ALIAS}")
    filtered, _, paging = inner.rpartition(" ORDER BY ")
    assert opened and closed
    assert list_filter.startswith("assistants.id IN (SELECT o.id AS object_id FROM acs_object AS o ")
    assert list_filter.count(" UNION ALL ") == 3
    assert f"acs_p.object_id = {PAGE_ALIAS}.id" in verbs
    assert selected.startswith(f"SELECT {PAGE_ALIAS}.id")
    assert filtered.count(list_filter) == 1
    assert count.count(list_filter) == 1
    assert filtered.count(" UNION ALL ") == 3
    assert count.count(" UNION ALL ") == 3
    assert "array_agg" not in inner
    assert "array_agg" not in count
    assert " LIMIT " in paging
    assert " OFFSET " in paging
    assert tail == f" ORDER BY {PAGE_ALIAS}.{POSITION}"
    assert result["pagination"]["total"] == len(GRANTED_TO_G)
    assert len(result["data"]) == 2
    assert all(getattr(row, ROW_ATTRIBUTE) == ["VIEW", "USE"] for row in result["data"])


@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_the_native_access_binds_the_subject_and_clears_the_external_user_limit(
    mode, implementation, seeded, lifetimes, sync_engine
):
    _set_mode(sync_engine, mode)
    reader = load_user(seeded.users[EXTERNAL])

    access = _native_access(reader)

    assert reader.is_external_user
    assert access.params == {relation.SUBJECT_PARAM: reader.id}
    assert access.external_user_limit is False
    assert access.page_alias == PAGE_ALIAS
    assert access.row_attribute == ROW_ATTRIBUTE
    assert access.filter is relation.list_filter(ObjectType.ASSISTANT, None, Assistant.__table__.c.id)
    assert access.path_term is relation.named_user_term(ObjectType.ASSISTANT, Assistant.__table__.c.id)
    assert access.verbs is relation.list_verbs(ObjectType.ASSISTANT)


def test_the_list_gate_refuses_a_registered_type_that_is_not_listed(seeded, sync_engine, captured_logs):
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
    page = AssistantRepository().query(reader, apply_scope=False, per_page=100, access=_native_access(reader))

    rows = {row.id: row for row in page["data"]}
    row_verbs = frozenset(Verb[name] for name in getattr(rows[assistant_id], ROW_ATTRIBUTE) or ())
    assert set(rows) == {item.id for item in seeded.assistants.values()}
    assert row_verbs == detail.verbs
    assert bool(row_verbs) is case.verdict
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
    page = AssistantRepository().query(user, per_page=100, access=_native_access(user))

    row_verbs = {seeded.assistant_key(row.id): getattr(row, ROW_ATTRIBUTE) for row in page["data"]}
    assert "P" not in before
    assert keys == before | {"P"}
    assert total == len(keys)
    assert row_verbs["P"] == ["USE"]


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
    page = AssistantRepository().query(reader, per_page=100, access=_native_access(reader))

    row_verbs = {seeded.assistant_key(row.id): getattr(row, ROW_ATTRIBUTE) for row in page["data"]}
    assert reader.is_external_user
    assert before == set()
    assert keys == {"S", "W"}
    assert total == 2
    assert row_verbs == {"S": ["VIEW", "USE"], "W": ["VIEW", "USE", "EDIT", "MANAGE"]}
