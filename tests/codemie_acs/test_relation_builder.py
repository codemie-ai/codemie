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

import pytest
from sqlalchemy import Text, bindparam, insert, select
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import IntegrityError

from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.security.user import User
from codemie_acs.models import acs_grant, acs_member, acs_object, acs_project, acs_subject
from codemie_acs.repository import relation
from codemie_acs.service import native, statements
from codemie_acs.service.context import make_context
from codemie_acs.service.native import NativeImplementation
from codemie_acs.service.registry.entries import any_code
from codemie_acs.service.registry.roles import ADMIN, DEFAULT_MEMBER
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.service.decision import PAGE_ALIAS
from codemie_acs.service.registry.type_rules import TYPE_RULES
from codemie_acs.service.rule_revision import RULE_REVISION
from codemie_acs.vocabulary import (
    FieldAccess,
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
from tests.codemie_acs.acs_rows import (
    add_assignment,
    add_grant,
    add_lifetime,
    add_object,
    add_override,
    add_role,
    set_operation,
    write_type_rule,
)
from tests.codemie_acs.conftest import seed_shipped_registry
from tests.codemie_acs.statement_snapshots import (
    LICENSE_HEADER,
    MANIFEST_PATH,
    SNAPSHOT_DIR,
    expected_golden,
    expected_manifest,
    manifest_text,
    read_golden,
    revision_of,
    snapshot_file_text,
)
from tests.codemie_acs.statement_texts import statement_texts

QUOTED = re.compile(r"'((?:[^']|'')*)'")
PARAMETER = re.compile(r"%\((\w+)\)s")
SUBJECT_BINDS_AND_TIME = frozenset({relation.SUBJECT_PARAM, relation.SUBJECT_TYPE_PARAM, relation.TIME_PARAM})
DETAIL_TYPES = [entry.type for entry in TYPE_RULES]
CONVERSATION_LIST_VERBS = f"{ObjectType.CONVERSATION}.list.verbs"
DIRECT_ARM = "assistant.list.direct_arm"
PATH_ARM = "assistant.list.path_arm"
NAMED_USER = "assistant.list.named_user"
LIST_VERBS = "assistant.list.verbs"
LIST_STATEMENTS = (DIRECT_ARM, PATH_ARM, NAMED_USER, LIST_VERBS)


def _list_keys(object_type: ObjectType) -> list[str]:
    direct = ("direct_arm",) if statements.type_facts(object_type).has_project else ()
    return [f"{object_type.value}.list.{part}" for part in (*direct, "path_arm", "named_user", "verbs")]


EVERY_LIST_STATEMENT = tuple(key for object_type in DETAIL_TYPES for key in _list_keys(object_type))


PERMISSION_PROVENANCE = "permission.provenance"
EFFECTIVE_PERMISSIONS = "permission.effective"
SCOPED_PERMISSIONS = "permission.scoped"
PERMISSION_STATEMENTS = (PERMISSION_PROVENANCE, EFFECTIVE_PERMISSIONS)
HELD_ROWS = "held_rows"
VERBS_HELD_CTE = "acs_held_verbs"
OBJECT_OPERATIONS = tuple(SHIPPED_REGISTRY.object_operation_verbs)
OBJECT_STATEMENTS = {f"{key.type.value}.{key.name}": key for key in OBJECT_OPERATIONS}
OPERATION_NAMES = frozenset(entry.name for entry in SHIPPED_REGISTRY.operations)
CONTEXT_STATEMENTS = {f"context.{name}": name for name in SHIPPED_REGISTRY.context_operations}
ROW_STATEMENTS = tuple(f"{entry.value}.row.{part}" for entry in DETAIL_TYPES for part in ("operations", "fields"))
EMPTY_STATEMENTS = frozenset({"data-source.row.fields", "data-source.list.raw.fields"})
RAW_COLUMNS = ("verbs", "operations", "fields")
ADMIN_RAW_STATEMENT = "context.conversation.admin-list.raw"
RAW_STATEMENTS = (
    *(
        f"{object_type.value}.list.raw.{part}"
        for object_type in DETAIL_TYPES
        for part in ("filter", "named_user", *RAW_COLUMNS)
    ),
    ADMIN_RAW_STATEMENT,
)


def _statement_texts() -> dict[str, str]:
    return {key: text for key, text in statement_texts().items() if key not in RAW_STATEMENTS}


FIELD_NAMES = frozenset(entry.field for entry in SHIPPED_REGISTRY.projections)
FIELD_ACCESS_VALUES = frozenset(access.value for access in FieldAccess)
TYPE = ObjectType.ASSISTANT
FACTS = statements.type_facts(TYPE)
CHECK_VIOLATION = "23514"
ID_COLUMN = Assistant.__table__.c.id
LIST_OPERATION = "assistant.list"
LIST_PERMISSION = "assistant:read"

OWNER = "owner"
GRANTEE = "grantee"
MEMBER = "member"
STRANGER = "stranger"
EXTERNAL = "external"
INACTIVE = "inactive"
GHOST = "ghost"

OWNED = "owned"
NAMED = "named"
SHARED = "shared"
PUBLIC = "public"
ENDED = "ended"

ALL_VERBS = ["EDIT", "MANAGE", "USE", "VIEW"]
VIEW_AND_USE = ["USE", "VIEW"]
USE_ANY_ROLE = "use-any-holder"
USE_ANY_TYPES = (ObjectType.SKILL, ObjectType.ASSISTANT)
VISIBLE = {
    OWNER: {OWNED, PUBLIC},
    GRANTEE: {NAMED, PUBLIC},
    MEMBER: {SHARED, PUBLIC},
    STRANGER: {PUBLIC},
    EXTERNAL: {PUBLIC},
    INACTIVE: set(),
    GHOST: set(),
}


def _subject(connection: Connection, id_: str, *, active: bool = True, external: bool = False) -> None:
    connection.execute(insert(acs_subject).values(id=id_, active=active, external=external))


def _lifetime(connection: Connection, *, ended: bool = False) -> int:
    ended_at = datetime.now(UTC) if ended else None
    return connection.execute(
        insert(acs_project).values(ended_at=ended_at).returning(acs_project.c.project_key)
    ).scalar_one()


def _member(connection: Connection, project_key: int, subject_id: str) -> None:
    connection.execute(insert(acs_member).values(project_key=project_key, subject_id=subject_id))


def _object(connection: Connection, id_: str, project_key: int, owner_id: str | None = None) -> None:
    connection.execute(
        insert(acs_object).values(type=ObjectType.ASSISTANT, id=id_, project_key=project_key, owner_id=owner_id)
    )


def _grant(
    connection: Connection,
    object_id: str,
    kind: PrincipalKind,
    principal_id: str | None = None,
    grade: Grade = Grade.VIEW_USE,
) -> None:
    connection.execute(
        insert(acs_grant).values(
            object_type=ObjectType.ASSISTANT,
            object_id=object_id,
            principal_kind=kind,
            principal_id=principal_id,
            grade=grade,
        )
    )


@pytest.fixture
def rows(sync_engine) -> Engine:
    with sync_engine.begin() as connection:
        for id_ in (OWNER, GRANTEE, MEMBER, STRANGER):
            _subject(connection, id_)
        _subject(connection, EXTERNAL, external=True)
        _subject(connection, INACTIVE, active=False)
        write_type_rule(connection, ObjectType.ASSISTANT)

        live = _lifetime(connection)
        _member(connection, live, MEMBER)
        _member(connection, live, INACTIVE)

        _object(connection, OWNED, live, OWNER)
        _object(connection, NAMED, live)
        _grant(connection, NAMED, PrincipalKind.USER, GRANTEE)
        _grant(connection, NAMED, PrincipalKind.USER, EXTERNAL)
        _grant(connection, NAMED, PrincipalKind.USER, INACTIVE)
        _grant(connection, NAMED, PrincipalKind.USER, GHOST)
        _object(connection, SHARED, live)
        _grant(connection, SHARED, PrincipalKind.PROJECT)
        _object(connection, PUBLIC, live, INACTIVE)
        _grant(connection, PUBLIC, PrincipalKind.EVERYONE)

        past = _lifetime(connection, ended=True)
        _member(connection, past, MEMBER)
        _object(connection, ENDED, past, OWNER)
        _grant(connection, ENDED, PrincipalKind.USER, GRANTEE)
        _grant(connection, ENDED, PrincipalKind.PROJECT)
        _grant(connection, ENDED, PrincipalKind.EVERYONE)
    return sync_engine


def _verbs(
    engine: Engine, subject_id: str, object_id: str, target_type: ObjectType = ObjectType.ASSISTANT
) -> list[str] | None:
    with engine.connect() as connection:
        names = connection.execute(
            select(
                relation.list_verbs(statements.type_facts(target_type), bindparam(relation.OBJECT_PARAM, type_=Text))
            ),
            {
                **relation.subject_binds(subject_id, SubjectType.USER),
                relation.OBJECT_PARAM: object_id,
                relation.TIME_PARAM: datetime.now(UTC),
            },
        ).scalar_one()
    return None if names is None else sorted(names)


@pytest.mark.parametrize(
    ("subject_id", "object_id", "expected"),
    [
        pytest.param(OWNER, OWNED, ALL_VERBS, id="owner"),
        pytest.param(STRANGER, OWNED, None, id="owner-branch-other-reader"),
        pytest.param(GRANTEE, NAMED, VIEW_AND_USE, id="user"),
        pytest.param(STRANGER, NAMED, None, id="user-branch-other-reader"),
        pytest.param(MEMBER, SHARED, VIEW_AND_USE, id="project"),
        pytest.param(STRANGER, SHARED, None, id="project-branch-not-a-member"),
        pytest.param(STRANGER, PUBLIC, VIEW_AND_USE, id="everyone"),
        pytest.param(EXTERNAL, PUBLIC, VIEW_AND_USE, id="everyone-external"),
    ],
)
def test_detail_verbs_follow_the_four_branches(rows, subject_id, object_id, expected):
    assert _verbs(rows, subject_id, object_id) == expected


@pytest.mark.parametrize("object_id", [NAMED, SHARED, PUBLIC])
def test_an_inactive_subject_gets_nothing_from_any_branch(rows, object_id):
    assert _verbs(rows, INACTIVE, object_id) is None


def test_a_reader_with_no_subject_row_gets_nothing(rows):
    assert _verbs(rows, GHOST, PUBLIC) is None


def _takes_an_object_with_no_project(sync_engine: Engine, object_type: ObjectType) -> bool:
    with sync_engine.begin() as connection:
        write_type_rule(connection, object_type)
    try:
        with sync_engine.begin() as connection:
            connection.execute(insert(acs_object).values(type=object_type, id=OWNED, project_key=None))
    except IntegrityError as error:
        assert error.orig.pgcode == CHECK_VIOLATION
        assert error.orig.diag.constraint_name == "acs_object_project_unless_conversation"
        return False
    return True


@pytest.mark.parametrize("entry", SHIPPED_REGISTRY.type_rules, ids=lambda entry: entry.type.value)
def test_the_table_takes_an_object_with_no_project_exactly_for_a_type_registered_with_no_project(sync_engine, entry):
    assert _takes_an_object_with_no_project(sync_engine, entry.type) is (entry.project is None)


def test_a_conversation_with_a_project_is_refused(sync_engine):
    with pytest.raises(IntegrityError) as error, sync_engine.begin() as connection:
        write_type_rule(connection, ObjectType.CONVERSATION)
        project_key = _lifetime(connection)
        connection.execute(insert(acs_object).values(type=ObjectType.CONVERSATION, id=OWNED, project_key=project_key))

    assert error.value.orig.diag.constraint_name == "acs_object_project_unless_conversation"


def test_a_conversation_with_no_project_gives_its_owner_and_its_grantee_the_verbs_of_their_grades(sync_engine):
    with sync_engine.begin() as connection:
        _subject(connection, OWNER)
        _subject(connection, GRANTEE)
        write_type_rule(connection, ObjectType.CONVERSATION)
    add_object(sync_engine, ObjectType.CONVERSATION, OWNED, OWNER, None)
    add_grant(sync_engine, OWNED, PrincipalKind.USER, GRANTEE, Grade.VIEW_USE, ObjectType.CONVERSATION)

    assert _verbs(sync_engine, OWNER, OWNED, ObjectType.CONVERSATION) == ALL_VERBS
    assert _verbs(sync_engine, GRANTEE, OWNED, ObjectType.CONVERSATION) == VIEW_AND_USE


def test_use_any_gives_view_on_a_skill_of_its_scope_and_not_on_an_assistant(sync_engine):
    seed_shipped_registry()
    with sync_engine.begin() as connection:
        _subject(connection, OWNER)
        _subject(connection, STRANGER)
    project_key = add_lifetime(sync_engine, ())
    add_object(sync_engine, ObjectType.SKILL, OWNED, OWNER, project_key)
    add_object(sync_engine, ObjectType.ASSISTANT, OWNED, OWNER, project_key)
    add_role(
        sync_engine,
        USE_ANY_ROLE,
        [(any_code(target_type, Verb.USE), RolePermissionSource.REGISTRY) for target_type in USE_ANY_TYPES],
    )
    add_assignment(sync_engine, STRANGER, USE_ANY_ROLE, project_key)

    assert _verbs(sync_engine, STRANGER, OWNED, ObjectType.SKILL) == VIEW_AND_USE
    assert _verbs(sync_engine, STRANGER, OWNED, ObjectType.ASSISTANT) == ["USE"]


def test_verbs_of_two_branches_come_once(rows):
    with rows.begin() as connection:
        _grant(connection, OWNED, PrincipalKind.EVERYONE)
        _grant(connection, SHARED, PrincipalKind.USER, MEMBER, Grade.EDIT)

    assert _verbs(rows, OWNER, OWNED) == ALL_VERBS
    assert _verbs(rows, MEMBER, SHARED) == ["EDIT", "USE", "VIEW"]


def _listed(engine: Engine, subject_id: str, condition) -> set[str]:
    with engine.connect() as connection:
        return set(
            connection.execute(
                select(acs_object.c.id).where(condition),
                {**relation.subject_binds(subject_id, SubjectType.USER), relation.TIME_PARAM: datetime.now(UTC)},
            ).scalars()
        )


def _pieces(facts: relation.TypeFacts = FACTS) -> relation.ListPieces:
    return relation.list_pieces(facts, statements.operation_ref(f"{facts.type}.list", facts.type), acs_object.c.id)


@pytest.fixture
def listing(rows) -> Engine:
    seed_shipped_registry()
    for subject_id in (OWNER, GRANTEE, MEMBER, STRANGER, EXTERNAL, INACTIVE):
        add_assignment(rows, subject_id, DEFAULT_MEMBER)
    return rows


def _project_of(engine: Engine, object_id: str) -> int:
    with engine.connect() as connection:
        return connection.execute(select(acs_object.c.project_key).where(acs_object.c.id == object_id)).scalar_one()


def _listed_by_arms(engine: Engine, subject_id: str) -> set[str]:
    by_arm = [_listed(engine, subject_id, arm) for arm in _pieces().arms]
    assert len(by_arm) == 2
    assert by_arm[0].isdisjoint(by_arm[1])
    return by_arm[0] | by_arm[1]


@pytest.mark.parametrize(("subject_id", "expected"), VISIBLE.items())
def test_the_list_arms_keep_the_rows_that_have_verbs(listing, subject_id, expected):
    assert _listed_by_arms(listing, subject_id) == expected


def test_the_list_arms_drop_every_row_of_a_subject_that_does_not_hold_the_list_permission(rows):
    seed_shipped_registry()

    assert _listed_by_arms(rows, OWNER) == set()
    assert _listed_by_arms(rows, STRANGER) == set()


def test_the_list_arms_of_the_verb_of_the_list_operation_drop_the_rows_that_lack_it(listing):
    with listing.begin() as connection:
        _grant(connection, OWNED, PrincipalKind.USER, STRANGER, Grade.USE)
    before = _listed_by_arms(listing, STRANGER)
    set_operation(listing, LIST_OPERATION, TYPE, verb=OperationVerb.VIEW)

    assert _verbs(listing, STRANGER, OWNED) == ["USE"]
    assert before == {OWNED, PUBLIC}
    assert _listed_by_arms(listing, STRANGER) == {PUBLIC}


def test_the_direct_arm_lists_every_live_object_of_a_platform_any_holder_and_the_path_arm_nothing(listing):
    add_assignment(listing, STRANGER, ADMIN)
    direct, path = _pieces().arms

    assert _listed(listing, STRANGER, direct) == {OWNED, NAMED, SHARED, PUBLIC}
    assert _listed(listing, STRANGER, path) == set()
    assert _listed(listing, OWNER, direct) == set()


def test_the_direct_arm_of_a_platform_any_holder_needs_no_list_permission_and_stops_on_its_deny(rows):
    seed_shipped_registry()
    add_assignment(rows, STRANGER, ADMIN)
    direct, _ = _pieces().arms
    before = _listed(rows, STRANGER, direct)
    add_override(rows, STRANGER, LIST_PERMISSION, OverrideEffect.DENY)

    assert before == {OWNED, NAMED, SHARED, PUBLIC}
    assert _listed(rows, STRANGER, direct) == set()


def test_a_project_scoped_list_permission_lists_the_verb_paths_of_its_project_only(rows):
    seed_shipped_registry()
    with rows.begin() as connection:
        elsewhere = _lifetime(connection)
        _object(connection, "elsewhere", elsewhere, OWNER)
    add_assignment(rows, OWNER, DEFAULT_MEMBER, _project_of(rows, OWNED))

    assert _listed_by_arms(rows, OWNER) == {OWNED, PUBLIC}


@pytest.mark.parametrize(
    ("subject_id", "expected"),
    [
        (GRANTEE, {NAMED}),
        (OWNER, set()),
        (MEMBER, set()),
        (STRANGER, set()),
        (EXTERNAL, set()),
        (INACTIVE, set()),
        (GHOST, set()),
    ],
)
def test_the_named_user_term_keeps_only_the_rows_granted_by_name(listing, subject_id, expected):
    assert _listed(listing, subject_id, _pieces().named_user) == expected


def test_the_named_user_term_needs_the_list_permission(rows):
    seed_shipped_registry()

    assert _listed(rows, GRANTEE, _pieces().named_user) == set()


def _list_page_plan(engine: Engine, subject_id: str) -> dict:
    page = acs_object.alias(PAGE_ALIAS)
    statement = (
        select(page.c.id, relation.list_verbs(FACTS))
        .select_from(page)
        .where(page.c.type == relation.rule_literal(TYPE.name))
    )
    binds = {**relation.subject_binds(subject_id, SubjectType.USER), relation.TIME_PARAM: datetime.now(UTC)}
    with engine.connect() as connection:
        explained = connection.exec_driver_sql(f"EXPLAIN (ANALYZE, FORMAT JSON) {relation.sql_text(statement)}", binds)
        return explained.scalar_one()[0]["Plan"]


def _loops_of_scans(plan: dict, table: str) -> list[int]:
    nodes, loops = [plan], []
    while nodes:
        node = nodes.pop()
        nodes.extend(node.get("Plans", []))
        if node.get("Relation Name") == table:
            loops.append(node["Actual Loops"])
    return loops


def _subplans(plan: dict, name: str) -> list[dict]:
    nodes, found = [plan], []
    while nodes:
        node = nodes.pop()
        nodes.extend(node.get("Plans", []))
        if node.get("Subplan Name") == name:
            found.append(node)
    return found


def test_the_list_verbs_read_the_held_rows_once_for_the_whole_page(rows):
    seed_shipped_registry()
    add_assignment(rows, OWNER, ADMIN)

    plan = _list_page_plan(rows, OWNER)

    held = _subplans(plan, f"CTE {VERBS_HELD_CTE}")
    assert plan["Actual Rows"] == 5
    assert [node["Actual Loops"] for node in held] == [1]
    assert _loops_of_scans(held[0], "acs_override")
    assert _loops_of_scans(plan, "acs_override") == _loops_of_scans(held[0], "acs_override")


def test_each_literal_of_the_builder_is_a_rule_constant():
    texts = dict(statement_texts())
    texts[HELD_ROWS] = relation.sql_text(relation.held_rows())

    for key, text in texts.items():
        literals = set(QUOTED.findall(text))

        assert literals or key in EMPTY_STATEMENTS, key
        has_fields = key in ROW_STATEMENTS or key in RAW_STATEMENTS
        row_literals = (FIELD_NAMES | FIELD_ACCESS_VALUES) if has_fields else frozenset()
        assert literals <= relation.RULE_CONSTANTS | OPERATION_NAMES | row_literals, (
            key,
            literals - relation.RULE_CONSTANTS,
        )


def test_the_rule_constants_are_the_closed_list_of_grade_verb_principal_type_permission_class_override_effect_and_subject_type_names():
    assert {
        "ANY",
        "VIEW",
        "USE",
        "VIEW_USE",
        "EDIT",
        "MANAGE",
        "USER",
        "PROJECT",
        "EVERYONE",
        "ASSISTANT",
        "DATA_SOURCE",
        "WORKFLOW",
        "INTEGRATION",
        "SKILL",
        "CONVERSATION",
        "HOSTED_APPLICATION",
        "SYSTEM",
    } | {member.name for enum in (PermissionClass, OverrideEffect) for member in enum} == relation.RULE_CONSTANTS


def test_only_the_subject_its_type_the_object_the_decision_time_and_the_project_name_are_bind_parameters():
    texts = _statement_texts()

    for key in OBJECT_STATEMENTS:
        assert set(PARAMETER.findall(texts.pop(key))) == {
            relation.SUBJECT_PARAM,
            relation.SUBJECT_TYPE_PARAM,
            relation.OBJECT_PARAM,
            relation.TIME_PARAM,
        }, key
    assert set(PARAMETER.findall(texts.pop(CONVERSATION_LIST_VERBS))) == {
        relation.SUBJECT_PARAM,
        relation.SUBJECT_TYPE_PARAM,
    }
    for key in EVERY_LIST_STATEMENT:
        if key != CONVERSATION_LIST_VERBS:
            assert set(PARAMETER.findall(texts.pop(key))) == SUBJECT_BINDS_AND_TIME, key
    for key in ROW_STATEMENTS:
        expected = set() if key in EMPTY_STATEMENTS else SUBJECT_BINDS_AND_TIME
        assert set(PARAMETER.findall(texts.pop(key))) == expected, key
    for key in (*PERMISSION_STATEMENTS, *CONTEXT_STATEMENTS):
        assert set(PARAMETER.findall(texts.pop(key))) == {
            relation.SUBJECT_PARAM,
            relation.SUBJECT_TYPE_PARAM,
            relation.TIME_PARAM,
            relation.PROJECT_NAME_PARAM,
        }, key
    assert set(PARAMETER.findall(texts.pop(SCOPED_PERMISSIONS))) == SUBJECT_BINDS_AND_TIME
    assert texts == {}


def test_the_held_rows_bind_only_the_subject_its_type_and_the_decision_time():
    text = relation.sql_text(relation.held_rows())

    assert set(PARAMETER.findall(text)) == SUBJECT_BINDS_AND_TIME
    assert [column.name for column in relation.held_rows().selected_columns] == [
        "permission_code",
        "permission_class",
        "any_type",
        "any_verb",
        "member_part",
        "source_id",
        "scope_key",
        "grantor_id",
        "granted_at",
        "expires_at",
        "deny",
        "reason_id",
        "denied",
    ]


def test_a_value_that_is_not_a_rule_constant_stops_the_builder():
    with pytest.raises(relation.NotARuleConstantError):
        relation.rule_literal("x'; DROP TABLE codemie.acs_grant; --")


def test_a_permission_code_is_not_a_rule_constant():
    with pytest.raises(relation.NotARuleConstantError):
        relation.rule_literal("assistant:view-any")


def test_a_type_that_is_not_governed_stops_the_builder():
    with pytest.raises(ValueError):
        relation.list_verbs(relation.TypeFacts("x'; DROP TABLE codemie.acs_grant; --", True, False))


@pytest.fixture(scope="module")
def stored_golden() -> dict[str, str]:
    return read_golden()


def test_each_statement_agrees_with_its_stored_copy(stored_golden):
    texts = dict(statement_texts())
    files = {path.stem: path.read_text() for path in SNAPSHOT_DIR.glob("*.sql")}
    expected = expected_golden(texts)

    assert all(text.startswith(f"{LICENSE_HEADER}\n\n") for text in files.values())
    assert files == {key: snapshot_file_text(sql) for key, sql in expected.items()}
    assert stored_golden == expected
    assert MANIFEST_PATH.read_text() == manifest_text(expected_manifest(texts))
    assert revision_of(texts) == RULE_REVISION


def test_no_stored_copy_holds_a_permission_code(stored_golden):
    codes = {entry.code for entry in SHIPPED_REGISTRY.permissions}
    code_like = re.compile(r"[\w.-]+(?::[\w.-]+)+")

    for name, text in [*stored_golden.items(), *statement_texts().items()]:
        assert set(code_like.findall(text)) & codes == set(), name


def _subject_context():
    user = User(id=OWNER, username=OWNER, name=OWNER, email=f"{OWNER}@example.com", project_names=[])
    return make_context(user, "corr")


def test_the_decision_native_joins_for_each_object_operation_is_its_stored_copy():
    texts = statement_texts()
    for key, operation in sorted(OBJECT_STATEMENTS.items()):
        lookup = native._detail_statement(Assistant, "id", operation.type, operation.name)

        assert f"JOIN ({texts[key]}) AS acs_decision ON true" in relation.sql_text(lookup), key


def test_the_list_pieces_native_runs_are_their_stored_copies(stored_golden):
    access = NativeImplementation().list_access(_subject_context(), TYPE, LIST_OPERATION, Assistant)
    direct, path = access.arms
    copies = {key: stored_golden[key] for key in LIST_STATEMENTS}

    assert copies == {
        DIRECT_ARM: relation.arm_text(direct, ID_COLUMN),
        PATH_ARM: relation.arm_text(path, ID_COLUMN),
        NAMED_USER: relation.sql_text(access.path_term),
        LIST_VERBS: relation.sql_text(access.verbs),
    }


def test_the_raw_texts_hold_named_parameters_only():
    texts = statement_texts()
    named = re.compile(r"(?<![:\w]):([A-Za-z_]\w*)")

    for key in RAW_STATEMENTS:
        assert "%(" not in texts[key], key
        assert set(named.findall(texts[key])) <= {*SUBJECT_BINDS_AND_TIME, relation.PROJECT_NAME_PARAM}, key
    for object_type in DETAIL_TYPES:
        assert set(named.findall(texts[f"{object_type.value}.list.raw.filter"])) == SUBJECT_BINDS_AND_TIME
