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
import itertools
from collections.abc import Callable, Mapping, Sequence
from typing import Any, NamedTuple

from sqlalchemy import (
    CTE,
    BindParameter,
    ClauseElement,
    ColumnElement,
    Compiled,
    CompoundSelect,
    DateTime,
    FromClause,
    ScalarSelect,
    Select,
    String,
    TableClause,
    Text,
    and_,
    bindparam,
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
    type_coerce,
    union_all,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Dialect
from sqlalchemy.sql import visitors
from sqlalchemy.sql.util import ClauseAdapter

from codemie_acs.models import (
    ACS_GRADE,
    acs_assignment,
    acs_grade_verb,
    acs_grant,
    acs_member,
    acs_object,
    acs_operation,
    acs_override,
    acs_permission,
    acs_project,
    acs_project_name,
    acs_role_permission,
    acs_subject,
    acs_system_authority,
)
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
FOUND_LABEL = "found"
HAS_PATH_LABEL = "has_path"
OWN_ALLOWED_LABEL = "allowed"
PERMITTED_LABEL = "acs_permitted"
LABEL_BRANCH_LABEL = "acs_label_branch"
OWN_ALIAS = "acs_own"
RECORD_ALIAS = "acs_record"
OBJECT_IDS_ALIAS = "acs_ids"
VERBS_LABEL = "acs_verbs"
ALLOWED_LABEL = "acs_allowed"
RULE_CONSTANTS: frozenset[str] = frozenset(
    member.name
    for enum in (Grade, Verb, OperationVerb, PrincipalKind, ObjectType, PermissionClass, OverrideEffect, SubjectType)
    for member in enum
)
SLICE_COLUMNS: frozenset[str] = frozenset({"class", "type", "verb"})
LIST_HELD_CTE = "acs_held"
LIST_VERBS_HELD_CTE = "acs_held_verbs"
OPERATION_HELD_CTE = "acs_held_operation"
LIST_OPERATION_HELD_CTE = "acs_held_list_operation"
LIST_OPERATION_HELD_LABEL = "acs_list_operation_held"
LIST_OPERATION_NOT_DENIED_LABEL = "acs_list_operation_not_denied"
CONTEXT_LABEL = "context_key"
PLATFORM_ANY_LABEL = "acs_platform_any"
PAGE_ROW_ID: ColumnElement[str] = literal_column(f"{PAGE_ALIAS}.id", Text)
PAGE_ROW_ID_TEXT: ColumnElement[str] = cast(PAGE_ROW_ID, Text)
FILTER_TEXT_HEAD = "SELECT 1 "
FILTER_TEXT_SEPARATOR = "\nWHERE "

type HeldSlice = tuple[tuple[str, str], ...]
type Narrowing = Callable[[FromClause], list[ColumnElement[bool]]]


class TypeFacts(NamedTuple):
    type: ObjectType
    has_project: bool
    use_implies_view: bool


class _PathFilter(NamedTuple):
    object_id: ColumnElement[str] | None
    operation_held: FromClause | None = None


class OperationRef(NamedTuple):
    name: str
    type: ObjectType | None
    known: frozenset[str]


class OwnedFacts(NamedTuple):
    table: TableClause
    id_column: str
    owner: ColumnElement[str]
    host_type: TypeFacts | None = None
    host_id_column: str | None = None
    project_column: str | None = None


class ObjectStatement(NamedTuple):
    verbs: ScalarSelect
    allowed: ScalarSelect


class ListPieces(NamedTuple):
    direct: ColumnElement[bool] | None
    path: ColumnElement[bool]
    named_user: ColumnElement[bool]
    verbs: ScalarSelect

    @property
    def arms(self) -> tuple[ColumnElement[bool], ...]:
        return (self.path,) if self.direct is None else (self.direct, self.path)


class NotARuleConstantError(ValueError):
    pass


class NotAPermissionColumnError(ValueError):
    pass


class NotAFilterTextError(ValueError):
    pass


def rule_literal(value: str) -> ColumnElement[str]:
    if value not in RULE_CONSTANTS:
        raise NotARuleConstantError(value)
    return literal_column(f"'{value}'", Text)


def operation_literal(operation: OperationRef) -> ColumnElement[str]:
    if operation.name not in operation.known:
        raise NotARuleConstantError(operation.name)
    return literal_column(f"'{operation.name}'", Text)


def subject_binds(subject_id: str, subject_type: SubjectType) -> dict[str, str]:
    return {SUBJECT_PARAM: subject_id, SUBJECT_TYPE_PARAM: subject_type.name}


def _subject() -> ColumnElement[str]:
    return bindparam(SUBJECT_PARAM, type_=Text)


def _a_subject_of_type(subject_type: SubjectType) -> ColumnElement[bool]:
    return bindparam(SUBJECT_TYPE_PARAM, type_=Text) == rule_literal(subject_type.name)


def _a_user_subject() -> ColumnElement[bool]:
    return _a_subject_of_type(SubjectType.USER)


def _decision_time() -> ColumnElement:
    return bindparam(TIME_PARAM, type_=DateTime(timezone=True))


def _the_active_subject(subject: FromClause) -> list[ColumnElement[bool]]:
    return [subject.c.id == _subject(), subject.c.active, _a_user_subject()]


def _of_type(obj: FromClause, target_type: ObjectType) -> ColumnElement[bool]:
    return obj.c.type == rule_literal(ObjectType(target_type).name)


def _live_lifetime(project: FromClause, project_key: ColumnElement) -> ColumnElement[bool]:
    return and_(project.c.project_key == project_key, project.c.ended_at.is_(None))


def _in_a_live_lifetime(query: Select, obj: FromClause) -> Select:
    project = acs_project.alias("p")
    return query.join(project, _live_lifetime(project, obj.c.project_key))


def _for_an_active_subject(query: Select, obj: FromClause, facts: TypeFacts, *, internal_only: bool) -> Select:
    subject = acs_subject.alias("s")
    subject_on = _the_active_subject(subject)
    if internal_only:
        subject_on.append(not_(subject.c.external))
    query = query.join(subject, and_(*subject_on))
    return _in_a_live_lifetime(query, obj) if facts.has_project else query


def _of_the_object(query: Select, obj: FromClause, object_id: ColumnElement[str] | None) -> Select:
    return query if object_id is None else query.where(obj.c.id == object_id)


def _grade_of(verb: ColumnElement) -> ColumnElement:
    return cast(cast(verb, Text), ACS_GRADE)


def _with_use_implying_view(grade: ColumnElement, facts: TypeFacts) -> ColumnElement:
    if not facts.use_implies_view:
        return grade
    return case((grade == rule_literal(Grade.USE.name), rule_literal(Grade.VIEW_USE.name)), else_=grade)


def _with_the_verbs_of(
    query: Select,
    grade: ColumnElement,
    *,
    ids_only: bool,
    verb: ColumnElement | None,
    correlate: FromClause | None = None,
) -> Select:
    grade_verb = acs_grade_verb.alias("v")
    gives = [grade_verb.c.grade == grade]
    if verb is not None:
        gives.append(_verb_match(grade_verb.c.verb, verb))
    if not ids_only:
        return query.join(grade_verb, and_(*gives)).add_columns(grade_verb.c.verb.label("verb"))
    gives_a_verb = exists(select(literal_column("1")).select_from(grade_verb).where(*gives))
    return query.where(gives_a_verb.correlate(correlate))


def _list_operation_held(held: FromClause, obj: FromClause, facts: TypeFacts) -> ColumnElement[bool]:
    rows = select(literal_column("1")).select_from(held)
    at_platform = exists(rows.where(held.c.scope_key.is_(None), not_(held.c.denied)))
    platform = select(at_platform.label(LIST_OPERATION_HELD_LABEL)).scalar_subquery()
    if not facts.has_project:
        return platform
    in_project = exists(rows.where(held.c.scope_key == obj.c.project_key, not_(held.c.denied))).correlate(obj)
    return or_(platform, in_project)


def _holding_the_list_operation(
    query: Select, obj: FromClause, facts: TypeFacts, operation_held: FromClause | None
) -> Select:
    if operation_held is None:
        return query
    return query.where(_list_operation_held(operation_held, obj, facts))


@functools.cache
def _owner_branch(facts: TypeFacts, ids_only: bool, verb: ColumnElement | None, path_filter: _PathFilter) -> Select:
    obj = acs_object.alias("o")
    query = select(obj.c.id.label("object_id")).select_from(obj)
    query = _for_an_active_subject(query, obj, facts, internal_only=False)
    query = _with_the_verbs_of(query, rule_literal(Grade.MANAGE.name), ids_only=ids_only, verb=verb)
    query = query.where(_of_type(obj, facts.type), obj.c.owner_id == _subject())
    query = _holding_the_list_operation(query, obj, facts, path_filter.operation_held)
    return _of_the_object(query, obj, path_filter.object_id)


@functools.cache
def _grant_branch(
    facts: TypeFacts, kind: PrincipalKind, ids_only: bool, verb: ColumnElement | None, path_filter: _PathFilter
) -> Select:
    grant, obj = acs_grant.alias("g"), acs_object.alias("o")
    query = (
        select(obj.c.id.label("object_id"))
        .select_from(grant)
        .join(obj, and_(obj.c.type == grant.c.object_type, obj.c.id == grant.c.object_id, _of_type(obj, facts.type)))
    )
    if kind is PrincipalKind.PROJECT:
        member = acs_member.alias("m")
        query = query.join(member, and_(member.c.project_key == obj.c.project_key, member.c.subject_id == _subject()))
    query = _for_an_active_subject(query, obj, facts, internal_only=kind is PrincipalKind.USER)
    grade = _with_use_implying_view(grant.c.grade, facts)
    query = _with_the_verbs_of(query, grade, ids_only=ids_only, verb=verb, correlate=grant)
    query = query.where(grant.c.principal_kind == rule_literal(kind.name))
    if kind is PrincipalKind.USER:
        query = query.where(grant.c.principal_id == _subject())
    query = _holding_the_list_operation(query, obj, facts, path_filter.operation_held)
    return _of_the_object(query, obj, path_filter.object_id)


@functools.cache
def _verb_paths(
    facts: TypeFacts, ids_only: bool, verb: ColumnElement | None, path_filter: _PathFilter
) -> tuple[Select, ...]:
    return (
        _owner_branch(facts, ids_only, verb, path_filter),
        *(_grant_branch(facts, kind, ids_only, verb, path_filter) for kind in PrincipalKind),
    )


def _any_rows_of(held: FromClause, target_type: ObjectType) -> list[ColumnElement[bool]]:
    return [
        not_(held.c.denied),
        held.c.permission_class == rule_literal(PermissionClass.ADMIN_SCOPE.name),
        held.c.any_type == rule_literal(ObjectType(target_type).name),
    ]


def _any_grade(held: FromClause, facts: TypeFacts) -> ColumnElement:
    return _with_use_implying_view(_grade_of(held.c.any_verb), facts)


def _platform_gate(facts: TypeFacts, verb: ColumnElement | None, held: FromClause) -> Select:
    gate = (
        select(literal_column("1")).select_from(held).where(held.c.scope_key.is_(None), *_any_rows_of(held, facts.type))
    )
    return _with_the_verbs_of(gate, _any_grade(held, facts), ids_only=True, verb=verb, correlate=held)


@functools.cache
def _live_objects(target_type: ObjectType) -> Select:
    obj = acs_object.alias("o")
    query = select(obj.c.id.label("object_id")).select_from(obj).where(_of_type(obj, target_type))
    return _in_a_live_lifetime(query, obj)


@functools.cache
def _platform_any_branch(
    facts: TypeFacts,
    ids_only: bool,
    verb: ColumnElement | None,
    held: FromClause,
    object_id: ColumnElement[str] | None,
) -> Select:
    if ids_only:
        live = _live_objects(facts.type).where(exists(_platform_gate(facts, verb, held)))
        return live if object_id is None else live.where(live.selected_columns.object_id == object_id)
    obj = acs_object.alias("o")
    query = select(obj.c.id.label("object_id")).select_from(held).join(obj, _of_type(obj, facts.type))
    query = _in_a_live_lifetime(query, obj)
    platform_rows = [held.c.scope_key.is_(None), *_any_rows_of(held, facts.type)]
    query = _with_the_verbs_of(query, _any_grade(held, facts), ids_only=False, verb=verb).where(*platform_rows)
    return _of_the_object(query, obj, object_id)


@functools.cache
def _project_any_branch(
    facts: TypeFacts,
    ids_only: bool,
    verb: ColumnElement | None,
    held: FromClause,
    object_id: ColumnElement[str] | None,
) -> Select:
    obj = acs_object.alias("o")
    in_scope = and_(obj.c.project_key == held.c.scope_key, _of_type(obj, facts.type))
    query = select(obj.c.id.label("object_id")).select_from(held).join(obj, in_scope)
    query = _in_a_live_lifetime(query, obj)
    query = _with_the_verbs_of(query, _any_grade(held, facts), ids_only=ids_only, verb=verb, correlate=held)
    query = query.where(*_any_rows_of(held, facts.type))
    return _of_the_object(query, obj, object_id)


@functools.cache
def _any_paths(
    facts: TypeFacts,
    ids_only: bool,
    verb: ColumnElement | None,
    held: FromClause,
    object_id: ColumnElement[str] | None,
) -> tuple[Select, ...]:
    if not facts.has_project:
        return ()
    return tuple(
        any_branch(facts, ids_only, verb, held, object_id) for any_branch in (_platform_any_branch, _project_any_branch)
    )


def _paths(
    facts: TypeFacts, ids_only: bool, verb: ColumnElement | None, held: FromClause, path_filter: _PathFilter
) -> CompoundSelect:
    verb_paths = _verb_paths(facts, ids_only, verb, path_filter)
    return union_all(*verb_paths, *_any_paths(facts, ids_only, verb, held, path_filter.object_id))


@functools.cache
def _held() -> FromClause:
    return held_rows().subquery("acs_h")


def _verbs_of(paths: CompoundSelect, object_id: ColumnElement[str] | None = None) -> Select:
    reads = paths.subquery("acs_p")
    verbs = select(cast(func.array_agg(distinct(reads.c.verb)), postgresql.ARRAY(Text)).label(VERBS_LABEL))
    verbs = verbs.select_from(reads)
    if object_id is not None:
        verbs = verbs.where(reads.c.object_id == object_id)
    return verbs.correlate(None)


@functools.cache
def object_verbs(facts: TypeFacts) -> ScalarSelect:
    held = _held_cte(LIST_HELD_CTE)
    verbs = _verbs_of(_paths(facts, False, None, held, _PathFilter(bindparam(OBJECT_PARAM, type_=Text))))
    if facts.has_project:
        verbs = verbs.add_cte(held, nest_here=True)
    return verbs.scalar_subquery()


@functools.cache
def _held_cte(name: str, slice_by: HeldSlice = ()) -> CTE:
    return held_rows(slice_by).cte(name).prefix_with("MATERIALIZED")


def _any_slice(target_type: ObjectType) -> HeldSlice:
    return (("class", PermissionClass.ADMIN_SCOPE.name), ("type", ObjectType(target_type).name))


@functools.cache
def _platform_any_gate(facts: TypeFacts, verb: ColumnElement | None) -> ScalarSelect:
    held = _held_cte(LIST_HELD_CTE, _any_slice(facts.type))
    holds = exists(_platform_gate(facts, verb, held)).label(PLATFORM_ANY_LABEL)
    return select(holds).add_cte(held, nest_here=True).scalar_subquery()


@functools.cache
def _operation_verb(operation: OperationRef) -> ScalarSelect:
    row = _operation_row(operation)
    return row.with_only_columns(row.selected_columns.operation_verb).scalar_subquery()


def _of_list_operation(permission: FromClause, operation: OperationRef) -> list[ColumnElement[bool]]:
    row = _operation_row(operation)
    return [permission.c.code.in_(row.with_only_columns(row.selected_columns.permission_code))]


@functools.cache
def held_rows_of_list_operation(operation: OperationRef) -> Select:
    return _held_select(functools.partial(_of_list_operation, operation=operation))


@functools.cache
def _held_list_operation_cte(operation: OperationRef) -> CTE:
    return held_rows_of_list_operation(operation).cte(LIST_OPERATION_HELD_CTE).prefix_with("MATERIALIZED")


@functools.cache
def _list_operation_not_denied(operation: OperationRef) -> ScalarSelect:
    held = _held_list_operation_cte(operation)
    no_deny = func.coalesce(func.bool_or(held.c.denied), false()).is_(false())
    not_denied = select(no_deny.label(LIST_OPERATION_NOT_DENIED_LABEL)).select_from(held)
    return not_denied.add_cte(held, nest_here=True).scalar_subquery()


@functools.cache
def list_pieces(facts: TypeFacts, operation: OperationRef, id_column: ColumnElement[str]) -> ListPieces:
    verb, operation_held = _operation_verb(operation), _held_list_operation_cte(operation)
    not_denied = _list_operation_not_denied(operation)
    held = _held_cte(LIST_HELD_CTE, _any_slice(facts.type))
    path_filter = _PathFilter(None, operation_held)
    row_verbs = list_verbs(facts) if _is_text(id_column) else list_verbs(facts, PAGE_ROW_ID_TEXT)
    paths = _paths(facts, True, verb, held, path_filter)
    if facts.has_project:
        paths = paths.add_cte(held, nest_here=True)
    paths = _in_object_ids(id_column, paths.add_cte(operation_held, nest_here=True))
    named_user = _grant_branch(facts, PrincipalKind.USER, True, verb, path_filter)
    named_user = _in_object_ids(id_column, named_user.add_cte(operation_held, nest_here=True))
    if not facts.has_project:
        return ListPieces(None, and_(not_denied, paths), named_user, row_verbs)
    gate = _platform_any_gate(facts, verb)
    direct = and_(gate, not_denied, _in_object_ids(id_column, _live_objects(facts.type)))
    return ListPieces(direct, and_(not_(gate), not_denied, paths), named_user, row_verbs)


def _in_object_ids(id_column: ColumnElement, object_ids: Select | CompoundSelect) -> ColumnElement[bool]:
    if _is_text(id_column):
        return id_column.in_(object_ids)
    ids = object_ids.subquery(OBJECT_IDS_ALIAS)
    return id_column.in_(select(cast(ids.c.object_id, id_column.type)).select_from(ids))


def row_id_of(id_column: ColumnElement) -> ColumnElement[str]:
    return PAGE_ROW_ID if _is_text(id_column) else PAGE_ROW_ID_TEXT


def _is_text(column: ColumnElement) -> bool:
    return isinstance(getattr(column.type, "impl_instance", column.type), String)


@functools.cache
def list_verbs(facts: TypeFacts, row_id: ColumnElement[str] = PAGE_ROW_ID) -> ScalarSelect:
    held = _held_cte(LIST_VERBS_HELD_CTE, _any_slice(facts.type))
    verbs = _verbs_of(_paths(facts, False, None, held, _PathFilter(None)), row_id)
    if facts.has_project:
        verbs = verbs.add_cte(held, nest_here=True)
    return verbs.scalar_subquery()


def _object_id() -> ColumnElement[str]:
    return bindparam(OBJECT_PARAM, type_=Text)


def _object_context(facts: TypeFacts, object_id: ColumnElement[str]) -> ColumnElement | None:
    if not facts.has_project:
        return None
    obj = acs_object.alias("o")
    project_key = select(obj.c.project_key).where(_of_type(obj, facts.type), obj.c.id == object_id)
    return _in_a_live_lifetime(project_key, obj).scalar_subquery()


def _in_context(held: FromClause, context: ColumnElement | None) -> ColumnElement[bool]:
    if context is None:
        return held.c.scope_key.is_(None)
    return or_(held.c.scope_key.is_(None), held.c.scope_key == context)


def _held_in(
    held: FromClause, row: FromClause, code: ColumnElement, context: ColumnElement | None
) -> ColumnElement[bool]:
    rows = select(literal_column("1")).select_from(held)
    matching = rows.where(held.c.permission_code == code, not_(held.c.denied), _in_context(held, context))
    return exists(matching).correlate(row)


def _not_denied(held: FromClause, row: FromClause, code: ColumnElement) -> ColumnElement[bool]:
    denied = select(func.coalesce(func.bool_or(held.c.denied), false())).select_from(held)
    return denied.where(held.c.permission_code == code).correlate(row).scalar_subquery().is_(false())


def _with_its_parent(row: FromClause, held: FromClause, context: ColumnElement | None) -> ColumnElement[bool]:
    parent = or_(row.c.parent_code.is_(None), _held_in(held, row, row.c.parent_code, context))
    return and_(_held_in(held, row, row.c.permission_code, context), parent)


def _class_is(row: FromClause, permission_class: PermissionClass) -> ColumnElement[bool]:
    return row.c.permission_class == rule_literal(permission_class.name)


def _verb_match(verb: ColumnElement, operation_verb: ColumnElement) -> ColumnElement[bool]:
    any_verb = operation_verb == rule_literal(OperationVerb.ANY.name)
    return or_(any_verb, cast(verb, Text) == cast(operation_verb, Text))


def _a_path_matches(paths: tuple[Select, ...], row: FromClause) -> ColumnElement[bool]:
    reads = union_all(*paths).subquery("acs_m")
    matches = _verb_match(reads.c.verb, row.c.operation_verb)
    return exists(select(literal_column("1")).select_from(reads).where(matches)).correlate(row)


def _object_branch(
    facts: TypeFacts,
    row: FromClause,
    held: FromClause,
    context: ColumnElement | None,
    object_id: ColumnElement[str],
) -> ColumnElement[bool]:
    verb_path = and_(
        _a_path_matches(_verb_paths(facts, False, None, _PathFilter(object_id)), row),
        _with_its_parent(row, held, context),
    )
    paths = [verb_path]
    if facts.has_project:
        paths.append(_a_path_matches(_any_paths(facts, False, None, held, object_id), row))
    return and_(_class_is(row, PermissionClass.OBJECT), _not_denied(held, row, row.c.permission_code), or_(*paths))


def _typed_admin_branch(
    facts: TypeFacts, row: FromClause, held: FromClause, context: ColumnElement | None
) -> ColumnElement[bool]:
    if not facts.has_project:
        return false()
    grade_verb = acs_grade_verb.alias("v")
    grade = _with_use_implying_view(_grade_of(row.c.permission_verb), facts)
    gives = select(literal_column("1")).select_from(grade_verb)
    gives = gives.where(grade_verb.c.grade == grade, _verb_match(grade_verb.c.verb, row.c.operation_verb))
    gives = exists(gives).correlate(row)
    return and_(
        _class_is(row, PermissionClass.ADMIN_SCOPE),
        row.c.permission_type == rule_literal(ObjectType(facts.type).name),
        gives,
        _held_in(held, row, row.c.permission_code, context),
    )


def _project_member(row: FromClause, context: ColumnElement | None) -> ColumnElement[bool]:
    if context is None:
        return false()
    member = acs_member.alias("m")
    rows = select(literal_column("1")).select_from(member)
    in_project = rows.where(member.c.project_key == context, member.c.subject_id == _subject(), _a_user_subject())
    return exists(in_project).correlate(row)


def _member_part_held(held: FromClause, row: FromClause, context: ColumnElement | None) -> ColumnElement[bool]:
    rows = select(literal_column("1")).select_from(held)
    return exists(rows.where(held.c.member_part, not_(held.c.denied), _in_context(held, context))).correlate(row)


def _context_branches(row: FromClause, held: FromClause, context: ColumnElement | None) -> list[ColumnElement[bool]]:
    untyped_admin = and_(
        _class_is(row, PermissionClass.ADMIN_SCOPE), row.c.permission_type.is_(None), row.c.permission_verb.is_(None)
    )
    no_member_rule = or_(untyped_admin, _class_is(row, PermissionClass.PROJECT_NO_MEMBER_RULE))
    member_part = or_(_project_member(row, context), _member_part_held(held, row, context))
    platform_only = or_(_class_is(row, PermissionClass.PLATFORM), _class_is(row, PermissionClass.CONVERSATION_ADMIN))
    return [
        and_(no_member_rule, _with_its_parent(row, held, context)),
        and_(_class_is(row, PermissionClass.PROJECT), _with_its_parent(row, held, context), member_part),
        and_(platform_only, _with_its_parent(row, held, None)),
        and_(_class_is(row, PermissionClass.ANONYMOUS), _a_subject_of_type(SubjectType.ANONYMOUS)),
    ]


def _system_label(row: FromClause) -> ColumnElement[bool]:
    authority = acs_system_authority.alias("sa")
    rows = select(literal_column("1")).select_from(authority)
    listed = rows.where(authority.c.label == _subject(), authority.c.operation_id == row.c.id)
    return and_(_a_subject_of_type(SubjectType.SYSTEM), exists(listed).correlate(row))


def _context_or_label_branches(
    row: FromClause, held: FromClause, context: ColumnElement | None
) -> list[ColumnElement[bool]]:
    return [*_context_branches(row, held, context), _system_label(row)]


@functools.cache
def _held_operation_cte(operation: OperationRef, *, with_any: bool = False) -> CTE:
    return held_rows_of_operation(operation, with_any=with_any).cte(OPERATION_HELD_CTE).prefix_with("MATERIALIZED")


type Branches = Callable[[FromClause, FromClause, ColumnElement | None], list[ColumnElement[bool]]]


def _allowed(operation: OperationRef, context: ColumnElement | None, branches: Branches) -> Select:
    held = _held_operation_cte(operation)
    row = _operation_row(operation)
    if context is not None:
        row = row.add_columns(context.label(CONTEXT_LABEL))
    row = row.subquery("acs_op")
    k = None if context is None else row.c[CONTEXT_LABEL]
    decided = and_(_not_denied(held, row, row.c.parent_code), or_(*branches(row, held, k)))
    allowed = select(func.coalesce(func.bool_or(decided), false()).label(ALLOWED_LABEL)).select_from(row)
    return allowed.add_cte(held, nest_here=True)


@functools.cache
def object_decision(
    facts: TypeFacts, operation: OperationRef, object_id: ColumnElement[str] | None = None
) -> ObjectStatement:
    verbs = (object_verbs(facts) if object_id is None else list_verbs(facts, object_id)).where(_a_user_subject())
    object_id = _object_id() if object_id is None else object_id

    def branches(row: FromClause, held: FromClause, context: ColumnElement | None) -> list[ColumnElement[bool]]:
        decided = [
            _object_branch(facts, row, held, context, object_id),
            _typed_admin_branch(facts, row, held, context),
            *_context_branches(row, held, context),
            _system_label(row),
        ]
        if context is None:
            return decided
        return [and_(context.is_not(None), or_(*decided))]

    allowed = _allowed(operation, _object_context(facts, object_id), branches)
    return ObjectStatement(verbs, allowed.scalar_subquery())


@functools.cache
def context_decision(operation: OperationRef) -> Select:
    return _allowed(operation, _project_context(), _context_or_label_branches)


class _RecordRef(NamedTuple):
    id: ColumnElement
    table: FromClause


def _record_bind(owned: OwnedFacts) -> _RecordRef:
    id_column = owned.table.c[owned.id_column]
    return _RecordRef(bindparam(RECORD_ID_PARAM, type_=id_column.type), owned.table)


def _the_record(owned: OwnedFacts, record: _RecordRef) -> Select:
    return select(literal_column("1")).select_from(record.table).where(record.table.c[owned.id_column] == record.id)


def _record_column(owned: OwnedFacts, name: str, record: _RecordRef) -> ScalarSelect:
    return _the_record(owned, record).with_only_columns(record.table.c[name]).scalar_subquery()


def _record_context(owned: OwnedFacts, host_id: ColumnElement[str] | None, record: _RecordRef) -> ColumnElement | None:
    if owned.host_type is not None and host_id is not None:
        return _object_context(owned.host_type, host_id)
    if owned.project_column is not None:
        return _live_project_key_named(_record_column(owned, owned.project_column, record))
    return None


def _host_verb_path(
    owned: OwnedFacts, host_id: ColumnElement[str] | None, row: FromClause, held: FromClause
) -> ColumnElement[bool]:
    if owned.host_type is None or host_id is None:
        return false()
    facts = owned.host_type
    paths = (*_verb_paths(facts, False, None, _PathFilter(host_id)), *_any_paths(facts, False, None, held, host_id))
    return _a_path_matches(paths, row)


class _OwnPieces(NamedTuple):
    held: CTE
    row: FromClause
    path: ColumnElement[bool]
    permitted: ColumnElement[bool]


def _own_pieces(owned: OwnedFacts, operation: OperationRef, record: _RecordRef) -> _OwnPieces:
    held = _held_operation_cte(operation, with_any=True)
    host_id = None if owned.host_id_column is None else _record_column(owned, owned.host_id_column, record)
    context = _record_context(owned, host_id, record)
    row = _operation_row(operation, with_any=True)
    if context is not None:
        row = row.add_columns(context.label(CONTEXT_LABEL))
    row = row.subquery("acs_op")
    k = None if context is None else row.c[CONTEXT_LABEL]
    owner = exists(_the_record(owned, record).where(owned.owner == _subject(), _a_user_subject()))
    any_permission = _held_in(held, row, row.c.any_permission_code, k)
    path = or_(owner, _host_verb_path(owned, host_id, row, held), any_permission)
    permitted = and_(_class_is(row, PermissionClass.OWNED_RECORD), _with_its_parent(row, held, k))
    return _OwnPieces(held, row, path, permitted)


@functools.cache
def own_decision(owned: OwnedFacts, operation: OperationRef) -> Select:
    record = _record_bind(owned)
    pieces = _own_pieces(owned, operation, record)
    found = exists(_the_record(owned, record))
    path = and_(found, pieces.path)
    label = and_(found, _system_label(pieces.row))
    decided = (
        select(
            path.label(HAS_PATH_LABEL),
            pieces.permitted.label(PERMITTED_LABEL),
            label.label(LABEL_BRANCH_LABEL),
        )
        .select_from(pieces.row)
        .subquery(OWN_ALIAS)
    )
    permitted_path = and_(decided.c[HAS_PATH_LABEL], decided.c[PERMITTED_LABEL])
    verdict = select(
        found.label(FOUND_LABEL),
        func.coalesce(func.bool_or(decided.c[HAS_PATH_LABEL]), false()).label(HAS_PATH_LABEL),
        func.coalesce(func.bool_or(or_(permitted_path, decided.c[LABEL_BRANCH_LABEL])), false()).label(
            OWN_ALLOWED_LABEL
        ),
    ).select_from(decided)
    return verdict.add_cte(pieces.held, nest_here=True)


def _held_at_platform(held: FromClause, code: ColumnElement) -> ColumnElement[bool]:
    rows = select(literal_column("1")).select_from(held)
    return exists(rows.where(held.c.permission_code == code, not_(held.c.denied), held.c.scope_key.is_(None)))


def _held_scopes(held: FromClause, code: ColumnElement) -> Select:
    scopes = select(held.c.scope_key).where(held.c.permission_code == code, not_(held.c.denied))
    return scopes.where(held.c.scope_key.is_not(None))


def _record_in_scopes(owned: OwnedFacts, record: FromClause, scopes: Select) -> ColumnElement[bool]:
    if owned.host_type is not None and owned.host_id_column is not None:
        if not owned.host_type.has_project:
            return false()
        obj = acs_object.alias("o")
        hosts = select(obj.c.id).where(_of_type(obj, owned.host_type.type), obj.c.project_key.in_(scopes))
        return record.c[owned.host_id_column].in_(_in_a_live_lifetime(hosts, obj))
    if owned.project_column is not None:
        tables = _function_level_tables()
        names = (
            select(tables.project_name.c.name)
            .select_from(tables.project_name)
            .join(tables.project, _live_lifetime(tables.project, tables.project_name.c.project_key))
            .where(tables.project.c.project_key.in_(scopes))
        )
        return record.c[owned.project_column].in_(names)
    return false()


def _held_for_record(owned: OwnedFacts, record: FromClause, held: FromClause, code: ColumnElement) -> ColumnElement:
    return or_(_held_at_platform(held, code), _record_in_scopes(owned, record, _held_scopes(held, code)))


def _operation_value(operation: OperationRef, name: str) -> ScalarSelect:
    row = _operation_row(operation, with_any=True)
    return row.with_only_columns(row.selected_columns[name]).scalar_subquery()


def _owned_arms(owned: OwnedFacts, operation: OperationRef, held: FromClause) -> list[Select]:
    record = owned.table.alias(RECORD_ALIAS)
    parent = _operation_value(operation, "parent_code")
    permitted = and_(
        _operation_value(operation, "permission_class") == rule_literal(PermissionClass.OWNED_RECORD.name),
        _held_for_record(owned, record, held, _operation_value(operation, "permission_code")),
        or_(parent.is_(None), _held_for_record(owned, record, held, parent)),
    )
    any_permission = _held_for_record(owned, record, held, _operation_value(operation, "any_permission_code"))
    paths = [and_(ClauseAdapter(record).traverse(owned.owner) == _subject(), _a_user_subject())]
    if owned.host_type is not None and owned.host_id_column is not None:
        hosts = _paths(owned.host_type, True, _operation_verb(operation), held, _PathFilter(None))
        paths.append(record.c[owned.host_id_column].in_(hosts))
    paths.append(any_permission)
    record_id = record.c[owned.id_column].label("object_id")
    return [select(record_id).select_from(record).where(path, permitted) for path in paths]


@functools.cache
def own_list_filter(owned: OwnedFacts, operation: OperationRef, id_column: ColumnElement) -> ColumnElement[bool]:
    held = _held_operation_cte(operation, with_any=True)
    records = union_all(*_owned_arms(owned, operation, held)).add_cte(held, nest_here=True)
    if _is_text(id_column) or not _is_text(owned.table.c[owned.id_column]):
        return id_column.in_(records)
    ids = records.subquery(OBJECT_IDS_ALIAS)
    return id_column.in_(select(cast(ids.c.object_id, id_column.type)).select_from(ids))


@functools.cache
def admin_list_filter(operation: OperationRef) -> ColumnElement[bool]:
    return context_decision(operation).scalar_subquery()


class _FunctionLevelTables(NamedTuple):
    assignment: FromClause
    role_permission: FromClause
    override: FromClause
    permission: FromClause
    project_name: FromClause
    project: FromClause


def _function_level_tables() -> _FunctionLevelTables:
    return _FunctionLevelTables(
        assignment=acs_assignment.alias("a"),
        role_permission=acs_role_permission.alias("rp"),
        override=acs_override.alias("ov"),
        permission=acs_permission.alias("pm"),
        project_name=acs_project_name.alias("pn"),
        project=acs_project.alias("p"),
    )


def _permission_columns(permission: FromClause) -> list[ColumnElement]:
    return [
        permission.c.code.label("permission_code"),
        permission.c["class"].label("permission_class"),
        permission.c.type.label("any_type"),
        permission.c.verb.label("any_verb"),
        permission.c.member_part,
    ]


def _sliced(permission: FromClause, slice_by: HeldSlice) -> list[ColumnElement[bool]]:
    conditions = []
    for column, value in slice_by:
        if column not in SLICE_COLUMNS:
            raise NotAPermissionColumnError(column)
        conditions.append(permission.c[column] == rule_literal(value))
    return conditions


def _assignment_rows(narrowing: Narrowing) -> Select:
    tables = _function_level_tables()
    assignment, permission, project = tables.assignment, tables.permission, tables.project
    subject = acs_subject.alias("s")
    role_permission = (
        select(tables.role_permission.c.role_code, tables.role_permission.c.permission_code)
        .distinct()
        .subquery("acs_rp")
    )
    return (
        select(
            *_permission_columns(permission),
            assignment.c.role_code.label("source_id"),
            assignment.c.project_key.label("scope_key"),
            assignment.c.grantor_id,
            assignment.c.granted_at,
            type_coerce(None, DateTime(timezone=True)).label("expires_at"),
            false().label("deny"),
            type_coerce(None, Text).label("reason_id"),
        )
        .select_from(assignment)
        .join(subject, and_(subject.c.id == assignment.c.subject_id, *_the_active_subject(subject)))
        .join(role_permission, role_permission.c.role_code == assignment.c.role_code)
        .join(
            permission,
            and_(
                permission.c.code == role_permission.c.permission_code,
                permission.c.retired_at.is_(None),
                *narrowing(permission),
            ),
        )
        .outerjoin(project, _live_lifetime(project, assignment.c.project_key))
        .where(
            or_(
                assignment.c.project_key.is_(None),
                and_(
                    project.c.project_key.is_not(None),
                    permission.c["class"] != rule_literal(PermissionClass.PLATFORM.name),
                ),
            )
        )
    )


def _override_rows(narrowing: Narrowing) -> Select:
    tables = _function_level_tables()
    override, permission = tables.override, tables.permission
    subject = acs_subject.alias("s")
    return (
        select(
            *_permission_columns(permission),
            override.c.id.label("source_id"),
            type_coerce(None, tables.project.c.project_key.type).label("scope_key"),
            override.c.grantor_id,
            override.c.granted_at,
            override.c.expires_at,
            (override.c.effect == rule_literal(OverrideEffect.DENY.name)).label("deny"),
            override.c.reason_id,
        )
        .select_from(override)
        .join(subject, and_(subject.c.id == override.c.subject_id, *_the_active_subject(subject)))
        .join(
            permission,
            and_(
                permission.c.code == override.c.permission_code,
                permission.c.retired_at.is_(None),
                *narrowing(permission),
            ),
        )
        .where(
            override.c.revoked_at.is_(None),
            or_(override.c.expires_at.is_(None), override.c.expires_at >= _decision_time()),
        )
    )


def _held_select(narrowing: Narrowing) -> Select:
    rows = union_all(_assignment_rows(narrowing), _override_rows(narrowing)).subquery("acs_r")
    denied = func.bool_or(rows.c.deny).over(partition_by=rows.c.permission_code)
    return select(*rows.c, denied.label("denied"))


@functools.cache
def held_rows(slice_by: HeldSlice = ()) -> Select:
    return _held_select(functools.partial(_sliced, slice_by=slice_by))


@functools.cache
def _operation_row(operation: OperationRef, *, with_any: bool = False) -> Select:
    op, permission = acs_operation.alias("op"), acs_permission.alias("opm")
    of_type = (
        op.c.type.is_(None) if operation.type is None else op.c.type == rule_literal(ObjectType(operation.type).name)
    )
    columns = [
        op.c.id,
        op.c.permission_code,
        op.c.verb.label("operation_verb"),
        permission.c["class"].label("permission_class"),
        permission.c.type.label("permission_type"),
        permission.c.verb.label("permission_verb"),
        permission.c.parent_code,
    ]
    if with_any:
        columns.append(op.c.any_permission_code)
    return (
        select(*columns)
        .select_from(op)
        .join(permission, permission.c.code == op.c.permission_code)
        .where(op.c.name == operation_literal(operation), of_type)
    )


def _operation_codes(operation: OperationRef, *, with_any: bool = False) -> CompoundSelect:
    row = _operation_row(operation, with_any=with_any)
    codes = [row.selected_columns.permission_code, row.selected_columns.parent_code]
    if with_any:
        codes.append(row.selected_columns.any_permission_code)
    return union_all(*(row.with_only_columns(code) for code in codes))


def _of_operation(
    permission: FromClause, operation: OperationRef, *, with_any: bool = False
) -> list[ColumnElement[bool]]:
    kept = [permission.c.code.in_(_operation_codes(operation, with_any=with_any))]
    if operation.type is not None:
        kept.append(and_(*_sliced(permission, _any_slice(operation.type))))
    kept.append(permission.c.member_part)
    return [or_(*kept)]


@functools.cache
def held_rows_of_operation(operation: OperationRef, *, with_any: bool = False) -> Select:
    return _held_select(functools.partial(_of_operation, operation=operation, with_any=with_any))


def _live_project_key_named(name: ColumnElement[str]) -> ScalarSelect:
    tables = _function_level_tables()
    project_name, project = tables.project_name, tables.project
    return (
        select(func.max(project.c.project_key))
        .select_from(project_name)
        .join(project, _live_lifetime(project, project_name.c.project_key))
        .where(project_name.c.name == name)
        .scalar_subquery()
    )


def _project_context() -> ScalarSelect:
    return _live_project_key_named(bindparam(PROJECT_NAME_PARAM, type_=Text))


@functools.cache
def _held_provenance() -> Select:
    held = _held()
    return select(*held.c).where(_in_context(held, _project_context()))


def _source_columns(permission: FromClause, source: ColumnElement[str]) -> list[ColumnElement]:
    return [
        *_permission_columns(permission),
        source.label("source_id"),
        type_coerce(None, acs_assignment.c.project_key.type).label("scope_key"),
        type_coerce(None, Text).label("grantor_id"),
        type_coerce(None, DateTime(timezone=True)).label("granted_at"),
        type_coerce(None, DateTime(timezone=True)).label("expires_at"),
        false().label("deny"),
        type_coerce(None, Text).label("reason_id"),
        false().label("denied"),
    ]


def _system_label_provenance() -> Select:
    authority, op, permission = acs_system_authority.alias("sa"), acs_operation.alias("op"), acs_permission.alias("opm")
    return (
        select(*_source_columns(permission, authority.c.label))
        .select_from(authority)
        .join(op, op.c.id == authority.c.operation_id)
        .join(permission, permission.c.code == op.c.permission_code)
        .where(authority.c.label == _subject(), _a_subject_of_type(SubjectType.SYSTEM))
    )


def _anonymous_provenance() -> Select:
    op, permission = acs_operation.alias("op"), acs_permission.alias("opm")
    return (
        select(*_source_columns(permission, _subject()))
        .select_from(op)
        .join(permission, permission.c.code == op.c.permission_code)
        .where(
            permission.c["class"] == rule_literal(PermissionClass.ANONYMOUS.name),
            _a_subject_of_type(SubjectType.ANONYMOUS),
        )
    )


@functools.cache
def permission_provenance() -> Select:
    return union_all(_held_provenance(), _system_label_provenance(), _anonymous_provenance())


@functools.cache
def effective_permissions() -> Select:
    provenance_rows = _held_provenance().subquery("acs_pp")
    return select(provenance_rows.c.permission_code).distinct().where(not_(provenance_rows.c.denied))


@functools.cache
def scoped_permissions() -> Select:
    held = _held()
    at_platform = func.bool_or(held.c.scope_key.is_(None)).over(partition_by=held.c.permission_code)
    rows = select(*held.c, at_platform.label("at_platform")).subquery("acs_sc")
    project_name = acs_project_name.alias("pn")
    return (
        select(rows.c.permission_code, project_name.c.name)
        .select_from(rows)
        .join(project_name, project_name.c.project_key == rows.c.scope_key)
        .where(rows.c.scope_key.is_not(None), not_(rows.c.denied), not_(rows.c.at_platform))
    )


def sql_text(element: ClauseElement) -> str:
    return str(element.compile(dialect=postgresql.dialect()))


def _bound_values(compiled: Compiled, dialect: Dialect) -> dict[str, Any]:
    values = {}
    for name, value in compiled.params.items():
        bind = compiled.binds.get(name, compiled.binds.get(name.rsplit("_", 1)[0]))
        processor = None if bind is None else bind.type.dialect_impl(dialect).bind_processor(dialect)
        values[name] = value if processor is None or value is None else processor(value)
    return values


def named_text(element: ClauseElement) -> tuple[str, dict[str, Any]]:
    dialect = postgresql.dialect(paramstyle="named")
    compiled = element.compile(dialect=dialect, compile_kwargs={"render_postcompile": True})
    return str(compiled), _bound_values(compiled, dialect)


def with_bind_prefix[E: ClauseElement](element: E, prefix: str) -> E:
    counter = itertools.count(1)

    def rename(bind: BindParameter) -> None:
        if bind.unique:
            bind.key = f"{prefix}{next(counter)}"

    return visitors.cloned_traverse(element, {}, {"bindparam": rename})


def named_filter_text(arms: Sequence[ColumnElement[bool]], row: FromClause | None = None) -> tuple[str, dict[str, Any]]:
    page = select(literal_column("1")).where(or_(*arms))
    text, params = named_text(page if row is None else page.select_from(row))
    head, separator, filter_text = text.partition(FILTER_TEXT_SEPARATOR)
    if not separator or not head.startswith(FILTER_TEXT_HEAD) or "(" in head:
        raise NotAFilterTextError(head)
    return f"({filter_text})", params


def arm_text(arm: ColumnElement[bool], id_column: ColumnElement[str]) -> str:
    return sql_text(select(id_column).where(arm))


def rule_revision(texts: Mapping[str, str]) -> str:
    digest = hashlib.sha256()
    for name in sorted(texts):
        digest.update(name.encode())
        digest.update(b"\0")
        digest.update(texts[name].encode())
        digest.update(b"\0")
    return digest.hexdigest()
