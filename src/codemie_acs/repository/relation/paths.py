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

from sqlalchemy import (
    ColumnElement,
    FromClause,
    Select,
    Text,
    and_,
    any_,
    case,
    cast,
    distinct,
    exists,
    false,
    func,
    literal_column,
    not_,
    or_,
    select,
    true,
    union_all,
)
from sqlalchemy.dialects import postgresql

from codemie_acs.models import ACS_GRADE, acs_grade_verb, acs_grant, acs_member, acs_object, acs_subject
from codemie_acs.repository.relation.held import in_a_live_lifetime, of_type, the_active_subject
from codemie_acs.repository.relation.literals import TypeFacts, rule_literal, subject_param
from codemie_acs.vocabulary import Grade, ObjectType, OperationVerb, PermissionClass, PrincipalKind

LIST_OPERATION_HELD_LABEL = "acs_list_operation_held"


def _for_an_active_subject(query: Select, obj: FromClause, facts: TypeFacts, *, internal_only: bool) -> Select:
    subject = acs_subject.alias("s")
    subject_on = the_active_subject(subject)
    if internal_only:
        subject_on.append(not_(subject.c.external))
    query = query.join(subject, and_(*subject_on))
    return in_a_live_lifetime(query, obj) if facts.has_project else query


def grade_of(verb: ColumnElement) -> ColumnElement:
    return cast(cast(verb, Text), ACS_GRADE)


def with_use_implying_view(grade: ColumnElement, facts: TypeFacts) -> ColumnElement:
    if not facts.use_implies_view:
        return grade
    return case((grade == rule_literal(Grade.USE.name), rule_literal(Grade.VIEW_USE.name)), else_=grade)


def _verb_match(verb: ColumnElement, operation_verb: ColumnElement) -> ColumnElement[bool]:
    any_verb = operation_verb == rule_literal(OperationVerb.ANY.name)
    return or_(any_verb, cast(verb, Text) == cast(operation_verb, Text))


def gives(grade: ColumnElement, operation_verb: ColumnElement) -> ColumnElement[bool]:
    grade_verb = acs_grade_verb.alias("v")
    grades = select(grade_verb.c.grade).where(_verb_match(grade_verb.c.verb, operation_verb))
    return grade == any_(func.array(grades.scalar_subquery()))


def _list_operation_held(held: FromClause, obj: FromClause) -> ColumnElement[bool]:
    rows = select(literal_column("1")).select_from(held)
    at_platform = exists(rows.where(held.c.scope_key.is_(None), not_(held.c.denied)))
    platform = select(at_platform.label(LIST_OPERATION_HELD_LABEL)).scalar_subquery()
    in_project = exists(rows.where(held.c.scope_key == obj.c.project_key, not_(held.c.denied))).correlate(obj)
    return or_(platform, in_project)


class _VerbsOfAnObject(NamedTuple):
    object_id: ColumnElement[str]

    def read(self, query: Select, obj: FromClause, grade: ColumnElement) -> Select:
        grade_verb = acs_grade_verb.alias("v")
        query = query.join(grade_verb, grade_verb.c.grade == grade).where(obj.c.id == self.object_id)
        return query.add_columns(grade_verb.c.verb.label("verb"))


class IdsWithAVerb(NamedTuple):
    verb: ColumnElement
    operation_held: FromClause | None = None

    def read(self, query: Select, obj: FromClause, grade: ColumnElement) -> Select:
        query = query.add_columns(obj.c.id.label("object_id")).where(gives(grade, self.verb))
        if self.operation_held is None:
            return query
        return query.where(_list_operation_held(self.operation_held, obj))


type PathForm = _VerbsOfAnObject | IdsWithAVerb


def _owner_path(facts: TypeFacts, form: PathForm) -> Select:
    obj = acs_object.alias("o")
    query = select().select_from(obj).where(of_type(obj, facts.type), obj.c.owner_id == subject_param())
    query = _for_an_active_subject(query, obj, facts, internal_only=False)
    return form.read(query, obj, rule_literal(Grade.MANAGE.name))


def grant_path(
    facts: TypeFacts, kind: PrincipalKind, form: PathForm, projects_shown_whole: Select | None = None
) -> Select:
    grant, obj = acs_grant.alias("g"), acs_object.alias("o")
    granted = and_(obj.c.type == grant.c.object_type, obj.c.id == grant.c.object_id, of_type(obj, facts.type))
    query = select().select_from(grant).join(obj, granted)
    query = query.where(grant.c.principal_kind == rule_literal(kind.name))
    if kind is PrincipalKind.USER:
        query = query.where(grant.c.principal_id == subject_param())
    if kind is PrincipalKind.PROJECT:
        member = acs_member.alias("m")
        query = query.join(
            member, and_(member.c.project_key == obj.c.project_key, member.c.subject_id == subject_param())
        )
        if projects_shown_whole is not None:
            query = query.where(member.c.project_key.not_in(projects_shown_whole))
    query = _for_an_active_subject(query, obj, facts, internal_only=kind is PrincipalKind.USER)
    return form.read(query, obj, with_use_implying_view(grant.c.grade, facts))


def sharing_paths(facts: TypeFacts, form: PathForm, projects_shown_whole: Select | None = None) -> list[Select]:
    grants = (grant_path(facts, kind, form, projects_shown_whole) for kind in PrincipalKind)
    return [_owner_path(facts, form), *grants]


def _any_rows_of(held: FromClause, target_type: ObjectType) -> list[ColumnElement[bool]]:
    return [
        not_(held.c.denied),
        held.c.permission_class == rule_literal(PermissionClass.ADMIN_SCOPE.name),
        held.c.any_type == rule_literal(ObjectType(target_type).name),
    ]


def _any_grade(held: FromClause, facts: TypeFacts) -> ColumnElement:
    return with_use_implying_view(grade_of(held.c.any_verb), facts)


def _any_path_of_an_object(facts: TypeFacts, held: FromClause, form: _VerbsOfAnObject) -> Select:
    obj = acs_object.alias("o")
    in_scope = or_(held.c.scope_key.is_(None), held.c.scope_key == obj.c.project_key)
    query = in_a_live_lifetime(select().select_from(obj).where(of_type(obj, facts.type)), obj)
    query = query.join(held, and_(in_scope, *_any_rows_of(held, facts.type)))
    return form.read(query, obj, _any_grade(held, facts))


def access_to(facts: TypeFacts, held: FromClause, object_id: ColumnElement[str]) -> FromClause:
    form = _VerbsOfAnObject(object_id)
    paths = [path.add_columns(false().label("by_any")) for path in sharing_paths(facts, form)]
    if facts.has_project:
        paths.append(_any_path_of_an_object(facts, held, form).add_columns(true().label("by_any")))
    reads = union_all(*paths).subquery("acs_p")
    verbs = func.array_agg(distinct(reads.c.verb))
    columns = {
        "verbs": verbs,
        "shared_verbs": verbs.filter(not_(reads.c.by_any)),
        "any_verbs": verbs.filter(reads.c.by_any),
    }
    names = [cast(column, postgresql.ARRAY(Text)).label(name) for name, column in columns.items()]
    return select(*names).select_from(reads).subquery("acs_access")


def _any_scopes(facts: TypeFacts, verb: ColumnElement, held: FromClause) -> Select:
    scopes = select(held.c.scope_key).where(*_any_rows_of(held, facts.type))
    return scopes.where(gives(_any_grade(held, facts), verb))


def any_at_platform(facts: TypeFacts, verb: ColumnElement, held: FromClause) -> ColumnElement[bool]:
    return exists(_any_scopes(facts, verb, held).where(held.c.scope_key.is_(None)))


def live_objects(target_type: ObjectType, obj: FromClause) -> Select:
    query = select(obj.c.id.label("object_id")).select_from(obj).where(of_type(obj, target_type))
    return in_a_live_lifetime(query, obj)


def ids_any_at_platform(facts: TypeFacts, verb: ColumnElement, held: FromClause) -> Select:
    return live_objects(facts.type, acs_object.alias("o")).where(any_at_platform(facts, verb, held))


def any_projects(facts: TypeFacts, verb: ColumnElement, held: FromClause) -> Select:
    return _any_scopes(facts, verb, held).where(held.c.scope_key.is_not(None))


def ids_any_in_projects(facts: TypeFacts, verb: ColumnElement, held: FromClause) -> Select:
    obj = acs_object.alias("o")
    return live_objects(facts.type, obj).where(obj.c.project_key.in_(any_projects(facts, verb, held)))
