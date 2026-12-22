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

import hashlib
import re
from collections import Counter
from datetime import UTC, datetime

import pytest
from sqlalchemy import CompoundSelect, insert, select
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import IntegrityError

from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.models.hosted_application import HostedApplications
from codemie.rest_api.security.user import User
from codemie_acs.models import acs_grant, acs_member, acs_object, acs_project, acs_subject
from codemie_acs.repository import relation, row_values
from codemie_acs.service import native, rule_revision, statements
from codemie_acs.service.context import make_context
from codemie_acs.service.native import NativeImplementation
from codemie_acs.service.registry import field_updates
from codemie_acs.service.registry.checks import any_code
from codemie_acs.service.registry.roles import ADMIN, DEFAULT_MEMBER
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.service.registry.sync import sync
from codemie_acs.service.decision import PAGE_ALIAS
from codemie_acs.service.registry.type_rules import TYPE_RULES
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
from tests.codemie_acs.statement_snapshots import (
    LICENSE_HEADER,
    MANIFEST_PATH,
    SNAPSHOT_DIR,
    expected_golden,
    expected_manifest,
    manifest_text,
    read_golden,
    read_manifest,
    snapshot_file_text,
    statement_digest,
)

QUOTED = re.compile(r"'((?:[^']|'')*)'")
PARAMETER = re.compile(r"%\((\w+)\)s")
SUBJECT_BINDS_AND_TIME = frozenset({relation.SUBJECT_PARAM, relation.SUBJECT_TYPE_PARAM, relation.TIME_PARAM})
DETAIL_TYPES = [entry.type for entry in TYPE_RULES]
DETAIL_VERBS = "assistant.read.verbs"
DETAIL_STATEMENTS = tuple(f"{target_type}.read.verbs" for target_type in DETAIL_TYPES)
CONVERSATION_VERBS = f"{ObjectType.CONVERSATION}.read.verbs"
CONVERSATION_LIST_VERBS = f"{ObjectType.CONVERSATION}.list.verbs"
ANY_DETAIL_STATEMENTS = tuple(key for key in DETAIL_STATEMENTS if key != CONVERSATION_VERBS)
DIRECT_ARM = "assistant.list.direct_arm"
PATH_ARM = "assistant.list.path_arm"
NAMED_USER = "assistant.list.named_user"
LIST_VERBS = "assistant.list.verbs"
LIST_STATEMENTS = (DIRECT_ARM, PATH_ARM, NAMED_USER, LIST_VERBS)


def _list_branches(object_type: ObjectType) -> dict[str, int]:
    name = f"{object_type.value}.list"
    if not statements.type_facts(object_type).has_project:
        return {f"{name}.path_arm": 2, f"{name}.named_user": 1, f"{name}.verbs": 0}
    return {f"{name}.direct_arm": 3, f"{name}.path_arm": 10, f"{name}.named_user": 2, f"{name}.verbs": 7}


OTHER_LIST_BRANCHES = {
    key: count
    for object_type in DETAIL_TYPES
    if object_type is not ObjectType.ASSISTANT
    for key, count in _list_branches(object_type).items()
}
OTHER_LIST_STATEMENTS = tuple(OTHER_LIST_BRANCHES)
PERMISSION_PROVENANCE = "permission.provenance"
EFFECTIVE_PERMISSIONS = "permission.effective"
SCOPED_PERMISSIONS = "permission.scoped"
PERMISSION_STATEMENTS = (PERMISSION_PROVENANCE, EFFECTIVE_PERMISSIONS)
HELD_ROWS = "held_rows"
VERBS_HELD_CTE = "acs_held_verbs"
LIST_HELD_CTE = "acs_held"
PROVENANCE_IDS = "provenance.ids"
OBJECT_OPERATIONS = tuple(SHIPPED_REGISTRY.object_operation_verbs)
OBJECT_STATEMENTS = {f"{key.type.value}.{key.name}": key for key in OBJECT_OPERATIONS}
CONVERSATION_OBJECT_STATEMENTS = tuple(
    key for key in OBJECT_STATEMENTS if key.startswith(f"{ObjectType.CONVERSATION}.")
)
OPERATION_NAMES = frozenset(entry.name for entry in SHIPPED_REGISTRY.operations)
CONTEXT_STATEMENTS = {f"context.{name}": name for name in SHIPPED_REGISTRY.context_operations}
OPERATION_HELD_CTE = "acs_held_operation"
ROW_BRANCHES = {
    ("assistant", 168, 23),
    ("conversation", 19, 1),
    ("data-source", 88, 0),
    ("hosted-application", 72, 15),
    ("integration", 72, 15),
    ("skill", 80, 15),
    ("workflow", 104, 15),
}
ROW_STATEMENTS = tuple(
    key for name, _, _ in sorted(ROW_BRANCHES) for key in (f"{name}.row.operations", f"{name}.row.fields")
)
ROW_BRANCH_COUNTS = {
    **{f"{name}.row.operations": operations for name, operations, _ in ROW_BRANCHES},
    **{f"{name}.row.fields": fields for name, _, fields in ROW_BRANCHES},
}
EMPTY_ROW_STATEMENTS = frozenset({"data-source.row.fields"})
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
    return {key: text for key, text in rule_revision.statement_texts().items() if key not in RAW_STATEMENTS}


FIELD_NAMES = frozenset(entry.field for entry in SHIPPED_REGISTRY.projections)
FIELD_ACCESS_VALUES = frozenset(access.value for access in FieldAccess)
BRANCHES = {
    **dict.fromkeys(OBJECT_STATEMENTS, 15),
    **dict.fromkeys(CONVERSATION_OBJECT_STATEMENTS, 1),
    **dict.fromkeys(ANY_DETAIL_STATEMENTS, 7),
    CONVERSATION_VERBS: 0,
    DIRECT_ARM: 3,
    PATH_ARM: 10,
    NAMED_USER: 2,
    LIST_VERBS: 7,
    **OTHER_LIST_BRANCHES,
    PROVENANCE_IDS: 7,
    HELD_ROWS: 1,
    PERMISSION_PROVENANCE: 2,
    EFFECTIVE_PERMISSIONS: 2,
    SCOPED_PERMISSIONS: 1,
    **dict.fromkeys(CONTEXT_STATEMENTS, 2),
    **ROW_BRANCH_COUNTS,
}
TYPE = ObjectType.ASSISTANT
FACTS = statements.type_facts(TYPE)
CONVERSATION_FACTS = statements.type_facts(ObjectType.CONVERSATION)
ASSISTANT_SLICE = (("class", PermissionClass.ADMIN_SCOPE.name), ("type", TYPE.name))
CHECK_VIOLATION = "23514"
ID_COLUMN = Assistant.__table__.c.id
LIST_OPERATION = "assistant.list"
LIST_PERMISSION = "assistant:read"
LIST_OPERATION_HELD_CTE = "acs_held_list_operation"
LIST_REF = statements.operation_ref(LIST_OPERATION, TYPE)
LIST_PIECES = statements.list_statement(TYPE, LIST_OPERATION, ID_COLUMN)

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


def _verbs(engine: Engine, subject_id: str, object_id: str) -> list[str] | None:
    with engine.connect() as connection:
        names = connection.execute(
            select(relation.object_verbs(FACTS)),
            {
                **relation.subject_binds(subject_id, SubjectType.USER),
                relation.OBJECT_PARAM: object_id,
                relation.TIME_PARAM: datetime.now(UTC),
            },
        ).scalar_one()
    return None if names is None else sorted(names)


def _provenance(*, ids_only: bool) -> CompoundSelect:
    held = relation._held_cte(LIST_HELD_CTE)
    return relation._paths(FACTS, ids_only, None, held, relation._PathFilter(None)).add_cte(held, nest_here=True)


def _object_ids(engine: Engine, subject_id: str, *, ids_only: bool) -> set[str]:
    reads = _provenance(ids_only=ids_only).subquery("acs_p")
    binds = {**relation.subject_binds(subject_id, SubjectType.USER), relation.TIME_PARAM: datetime.now(UTC)}
    with engine.connect() as connection:
        return set(connection.execute(select(reads.c.object_id), binds).scalars())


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


@pytest.mark.parametrize("object_id", [PUBLIC])
def test_a_reader_with_no_subject_row_gets_nothing(rows, object_id):
    assert _verbs(rows, GHOST, object_id) is None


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


def _object_verbs(engine: Engine, target_type: ObjectType, subject_id: str, object_id: str) -> list[str] | None:
    binds = {
        **relation.subject_binds(subject_id, SubjectType.USER),
        relation.OBJECT_PARAM: object_id,
        relation.TIME_PARAM: datetime.now(UTC),
    }
    with engine.connect() as connection:
        verbs = relation.object_verbs(statements.type_facts(target_type))
        names = connection.execute(select(verbs), binds).scalar_one()
    return None if names is None else sorted(names)


def test_a_conversation_with_no_project_gives_its_owner_and_its_grantee_the_verbs_of_their_grades(sync_engine):
    with sync_engine.begin() as connection:
        _subject(connection, OWNER)
        _subject(connection, GRANTEE)
        write_type_rule(connection, ObjectType.CONVERSATION)
    add_object(sync_engine, ObjectType.CONVERSATION, OWNED, OWNER, None)
    add_grant(sync_engine, OWNED, PrincipalKind.USER, GRANTEE, Grade.VIEW_USE, ObjectType.CONVERSATION)

    assert _object_verbs(sync_engine, ObjectType.CONVERSATION, OWNER, OWNED) == ALL_VERBS
    assert _object_verbs(sync_engine, ObjectType.CONVERSATION, GRANTEE, OWNED) == VIEW_AND_USE


def test_use_any_gives_view_on_a_skill_of_its_scope_and_not_on_an_assistant(sync_engine):
    sync(SHIPPED_REGISTRY)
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

    assert _object_verbs(sync_engine, ObjectType.SKILL, STRANGER, OWNED) == VIEW_AND_USE
    assert _object_verbs(sync_engine, ObjectType.ASSISTANT, STRANGER, OWNED) == ["USE"]


def test_verbs_of_two_branches_come_once(rows):
    with rows.begin() as connection:
        _grant(connection, OWNED, PrincipalKind.EVERYONE)
        _grant(connection, SHARED, PrincipalKind.USER, MEMBER, Grade.EDIT)

    assert _verbs(rows, OWNER, OWNED) == ALL_VERBS
    assert _verbs(rows, MEMBER, SHARED) == ["EDIT", "USE", "VIEW"]


@pytest.mark.parametrize(("subject_id", "expected"), VISIBLE.items())
def test_the_ids_only_form_gives_the_objects_that_have_verbs(rows, subject_id, expected):
    assert _object_ids(rows, subject_id, ids_only=True) == expected
    assert _object_ids(rows, subject_id, ids_only=False) == expected


def test_the_ids_only_form_has_one_column_and_the_verb_join_as_exists():
    ids = _provenance(ids_only=True)
    text = relation.sql_text(ids)

    assert [column.name for column in ids.selected_columns] == ["object_id"]
    assert len(ids.selects) == 6
    assert text.count("EXISTS (SELECT") == 7
    assert text.count("FROM acs_grade_verb AS v") == 6
    assert "JOIN acs_grade_verb" not in text
    assert set(PARAMETER.findall(text)) == SUBJECT_BINDS_AND_TIME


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
    sync(SHIPPED_REGISTRY)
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
    sync(SHIPPED_REGISTRY)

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
    sync(SHIPPED_REGISTRY)
    add_assignment(rows, STRANGER, ADMIN)
    direct, _ = _pieces().arms
    before = _listed(rows, STRANGER, direct)
    add_override(rows, STRANGER, LIST_PERMISSION, OverrideEffect.DENY)

    assert before == {OWNED, NAMED, SHARED, PUBLIC}
    assert _listed(rows, STRANGER, direct) == set()


def test_a_project_scoped_list_permission_lists_the_verb_paths_of_its_project_only(rows):
    sync(SHIPPED_REGISTRY)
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
    sync(SHIPPED_REGISTRY)

    assert _listed(rows, GRANTEE, _pieces().named_user) == set()


def _arm_where(arm) -> str:
    return relation.arm_text(arm, ID_COLUMN).partition("\nWHERE ")[2]


def _list_text_pieces() -> tuple[str, str]:
    direct, path = relation.list_pieces(FACTS, LIST_REF, ID_COLUMN).arms
    return _arm_where(direct), _arm_where(path)


def _without_its_cte(branch) -> str:
    text = relation.sql_text(branch)
    return text[text.index("\n SELECT o.id AS object_id ") + 2 :]


def test_the_path_arm_is_not_the_platform_gate_with_no_deny_of_the_list_permission_and_an_in_over_the_provenance():
    operation_held = relation._held_list_operation_cte(LIST_REF)
    owner_and_grants = relation._verb_paths(
        FACTS, True, relation._operation_verb(LIST_REF), relation._PathFilter(None, operation_held)
    )

    _, text = _list_text_pieces()

    assert text.startswith("NOT (WITH acs_held AS MATERIALIZED \n(SELECT acs_r.permission_code ")
    assert text.count(f") AND (WITH {LIST_OPERATION_HELD_CTE} AS MATERIALIZED \n(SELECT acs_r.permission_code ") == 1
    assert text.count(") AND assistants.id IN (WITH acs_held AS MATERIALIZED \n(SELECT acs_r.permission_code ") == 1
    assert text.count(f"), \n{LIST_OPERATION_HELD_CTE} AS MATERIALIZED \n(SELECT acs_r.permission_code ") == 1
    assert all(text.count(_without_its_cte(branch)) == 1 for branch in owner_and_grants)
    assert text.endswith(" AND acs_held.any_type = 'ASSISTANT')")
    assert text.count("MATERIALIZED") == 4
    assert text.count(" UNION ALL ") == 9


def test_the_direct_arm_is_the_platform_gate_with_no_deny_of_the_list_permission_and_an_in_over_the_live_objects():
    direct, path = _list_text_pieces()
    gate = path.removeprefix("NOT ").partition(f") AND (WITH {LIST_OPERATION_HELD_CTE} ")[0] + ")"
    not_denied = relation.sql_text(relation._list_operation_not_denied(LIST_REF))

    assert direct == (
        f"{gate} AND {not_denied} AND assistants.id IN (SELECT o.id AS object_id \nFROM acs_object AS o "
        "JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL \nWHERE o.type = 'ASSISTANT')"
    )
    assert f" AND {not_denied} AND " in path
    assert gate.count("MATERIALIZED") == 1
    assert gate.count(f"{LIST_HELD_CTE}.scope_key IS NULL") == 1
    assert f"SELECT EXISTS (SELECT 1 \nFROM {LIST_HELD_CTE} \nWHERE " in gate
    assert not_denied.count("MATERIALIZED") == 1
    assert f"SELECT coalesce(bool_or({LIST_OPERATION_HELD_CTE}.denied), false) IS false AS " in not_denied


def test_the_list_operation_slice_keeps_only_the_rows_of_the_permission_of_the_operation_row():
    full = relation.sql_text(relation.held_rows())

    sliced = relation.sql_text(relation.held_rows_of_list_operation(LIST_REF))

    narrowed = sliced.count("pm.code IN (SELECT op.permission_code \nFROM acs_operation AS op")
    assert narrowed == 2
    assert sliced.count(f"'{LIST_OPERATION}'") == 2
    assert "assistant:" not in sliced
    assert "ADMIN_SCOPE" not in sliced
    assert "member_part)" not in sliced
    assert full.count("pm.retired_at IS NULL") == sliced.count("pm.retired_at IS NULL") == 2


def test_each_verb_path_of_the_list_holds_the_list_permission_at_platform_scope_or_in_the_project_of_its_object():
    _, text = _list_text_pieces()

    assert text.count(f"FROM {LIST_OPERATION_HELD_CTE} \nWHERE {LIST_OPERATION_HELD_CTE}.scope_key IS NULL") == 4
    assert text.count(f"WHERE {LIST_OPERATION_HELD_CTE}.scope_key = o.project_key") == 4


def test_a_type_without_an_any_path_lists_through_the_path_arm_alone_holding_the_list_permission_at_platform_scope():
    pieces = _pieces(CONVERSATION_FACTS)
    text = relation.arm_text(pieces.arms[0], acs_object.c.id)

    assert len(pieces.arms) == 1
    assert "NOT (" not in text
    assert text.count(f"WHERE {LIST_OPERATION_HELD_CTE}.scope_key IS NULL") == 4
    assert f"{LIST_OPERATION_HELD_CTE}.scope_key =" not in text


def test_the_any_branches_of_the_path_arm_gate_the_platform_rows_and_join_the_project_rows_on_the_scope_key():
    _, text = _list_text_pieces()

    assert f"{LIST_HELD_CTE}.scope_key IS NULL OR" not in text
    assert text.count(f"{LIST_HELD_CTE}.scope_key IS NULL") == 2
    assert text.count(f"o.project_key = {LIST_HELD_CTE}.scope_key") == 1


def _listed_ids(engine: Engine, subject_id: str) -> Counter:
    held = relation._held_cte(LIST_HELD_CTE)
    ids = (
        relation._paths(FACTS, True, None, held, relation._PathFilter(None))
        .add_cte(held, nest_here=True)
        .subquery("acs_p")
    )
    binds = {**relation.subject_binds(subject_id, SubjectType.USER), relation.TIME_PARAM: datetime.now(UTC)}
    with engine.connect() as connection:
        return Counter(connection.execute(select(ids.c.object_id), binds).scalars())


def test_the_ids_only_provenance_gives_each_object_of_a_platform_admin_once_from_the_any_branches(rows):
    sync(SHIPPED_REGISTRY)
    add_assignment(rows, STRANGER, ADMIN)

    assert _listed_ids(rows, STRANGER) == Counter([OWNED, NAMED, SHARED, PUBLIC, PUBLIC])


def _held_from(slice_by: relation.HeldSlice = ()) -> str:
    held = relation.sql_text(relation.held_rows(slice_by))
    return held[held.index("\nFROM (") :]


def test_the_list_arms_and_the_detail_verbs_read_the_one_held_rows_select():
    texts = rule_revision.statement_texts()
    list_operation_held = relation.sql_text(relation.held_rows_of_list_operation(LIST_REF))
    list_operation_from = list_operation_held[list_operation_held.index("\nFROM (") :]

    for key in ANY_DETAIL_STATEMENTS:
        assert texts[key].count(f"{_held_from()})") == 1, key
    for key, reads in ((DIRECT_ARM, 1), (PATH_ARM, 2), (LIST_VERBS, 1)):
        assert texts[key].count(f"{_held_from(ASSISTANT_SLICE)})") == reads, key
    for key, reads in ((DIRECT_ARM, 1), (PATH_ARM, 2), (NAMED_USER, 1), (LIST_VERBS, 0)):
        assert texts[key].count(f"{list_operation_from})") == reads, key


def test_the_list_slice_of_the_held_rows_narrows_each_permission_join_by_class_and_type_only():
    full = relation.sql_text(relation.held_rows())
    narrowed = " AND pm.class = 'ADMIN_SCOPE' AND pm.type = 'ASSISTANT'"

    sliced = relation.sql_text(relation.held_rows(ASSISTANT_SLICE))

    assert sliced.count(narrowed) == 2
    assert sliced.replace(narrowed, "") == full


@pytest.mark.parametrize("key", [DIRECT_ARM, PATH_ARM, NAMED_USER])
def test_each_verb_match_of_the_list_reads_the_verb_of_the_list_operation_row(key):
    text = rule_revision.statement_texts()[key]

    assert text.count("FROM acs_grade_verb AS v") == text.count(
        "CAST(v.verb AS TEXT) = CAST((SELECT op.verb AS operation_verb"
    ), key
    assert text.count("FROM acs_grade_verb AS v") >= 1, key
    assert set(QUOTED.findall(text)) & OPERATION_NAMES == {LIST_OPERATION}, key


def test_the_named_user_term_is_an_in_over_the_user_branch_holding_the_list_permission():
    operation_held = relation._held_list_operation_cte(LIST_REF)
    verb = relation._operation_verb(LIST_REF)
    branch = relation._grant_branch(FACTS, PrincipalKind.USER, True, verb, relation._PathFilter(None, operation_held))

    text = relation.sql_text(relation.list_pieces(FACTS, LIST_REF, ID_COLUMN).named_user)

    assert text.startswith(f"assistants.id IN (WITH {LIST_OPERATION_HELD_CTE} AS MATERIALIZED \n(SELECT ")
    assert text.endswith(f"{_without_its_cte(branch)})")
    assert "g.principal_kind = 'USER'" in text
    assert text.count("MATERIALIZED") == 1
    assert text.count(" UNION ALL ") == 1


def test_the_list_verbs_read_the_held_rows_in_a_nested_materialized_cte_and_add_no_from():
    held = relation.sql_text(relation.held_rows(ASSISTANT_SLICE))
    held_from = held[held.index("\nFROM (") :]

    text = relation.sql_text(relation.list_verbs(FACTS))

    assert text.startswith(
        f"(WITH {VERBS_HELD_CTE} AS MATERIALIZED \n(SELECT acs_r.permission_code AS permission_code, "
    )
    assert text.count(f"{held_from})") == 1
    assert text.count("MATERIALIZED") == 1
    assert text.count(f"FROM {VERBS_HELD_CTE} JOIN acs_object AS o ") == 2
    assert f"acs_p.object_id = {PAGE_ALIAS}.id" in text
    assert PAGE_ALIAS not in held
    assert f"FROM {PAGE_ALIAS}" not in text
    assert f"JOIN {PAGE_ALIAS}" not in text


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
    sync(SHIPPED_REGISTRY)
    add_assignment(rows, OWNER, ADMIN)

    plan = _list_page_plan(rows, OWNER)

    held = _subplans(plan, f"CTE {VERBS_HELD_CTE}")
    assert plan["Actual Rows"] == 5
    assert [node["Actual Loops"] for node in held] == [1]
    assert _loops_of_scans(held[0], "acs_override")
    assert _loops_of_scans(plan, "acs_override") == _loops_of_scans(held[0], "acs_override")


def test_the_page_alias_is_a_lowercase_sql_name():
    assert re.fullmatch(r"[a-z_][a-z0-9_]*", PAGE_ALIAS)


def test_each_literal_of_the_builder_is_a_rule_constant():
    texts = _statement_texts()
    texts[PROVENANCE_IDS] = relation.sql_text(_provenance(ids_only=True))
    texts[HELD_ROWS] = relation.sql_text(relation.held_rows())

    for key, text in texts.items():
        literals = set(QUOTED.findall(text))

        assert literals or key in EMPTY_ROW_STATEMENTS, key
        row_literals = (FIELD_NAMES | FIELD_ACCESS_VALUES) if key in ROW_STATEMENTS else frozenset()
        assert literals <= relation.RULE_CONSTANTS | OPERATION_NAMES | row_literals, (
            key,
            literals - relation.RULE_CONSTANTS,
        )


def test_each_object_statement_writes_only_its_own_operation_name():
    texts = rule_revision.statement_texts()

    for key, operation in OBJECT_STATEMENTS.items():
        assert set(QUOTED.findall(texts[key])) & OPERATION_NAMES == {operation.name}, key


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
    for key in ANY_DETAIL_STATEMENTS:
        assert set(PARAMETER.findall(texts.pop(key))) == {
            relation.SUBJECT_PARAM,
            relation.SUBJECT_TYPE_PARAM,
            relation.OBJECT_PARAM,
            relation.TIME_PARAM,
        }, key
    assert set(PARAMETER.findall(texts.pop(CONVERSATION_VERBS))) == {
        relation.SUBJECT_PARAM,
        relation.SUBJECT_TYPE_PARAM,
        relation.OBJECT_PARAM,
    }
    assert set(PARAMETER.findall(texts.pop(CONVERSATION_LIST_VERBS))) == {
        relation.SUBJECT_PARAM,
        relation.SUBJECT_TYPE_PARAM,
    }
    for key in (DIRECT_ARM, PATH_ARM, NAMED_USER, LIST_VERBS, *OTHER_LIST_STATEMENTS):
        if key != CONVERSATION_LIST_VERBS:
            assert set(PARAMETER.findall(texts.pop(key))) == SUBJECT_BINDS_AND_TIME, key
    for key in ROW_STATEMENTS:
        expected = set() if key in EMPTY_ROW_STATEMENTS else SUBJECT_BINDS_AND_TIME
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


def test_the_detail_verbs_of_each_governed_type_read_the_held_rows_and_the_conversation_verbs_do_not():
    texts = dict(rule_revision.statement_texts())
    held_sources = {**dict.fromkeys(ANY_DETAIL_STATEMENTS, LIST_HELD_CTE), LIST_VERBS: VERBS_HELD_CTE}

    for key, held in held_sources.items():
        assert texts[key].count("FROM acs_override AS ov") == 1, key
        assert texts[key].count(" UNION ALL ") == 6, key
        assert f"{held}.permission_class = 'ADMIN_SCOPE'" in texts[key], key
        assert f"NOT {held}.denied" in texts[key], key
    for key in ANY_DETAIL_STATEMENTS:
        assert texts[key].startswith(f"(WITH {LIST_HELD_CTE} AS MATERIALIZED \n"), key
    assert LIST_HELD_CTE not in texts[CONVERSATION_VERBS]
    assert "acs_override" not in texts[CONVERSATION_VERBS]
    assert texts[CONVERSATION_VERBS].count(" UNION ALL ") == 3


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


def test_no_statement_has_an_anti_join():
    texts = _statement_texts()
    texts[PROVENANCE_IDS] = relation.sql_text(_provenance(ids_only=True))
    texts[HELD_ROWS] = relation.sql_text(relation.held_rows())

    for key, text in texts.items():
        assert "NOT EXISTS" not in text, key
        assert "NOT (EXISTS" not in text, key
        assert "NOT IN" not in text, key
        assert text.count("ended_at IS NULL") == BRANCHES.get(key, 4), key


def test_a_value_that_is_not_a_rule_constant_stops_the_builder():
    with pytest.raises(relation.NotARuleConstantError):
        relation.rule_literal("x'; DROP TABLE codemie.acs_grant; --")


def test_a_permission_code_is_not_a_rule_constant():
    with pytest.raises(relation.NotARuleConstantError):
        relation.rule_literal("assistant:view-any")


def test_a_type_that_is_not_governed_stops_the_builder():
    with pytest.raises(ValueError):
        relation.object_verbs(relation.TypeFacts("x'; DROP TABLE codemie.acs_grant; --", True, False))


@pytest.fixture(scope="module")
def stored_golden() -> dict[str, str]:
    return read_golden()


@pytest.fixture(scope="module")
def stored_manifest() -> dict:
    return read_manifest()


def test_each_statement_agrees_with_its_stored_copy(stored_golden):
    texts = dict(rule_revision.statement_texts())
    files = {path.stem: path.read_text() for path in SNAPSHOT_DIR.glob("*.sql")}
    expected = expected_golden(texts)

    assert all(text.startswith(f"{LICENSE_HEADER}\n\n") for text in files.values())
    assert files == {key: snapshot_file_text(sql) for key, sql in expected.items()}
    assert stored_golden == expected
    assert MANIFEST_PATH.read_text() == manifest_text(expected_manifest(texts))


def test_the_statement_texts_are_keyed_by_the_stored_copy_stem():
    texts = _statement_texts()

    assert texts == {
        **{
            f"{target_type}.read.verbs": relation.sql_text(relation.object_verbs(statements.type_facts(target_type)))
            for target_type in DETAIL_TYPES
        },
        DIRECT_ARM: relation.arm_text(LIST_PIECES.arms[0], ID_COLUMN),
        PATH_ARM: relation.arm_text(LIST_PIECES.arms[1], ID_COLUMN),
        NAMED_USER: relation.sql_text(LIST_PIECES.named_user),
        LIST_VERBS: relation.sql_text(LIST_PIECES.verbs),
        **_other_list_texts(),
        **_row_texts(),
        PERMISSION_PROVENANCE: relation.sql_text(relation.permission_provenance()),
        EFFECTIVE_PERMISSIONS: relation.sql_text(relation.effective_permissions()),
        SCOPED_PERMISSIONS: relation.sql_text(relation.scoped_permissions()),
        **{key: _object_statement_text(operation) for key, operation in OBJECT_STATEMENTS.items()},
        **{
            key: relation.sql_text(relation.context_decision(statements.operation_ref(name, None)))
            for key, name in CONTEXT_STATEMENTS.items()
        },
    }


def _row_texts() -> dict[str, str]:
    texts = {}
    for entry in SHIPPED_REGISTRY.type_rules:
        texts[f"{entry.type.value}.row.operations"] = relation.sql_text(
            statements.row_operations(entry.type, entry.id_column)
        )
        texts[f"{entry.type.value}.row.fields"] = relation.sql_text(statements.row_fields(entry.type, entry.id_column))
    return texts


def _other_list_texts() -> dict[str, str]:
    texts = {}
    for entry in SHIPPED_REGISTRY.type_rules:
        if entry.type is ObjectType.ASSISTANT:
            continue
        name = f"{entry.type.value}.list"
        pieces = statements.list_statement(entry.type, name, entry.id_column)
        if pieces.direct is not None:
            texts[f"{name}.direct_arm"] = relation.arm_text(pieces.direct, entry.id_column)
        texts[f"{name}.path_arm"] = relation.arm_text(pieces.path, entry.id_column)
        texts[f"{name}.named_user"] = relation.sql_text(pieces.named_user)
        texts[f"{name}.verbs"] = relation.sql_text(pieces.verbs)
    return texts


def _object_statement_text(operation) -> str:
    decision = relation.object_decision(
        statements.type_facts(operation.type), statements.operation_ref(operation.name, operation.type)
    )
    return relation.sql_text(select(decision.verbs, decision.allowed))


def test_each_context_statement_writes_only_its_own_operation_name():
    texts = rule_revision.statement_texts()

    for key, name in CONTEXT_STATEMENTS.items():
        assert set(QUOTED.findall(texts[key])) & OPERATION_NAMES == {name}, key


def test_each_context_statement_reads_its_held_rows_in_its_own_nested_cte_and_resolves_the_project_name():
    texts = rule_revision.statement_texts()

    for key in CONTEXT_STATEMENTS:
        assert texts[key].startswith(f"WITH {OPERATION_HELD_CTE} AS MATERIALIZED \n"), key
        assert texts[key].count(" AS MATERIALIZED") == 1, key
        assert texts[key].count(f"pn.name = %({relation.PROJECT_NAME_PARAM})s") == 1, key
    assert texts[PERMISSION_PROVENANCE].count(f"pn.name = %({relation.PROJECT_NAME_PARAM})s") == 1


def _expected_statement_keys() -> list[str]:
    return [
        *(f"{entry.type.value}.read.verbs" for entry in SHIPPED_REGISTRY.type_rules),
        *(f"{key.type.value}.{key.name}" for key in SHIPPED_REGISTRY.object_operation_verbs),
        *CONTEXT_STATEMENTS,
        *LIST_STATEMENTS,
        *OTHER_LIST_STATEMENTS,
        *ROW_STATEMENTS,
        *PERMISSION_STATEMENTS,
        SCOPED_PERMISSIONS,
    ]


def test_the_statement_keys_are_the_verbs_the_object_operations_the_context_operations_the_list_and_the_permissions():
    expected = _expected_statement_keys()

    keys = list(_statement_texts())

    assert (
        len(expected)
        == len(set(expected))
        == len(DETAIL_TYPES) + 92 + 141 + 4 + len(OTHER_LIST_STATEMENTS) + len(ROW_STATEMENTS) + 3
    )
    assert sorted(keys) == sorted(expected)
    assert sum(1 for key in keys if key.endswith(".marketplace.publish")) == 4


def test_a_statement_key_written_twice_stops_the_statement_set():
    texts = rule_revision._StatementTexts()
    texts[DETAIL_VERBS] = "SELECT 1"

    with pytest.raises(rule_revision.RepeatedStatementKeyError, match=re.escape(DETAIL_VERBS)):
        texts[DETAIL_VERBS] = "SELECT 2"


def test_no_stored_copy_holds_a_permission_code(stored_golden):
    codes = {entry.code for entry in SHIPPED_REGISTRY.permissions}
    code_like = re.compile(r"[\w.-]+(?::[\w.-]+)+")

    for name, text in [*stored_golden.items(), *rule_revision.statement_texts().items()]:
        assert set(code_like.findall(text)) & codes == set(), name


def _subject_context():
    user = User(id=OWNER, username=OWNER, name=OWNER, email=f"{OWNER}@example.com", project_names=[])
    return make_context(user, "corr")


def test_the_decision_columns_native_runs_for_each_object_operation_are_its_stored_copy(stored_manifest):
    texts = rule_revision.statement_texts()
    for key, operation in sorted(OBJECT_STATEMENTS.items()):
        lookup = native._detail_statement(Assistant, "id", operation.type, operation.name)

        executed = relation.sql_text(select(*lookup.selected_columns[-2:]))

        assert executed == texts[key], key
        assert statement_digest(executed) == stored_manifest["statements"][key], key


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


def test_each_object_statement_embeds_the_object_verbs_of_a_user_subject_and_reads_its_held_rows_in_its_own_nested_cte():
    texts = rule_revision.statement_texts()
    user_only = f" \nWHERE %({relation.SUBJECT_TYPE_PARAM})s = 'USER')"

    for key, operation in OBJECT_STATEMENTS.items():
        verbs = texts[f"{operation.type}.read.verbs"].removesuffix(")") + user_only
        assert texts[key].startswith(f"SELECT {verbs} AS anon_1, (WITH {OPERATION_HELD_CTE} AS MATERIALIZED \n"), key
        assert texts[key].count(f"{OPERATION_HELD_CTE} AS MATERIALIZED") == 1, key
        assert texts[key].count(f"{LIST_HELD_CTE} AS MATERIALIZED") == (
            0 if key in CONVERSATION_OBJECT_STATEMENTS else 1
        )


def test_the_operation_slice_keeps_the_codes_of_the_operation_row_the_any_rows_of_the_type_and_the_member_rows():
    full = relation.sql_text(relation.held_rows())

    sliced = relation.sql_text(relation.held_rows_of_operation(statements.operation_ref("assistant.update", TYPE)))

    assert sliced.count("'assistant.update'") == 4
    assert sliced.count("pm.class = 'ADMIN_SCOPE' AND pm.type = 'ASSISTANT'") == 2
    assert sliced.count("OR pm.member_part)") == 2
    assert "assistant:" not in sliced
    assert full.count("pm.retired_at IS NULL") == sliced.count("pm.retired_at IS NULL") == 2


def test_the_slice_of_an_operation_with_no_type_keeps_no_any_rows():
    reference = statements.operation_ref("integration.manage-llm-key", None)

    sliced = relation.sql_text(relation.held_rows_of_operation(reference))

    assert "ADMIN_SCOPE" not in sliced
    assert sliced.count("op.type IS NULL") == 4
    assert sliced.count("OR pm.member_part)") == 2


def test_the_rule_revision_is_the_hash_of_the_sorted_names_and_texts():
    texts = {"b.read.verbs": "SELECT 2", "a.read.verbs": "SELECT 1"}
    expected = hashlib.sha256(b"a.read.verbs\0SELECT 1\0b.read.verbs\0SELECT 2\0").hexdigest()

    assert relation.rule_revision(texts) == expected
    assert relation.rule_revision(dict(sorted(texts.items()))) == expected
    assert re.fullmatch(r"[0-9a-f]{64}", rule_revision.rule_revision())


def test_the_builder_builds_each_statement_one_time():
    same_facts = relation.TypeFacts(ObjectType.ASSISTANT, has_project=True, use_implies_view=False)
    assert relation.object_verbs(FACTS) is relation.object_verbs(FACTS)
    assert relation.object_verbs(FACTS) is relation.object_verbs(same_facts)
    assert relation.list_pieces(FACTS, LIST_REF, ID_COLUMN) is relation.list_pieces(same_facts, LIST_REF, ID_COLUMN)
    assert LIST_PIECES is statements.list_statement(TYPE, LIST_OPERATION, ID_COLUMN)
    assert LIST_PIECES.verbs is relation.list_verbs(same_facts)
    operation = statements.operation_ref("assistant.read", TYPE)
    assert relation.object_decision(FACTS, operation) is relation.object_decision(same_facts, operation)
    assert relation.held_rows() is relation.held_rows()
    assert relation.held_rows(ASSISTANT_SLICE) is relation.held_rows(ASSISTANT_SLICE)
    assert relation.permission_provenance() is relation.permission_provenance()
    assert relation.effective_permissions() is relation.effective_permissions()


def _hosted_list_pieces() -> relation.ListPieces:
    return statements.list_statement(
        ObjectType.HOSTED_APPLICATION, f"{ObjectType.HOSTED_APPLICATION}.list", HostedApplications.__table__.c.id
    )


def test_builders_cached_for_text_and_uuid_id():
    hosted_facts = statements.type_facts(ObjectType.HOSTED_APPLICATION)
    hosted_ref = statements.operation_ref(f"{ObjectType.HOSTED_APPLICATION}.list", ObjectType.HOSTED_APPLICATION)
    hosted_id = HostedApplications.__table__.c.id
    cases = [(FACTS, LIST_REF, ID_COLUMN), (hosted_facts, hosted_ref, hosted_id)]

    for case in cases:
        first = relation.list_pieces(*case)
        sizes = (relation.list_pieces.cache_info().currsize, relation.list_verbs.cache_info().currsize)
        second = relation.list_pieces(*case)
        assert second is first
        assert (relation.list_pieces.cache_info().currsize, relation.list_verbs.cache_info().currsize) == sizes
        assert relation.list_pieces(*case).verbs is first.verbs
    assert _hosted_list_pieces() is relation.list_pieces(hosted_facts, hosted_ref, hosted_id)


def test_the_hosted_list_compares_its_uuid_id_with_the_visible_set_cast_to_the_column_type():
    pieces = _hosted_list_pieces()
    hosted_id = HostedApplications.__table__.c.id

    texts = [*(relation.arm_text(arm, hosted_id) for arm in pieces.arms), relation.sql_text(pieces.named_user)]

    for text in texts:
        assert f"CAST({hosted_id.table.name}.id AS TEXT)" not in text
        assert f"{hosted_id.table.name}.id IN (SELECT CAST(acs_ids.object_id AS UUID)" in text
    verbs = relation.sql_text(pieces.verbs)
    assert f"acs_p.object_id = CAST({PAGE_ALIAS}.id AS TEXT)" in verbs
    assert "CAST(assistants.id" not in "".join(relation.arm_text(arm, ID_COLUMN) for arm in LIST_PIECES.arms)
    assert "CAST(assistants.id" not in relation.sql_text(LIST_PIECES.named_user)
    assert f"acs_p.object_id = {PAGE_ALIAS}.id" in relation.sql_text(LIST_PIECES.verbs)


def test_the_raw_texts_are_keyed_by_the_stored_copy_stem_and_hold_named_parameters_only(stored_golden, stored_manifest):
    texts = rule_revision.statement_texts()
    raw = {key: texts[key] for key in texts if key in RAW_STATEMENTS}
    named = re.compile(r"(?<![:\w]):([A-Za-z_]\w*)")

    assert sorted(raw) == sorted(RAW_STATEMENTS)
    for key, text in raw.items():
        assert statement_digest(text) == stored_manifest["statements"][key], key
        if key in stored_golden:
            assert stored_golden[key] == text, key
        assert "%(" not in text, key
        assert set(named.findall(text)) <= {*SUBJECT_BINDS_AND_TIME, relation.PROJECT_NAME_PARAM}
    for object_type in DETAIL_TYPES:
        assert set(named.findall(raw[f"{object_type.value}.list.raw.filter"])) == SUBJECT_BINDS_AND_TIME


def test_the_raw_texts_write_only_rule_constants_and_have_no_anti_join():
    texts = rule_revision.statement_texts()

    for key in RAW_STATEMENTS:
        literals = set(QUOTED.findall(texts[key]))
        row_literals = FIELD_NAMES | FIELD_ACCESS_VALUES
        assert literals <= relation.RULE_CONSTANTS | OPERATION_NAMES | row_literals, key
        assert "NOT EXISTS" not in texts[key], key
        assert "NOT IN" not in texts[key], key


ROW_OPERATION_NAMES = sorted(key.name for key in OBJECT_OPERATIONS if key.type is TYPE)
ROW_ID_BIND = f"%({relation.OBJECT_PARAM})s"


def _without_anonymous_numbers(text: str) -> str:
    return re.sub(r"\b(AS \w+?)_\d+\b", r"\1", text)


def test_each_row_operation_is_the_object_statement_with_the_bind_replaced_by_the_page_row():
    column = relation.sql_text(statements.row_operations(TYPE, ID_COLUMN))

    assert len(ROW_OPERATION_NAMES) == 21
    for name in ROW_OPERATION_NAMES:
        per_object = relation.sql_text(statements.object_statement(TYPE, name).allowed)
        row = relation.sql_text(
            relation.object_decision(FACTS, statements.operation_ref(name, TYPE), relation.PAGE_ROW_ID).allowed
        )
        assert row == per_object.replace(ROW_ID_BIND, f"{PAGE_ALIAS}.id"), name
        assert _without_anonymous_numbers(row) in _without_anonymous_numbers(column), name


def test_the_row_columns_carry_one_nested_materialized_held_cte_for_each_decision_and_no_top_level_with():
    operations = relation.sql_text(statements.row_operations(TYPE, ID_COLUMN))
    fields = relation.sql_text(statements.row_fields(TYPE, ID_COLUMN))

    assert not operations.startswith("WITH")
    assert not fields.startswith("WITH")
    assert operations.count(f"{OPERATION_HELD_CTE} AS MATERIALIZED") == len(ROW_OPERATION_NAMES)
    assert fields.count(f"{OPERATION_HELD_CTE} AS MATERIALIZED") == len({update for _, update in field_updates(TYPE)})
    assert relation.OBJECT_PARAM not in operations + fields
    assert operations.startswith("(SELECT jsonb_build_object(")
    assert fields.startswith("(SELECT jsonb_build_object(")


def test_the_row_builders_are_built_one_time_for_a_type_and_an_id_column():
    assert statements.row_operations(TYPE, ID_COLUMN) is statements.row_operations(TYPE, ID_COLUMN)
    assert statements.row_fields(TYPE, ID_COLUMN) is statements.row_fields(TYPE, ID_COLUMN)


def test_a_row_key_that_is_not_a_plain_name_stops_the_builder():
    with pytest.raises(row_values.NotAJsonKeyError):
        row_values.row_fields(
            FACTS,
            (
                row_values.RowField(
                    "x'; DROP TABLE t; --", Verb.EDIT, statements.operation_ref("assistant.update", TYPE)
                ),
            ),
        )


def test_a_row_object_over_the_function_argument_limit_stops_the_builder():
    reference = statements.operation_ref("assistant.read", TYPE)
    operations = tuple(reference for _ in range(row_values.ROW_OBJECT_KEY_LIMIT + 1))

    with pytest.raises(row_values.RowObjectTooLargeError):
        row_values.row_operations(FACTS, operations)
