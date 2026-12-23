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

from sqlalchemy import (
    ColumnElement,
    DateTime,
    FromClause,
    Select,
    Text,
    false,
    func,
    not_,
    select,
    type_coerce,
    union_all,
)

from codemie_acs.models import acs_assignment, acs_operation, acs_permission, acs_project_name, acs_system_authority
from codemie_acs.repository.relation.held import (
    held_rows_in_context,
    permission_columns,
    project_rows_not_held_at_platform,
)
from codemie_acs.repository.relation.literals import a_subject_of_type, rule_literal, subject_param
from codemie_acs.vocabulary import PermissionClass, SubjectType


def _source_columns(permission: FromClause, source: ColumnElement[str]) -> list[ColumnElement]:
    return [
        *permission_columns(permission),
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
        .where(authority.c.label == subject_param(), a_subject_of_type(SubjectType.SYSTEM))
    )


def _anonymous_provenance() -> Select:
    op, permission = acs_operation.alias("op"), acs_permission.alias("opm")
    return (
        select(*_source_columns(permission, subject_param()))
        .select_from(op)
        .join(permission, permission.c.code == op.c.permission_code)
        .where(
            permission.c["class"] == rule_literal(PermissionClass.ANONYMOUS.name),
            permission.c.retired_at.is_(None),
            a_subject_of_type(SubjectType.ANONYMOUS),
        )
    )


@functools.cache
def permission_provenance() -> Select:
    return union_all(held_rows_in_context(), _system_label_provenance(), _anonymous_provenance())


@functools.cache
def effective_permissions() -> Select:
    provenance_rows = held_rows_in_context().subquery("acs_pp")
    return select(provenance_rows.c.permission_code).distinct().where(not_(provenance_rows.c.denied))


@functools.cache
def scoped_permissions() -> Select:
    rows = project_rows_not_held_at_platform().subquery("acs_h")
    project_name = acs_project_name.alias("pn")
    return (
        select(rows.c.permission_code, func.array_agg(project_name.c.name).label("project_names"))
        .select_from(rows)
        .join(project_name, project_name.c.project_key == rows.c.scope_key)
        .group_by(rows.c.permission_code)
    )
