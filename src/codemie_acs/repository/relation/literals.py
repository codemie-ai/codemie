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

from typing import NamedTuple

from sqlalchemy import ColumnElement, DateTime, String, Text, bindparam, cast, literal_column

from codemie_acs.vocabulary import (
    Grade,
    ObjectType,
    OperationVerb,
    OverrideEffect,
    PermissionClass,
    PrincipalKind,
    SubjectType,
    Verb,
)

PAGE_ALIAS = "acs_page"
SUBJECT_PARAM = "acs_subject"
SUBJECT_TYPE_PARAM = "acs_subject_type"
OBJECT_PARAM = "acs_object_id"
TIME_PARAM = "acs_decision_time"
PROJECT_NAME_PARAM = "acs_project_name"
RECORD_ID_PARAM = "acs_record_id"
VERBS_LABEL = "acs_verbs"
ALLOWED_LABEL = "acs_allowed"
PROJECT_KEY_LABEL = "acs_project_key"
XACT_ID_LABEL = "acs_xact_id"
SNAPSHOT_LABEL = "acs_snapshot"
OBJECT_IDS_ALIAS = "acs_ids"
PAGE_ROW_ID: ColumnElement[str] = literal_column(f"{PAGE_ALIAS}.id", Text)
PAGE_ROW_ID_TEXT: ColumnElement[str] = cast(PAGE_ROW_ID, Text)
RULE_CONSTANTS: frozenset[str] = frozenset(
    member.name
    for enum in (Grade, Verb, OperationVerb, PrincipalKind, ObjectType, PermissionClass, OverrideEffect, SubjectType)
    for member in enum
)


class TypeFacts(NamedTuple):
    type: ObjectType
    has_project: bool
    use_implies_view: bool


class OperationRef(NamedTuple):
    name: str
    type: ObjectType | None


class NotARuleConstantError(ValueError):
    pass


def text_literal(value: str) -> ColumnElement[str]:
    quoted = value.replace("'", "''")
    return literal_column(f"'{quoted}'", Text)


def rule_literal(value: str) -> ColumnElement[str]:
    if value not in RULE_CONSTANTS:
        raise NotARuleConstantError(value)
    return text_literal(value)


def subject_binds(subject_id: str, subject_type: SubjectType) -> dict[str, str]:
    return {SUBJECT_PARAM: subject_id, SUBJECT_TYPE_PARAM: subject_type.name}


def subject_param() -> ColumnElement[str]:
    return bindparam(SUBJECT_PARAM, type_=Text)


def a_subject_of_type(subject_type: SubjectType) -> ColumnElement[bool]:
    return bindparam(SUBJECT_TYPE_PARAM, type_=Text) == rule_literal(subject_type.name)


def a_user_subject() -> ColumnElement[bool]:
    return a_subject_of_type(SubjectType.USER)


def decision_time() -> ColumnElement:
    return bindparam(TIME_PARAM, type_=DateTime(timezone=True))


def object_param() -> ColumnElement[str]:
    return bindparam(OBJECT_PARAM, type_=Text)


def is_text(column: ColumnElement) -> bool:
    return isinstance(getattr(column.type, "impl_instance", column.type), String)


def row_id_of(id_column: ColumnElement) -> ColumnElement[str]:
    return PAGE_ROW_ID if is_text(id_column) else PAGE_ROW_ID_TEXT
