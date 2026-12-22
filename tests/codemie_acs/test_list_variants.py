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

import re
from datetime import UTC, datetime
from typing import NamedTuple

import pytest
from sqlalchemy import false, or_, select, true
from sqlalchemy import text as raw_sql

from codemie.core.models import CreatedByUser
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.models.guardrail import Guardrail
from codemie.rest_api.models.settings import Settings
from codemie.rest_api.models.usage.assistant_user_mapping import AssistantUserMapping
from codemie.rest_api.security.user import User
from codemie.service.assistant.list_access import default_list_access
from codemie_acs.legacy.adapter import LegacyAdapter
from codemie_acs.repository import relation
from codemie_acs.service import rule_revision, statements
from codemie_acs.service.context import make_context
from codemie_acs.service.native import NativeImplementation
from codemie_acs.service.registry import list_operation
from codemie_acs.service.registry.checks import any_code
from codemie_acs.service.registry.entries import OwnedClassEntry
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.service.registry.sync import sync
from codemie_acs.vocabulary import Grade, ObjectType, OverrideEffect, PrincipalKind, SubjectType, Verb
from tests.codemie_acs.acs_rows import (
    add_grant,
    add_lifetime,
    add_object,
    add_override,
    add_project_name,
    add_subject,
    assign_permissions,
)
from tests.codemie_acs.capture import statements as executed_statements
from tests.codemie_acs.legacy_rows import save_assistant, save_conversation, save_hosted_application
from tests.codemie_acs.owned_classes import (
    GOVERNED_HOST_CLASS,
    GOVERNED_HOST_OPERATION,
    HOST_LESS_CLASS,
    HOST_LESS_OPERATION,
    PROJECT_HOST_CLASS,
    PROJECT_HOST_OPERATION,
    declare_owned_classes,
    save_governed_host_record,
    save_host_less_record,
    save_project_host_record,
)
from tests.codemie_acs.test_registrations import MODELS

OWNER = "owner"
HOLDER = "holder"
DENIED = "denied"
ADMIN = "admin"
PROJECT_ONLY = "project-only"
NOBODY = "nobody"
NAMED_ONLY = "named-only"
SUBJECTS = (OWNER, HOLDER, DENIED, ADMIN, PROJECT_ONLY, NOBODY, NAMED_ONLY)
SAVERS = {
    ObjectType.ASSISTANT: save_assistant,
    ObjectType.CONVERSATION: save_conversation,
    ObjectType.HOSTED_APPLICATION: save_hosted_application,
}
COMPARED_TYPES = [ObjectType.ASSISTANT, ObjectType.CONVERSATION, ObjectType.HOSTED_APPLICATION]
ALL_TYPES = list(MODELS)
HELD_CTES = ("acs_held_list_operation", "acs_held_verbs", "acs_held")
FORBIDDEN_KEYWORDS = ("row_number", "LIMIT", "ORDER BY")
HOSTED = ObjectType.HOSTED_APPLICATION


class World(NamedTuple):
    object_type: ObjectType
    in_project: str
    in_other_project: str
    project_key: int | None
    other_project_key: int | None


def _list_code(object_type: ObjectType) -> str:
    entry = next(
        item
        for item in SHIPPED_REGISTRY.operations
        if item.type is object_type and item.name == list_operation(object_type)
    )
    return entry.permission_code


def _has_any_permission(object_type: ObjectType) -> bool:
    return any_code(object_type, Verb.VIEW) in {entry.code for entry in SHIPPED_REGISTRY.permissions}


def _saved_id(object_type: ObjectType) -> str:
    return str(SAVERS[object_type]().id)


def _world(sync_engine, object_type: ObjectType) -> World:
    sync(SHIPPED_REGISTRY)
    has_project = statements.type_facts(object_type).has_project
    for subject in SUBJECTS:
        add_subject(sync_engine, subject)
    project_key = add_lifetime(sync_engine, (OWNER, HOLDER, DENIED, PROJECT_ONLY)) if has_project else None
    other_key = add_lifetime(sync_engine, ()) if has_project else None
    in_project, in_other = _saved_id(object_type), _saved_id(object_type)
    add_object(sync_engine, object_type, in_project, OWNER, project_key)
    add_object(sync_engine, object_type, in_other, OWNER, other_key)
    code = _list_code(object_type)
    for subject in (HOLDER, DENIED):
        add_grant(sync_engine, in_project, PrincipalKind.USER, subject, Grade.VIEW, object_type)
        add_grant(sync_engine, in_other, PrincipalKind.USER, subject, Grade.VIEW, object_type)
        assign_permissions(sync_engine, subject, [code], project_key)
    add_override(sync_engine, DENIED, code, OverrideEffect.DENY)
    add_grant(sync_engine, in_project, PrincipalKind.PROJECT, None, Grade.VIEW, object_type)
    assign_permissions(sync_engine, PROJECT_ONLY, [code], project_key)
    if _has_any_permission(object_type):
        assign_permissions(sync_engine, ADMIN, [any_code(object_type, Verb.VIEW)])
    add_grant(sync_engine, in_project, PrincipalKind.USER, NAMED_ONLY, Grade.VIEW, object_type)
    return World(object_type, in_project, in_other, project_key, other_key)


def _access(object_type: ObjectType, subject: str):
    context = make_context(User(id=subject, username=subject, name=subject), "corr")
    return NativeImplementation().list_access(context, object_type, list_operation(object_type), MODELS[object_type])


def _ids(sync_engine, object_type: ObjectType, access, expression) -> set[str]:
    model_id = MODELS[object_type].__table__.c.id
    with sync_engine.connect() as connection:
        rows = connection.execute(select(model_id).where(expression), access.params).scalars()
        return {str(row) for row in rows}


def _oracle(sync_engine, world: World, subject: str) -> set[str]:
    decision = statements.object_statement(world.object_type, list_operation(world.object_type))
    allowed = set()
    with sync_engine.connect() as connection:
        for object_id in (world.in_project, world.in_other_project):
            binds = {
                **relation.subject_binds(subject, SubjectType.USER),
                relation.OBJECT_PARAM: object_id,
                relation.TIME_PARAM: datetime.now(UTC),
            }
            if connection.execute(select(decision.allowed), binds).scalar_one():
                allowed.add(object_id)
    return allowed


@pytest.mark.parametrize("object_type", COMPARED_TYPES)
def test_the_arms_list_the_rows_of_the_object_statement_for_each_kind_of_subject(object_type, sync_engine):
    world = _world(sync_engine, object_type)
    listed = {}

    for subject in SUBJECTS:
        access = _access(object_type, subject)
        listed[subject] = _ids(sync_engine, object_type, access, or_(*access.arms))

        assert listed[subject] == _oracle(sync_engine, world, subject), subject

    assert world.in_project in listed[HOLDER]
    assert world.in_project not in listed[DENIED]
    assert listed[ADMIN] == ({world.in_project, world.in_other_project} if _has_any_permission(object_type) else set())
    assert listed[NOBODY] == set()
    assert (world.in_project in listed[PROJECT_ONLY]) is statements.type_facts(object_type).has_project


@pytest.mark.parametrize("object_type", COMPARED_TYPES)
def test_the_path_term_gives_the_named_grants_of_a_subject_holding_the_list_permission(object_type, sync_engine):
    world = _world(sync_engine, object_type)

    held = {subject: _access(object_type, subject) for subject in (HOLDER, DENIED, NOBODY, NAMED_ONLY)}
    listed = {subject: _ids(sync_engine, object_type, held[subject], held[subject].path_term) for subject in held}

    assert world.in_project in listed[HOLDER]
    assert listed[HOLDER] == _oracle(sync_engine, world, HOLDER)
    assert listed[DENIED] == set()
    assert listed[NOBODY] == set()
    assert listed[NAMED_ONLY] == set()


def _verdict_verbs(sync_engine, object_type: ObjectType, subject: str, object_id: str) -> frozenset[Verb]:
    decision = statements.object_statement(object_type, list_operation(object_type))
    binds = {
        **relation.subject_binds(subject, SubjectType.USER),
        relation.OBJECT_PARAM: object_id,
        relation.TIME_PARAM: datetime.now(UTC),
    }
    with sync_engine.connect() as connection:
        return frozenset(Verb[name] for name in connection.execute(select(decision.verbs), binds).scalar_one() or ())


@pytest.mark.parametrize("object_type", COMPARED_TYPES)
def test_the_verb_column_gives_each_listed_row_the_verbs_of_its_object_verdict_in_the_same_query(
    object_type, sync_engine
):
    _world(sync_engine, object_type)
    table = MODELS[object_type].__table__
    compared = 0

    for subject in SUBJECTS:
        access = _access(object_type, subject)
        page = select(table.c.id).where(or_(*access.arms, access.path_term)).subquery(relation.PAGE_ALIAS)
        with sync_engine.connect() as connection:
            rows = connection.execute(select(page.c.id, access.verbs), access.params).all()
        for row_id, verbs in rows:
            held = frozenset(Verb[name] for name in verbs or ())
            assert held == _verdict_verbs(sync_engine, object_type, subject, str(row_id)), (subject, row_id)
            compared += 1

    assert compared


def _compiled(object_type: ObjectType) -> dict[str, str]:
    entry = next(item for item in SHIPPED_REGISTRY.type_rules if item.type is object_type)
    pieces = statements.list_statement(object_type, list_operation(object_type), entry.id_column)
    texts = {f"arm{index}": relation.arm_text(arm, entry.id_column) for index, arm in enumerate(pieces.arms)}
    texts["path_term"] = relation.sql_text(pieces.named_user)
    texts["verbs"] = relation.sql_text(pieces.verbs)
    return texts


def test_the_compiled_list_expressions_hold_no_window_limit_or_order():
    for object_type in ALL_TYPES:
        for name, text in _compiled(object_type).items():
            if name == "verbs":
                continue
            assert not any(keyword in text for keyword in FORBIDDEN_KEYWORDS), (object_type, name)


def test_each_expression_reading_held_rows_carries_its_own_nested_materialized_cte():
    for object_type in ALL_TYPES:
        for name, text in _compiled(object_type).items():
            for cte in HELD_CTES:
                reads = re.search(rf"(FROM|JOIN) {cte}\b", text) is not None
                assert not reads or re.search(rf"{cte} AS MATERIALIZED\s*\(", text), (object_type, name, cte)
            assert not text.lstrip().startswith("WITH"), (object_type, name)


def test_the_hosted_named_user_term_gives_named_grants_in_any_project_and_none_for_a_grant_without_effect(
    sync_engine,
):
    sync(SHIPPED_REGISTRY)
    for subject in (HOLDER, NOBODY):
        add_subject(sync_engine, subject)
    add_subject(sync_engine, OWNER)
    first, second = add_lifetime(sync_engine, (OWNER,)), add_lifetime(sync_engine, ())
    in_first, in_second = _saved_id(HOSTED), _saved_id(HOSTED)
    add_object(sync_engine, HOSTED, in_first, OWNER, first)
    add_object(sync_engine, HOSTED, in_second, OWNER, second)
    for subject in (HOLDER, NOBODY):
        add_grant(sync_engine, in_first, PrincipalKind.USER, subject, Grade.VIEW, HOSTED)
        add_grant(sync_engine, in_second, PrincipalKind.USER, subject, Grade.VIEW, HOSTED)
    assign_permissions(sync_engine, HOLDER, [_list_code(HOSTED)])

    holder, nobody = _access(HOSTED, HOLDER), _access(HOSTED, NOBODY)

    assert _ids(sync_engine, HOSTED, holder, holder.path_term) == {in_first, in_second}
    assert _ids(sync_engine, HOSTED, nobody, nobody.path_term) == set()


ADMIN_LIST_OPERATION = "conversation.admin-list"
ADMIN_LIST_CODE = "conversation:admin-list"
STRANGER = "stranger"
HOLDER_OF_ANY = "holder-of-any"
HOLDER_OF_ANY_ELSEWHERE = "holder-of-any-elsewhere"
RECORD_OWNER = "record-owner"
PROJECT = "alpha"
OTHER_PROJECT = "beta"
OWNED_SUBJECTS = (OWNER, HOLDER, HOLDER_OF_ANY, HOLDER_OF_ANY_ELSEWHERE, STRANGER, NOBODY, RECORD_OWNER)


class OwnedCase(NamedTuple):
    owned: OwnedClassEntry
    operation: str
    model: type
    permission: str
    any_permission: str
    platform_scoped: bool


OWNED_CASES = [
    OwnedCase(
        GOVERNED_HOST_CLASS,
        GOVERNED_HOST_OPERATION,
        AssistantUserMapping,
        "mapping:manage",
        any_code(ObjectType.ASSISTANT, Verb.USE),
        False,
    ),
    OwnedCase(PROJECT_HOST_CLASS, PROJECT_HOST_OPERATION, Guardrail, "guardrail:manage", "guardrail:manage-any", False),
    OwnedCase(
        HOST_LESS_CLASS,
        HOST_LESS_OPERATION,
        Settings,
        "personal-integration:delete",
        "personal-integration:delete-any",
        True,
    ),
]
OWNED_IDS = ["governed host", "project host", "host-less"]


class OwnedWorld(NamedTuple):
    records: dict[str, str]
    project_key: int
    other_project_key: int


def _owned_records(case: OwnedCase) -> dict[str, str]:
    if case.owned is GOVERNED_HOST_CLASS:
        return {
            "owned": save_governed_host_record(OWNER, "assistant-1"),
            "owned elsewhere": save_governed_host_record(OWNER, "assistant-2"),
            "foreign": save_governed_host_record(RECORD_OWNER, "assistant-1"),
        }
    if case.owned is PROJECT_HOST_CLASS:
        return {
            "owned": save_project_host_record(OWNER, PROJECT),
            "owned elsewhere": save_project_host_record(OWNER, OTHER_PROJECT),
            "foreign": save_project_host_record(RECORD_OWNER, PROJECT),
        }
    return {
        "owned": save_host_less_record(OWNER),
        "owned elsewhere": save_host_less_record(OWNER),
        "foreign": save_host_less_record(RECORD_OWNER),
    }


def _owned_world(sync_engine, case: OwnedCase) -> OwnedWorld:
    sync(SHIPPED_REGISTRY)
    for subject in OWNED_SUBJECTS:
        add_subject(sync_engine, subject)
    project_key, other_key = add_lifetime(sync_engine, ()), add_lifetime(sync_engine, ())
    add_project_name(sync_engine, project_key, PROJECT)
    add_project_name(sync_engine, other_key, OTHER_PROJECT)
    add_object(sync_engine, ObjectType.ASSISTANT, "assistant-1", RECORD_OWNER, project_key)
    add_object(sync_engine, ObjectType.ASSISTANT, "assistant-2", RECORD_OWNER, other_key)
    add_grant(sync_engine, "assistant-1", PrincipalKind.USER, HOLDER, Grade.USE, ObjectType.ASSISTANT)
    scope = None if case.platform_scoped else project_key
    for subject in (OWNER, HOLDER, HOLDER_OF_ANY, HOLDER_OF_ANY_ELSEWHERE, STRANGER):
        assign_permissions(sync_engine, subject, [case.permission], scope)
    assign_permissions(sync_engine, HOLDER_OF_ANY, [case.any_permission], scope)
    assign_permissions(sync_engine, HOLDER_OF_ANY_ELSEWHERE, [case.any_permission], other_key)
    return OwnedWorld(_owned_records(case), project_key, other_key)


def _owned_access(case: OwnedCase, subject: str):
    context = make_context(User(id=subject, username=subject, name=subject), "corr")
    return NativeImplementation().list_access(context, case.owned, case.operation, case.model)


def _owned_ids(sync_engine, case: OwnedCase, subject: str) -> set[str]:
    access = _owned_access(case, subject)
    with sync_engine.connect() as connection:
        rows = connection.execute(select(case.model.__table__.c.id).where(or_(*access.arms)), access.params).scalars()
        return {str(row) for row in rows}


def _authorized_ids(sync_engine, case: OwnedCase, world: OwnedWorld, subject: str) -> set[str]:
    allowed = set()
    with sync_engine.connect() as connection:
        for record_id in world.records.values():
            binds = {
                **relation.subject_binds(subject, SubjectType.USER),
                relation.RECORD_ID_PARAM: record_id,
                relation.TIME_PARAM: datetime.now(UTC),
            }
            if connection.execute(statements.own_statement(case.owned, case.operation), binds).one().allowed:
                allowed.add(record_id)
    return allowed


def _labels(world: OwnedWorld, ids: set[str]) -> set[str]:
    return {label for label, record_id in world.records.items() if record_id in ids}


@pytest.mark.parametrize("case", OWNED_CASES, ids=OWNED_IDS)
def test_the_owned_list_gives_the_records_authorize_allows_for_each_kind_of_subject(case, sync_engine, monkeypatch):
    declare_owned_classes(monkeypatch)
    world = _owned_world(sync_engine, case)

    listed = {subject: _owned_ids(sync_engine, case, subject) for subject in OWNED_SUBJECTS}

    for subject in OWNED_SUBJECTS:
        assert listed[subject] == _authorized_ids(sync_engine, case, world, subject), subject
    everything = {"owned", "owned elsewhere", "foreign"}
    assert _labels(world, listed[OWNER]) == ({"owned", "owned elsewhere"} if case.platform_scoped else {"owned"})
    assert _labels(world, listed[HOLDER_OF_ANY]) == (everything if case.platform_scoped else {"owned", "foreign"})
    assert _labels(world, listed[HOLDER]) == ({"owned", "foreign"} if case.owned is GOVERNED_HOST_CLASS else set())
    assert listed[HOLDER_OF_ANY_ELSEWHERE] == set()
    assert listed[STRANGER] == set()
    assert listed[NOBODY] == set()


def test_the_owned_list_is_one_query_with_no_columns_and_no_permission_code(sync_engine, monkeypatch):
    declare_owned_classes(monkeypatch)
    for case in OWNED_CASES:
        access = _owned_access(case, OWNER)

        with executed_statements() as executed:
            _owned_ids(sync_engine, case, OWNER)
        text = relation.arm_text(access.arms[0], case.model.__table__.c.id)

        assert len(executed) == 1, case.operation
        assert (access.verbs, access.operations, access.fields, access.page_reader) == (None, None, None, None)
        assert access.path_term.compare(false())
        assert access.marketplace_limit.compare(true())
        assert set(access.params) == {relation.SUBJECT_PARAM, relation.SUBJECT_TYPE_PARAM, relation.TIME_PARAM}
        assert [entry.code for entry in SHIPPED_REGISTRY.permissions if entry.code in text] == [], case.operation
        assert not any(keyword in text for keyword in FORBIDDEN_KEYWORDS), case.operation
        assert re.search(r"acs_held_operation AS MATERIALIZED\s*\(", text), case.operation
        assert not text.lstrip().startswith("WITH"), case.operation


def test_the_owned_list_is_a_set_of_record_ids_built_one_time_that_never_reads_the_owned_table_for_the_outer_row():
    for case, arms in zip(OWNED_CASES, (3, 2, 2), strict=True):
        outer = case.model.__table__.c.id
        statement = statements.own_list_statement(case.owned, case.operation, outer)
        text = relation.sql_text(statement)

        assert statements.own_list_statement(case.owned, case.operation, outer) is statement, case.operation
        assert text.startswith(f"{outer.table.name}.id IN ("), case.operation
        assert f"= {outer.table.name}.id" not in text, case.operation
        assert text.count(f"FROM {case.owned.table.name} AS {relation.RECORD_ALIAS}") == arms, case.operation


def test_the_statement_texts_hold_an_owned_list_and_raw_filter_for_each_declared_class_operation(monkeypatch):
    declare_owned_classes(monkeypatch)
    texts = rule_revision.statement_texts()
    context = make_context(User(id=OWNER, username=OWNER, name=OWNER), "corr")

    for owned in (GOVERNED_HOST_CLASS, PROJECT_HOST_CLASS, HOST_LESS_CLASS):
        for operation in owned.operations:
            key = f"own-list.{owned.table.name}.{operation}"
            page = owned.table.alias(relation.PAGE_ALIAS)
            id_column = page.c[owned.id_column.name]
            filter_text = relation.arm_text(statements.own_list_statement(owned, operation, id_column), id_column)
            assert texts[key] == filter_text
    for case in OWNED_CASES:
        raw = NativeImplementation().list_text(context, case.owned, case.operation, case.model)
        assert texts[f"own-list.{case.owned.table.name}.{case.operation}.raw"] == raw.filter


ADMIN_SCOPED = "admin-scoped"
ADMIN_DENIED = "admin-denied"
ADMIN_SUBJECTS = (ADMIN, ADMIN_SCOPED, ADMIN_DENIED, NOBODY)


def _admin_world(sync_engine) -> set[str]:
    sync(SHIPPED_REGISTRY)
    for subject in ADMIN_SUBJECTS:
        add_subject(sync_engine, subject)
    project_key = add_lifetime(sync_engine, ())
    assign_permissions(sync_engine, ADMIN, [ADMIN_LIST_CODE])
    assign_permissions(sync_engine, ADMIN_SCOPED, [ADMIN_LIST_CODE], project_key)
    assign_permissions(sync_engine, ADMIN_DENIED, [ADMIN_LIST_CODE])
    add_override(sync_engine, ADMIN_DENIED, ADMIN_LIST_CODE, OverrideEffect.DENY)
    return {str(save_conversation().id), str(save_conversation().id)}


def _admin_access(subject: str):
    context = make_context(User(id=subject, username=subject, name=subject), "corr")
    return NativeImplementation().list_access(context, ObjectType.CONVERSATION, ADMIN_LIST_OPERATION, Conversation)


def _admin_listed(sync_engine, subject: str) -> set[str]:
    access = _admin_access(subject)
    with sync_engine.connect() as connection:
        rows = connection.execute(select(Conversation.id).where(or_(*access.arms)), access.params).scalars()
        return {str(row) for row in rows}


def _context_allowed(sync_engine, subject: str) -> bool:
    binds = {
        **relation.subject_binds(subject, SubjectType.USER),
        relation.PROJECT_NAME_PARAM: None,
        relation.TIME_PARAM: datetime.now(UTC),
    }
    with sync_engine.connect() as connection:
        return bool(connection.execute(statements.context_statement(ADMIN_LIST_OPERATION), binds).scalar_one())


def test_the_admin_list_gives_all_rows_only_to_a_platform_holder_and_agrees_with_the_context_statement(sync_engine):
    rows = _admin_world(sync_engine)

    listed = {subject: _admin_listed(sync_engine, subject) for subject in ADMIN_SUBJECTS}

    assert listed[ADMIN] == rows
    assert listed[ADMIN_SCOPED] == set()
    assert listed[ADMIN_DENIED] == set()
    assert listed[NOBODY] == set()
    for subject in ADMIN_SUBJECTS:
        assert bool(listed[subject]) is _context_allowed(sync_engine, subject), subject


def test_the_admin_list_has_no_columns_no_path_term_and_binds_the_project_name_as_null():
    access = _admin_access(ADMIN)

    assert (access.verbs, access.operations, access.fields, access.page_reader) == (None, None, None, None)
    assert access.path_term.compare(false())
    assert access.marketplace_limit.compare(true())
    assert dict(access.params) | {relation.TIME_PARAM: None} == {
        **relation.subject_binds(ADMIN, SubjectType.USER),
        relation.TIME_PARAM: None,
        relation.PROJECT_NAME_PARAM: None,
    }


def test_the_admin_filter_is_the_context_statement_and_adds_no_statement_key():
    text = relation.sql_text(statements.admin_list_statement(ADMIN_LIST_OPERATION))
    texts = rule_revision.statement_texts()

    assert text == f"({texts['context.conversation.admin-list']})"
    assert [key for key in texts if "admin-list" in key and not key.endswith(".raw")] == [
        "context.conversation.admin-list"
    ]


def test_the_admin_filter_holds_no_window_limit_or_order_and_its_own_nested_materialized_cte():
    text = relation.arm_text(statements.admin_list_statement(ADMIN_LIST_OPERATION), Conversation.__table__.c.id)

    assert not any(keyword in text for keyword in FORBIDDEN_KEYWORDS)
    assert re.search(r"acs_held_operation AS MATERIALIZED\s*\(", text)
    assert not text.lstrip().startswith("WITH")


RAW_PARAMETER = re.compile(r"(?<![:\w]):([A-Za-z_]\w*)")
RAW_COLUMNS = ("verbs", "operations", "fields")
EXTERNAL_PROJECT = "external-project"


def _raw_text(object_type: ObjectType, subject: str):
    context = make_context(User(id=subject, username=subject, name=subject), "corr")
    return NativeImplementation().list_text(context, object_type, list_operation(object_type), MODELS[object_type])


def _raw_rows(sync_engine, table: str, raw, names: tuple[str, ...]) -> dict[str, tuple]:
    columns = "".join(f", {raw.columns[name]} AS {name}" for name in names)
    page = f"SELECT acs_page.* FROM {table} AS acs_page WHERE {raw.filter} ORDER BY acs_page.id LIMIT 100"
    query = raw_sql(f"SELECT acs_page.id AS row_id{columns} FROM ({page}) AS acs_page")
    with sync_engine.connect() as connection:
        return {str(row.row_id): tuple(row)[1:] for row in connection.execute(query, raw.params)}


def _orm_rows(sync_engine, object_type: ObjectType, access, names: tuple[str, ...]) -> dict[str, tuple]:
    table = MODELS[object_type].__table__
    page = select(table).where(or_(*access.arms)).order_by(table.c.id).limit(100).subquery(relation.PAGE_ALIAS)
    query = select(page.c.id, *(getattr(access, name) for name in names))
    with sync_engine.connect() as connection:
        return {str(row[0]): tuple(row)[1:] for row in connection.execute(query, access.params)}


@pytest.mark.parametrize("object_type", COMPARED_TYPES)
def test_the_raw_text_returns_the_rows_of_the_orm_form_for_each_kind_of_subject(object_type, sync_engine):
    _world(sync_engine, object_type)
    table = MODELS[object_type].__table__.name

    for subject in SUBJECTS:
        raw = _raw_text(object_type, subject)
        orm = _orm_rows(sync_engine, object_type, _access(object_type, subject), ())

        assert set(_raw_rows(sync_engine, table, raw, ())) == set(orm), subject
    assert _raw_rows(sync_engine, table, _raw_text(object_type, HOLDER), ())


@pytest.mark.parametrize("object_type", COMPARED_TYPES)
def test_the_raw_text_returns_the_column_values_of_the_orm_form(object_type, sync_engine):
    _world(sync_engine, object_type)
    table = MODELS[object_type].__table__.name
    raw, access = _raw_text(object_type, HOLDER), _access(object_type, HOLDER)

    assert set(raw.columns) == set(RAW_COLUMNS)
    assert _raw_rows(sync_engine, table, raw, RAW_COLUMNS) == _orm_rows(sync_engine, object_type, access, RAW_COLUMNS)


@pytest.mark.parametrize("object_type", COMPARED_TYPES)
def test_the_raw_path_term_gives_the_rows_of_the_orm_path_term(object_type, sync_engine):
    _world(sync_engine, object_type)
    table = MODELS[object_type].__table__.name
    listed = {}

    for subject in (HOLDER, DENIED, NAMED_ONLY):
        raw, access = _raw_text(object_type, subject), _access(object_type, subject)
        query = raw_sql(f"SELECT acs_page.id FROM {table} AS acs_page WHERE {raw.path_term}")
        with sync_engine.connect() as connection:
            listed[subject] = {str(row) for row in connection.execute(query, raw.params).scalars()}

        assert listed[subject] == _ids(sync_engine, object_type, access, access.path_term), subject
        assert raw.marketplace_limit == "(true)"
    assert listed[HOLDER]


def test_the_raw_text_names_the_row_acs_page_and_binds_only_named_parameters_it_is_given():
    for object_type in ALL_TYPES:
        raw = _raw_text(object_type, HOLDER)

        assert "acs_page" in raw.filter, object_type
        assert "acs_page" in raw.path_term, object_type
        assert "acs_page" in raw.columns["verbs"], object_type
        for expression in (raw.filter, raw.path_term, *raw.columns.values()):
            assert "%(" not in expression, object_type
            assert set(RAW_PARAMETER.findall(expression)) <= set(raw.params), object_type
        assert raw.filter.startswith("(") and raw.filter.endswith(")"), object_type
        assert set(raw.params) == {relation.SUBJECT_PARAM, relation.SUBJECT_TYPE_PARAM, relation.TIME_PARAM}


def test_the_raw_text_is_built_one_time_and_equals_its_stored_texts():
    texts = rule_revision.statement_texts()
    for object_type in ALL_TYPES:
        raw, again = _raw_text(object_type, HOLDER), _raw_text(object_type, NOBODY)
        name = list_operation(object_type)

        assert again.filter is raw.filter, object_type
        assert all(again.columns[column] is raw.columns[column] for column in raw.columns), object_type
        assert texts[f"{name}.raw.filter"] == raw.filter, object_type
        assert texts[f"{name}.raw.named_user"] == raw.path_term, object_type
        for column, expression in raw.columns.items():
            assert texts[f"{name}.raw.{column}"] == expression, (object_type, column)


def _legacy_world() -> dict[str, User]:
    creator = CreatedByUser(id="legacy-creator", username="creator", name="creator")
    stranger = CreatedByUser(id="legacy-stranger", username="stranger", name="stranger")
    save_assistant(project="shared-project", shared=True, created_by=stranger)
    save_assistant(project="shared-project", shared=False, created_by=stranger)
    save_assistant(project="other-project", shared=False, created_by=creator)
    save_assistant(project=EXTERNAL_PROJECT, is_global=True, created_by=stranger)
    save_assistant(project="other-project", is_global=True, created_by=stranger)
    save_assistant(project="admin-project", shared=False, created_by=stranger)
    return {
        "member": User(id="legacy-member", username="member", name="member", project_names=["shared-project"]),
        "creator": User(id=creator.id, username="creator", name="creator", project_names=["nowhere"]),
        "project admin": User(
            id="legacy-pa", username="pa", name="pa", project_names=["nowhere"], admin_project_names=["admin-project"]
        ),
        "admin": User(id="legacy-admin", username="admin", name="admin", is_admin=True),
        "stranger to all": User(id="legacy-none", username="none", name="none", project_names=["nowhere"]),
    }


def test_the_legacy_raw_text_returns_the_rows_of_the_legacy_conditions(sync_engine):
    users = _legacy_world()

    for label, user in users.items():
        context = make_context(user, "corr")
        raw = LegacyAdapter().list_text(context, ObjectType.ASSISTANT, "assistant.list", Assistant)
        arms = default_list_access(user).arms
        with sync_engine.connect() as connection:
            today = {str(row) for row in connection.execute(select(Assistant.id).where(or_(*arms))).scalars()}
            query = raw_sql(f"SELECT acs_page.id FROM assistants AS acs_page WHERE {raw.filter}")
            listed = {str(row) for row in connection.execute(query, raw.params).scalars()}

        assert listed == today, label
        assert raw.columns == {}
        assert ("acs_page" in raw.filter) is not user.is_admin
        assert "%(" not in raw.filter


def test_the_legacy_raw_text_binds_the_user_names_as_named_parameters():
    user = User(id="legacy-member", username="member", name="member", project_names=["shared-project"])
    raw = LegacyAdapter().list_text(make_context(user, "corr"), ObjectType.ASSISTANT, "assistant.list", Assistant)

    texts = (raw.filter, raw.path_term, raw.marketplace_limit)
    assert {name for text in texts for name in RAW_PARAMETER.findall(text)} == set(raw.params)
    assert "shared-project" in raw.params.values()
    assert all("shared-project" not in text for text in texts)


@pytest.mark.parametrize("case", OWNED_CASES, ids=OWNED_IDS)
def test_the_owned_raw_text_returns_the_records_of_the_orm_form(case, sync_engine, monkeypatch):
    declare_owned_classes(monkeypatch)
    _owned_world(sync_engine, case)
    table = case.owned.table.name

    for subject in OWNED_SUBJECTS:
        context = make_context(User(id=subject, username=subject, name=subject), "corr")
        raw = NativeImplementation().list_text(context, case.owned, case.operation, case.model)
        query = raw_sql(f"SELECT acs_page.id FROM {table} AS acs_page WHERE {raw.filter}")
        with sync_engine.connect() as connection:
            listed = {str(row) for row in connection.execute(query, raw.params).scalars()}

        assert listed == _owned_ids(sync_engine, case, subject), subject
        assert raw.columns == {}
        assert set(raw.params) == {relation.SUBJECT_PARAM, relation.SUBJECT_TYPE_PARAM, relation.TIME_PARAM}


def test_the_admin_raw_text_gives_all_rows_to_a_platform_holder_and_binds_the_project_name_as_null(sync_engine):
    rows = _admin_world(sync_engine)

    for subject in ADMIN_SUBJECTS:
        context = make_context(User(id=subject, username=subject, name=subject), "corr")
        raw = NativeImplementation().list_text(context, ObjectType.CONVERSATION, ADMIN_LIST_OPERATION, Conversation)
        query = raw_sql(f"SELECT acs_page.id FROM conversations AS acs_page WHERE {raw.filter}")
        with sync_engine.connect() as connection:
            listed = {str(row) for row in connection.execute(query, raw.params).scalars()}

        assert listed == (rows if subject == ADMIN else set()), subject
        assert raw.columns == {}
        assert raw.params[relation.PROJECT_NAME_PARAM] is None
    assert rule_revision.statement_texts()["context.conversation.admin-list.raw"] == raw.filter
