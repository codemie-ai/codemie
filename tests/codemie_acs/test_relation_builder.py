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
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import insert, select
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import IntegrityError

from codemie.rest_api.models.assistant import Assistant
from codemie_acs.models import acs_grant, acs_member, acs_object, acs_project, acs_subject
from codemie_acs.repository import relation
from codemie_acs.service import rule_revision
from codemie_acs.service.decision import PAGE_ALIAS
from codemie_acs.service.registry.type_rules import TYPE_RULES
from codemie_acs.vocabulary import Grade, ObjectType, PrincipalKind, Verb
from tests.codemie_acs.acs_rows import write_type_rule

STORED_COPIES = Path(relation.__file__).with_name("statement_copies")
SQL_SOURCES = Path(relation.__file__).with_name("sql")
LICENSE_HEADER = (SQL_SOURCES / "010_acs_mode.sql").read_text().split("\n\n", 1)[0] + "\n\n"
QUOTED = re.compile(r"'((?:[^']|'')*)'")
PARAMETER = re.compile(r"%\((\w+)\)s")
DETAIL_TYPES = [entry.type for entry in TYPE_RULES]
DETAIL_VERBS = "assistant.read.verbs"
DETAIL_STATEMENTS = tuple(f"{target_type}.read.verbs" for target_type in DETAIL_TYPES)
LIST_FILTER = "assistant.list.filter"
NAMED_USER = "assistant.list.named_user"
LIST_VERBS = "assistant.list.verbs"
LIST_STATEMENTS = (LIST_FILTER, NAMED_USER, LIST_VERBS)
BRANCHES = {DETAIL_VERBS: 4, LIST_FILTER: 4, NAMED_USER: 1, LIST_VERBS: 4}
TYPE = ObjectType.ASSISTANT
NOT_NULL_VIOLATION = "23502"
ID_COLUMN = Assistant.__table__.c.id
USER_BRANCH = 1 + list(PrincipalKind).index(PrincipalKind.USER)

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
            select(relation.detail_verbs(TYPE)),
            {relation.SUBJECT_PARAM: subject_id, relation.OBJECT_PARAM: object_id},
        ).scalar_one()
    return None if names is None else sorted(names)


def _object_ids(engine: Engine, subject_id: str, *, ids_only: bool) -> set[str]:
    reads = relation.provenance(TYPE, ids_only=ids_only).subquery("acs_p")
    with engine.connect() as connection:
        return set(connection.execute(select(reads.c.object_id), {relation.SUBJECT_PARAM: subject_id}).scalars())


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


def test_an_object_needs_a_project(sync_engine):
    with pytest.raises(IntegrityError) as error, sync_engine.begin() as connection:
        write_type_rule(connection, ObjectType.ASSISTANT)
        connection.execute(insert(acs_object).values(type=ObjectType.ASSISTANT, id=OWNED, project_key=None))

    assert error.value.orig.pgcode == NOT_NULL_VIOLATION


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
    ids = relation.provenance(TYPE, ids_only=True)
    text = relation.sql_text(ids)

    assert [column.name for column in ids.selected_columns] == ["object_id"]
    assert len(ids.selects) == 4
    assert text.count("EXISTS (SELECT") == 4
    assert text.count("FROM acs_grade_verb AS v") == 4
    assert "JOIN acs_grade_verb" not in text
    assert set(PARAMETER.findall(text)) == {relation.SUBJECT_PARAM}


def _listed(engine: Engine, subject_id: str, condition) -> set[str]:
    with engine.connect() as connection:
        return set(
            connection.execute(select(acs_object.c.id).where(condition), {relation.SUBJECT_PARAM: subject_id}).scalars()
        )


@pytest.mark.parametrize(("subject_id", "expected"), VISIBLE.items())
def test_the_list_filter_keeps_the_rows_that_have_verbs(rows, subject_id, expected):
    condition = relation.list_filter(TYPE, None, acs_object.c.id)

    assert _listed(rows, subject_id, condition) == expected


def test_the_list_filter_of_one_verb_drops_the_rows_that_lack_it(rows):
    with rows.begin() as connection:
        _grant(connection, OWNED, PrincipalKind.USER, STRANGER, Grade.USE)
    any_verb = relation.list_filter(TYPE, None, acs_object.c.id)
    view = relation.list_filter(TYPE, Verb.VIEW, acs_object.c.id)

    assert _verbs(rows, STRANGER, OWNED) == ["USE"]
    assert _listed(rows, STRANGER, any_verb) == {OWNED, PUBLIC}
    assert _listed(rows, STRANGER, view) == {PUBLIC}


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
def test_the_named_user_term_keeps_only_the_rows_granted_by_name(rows, subject_id, expected):
    condition = relation.named_user_term(TYPE, acs_object.c.id)

    assert _listed(rows, subject_id, condition) == expected


def test_the_list_filter_is_an_in_over_the_ids_only_provenance():
    ids = relation.sql_text(relation.provenance(TYPE, ids_only=True))

    text = relation.sql_text(relation.list_filter(TYPE, None, ID_COLUMN))

    assert text == f"assistants.id IN ({ids})"
    assert text.count(" UNION ALL ") == 3
    assert "v.verb" not in text


def test_the_list_filter_of_one_verb_names_the_verb_inside_each_exists():
    one_verb = relation.sql_text(relation.list_filter(TYPE, Verb.VIEW, ID_COLUMN))
    any_verb = relation.sql_text(relation.list_filter(TYPE, None, ID_COLUMN))

    assert one_verb.count("EXISTS (SELECT") == 4
    assert one_verb.count(" AND v.verb = 'VIEW')") == 4
    assert one_verb.replace(" AND v.verb = 'VIEW'", "") == any_verb


def test_the_named_user_term_is_an_in_over_the_user_branch_of_the_provenance():
    branch = relation.provenance(TYPE, ids_only=True).selects[USER_BRANCH]

    text = relation.sql_text(relation.named_user_term(TYPE, ID_COLUMN))

    assert text == f"assistants.id IN ({relation.sql_text(branch)})"
    assert "g.principal_kind = 'USER'" in text
    assert "UNION ALL" not in text


def test_the_list_verbs_are_the_detail_verbs_of_the_page_row_and_add_no_from():
    detail = relation.sql_text(relation.detail_verbs(TYPE))

    text = relation.sql_text(relation.list_verbs(TYPE))

    assert text == detail.replace(f"%({relation.OBJECT_PARAM})s", f"{PAGE_ALIAS}.id")
    assert f"FROM {PAGE_ALIAS}" not in text
    assert f"JOIN {PAGE_ALIAS}" not in text


def test_the_page_alias_is_a_lowercase_sql_name():
    assert re.fullmatch(r"[a-z_][a-z0-9_]*", PAGE_ALIAS)


def test_each_literal_of_the_builder_is_a_rule_constant():
    texts = dict(rule_revision.statement_texts())
    texts["provenance.ids"] = relation.sql_text(relation.provenance(TYPE, ids_only=True))

    for key, text in texts.items():
        literals = set(QUOTED.findall(text))

        assert literals, key
        assert literals <= relation.RULE_CONSTANTS, (key, literals - relation.RULE_CONSTANTS)


def test_the_rule_constants_are_the_closed_list_of_grade_verb_principal_and_type_names():
    assert {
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
    } == relation.RULE_CONSTANTS


def test_only_the_subject_and_the_object_are_bind_parameters():
    texts = dict(rule_revision.statement_texts())

    for key in DETAIL_STATEMENTS:
        assert set(PARAMETER.findall(texts.pop(key))) == {relation.SUBJECT_PARAM, relation.OBJECT_PARAM}, key
    assert set(texts) == set(LIST_STATEMENTS)
    for key, text in texts.items():
        assert set(PARAMETER.findall(text)) == {relation.SUBJECT_PARAM}, key


def test_no_statement_has_an_anti_join():
    texts = dict(rule_revision.statement_texts())
    texts["provenance.ids"] = relation.sql_text(relation.provenance(TYPE, ids_only=True))

    for key, text in texts.items():
        assert "NOT EXISTS" not in text, key
        assert "NOT (EXISTS" not in text, key
        assert "NOT IN" not in text, key
        assert text.count("ended_at IS NULL") == BRANCHES.get(key, 4), key


def test_a_value_that_is_not_a_rule_constant_stops_the_builder():
    with pytest.raises(relation.NotARuleConstantError):
        relation.rule_literal("x'; DROP TABLE codemie.acs_grant; --")


def test_a_type_that_is_not_governed_stops_the_builder():
    with pytest.raises(ValueError):
        relation.provenance("x'; DROP TABLE codemie.acs_grant; --", ids_only=False)


def test_each_statement_agrees_with_its_stored_copy():
    texts = dict(rule_revision.statement_texts())
    files = {path.stem: path.read_text() for path in STORED_COPIES.glob("*.sql")}

    assert all(text.startswith(LICENSE_HEADER) for text in files.values())
    assert {stem: text.removeprefix(LICENSE_HEADER).rstrip("\n") for stem, text in files.items()} == texts


def test_the_statement_texts_are_keyed_by_the_stored_copy_stem():
    texts = dict(rule_revision.statement_texts())

    assert texts == {
        **{
            f"{target_type}.read.verbs": relation.sql_text(relation.detail_verbs(target_type))
            for target_type in DETAIL_TYPES
        },
        LIST_FILTER: relation.sql_text(relation.list_filter(TYPE, None, ID_COLUMN)),
        NAMED_USER: relation.sql_text(relation.named_user_term(TYPE, ID_COLUMN)),
        LIST_VERBS: relation.sql_text(relation.list_verbs(TYPE)),
    }


def test_the_rule_revision_is_the_hash_of_the_sorted_names_and_texts():
    texts = {"b.read.verbs": "SELECT 2", "a.read.verbs": "SELECT 1"}
    expected = hashlib.sha256(b"a.read.verbs\0SELECT 1\0b.read.verbs\0SELECT 2\0").hexdigest()

    assert relation.rule_revision(texts) == expected
    assert relation.rule_revision(dict(sorted(texts.items()))) == expected
    assert re.fullmatch(r"[0-9a-f]{64}", rule_revision.rule_revision())


def test_the_builder_builds_each_statement_one_time():
    assert relation.detail_verbs(TYPE) is relation.detail_verbs(TYPE)
    assert relation.detail_verbs(TYPE) is relation.detail_verbs(ObjectType.ASSISTANT)
    assert relation.provenance(TYPE, ids_only=True) is relation.provenance(TYPE, ids_only=True)
    assert relation.provenance(TYPE, ids_only=False) is relation.provenance(TYPE, ids_only=False)
    assert relation.list_filter(TYPE, None, ID_COLUMN) is relation.list_filter(ObjectType.ASSISTANT, None, ID_COLUMN)
    assert relation.named_user_term(TYPE, ID_COLUMN) is relation.named_user_term(ObjectType.ASSISTANT, ID_COLUMN)
    assert relation.list_verbs(TYPE) is relation.list_verbs(ObjectType.ASSISTANT)
