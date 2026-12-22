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

import functools
import hashlib
from collections.abc import Mapping

from sqlalchemy import (
    ClauseElement,
    ColumnElement,
    CompoundSelect,
    FromClause,
    ScalarSelect,
    Select,
    Text,
    and_,
    bindparam,
    cast,
    distinct,
    exists,
    func,
    literal_column,
    not_,
    select,
    union_all,
)
from sqlalchemy.dialects import postgresql

from codemie_acs.models import acs_grade_verb, acs_grant, acs_member, acs_object, acs_project, acs_subject
from codemie_acs.vocabulary import Grade, ObjectType, PrincipalKind, Verb

PAGE_ALIAS = "acs_page"
SUBJECT_PARAM = "acs_subject"
OBJECT_PARAM = "acs_object_id"
VERBS_LABEL = "acs_verbs"
RULE_CONSTANTS: frozenset[str] = frozenset(
    member.name for enum in (Grade, Verb, PrincipalKind, ObjectType) for member in enum
)


class NotARuleConstantError(ValueError):
    pass


def rule_literal(value: str) -> ColumnElement[str]:
    if value not in RULE_CONSTANTS:
        raise NotARuleConstantError(value)
    return literal_column(f"'{value}'", Text)


def _subject() -> ColumnElement[str]:
    return bindparam(SUBJECT_PARAM, type_=Text)


def _of_type(obj: FromClause, target_type: ObjectType) -> ColumnElement[bool]:
    return obj.c.type == rule_literal(ObjectType(target_type).name)


def _for_an_active_subject_in_a_live_lifetime(query: Select, obj: FromClause, *, internal_only: bool) -> Select:
    subject, project = acs_subject.alias("s"), acs_project.alias("p")
    subject_on = [subject.c.id == _subject(), subject.c.active]
    if internal_only:
        subject_on.append(not_(subject.c.external))
    return query.join(subject, and_(*subject_on)).join(
        project, and_(project.c.project_key == obj.c.project_key, project.c.ended_at.is_(None))
    )


def _with_the_verbs_of(
    query: Select, grade: ColumnElement, *, ids_only: bool, verb: Verb | None, correlate: FromClause | None = None
) -> Select:
    grade_verb = acs_grade_verb.alias("v")
    gives = [grade_verb.c.grade == grade]
    if verb is not None:
        gives.append(grade_verb.c.verb == rule_literal(verb.name))
    if not ids_only:
        return query.join(grade_verb, and_(*gives)).add_columns(grade_verb.c.verb.label("verb"))
    gives_a_verb = exists(select(literal_column("1")).select_from(grade_verb).where(*gives))
    return query.where(gives_a_verb.correlate(correlate))


@functools.cache
def _owner_branch(target_type: ObjectType, ids_only: bool, verb: Verb | None) -> Select:
    obj = acs_object.alias("o")
    query = select(obj.c.id.label("object_id")).select_from(obj)
    query = _for_an_active_subject_in_a_live_lifetime(query, obj, internal_only=False)
    query = _with_the_verbs_of(query, rule_literal(Grade.MANAGE.name), ids_only=ids_only, verb=verb)
    return query.where(_of_type(obj, target_type), obj.c.owner_id == _subject())


@functools.cache
def _grant_branch(target_type: ObjectType, kind: PrincipalKind, ids_only: bool, verb: Verb | None) -> Select:
    grant, obj = acs_grant.alias("g"), acs_object.alias("o")
    query = (
        select(obj.c.id.label("object_id"))
        .select_from(grant)
        .join(obj, and_(obj.c.type == grant.c.object_type, obj.c.id == grant.c.object_id, _of_type(obj, target_type)))
    )
    if kind is PrincipalKind.PROJECT:
        member = acs_member.alias("m")
        query = query.join(member, and_(member.c.project_key == obj.c.project_key, member.c.subject_id == _subject()))
    query = _for_an_active_subject_in_a_live_lifetime(query, obj, internal_only=kind is PrincipalKind.USER)
    query = _with_the_verbs_of(query, grant.c.grade, ids_only=ids_only, verb=verb, correlate=grant)
    query = query.where(grant.c.principal_kind == rule_literal(kind.name))
    if kind is PrincipalKind.USER:
        query = query.where(grant.c.principal_id == _subject())
    return query


@functools.cache
def _provenance(target_type: ObjectType, ids_only: bool, verb: Verb | None) -> CompoundSelect:
    return union_all(
        _owner_branch(target_type, ids_only, verb),
        *(_grant_branch(target_type, kind, ids_only, verb) for kind in PrincipalKind),
    )


def provenance(target_type: ObjectType, *, ids_only: bool) -> CompoundSelect:
    return _provenance(target_type, ids_only, None)


def _verbs_of(target_type: ObjectType, object_id: ColumnElement[str]) -> ScalarSelect:
    reads = _provenance(target_type, False, None).subquery("acs_p")
    verbs = cast(func.array_agg(distinct(reads.c.verb)), postgresql.ARRAY(Text))
    return select(verbs.label(VERBS_LABEL)).where(reads.c.object_id == object_id).correlate(None).scalar_subquery()


@functools.cache
def detail_verbs(target_type: ObjectType) -> ScalarSelect:
    return _verbs_of(target_type, bindparam(OBJECT_PARAM, type_=Text))


@functools.cache
def list_filter(target_type: ObjectType, verb: Verb | None, id_column: ColumnElement[str]) -> ColumnElement[bool]:
    return id_column.in_(_provenance(target_type, True, verb))


@functools.cache
def named_user_term(target_type: ObjectType, id_column: ColumnElement[str]) -> ColumnElement[bool]:
    return id_column.in_(_grant_branch(target_type, PrincipalKind.USER, True, None))


@functools.cache
def list_verbs(target_type: ObjectType) -> ScalarSelect:
    return _verbs_of(target_type, literal_column(f"{PAGE_ALIAS}.id", Text))


def sql_text(element: ClauseElement) -> str:
    return str(element.compile(dialect=postgresql.dialect()))


def rule_revision(texts: Mapping[str, str]) -> str:
    digest = hashlib.sha256()
    for name in sorted(texts):
        digest.update(name.encode())
        digest.update(b"\0")
        digest.update(texts[name].encode())
        digest.update(b"\0")
    return digest.hexdigest()
