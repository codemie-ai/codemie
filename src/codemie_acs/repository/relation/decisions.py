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
from typing import NamedTuple

from sqlalchemy import (
    CTE,
    ColumnElement,
    FromClause,
    Select,
    Text,
    and_,
    any_,
    cast,
    distinct,
    exists,
    false,
    func,
    literal_column,
    null,
    not_,
    or_,
    select,
    true,
)

from codemie_acs.models import acs_member, acs_object, acs_system_authority
from codemie_acs.repository.relation.held import (
    CONTEXT_LABEL,
    held_operations_cte,
    in_a_live_lifetime,
    in_context,
    of_type,
    operation_rows,
    project_context,
)
from codemie_acs.repository.relation.literals import (
    ALLOWED_LABEL,
    OperationRef,
    PROJECT_KEY_LABEL,
    SNAPSHOT_LABEL,
    TypeFacts,
    VERBS_LABEL,
    XACT_ID_LABEL,
    a_subject_of_type,
    a_user_subject,
    object_param,
    rule_literal,
    subject_param,
)
from codemie_acs.repository.relation.paths import access_to, gives, grade_of, with_use_implying_view
from codemie_acs.vocabulary import ObjectType, OperationVerb, PermissionClass, SubjectType


def object_context(facts: TypeFacts, object_id: ColumnElement[str]) -> Select | None:
    if not facts.has_project:
        return None
    obj = acs_object.alias("o")
    project_key = select(func.max(obj.c.project_key).label(CONTEXT_LABEL)).select_from(obj)
    return in_a_live_lifetime(project_key.where(of_type(obj, facts.type), obj.c.id == object_id), obj)


class _Facts(NamedTuple):
    source: FromClause
    codes: FromClause
    context: ColumnElement | None


def _held_codes(held: FromClause, context: ColumnElement | None) -> Select:
    given, here = not_(held.c.denied), in_context(held.c.scope_key, context)
    codes = func.array_agg(distinct(held.c.permission_code))
    return select(
        codes.filter(given, here).label("held"),
        codes.filter(held.c.denied).label("denied"),
        func.bool_or(and_(held.c.member_part, given, here)).label("member_part"),
    ).select_from(held)


def facts_in(held: FromClause, context: Select | None) -> _Facts:
    if context is None:
        codes = _held_codes(held, None).subquery("acs_codes")
        return _Facts(codes, codes, None)
    project = context.subquery("acs_context")
    key = project.c[CONTEXT_LABEL]
    codes = _held_codes(held, key).lateral("acs_codes")
    return _Facts(project.join(codes, true()), codes, key)


def class_is(row: FromClause, permission_class: PermissionClass) -> ColumnElement[bool]:
    return row.c.permission_class == rule_literal(permission_class.name)


def with_its_parent(row: FromClause, codes: ColumnElement) -> ColumnElement[bool]:
    parent = or_(row.c.parent_code.is_(None), row.c.parent_code == any_(codes))
    return and_(row.c.permission_code == any_(codes), parent)


def _not_denied(row: FromClause, facts: _Facts) -> ColumnElement[bool]:
    codes = (row.c.permission_code, row.c.parent_code)
    return and_(*((code == any_(facts.codes.c.denied)).is_not(true()) for code in codes))


def satisfies(verbs: ColumnElement, operation_verb: ColumnElement) -> ColumnElement[bool]:
    any_verb = and_(operation_verb == rule_literal(OperationVerb.ANY.name), verbs.is_not(None))
    return or_(any_verb, cast(operation_verb, Text) == any_(verbs))


def _shared_object(row: FromClause, facts: _Facts, access: FromClause) -> ColumnElement[bool]:
    shared = and_(satisfies(access.c.shared_verbs, row.c.operation_verb), with_its_parent(row, facts.codes.c.held))
    return and_(class_is(row, PermissionClass.OBJECT), or_(shared, satisfies(access.c.any_verbs, row.c.operation_verb)))


def _typed_admin(type_facts: TypeFacts, row: FromClause, facts: _Facts) -> ColumnElement[bool]:
    grade = with_use_implying_view(grade_of(row.c.permission_verb), type_facts)
    return and_(
        class_is(row, PermissionClass.ADMIN_SCOPE),
        row.c.permission_type == rule_literal(ObjectType(type_facts.type).name),
        row.c.permission_code == any_(facts.codes.c.held),
        gives(grade, row.c.operation_verb),
    )


def _project_member(context: ColumnElement | None) -> ColumnElement[bool]:
    if context is None:
        return false()
    member = acs_member.alias("m")
    rows = select(literal_column("1")).select_from(member)
    return exists(rows.where(member.c.project_key == context, member.c.subject_id == subject_param(), a_user_subject()))


def system_label(row: FromClause) -> ColumnElement[bool]:
    authority = acs_system_authority.alias("sa")
    rows = select(literal_column("1")).select_from(authority)
    listed = rows.where(authority.c.label == subject_param(), authority.c.operation_id == row.c.id)
    return and_(a_subject_of_type(SubjectType.SYSTEM), exists(listed))


def _context_rules(row: FromClause, facts: _Facts) -> ColumnElement[bool]:
    untyped_admin = and_(
        class_is(row, PermissionClass.ADMIN_SCOPE), row.c.permission_type.is_(None), row.c.permission_verb.is_(None)
    )
    held_is_enough = or_(
        untyped_admin,
        class_is(row, PermissionClass.PROJECT_NO_MEMBER_RULE),
        class_is(row, PermissionClass.PLATFORM),
        class_is(row, PermissionClass.CONVERSATION_ADMIN),
    )
    member = or_(facts.codes.c.member_part, _project_member(facts.context))
    held = with_its_parent(row, facts.codes.c.held)
    return or_(
        and_(held_is_enough, held),
        and_(class_is(row, PermissionClass.PROJECT), held, member),
        and_(
            class_is(row, PermissionClass.ANONYMOUS),
            row.c.permission_retired_at.is_(None),
            a_subject_of_type(SubjectType.ANONYMOUS),
        ),
        system_label(row),
    )


def or_false(condition: ColumnElement[bool]) -> ColumnElement[bool]:
    return func.coalesce(condition, false())


def project_key_text(key: ColumnElement | None) -> ColumnElement:
    return cast(null() if key is None else key, Text).label(PROJECT_KEY_LABEL)


def transaction_columns() -> tuple[ColumnElement, ColumnElement]:
    return (
        func.pg_current_xact_id_if_assigned().label(XACT_ID_LABEL),
        func.pg_current_snapshot().label(SNAPSHOT_LABEL),
    )


class ObjectRule(NamedTuple):
    held: CTE
    source: FromClause
    context: ColumnElement | None
    verbs: ColumnElement
    operation: FromClause
    allowed: ColumnElement[bool]


def object_rule(
    type_facts: TypeFacts, operations: tuple[OperationRef, ...], object_id: ColumnElement[str]
) -> ObjectRule:
    held = held_operations_cte(operations)
    facts = facts_in(held, object_context(type_facts, object_id))
    access = access_to(type_facts, held, object_id)
    row = operation_rows(operations).subquery("acs_op")
    rules = [_shared_object(row, facts, access), _context_rules(row, facts)]
    is_live = true()
    if facts.context is not None:
        rules.append(_typed_admin(type_facts, row, facts))
        is_live = facts.context.is_not(None)
    allowed = or_false(and_(is_live, _not_denied(row, facts), or_(*rules)))
    return ObjectRule(held, facts.source.join(access, true()), facts.context, access.c.verbs, row, allowed)


@functools.cache
def object_decision(type_facts: TypeFacts, operation: OperationRef) -> Select:
    rule = object_rule(type_facts, (operation,), object_param())
    return (
        select(
            rule.verbs.label(VERBS_LABEL),
            rule.allowed.label(ALLOWED_LABEL),
            project_key_text(rule.context),
            *transaction_columns(),
        )
        .select_from(rule.source.outerjoin(rule.operation, true()))
        .add_cte(rule.held, nest_here=True)
    )


@functools.cache
def context_decision(operation: OperationRef) -> Select:
    held = held_operations_cte((operation,))
    facts = facts_in(held, project_context())
    row = operation_rows((operation,)).subquery("acs_op")
    allowed = or_false(and_(_not_denied(row, facts), _context_rules(row, facts)))
    return (
        select(allowed.label(ALLOWED_LABEL), project_key_text(facts.context), *transaction_columns())
        .select_from(facts.source.outerjoin(row, true()))
        .add_cte(held, nest_here=True)
    )


@functools.cache
def admin_list_filter(operation: OperationRef) -> ColumnElement[bool]:
    decision = context_decision(operation)
    return decision.with_only_columns(decision.selected_columns[ALLOWED_LABEL]).scalar_subquery()
