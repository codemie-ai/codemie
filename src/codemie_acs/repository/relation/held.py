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
from collections.abc import Callable
from typing import NamedTuple

from sqlalchemy import (
    CTE,
    ColumnElement,
    DateTime,
    FromClause,
    ScalarSelect,
    Select,
    Text,
    and_,
    bindparam,
    exists,
    false,
    func,
    literal_column,
    not_,
    or_,
    select,
    true,
    type_coerce,
    union_all,
)
from sqlalchemy.dialects import postgresql

from codemie_acs.models import (
    acs_assignment,
    acs_operation,
    acs_override,
    acs_permission,
    acs_project,
    acs_project_name,
    acs_role_permission,
    acs_subject,
)
from codemie_acs.repository.override import override_is_active
from codemie_acs.repository.relation.literals import (
    OperationRef,
    PROJECT_NAME_PARAM,
    a_user_subject,
    decision_time,
    rule_literal,
    subject_param,
    text_literal,
)
from codemie_acs.vocabulary import ObjectType, OverrideEffect, PermissionClass

OPERATION_HELD_CTE = "acs_held_operation"
CONTEXT_LABEL = "context_key"
type Narrowing = Callable[[FromClause], ColumnElement[bool]]


def of_type(obj: FromClause, target_type: ObjectType) -> ColumnElement[bool]:
    return obj.c.type == rule_literal(ObjectType(target_type).name)


def the_active_subject(subject: FromClause) -> list[ColumnElement[bool]]:
    return [subject.c.id == subject_param(), subject.c.active, a_user_subject()]


def live_lifetime(project: FromClause, project_key: ColumnElement) -> ColumnElement[bool]:
    return and_(project.c.project_key == project_key, project.c.ended_at.is_(None))


def in_a_live_lifetime(query: Select, obj: FromClause) -> Select:
    project = acs_project.alias("p")
    return query.join(project, live_lifetime(project, obj.c.project_key))


class _FunctionLevelTables(NamedTuple):
    assignment: FromClause
    role_permission: FromClause
    override: FromClause
    permission: FromClause
    project_name: FromClause
    project: FromClause


def function_level_tables() -> _FunctionLevelTables:
    return _FunctionLevelTables(
        assignment=acs_assignment.alias("a"),
        role_permission=acs_role_permission.alias("rp"),
        override=acs_override.alias("ov"),
        permission=acs_permission.alias("pm"),
        project_name=acs_project_name.alias("pn"),
        project=acs_project.alias("p"),
    )


def permission_columns(permission: FromClause) -> list[ColumnElement]:
    return [
        permission.c.code.label("permission_code"),
        permission.c["class"].label("permission_class"),
        permission.c.type.label("any_type"),
        permission.c.verb.label("any_verb"),
        permission.c.member_part,
    ]


def _assignment_rows(
    narrowing: Narrowing, scoping: Narrowing | None = None, pairing: Narrowing | None = None
) -> Select:
    tables = function_level_tables()
    assignment, permission, project = tables.assignment, tables.permission, tables.project
    subject = acs_subject.alias("s")
    pairs = select(tables.role_permission.c.role_code, tables.role_permission.c.permission_code).distinct()
    if pairing is not None:
        pairs = pairs.where(pairing(tables.role_permission))
    role_permission = pairs.subquery("acs_rp")
    rows = (
        select(
            *permission_columns(permission),
            assignment.c.role_code.label("source_id"),
            assignment.c.project_key.label("scope_key"),
            assignment.c.grantor_id,
            assignment.c.granted_at,
            type_coerce(None, DateTime(timezone=True)).label("expires_at"),
            false().label("deny"),
            type_coerce(None, Text).label("reason_id"),
        )
        .select_from(assignment)
        .join(subject, and_(subject.c.id == assignment.c.subject_id, *the_active_subject(subject)))
        .join(role_permission, role_permission.c.role_code == assignment.c.role_code)
        .join(
            permission,
            and_(
                permission.c.code == role_permission.c.permission_code,
                permission.c.retired_at.is_(None),
                narrowing(permission),
            ),
        )
        .outerjoin(project, live_lifetime(project, assignment.c.project_key))
        .where(
            or_(
                assignment.c.project_key.is_(None),
                and_(
                    project.c.project_key.is_not(None),
                    permission.c["class"] != rule_literal(PermissionClass.PLATFORM.name),
                    permission.c["class"] != rule_literal(PermissionClass.CONVERSATION_ADMIN.name),
                ),
            )
        )
    )
    return rows if scoping is None else rows.where(scoping(assignment))


def _override_rows(narrowing: Narrowing) -> Select:
    tables = function_level_tables()
    override, permission = tables.override, tables.permission
    subject = acs_subject.alias("s")
    return (
        select(
            *permission_columns(permission),
            override.c.id.label("source_id"),
            type_coerce(None, tables.project.c.project_key.type).label("scope_key"),
            override.c.grantor_id,
            override.c.granted_at,
            override.c.expires_at,
            (override.c.effect == rule_literal(OverrideEffect.DENY.name)).label("deny"),
            override.c.reason_id,
        )
        .select_from(override)
        .join(subject, and_(subject.c.id == override.c.subject_id, *the_active_subject(subject)))
        .join(
            permission,
            and_(
                permission.c.code == override.c.permission_code,
                permission.c.retired_at.is_(None),
                narrowing(permission),
            ),
        )
        .where(*override_is_active(override, decision_time()))
    )


def _held_select(narrowing: Narrowing, scoping: Narrowing | None = None) -> Select:
    rows = union_all(_assignment_rows(narrowing, scoping), _override_rows(narrowing)).subquery("acs_r")
    denied = func.bool_or(rows.c.deny).over(partition_by=rows.c.permission_code)
    return select(*rows.c, denied.label("denied"))


def _every_permission(_: FromClause) -> ColumnElement[bool]:
    return true()


@functools.cache
def held_rows() -> Select:
    return _held_select(_every_permission)


@functools.cache
def held_rows_in_context() -> Select:
    context = project_context().scalar_subquery()
    return _held_select(_every_permission, lambda assignment: in_context(assignment.c.project_key, context))


@functools.cache
def project_rows_not_held_at_platform() -> Select:
    at_platform = _held_select(_every_permission, lambda assignment: assignment.c.project_key.is_(None))
    at_platform = at_platform.subquery("acs_hp")

    def not_at_platform(role_permission: FromClause) -> ColumnElement[bool]:
        held = select(literal_column("1")).where(at_platform.c.permission_code == role_permission.c.permission_code)
        return not_(exists(held))

    return _assignment_rows(
        _every_permission, lambda assignment: assignment.c.project_key.is_not(None), not_at_platform
    )


def _any_permissions_of(permission: FromClause, target_type: ObjectType) -> ColumnElement[bool]:
    admin_scope = permission.c["class"] == rule_literal(PermissionClass.ADMIN_SCOPE.name)
    return and_(admin_scope, of_type(permission, target_type))


@functools.cache
def held_any_rows(target_type: ObjectType) -> Select:
    return _held_select(lambda permission: _any_permissions_of(permission, target_type))


def operation_rows(operations: tuple[OperationRef, ...]) -> Select:
    op, permission = acs_operation.alias("op"), acs_permission.alias("opm")
    target_type = operations[0].type
    typed = op.c.type.is_(None) if target_type is None else of_type(op, target_type)
    return (
        select(
            op.c.id,
            op.c.name,
            op.c.permission_code,
            op.c.any_permission_code,
            op.c.verb.label("operation_verb"),
            permission.c["class"].label("permission_class"),
            permission.c.type.label("permission_type"),
            permission.c.verb.label("permission_verb"),
            permission.c.parent_code,
            permission.c.retired_at.label("permission_retired_at"),
        )
        .select_from(op)
        .join(permission, permission.c.code == op.c.permission_code)
        .where(op.c.name.in_([text_literal(operation.name) for operation in operations]), typed)
    )


def operation_value(operation: OperationRef, name: str) -> ScalarSelect:
    row = operation_rows((operation,))
    return row.with_only_columns(row.selected_columns[name]).scalar_subquery()


def operation_verb(operation: OperationRef) -> ScalarSelect:
    return operation_value(operation, "operation_verb")


def _codes_of(operations: tuple[OperationRef, ...]) -> Select:
    rows = operation_rows(operations)
    names = ("permission_code", "parent_code", "any_permission_code")
    codes = postgresql.array([rows.selected_columns[name] for name in names])
    return rows.with_only_columns(func.unnest(codes))


@functools.cache
def held_rows_of_operations(operations: tuple[OperationRef, ...]) -> Select:
    target_type = operations[0].type

    def narrowing(permission: FromClause) -> ColumnElement[bool]:
        kept = [permission.c.code.in_(_codes_of(operations)), permission.c.member_part]
        if target_type is not None:
            kept.append(_any_permissions_of(permission, target_type))
        return or_(*kept)

    return _held_select(narrowing)


@functools.cache
def held_rows_of_list_operation(operation: OperationRef) -> Select:
    row = operation_rows((operation,))
    code = row.with_only_columns(row.selected_columns.permission_code)
    return _held_select(lambda permission: permission.c.code.in_(code))


def materialized(held: Select, name: str) -> CTE:
    return held.cte(name).prefix_with("MATERIALIZED")


def held_operations_cte(operations: tuple[OperationRef, ...]) -> CTE:
    return materialized(held_rows_of_operations(operations), OPERATION_HELD_CTE)


def in_context(scope_key: ColumnElement, context: ColumnElement | None) -> ColumnElement[bool]:
    if context is None:
        return scope_key.is_(None)
    return or_(scope_key.is_(None), scope_key == context)


def live_project_key_named(name: ColumnElement[str]) -> Select:
    tables = function_level_tables()
    project_name, project = tables.project_name, tables.project
    return (
        select(func.max(project.c.project_key).label(CONTEXT_LABEL))
        .select_from(project_name)
        .join(project, live_lifetime(project, project_name.c.project_key))
        .where(project_name.c.name == name)
    )


def project_context() -> Select:
    return live_project_key_named(bindparam(PROJECT_NAME_PARAM, type_=Text))
