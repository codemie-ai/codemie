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
    ColumnElement,
    CompoundSelect,
    FromClause,
    ScalarSelect,
    Select,
    TableClause,
    and_,
    any_,
    bindparam,
    cast,
    exists,
    false,
    literal_column,
    not_,
    or_,
    select,
    true,
    union_all,
)
from sqlalchemy.sql.util import ClauseAdapter

from codemie_acs.models import acs_object, acs_subject
from codemie_acs.repository.relation.decisions import (
    class_is,
    facts_in,
    object_context,
    or_false,
    project_key_text,
    satisfies,
    system_label,
    transaction_columns,
    with_its_parent,
)
from codemie_acs.repository.relation.held import (
    function_level_tables,
    held_operations_cte,
    in_a_live_lifetime,
    live_lifetime,
    live_project_key_named,
    of_type,
    operation_rows,
    operation_value,
    operation_verb,
    the_active_subject,
)
from codemie_acs.repository.relation.literals import (
    OBJECT_IDS_ALIAS,
    OperationRef,
    RECORD_ID_PARAM,
    TypeFacts,
    a_user_subject,
    is_text,
    rule_literal,
    subject_param,
)
from codemie_acs.repository.relation.paths import (
    IdsWithAVerb,
    access_to,
    ids_any_at_platform,
    ids_any_in_projects,
    sharing_paths,
)
from codemie_acs.vocabulary import PermissionClass

FOUND_LABEL = "found"
HAS_PATH_LABEL = "has_path"
OWN_ALLOWED_LABEL = "allowed"
RECORD_ALIAS = "acs_record"


class OwnedFacts(NamedTuple):
    table: TableClause
    id_column: str
    owner: ColumnElement[str]
    host_type: TypeFacts | None = None
    host_id_column: str | None = None
    project_column: str | None = None


def _the_record(owned: OwnedFacts) -> Select:
    id_column = owned.table.c[owned.id_column]
    record_id = bindparam(RECORD_ID_PARAM, type_=id_column.type)
    return select(literal_column("1")).select_from(owned.table).where(id_column == record_id)


def _record_column(owned: OwnedFacts, name: str) -> ScalarSelect:
    return _the_record(owned).with_only_columns(owned.table.c[name]).scalar_subquery()


def _record_context(owned: OwnedFacts, host_id: ColumnElement[str] | None) -> Select | None:
    if owned.host_type is not None and host_id is not None:
        return object_context(owned.host_type, host_id)
    if owned.project_column is not None:
        return live_project_key_named(_record_column(owned, owned.project_column))
    return None


def _owned_by_the_active_subject(owned: OwnedFacts) -> ColumnElement[bool]:
    subject = acs_subject.alias("s")
    record = _the_record(owned).join(subject, and_(*the_active_subject(subject)))
    return exists(record.where(owned.owner == subject_param()))


@functools.cache
def own_decision(owned: OwnedFacts, operation: OperationRef) -> Select:
    host_id = None if owned.host_id_column is None else _record_column(owned, owned.host_id_column)
    held = held_operations_cte((operation,))
    facts = facts_in(held, _record_context(owned, host_id))
    row = operation_rows((operation,)).subquery("acs_op")
    source = facts.source
    paths = [
        _owned_by_the_active_subject(owned),
        row.c.any_permission_code == any_(facts.codes.c.held),
    ]
    if owned.host_type is not None and host_id is not None:
        access = access_to(owned.host_type, held, host_id)
        source = source.join(access, true())
        paths.append(satisfies(access.c.verbs, row.c.operation_verb))
    found = exists(_the_record(owned))
    has_path = and_(found, or_(*paths))
    permitted = and_(class_is(row, PermissionClass.OWNED_RECORD), with_its_parent(row, facts.codes.c.held))
    return (
        select(
            found.label(FOUND_LABEL),
            or_false(has_path).label(HAS_PATH_LABEL),
            or_false(or_(and_(has_path, permitted), and_(found, system_label(row)))).label(OWN_ALLOWED_LABEL),
            project_key_text(facts.context),
            *transaction_columns(),
        )
        .select_from(source.outerjoin(row, true()))
        .add_cte(held, nest_here=True)
    )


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
        hosts = select(obj.c.id).where(of_type(obj, owned.host_type.type), obj.c.project_key.in_(scopes))
        return record.c[owned.host_id_column].in_(in_a_live_lifetime(hosts, obj))
    if owned.project_column is not None:
        tables = function_level_tables()
        names = (
            select(tables.project_name.c.name)
            .select_from(tables.project_name)
            .join(tables.project, live_lifetime(tables.project, tables.project_name.c.project_key))
            .where(tables.project.c.project_key.in_(scopes))
        )
        return record.c[owned.project_column].in_(names)
    return false()


def _held_for_record(owned: OwnedFacts, record: FromClause, held: FromClause, code: ColumnElement) -> ColumnElement:
    return or_(_held_at_platform(held, code), _record_in_scopes(owned, record, _held_scopes(held, code)))


def _hosts_with_the_verb(facts: TypeFacts, verb: ColumnElement, held: FromClause) -> CompoundSelect:
    paths = sharing_paths(facts, IdsWithAVerb(verb))
    if facts.has_project:
        paths += [ids_any_at_platform(facts, verb, held), ids_any_in_projects(facts, verb, held)]
    return union_all(*paths)


def _owned_arms(owned: OwnedFacts, operation: OperationRef, held: FromClause) -> list[Select]:
    record = owned.table.alias(RECORD_ALIAS)
    parent = operation_value(operation, "parent_code")
    permitted = and_(
        operation_value(operation, "permission_class") == rule_literal(PermissionClass.OWNED_RECORD.name),
        _held_for_record(owned, record, held, operation_value(operation, "permission_code")),
        or_(parent.is_(None), _held_for_record(owned, record, held, parent)),
    )
    any_permission = _held_for_record(owned, record, held, operation_value(operation, "any_permission_code"))
    paths = [and_(ClauseAdapter(record).traverse(owned.owner) == subject_param(), a_user_subject())]
    if owned.host_type is not None and owned.host_id_column is not None:
        hosts = _hosts_with_the_verb(owned.host_type, operation_verb(operation), held)
        paths.append(record.c[owned.host_id_column].in_(hosts))
    paths.append(any_permission)
    record_id = record.c[owned.id_column].label("object_id")
    return [select(record_id).select_from(record).where(path, permitted) for path in paths]


@functools.cache
def own_list_filter(owned: OwnedFacts, operation: OperationRef, id_column: ColumnElement) -> ColumnElement[bool]:
    held = held_operations_cte((operation,))
    records = union_all(*_owned_arms(owned, operation, held)).add_cte(held, nest_here=True)
    if is_text(id_column) or not is_text(owned.table.c[owned.id_column]):
        return id_column.in_(records)
    ids = records.subquery(OBJECT_IDS_ALIAS)
    return id_column.in_(select(cast(ids.c.object_id, id_column.type)).select_from(ids))
