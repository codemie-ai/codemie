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

from collections.abc import Mapping
from typing import Any

import pytest
from sqlalchemy import Engine, insert, select, text
from sqlalchemy.dialects.postgresql import ENUM
from sqlalchemy.exc import IntegrityError

from codemie.configs import config
from codemie_acs.models import ACS_METADATA, acs_object, acs_project, acs_role_permission
from codemie_acs.vocabulary import ObjectType, RolePermissionSource
from tests.codemie_acs.acs_rows import write_type_rule

CHECK_VIOLATION = "23514"
UNIQUE_VIOLATION = "23505"
FOREIGN_KEY_VIOLATION = "23503"
SPEC_COLUMNS: dict[str, list[tuple[str, bool]]] = {
    "acs_permission": [
        ("code", False),
        ("class", False),
        ("parent_code", True),
        ("display_name", False),
        ("bypasses_sharing", False),
        ("retired_at", True),
        ("successor_code", True),
        ("type", True),
        ("verb", True),
        ("member_part", False),
        ("writer", True),
    ],
    "acs_type_rule": [("type", False), ("use_implies_view", False), ("writer", True)],
    "acs_operation": [
        ("id", False),
        ("name", False),
        ("type", True),
        ("permission_code", False),
        ("verb", True),
        ("any_permission_code", True),
        ("writer", True),
    ],
    "acs_role": [
        ("code", False),
        ("display_name", False),
        ("assign_permission_code", True),
        ("confined", False),
        ("writer", True),
    ],
    "acs_role_permission": [("role_code", False), ("permission_code", False), ("source", False), ("writer", True)],
    "acs_project_name": [("project_key", False), ("name", False)],
    "acs_assignment": [
        ("id", False),
        ("subject_id", False),
        ("role_code", False),
        ("project_key", True),
        ("grantor_id", False),
        ("granted_at", False),
        ("writer", True),
    ],
    "acs_override_reason": [("id", False), ("reason", False)],
    "acs_override": [
        ("id", False),
        ("subject_id", False),
        ("permission_code", False),
        ("effect", False),
        ("expires_at", True),
        ("revoked_at", True),
        ("reason_id", False),
        ("grantor_id", False),
        ("granted_at", False),
        ("writer", True),
    ],
    "acs_sync_error": [
        ("id", False),
        ("source", False),
        ("row_table", False),
        ("row_key", False),
        ("subject_id", True),
        ("error_at", False),
        ("closed_at", True),
    ],
    "acs_evidence_gap": [
        ("id", False),
        ("rule", False),
        ("subject_id", True),
        ("row_table", True),
        ("row_key", True),
        ("window_starts_at", False),
        ("window_ends_at", True),
        ("alarm_at", False),
        ("writer_session_id", True),
        ("missed_count", True),
        ("metric_sent_at", True),
    ],
    "acs_registry_revision": [("revision", False), ("synced_at", False)],
}
MALFORMED_PERMISSION_CODES = (
    "assistant",
    "Assistant:update",
    "assistant_x:update",
    "assistant:update:model:extra",
    "assistant:up--date",
    "assistant:update-",
    "assistant:-update",
    "assistant:update:Model",
    "assistant:update:",
    "assistant:read\n",
    "\u0430ssistant:read",
)
INSERT_PERMISSION = text("INSERT INTO acs_permission (code, class, display_name) VALUES (:code, 'OBJECT', :code)")
INSERT_CHILD_PERMISSION = text(
    "INSERT INTO acs_permission (code, class, parent_code, display_name) VALUES (:code, 'OBJECT', :parent, :code)"
)
INSERT_ROLE = text("INSERT INTO acs_role (code, display_name) VALUES ('viewer', 'Viewer')")
INSERT_PROJECT = text("INSERT INTO acs_project DEFAULT VALUES RETURNING project_key")
INSERT_PROJECT_NAME = text("INSERT INTO acs_project_name (project_key, name) VALUES (:project_key, :name)")
INSERT_REASON = text("INSERT INTO acs_override_reason (id, reason) VALUES (:id, :reason)")
INSERT_REVISION = text("INSERT INTO acs_registry_revision (revision, synced_at) VALUES (:revision, now())")
INSERT_ASSIGNMENT = text(
    "INSERT INTO acs_assignment (subject_id, role_code, project_key, grantor_id, granted_at) "
    "VALUES ('subject-a', 'viewer', :project_key, 'grantor-a', now())"
)
INSERT_OVERRIDE = text(
    "INSERT INTO acs_override (subject_id, permission_code, effect, reason_id, grantor_id, granted_at) "
    "VALUES ('subject-a', 'assistant:read', :effect, 'reason-a', 'grantor-a', now())"
)
ENUM_LABELS = text(
    "SELECT e.enumlabel FROM pg_enum e "
    "JOIN pg_type t ON t.oid = e.enumtypid "
    "JOIN pg_namespace n ON n.oid = t.typnamespace "
    "WHERE n.nspname = :s AND t.typname = :t ORDER BY e.enumsortorder"
)
METADATA_ENUMS = {
    column.type.name: column.type.enum_class
    for table in ACS_METADATA.tables.values()
    for column in table.columns
    if isinstance(column.type, ENUM)
}
INSERT_OPERATION = text(
    "INSERT INTO acs_operation (name, type, permission_code, verb) VALUES (:name, :type, 'assistant:read', :verb)"
)
OPERATION_ROWS = text("SELECT name, type::text, verb::text FROM acs_operation ORDER BY name, type NULLS FIRST")


def _sqlstate(engine: Engine, statement: Any, params: Mapping[str, Any] | None = None) -> str:
    with pytest.raises(IntegrityError) as error:
        with engine.begin() as connection:
            connection.execute(statement, params or {})
    return error.value.orig.pgcode


def _execute(engine: Engine, statement: Any, params: Mapping[str, Any] | None = None) -> None:
    with engine.begin() as connection:
        connection.execute(statement, params or {})


def _permissions(engine: Engine, *codes: str) -> None:
    for code in codes:
        _execute(engine, INSERT_PERMISSION, {"code": code})


def test_role_tables_have_the_columns_of_the_spec_and_no_row_after_the_upgrade(sync_engine):
    with sync_engine.connect() as connection:
        for table, spec in SPEC_COLUMNS.items():
            columns = connection.execute(
                text(
                    "SELECT column_name, is_nullable = 'YES' FROM information_schema.columns "
                    "WHERE table_schema = :s AND table_name = :t ORDER BY ordinal_position"
                ),
                {"s": config.DEFAULT_DB_SCHEMA, "t": table},
            ).all()
            rows = connection.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()

            assert ([tuple(column) for column in columns], rows) == (spec, 0), table


@pytest.mark.parametrize(
    "code", ["assistant:update", "assistant:update:model", "a2a:discover", "personal-integration:delete-any"]
)
def test_permission_code_format_accepts(sync_engine, code):
    _execute(sync_engine, INSERT_PERMISSION, {"code": code})

    with sync_engine.connect() as connection:
        stored = connection.execute(text("SELECT code FROM acs_permission")).scalars().all()

    assert stored == [code]


def test_permission_code_format_rejects(sync_engine):
    states = {code: _sqlstate(sync_engine, INSERT_PERMISSION, {"code": code}) for code in MALFORMED_PERMISSION_CODES}

    assert states == dict.fromkeys(MALFORMED_PERMISSION_CODES, CHECK_VIOLATION)


def test_permission_parent_is_set_only_on_a_field_code_under_it(sync_engine):
    _permissions(sync_engine, "assistant:read", "assistant:update", "prompt:read")

    two_part = _sqlstate(sync_engine, INSERT_CHILD_PERMISSION, {"code": "assistant:create", "parent": "assistant:read"})
    foreign_parent = _sqlstate(
        sync_engine, INSERT_CHILD_PERMISSION, {"code": "assistant:update:model", "parent": "prompt:read"}
    )
    _execute(sync_engine, INSERT_CHILD_PERMISSION, {"code": "assistant:update:model", "parent": "assistant:update"})

    assert (two_part, foreign_parent) == (CHECK_VIOLATION, CHECK_VIOLATION)
    with sync_engine.connect() as connection:
        parent = connection.execute(
            text("SELECT parent_code FROM acs_permission WHERE code = 'assistant:update:model'")
        ).scalar_one()
    assert parent == "assistant:update"


def _operation(name: str, type_: str | None = None, verb: str | None = None) -> dict[str, str | None]:
    return {"name": name, "type": type_, "verb": verb}


def test_operation_name_is_unique_per_type_with_null_as_one_type(sync_engine):
    _permissions(sync_engine, "assistant:read")
    _execute(sync_engine, INSERT_OPERATION, _operation("read"))

    assert _sqlstate(sync_engine, INSERT_OPERATION, _operation("read")) == UNIQUE_VIOLATION


def test_operation_name_repeats_under_another_type(sync_engine):
    _permissions(sync_engine, "assistant:read")
    with sync_engine.begin() as connection:
        write_type_rule(connection, ObjectType.ASSISTANT)

    _execute(sync_engine, INSERT_OPERATION, _operation("read"))
    _execute(sync_engine, INSERT_OPERATION, _operation("read", "ASSISTANT", "VIEW"))

    with sync_engine.connect() as connection:
        rows = connection.execute(OPERATION_ROWS).all()
    assert [tuple(row) for row in rows] == [("read", None, None), ("read", "ASSISTANT", "VIEW")]


def test_operation_takes_a_type_and_a_verb_apart(sync_engine):
    _permissions(sync_engine, "assistant:read")
    with sync_engine.begin() as connection:
        write_type_rule(connection, ObjectType.ASSISTANT)

    _execute(sync_engine, INSERT_OPERATION, _operation("typed", "ASSISTANT"))
    _execute(sync_engine, INSERT_OPERATION, _operation("verbed", verb="ANY"))

    with sync_engine.connect() as connection:
        rows = connection.execute(OPERATION_ROWS).all()
    assert [tuple(row) for row in rows] == [("typed", "ASSISTANT", None), ("verbed", None, "ANY")]


def test_project_name_takes_a_reused_name_for_each_lifetime(sync_engine):
    with sync_engine.begin() as connection:
        lifetimes = [connection.execute(INSERT_PROJECT).scalar_one() for _ in range(2)]
    for project_key in lifetimes:
        _execute(sync_engine, INSERT_PROJECT_NAME, {"project_key": project_key, "name": "alpha"})

    with sync_engine.connect() as connection:
        rows = connection.execute(text("SELECT project_key, name FROM acs_project_name ORDER BY project_key")).all()
    assert [tuple(row) for row in rows] == [(project_key, "alpha") for project_key in lifetimes]


def test_role_permission_takes_both_sources(sync_engine):
    _permissions(sync_engine, "assistant:read")
    _execute(sync_engine, INSERT_ROLE)

    with sync_engine.begin() as connection:
        for source in (RolePermissionSource.REGISTRY, RolePermissionSource.TRANSLATED):
            connection.execute(
                insert(acs_role_permission).values(role_code="viewer", permission_code="assistant:read", source=source)
            )

    with sync_engine.connect() as connection:
        raw = connection.execute(text("SELECT source::text FROM acs_role_permission")).scalars().all()
        read_back = connection.execute(select(acs_role_permission.c.source)).scalars().all()
    assert set(raw) == {"REGISTRY", "TRANSLATED"}
    assert set(read_back) == {RolePermissionSource.REGISTRY, RolePermissionSource.TRANSLATED}
    assert all(isinstance(source, RolePermissionSource) for source in read_back)


def test_object_type_enum_holds_the_seven_governed_types(sync_engine):
    with sync_engine.connect() as connection:
        labels = (
            connection.execute(ENUM_LABELS, {"s": config.DEFAULT_DB_SCHEMA, "t": "acs_object_type"}).scalars().all()
        )

    assert labels == [
        "ASSISTANT",
        "DATA_SOURCE",
        "WORKFLOW",
        "INTEGRATION",
        "SKILL",
        "CONVERSATION",
        "HOSTED_APPLICATION",
    ]


def test_metadata_enum_names_are_the_database_labels(sync_engine):
    with sync_engine.connect() as connection:
        labels = {
            type_name: connection.execute(ENUM_LABELS, {"s": config.DEFAULT_DB_SCHEMA, "t": type_name}).scalars().all()
            for type_name in METADATA_ENUMS
        }

    assert labels == {type_name: [member.name for member in enum] for type_name, enum in METADATA_ENUMS.items()}


def test_override_reason_rejects_blank_text(sync_engine):
    assert _sqlstate(sync_engine, INSERT_REASON, {"id": "reason-a", "reason": "   "}) == CHECK_VIOLATION


def test_override_reason_keeps_a_text_with_spaces_around_it(sync_engine):
    _execute(sync_engine, INSERT_REASON, {"id": "reason-a", "reason": "  audit  "})

    with sync_engine.connect() as connection:
        assert connection.execute(text("SELECT reason FROM acs_override_reason")).scalar_one() == "  audit  "


def test_registry_revision_rejects_a_second_row(sync_engine):
    _execute(sync_engine, INSERT_REVISION, {"revision": 1})

    assert _sqlstate(sync_engine, INSERT_REVISION, {"revision": 2}) == UNIQUE_VIOLATION


def test_registry_revision_rejects_revision_zero(sync_engine):
    assert _sqlstate(sync_engine, INSERT_REVISION, {"revision": 0}) == CHECK_VIOLATION


def _subject_and_role(engine: Engine) -> None:
    _permissions(engine, "assistant:read")
    _execute(engine, text("INSERT INTO acs_subject (id) VALUES ('subject-a')"))
    _execute(engine, INSERT_ROLE)


def test_assignment_takes_platform_and_project_scope_once_each(sync_engine):
    _subject_and_role(sync_engine)
    with sync_engine.begin() as connection:
        project_key = connection.execute(INSERT_PROJECT).scalar()
    _execute(sync_engine, INSERT_ASSIGNMENT, {"project_key": None})
    _execute(sync_engine, INSERT_ASSIGNMENT, {"project_key": project_key})

    assert _sqlstate(sync_engine, INSERT_ASSIGNMENT, {"project_key": None}) == UNIQUE_VIOLATION
    with sync_engine.connect() as connection:
        scopes = connection.execute(text("SELECT project_key FROM acs_assignment")).scalars().all()
    assert sorted(scopes, key=lambda key: key is not None) == [None, project_key]


def test_one_reason_belongs_to_one_override(sync_engine):
    _subject_and_role(sync_engine)
    _execute(sync_engine, INSERT_REASON, {"id": "reason-a", "reason": "Granted for the audit"})
    _execute(sync_engine, INSERT_OVERRIDE, {"effect": "GRANT"})

    assert _sqlstate(sync_engine, INSERT_OVERRIDE, {"effect": "DENY"}) == UNIQUE_VIOLATION


def test_object_needs_its_type_rule(sync_engine):
    with sync_engine.begin() as connection:
        project_key = connection.execute(insert(acs_project).returning(acs_project.c.project_key)).scalar_one()
    statement = insert(acs_object).values(type=ObjectType.ASSISTANT, id="typed-object", project_key=project_key)

    assert _sqlstate(sync_engine, statement) == FOREIGN_KEY_VIOLATION

    with sync_engine.begin() as connection:
        write_type_rule(connection, ObjectType.ASSISTANT)
        connection.execute(statement)
    with sync_engine.connect() as connection:
        assert connection.execute(text("SELECT id FROM acs_object")).scalars().all() == ["typed-object"]
