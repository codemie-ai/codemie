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
from types import MappingProxyType

from sqlalchemy import ColumnElement, ScalarSelect, Select, TableClause, false

from codemie_acs.repository import relation, row_values
from codemie_acs.repository.relation import (
    ListPieces,
    NotARuleConstantError,
    OperationRef,
    OwnedFacts,
    TypeFacts,
)
from codemie_acs.repository.list_text import RawList, page_row, raw_access, raw_list
from codemie_acs.repository.row_values import RowField
from codemie_acs.service.decision import ListAccess, ListText
from codemie_acs.service.parameters import merge_parameters
from codemie_acs.service.registry import field_updates, object_operation_names, shipped_cache, shipped_registry
from codemie_acs.service.registry.entries import GovernedHost, OwnedClassEntry, ProjectHost, TypeRuleEntry
from codemie_acs.vocabulary import ObjectType


@shipped_cache
def _type_rules() -> Mapping[ObjectType, TypeRuleEntry]:
    return MappingProxyType({entry.type: entry for entry in shipped_registry().type_rules})


@shipped_cache
def type_facts(target_type: ObjectType) -> TypeFacts:
    entry = _type_rules()[ObjectType(target_type)]
    return TypeFacts(entry.type, has_project=entry.project is not None, use_implies_view=entry.use_implies_view)


@shipped_cache
def _operation_names() -> frozenset[str]:
    return frozenset(entry.name for entry in shipped_registry().operations)


@shipped_cache
def operation_ref(name: str, target_type: ObjectType | None) -> OperationRef:
    if name not in _operation_names():
        raise NotARuleConstantError(name)
    return OperationRef(name, None if target_type is None else ObjectType(target_type))


@shipped_cache
def object_statement(target_type: ObjectType, operation: str) -> Select:
    return relation.object_decision(type_facts(target_type), operation_ref(operation, target_type))


@shipped_cache
def context_statement(operation: str) -> Select:
    return relation.context_decision(operation_ref(operation, None))


@shipped_cache
def list_statement(target_type: ObjectType, operation: str, id_column: ColumnElement[str]) -> ListPieces:
    return relation.list_pieces(type_facts(target_type), operation_ref(operation, target_type), id_column)


@shipped_cache
def _row_operation_refs(target_type: ObjectType) -> tuple[OperationRef, ...]:
    return tuple(operation_ref(name, target_type) for name in object_operation_names(target_type))


@shipped_cache
def _row_fields(target_type: ObjectType) -> tuple[RowField, ...]:
    return tuple(
        RowField(entry.field, entry.verb, operation_ref(update, target_type))
        for entry, update in field_updates(target_type)
    )


@shipped_cache
def row_operations(target_type: ObjectType, id_column: ColumnElement[str]) -> ScalarSelect:
    return row_values.row_operations(
        type_facts(target_type), _row_operation_refs(target_type), relation.row_id_of(id_column)
    )


@shipped_cache
def row_fields(target_type: ObjectType, id_column: ColumnElement[str]) -> ScalarSelect:
    return row_values.row_fields(type_facts(target_type), _row_fields(target_type), relation.row_id_of(id_column))


def owned_facts(owned: OwnedClassEntry) -> OwnedFacts:
    id_column = owned.id_column.name
    if isinstance(owned.host, GovernedHost):
        host = owned.host
        return OwnedFacts(owned.table, id_column, owned.owner, type_facts(host.type), host.id_column.name)
    if isinstance(owned.host, ProjectHost):
        return OwnedFacts(owned.table, id_column, owned.owner, project_column=owned.host.project_column.name)
    return OwnedFacts(owned.table, id_column, owned.owner)


def own_statement(owned: OwnedClassEntry, operation: str) -> Select:
    return relation.own_decision(owned_facts(owned), operation_ref(operation, owned.host_type))


def own_list_statement(owned: OwnedClassEntry, operation: str, id_column: ColumnElement) -> ColumnElement[bool]:
    return relation.own_list_filter(owned_facts(owned), operation_ref(operation, owned.host_type), id_column)


@shipped_cache
def admin_list_statement(operation: str) -> ColumnElement[bool]:
    return relation.admin_list_filter(operation_ref(operation, None))


@shipped_cache
def raw_type_list(target_type: ObjectType, operation: str, table: TableClause, id_name: str) -> RawList:
    id_column = page_row(table).c[id_name]
    pieces = list_statement(target_type, operation, id_column)
    columns = {
        "verbs": pieces.verbs,
        "operations": row_operations(target_type, id_column),
        "fields": row_fields(target_type, id_column),
    }
    return raw_list(pieces.arms, pieces.named_user, columns, page_row(table))


@shipped_cache
def raw_owned_list(owned: OwnedClassEntry, operation: str) -> RawList:
    row = page_row(owned.table)
    return raw_list((own_list_statement(owned, operation, row.c[owned.id_column.name]),), false(), {}, row)


@shipped_cache
def raw_admin_list(operation: str) -> RawList:
    return raw_list((admin_list_statement(operation),), false(), {}, None)


def access_text(access: ListAccess, table: TableClause) -> ListText:
    raw = raw_access(access.arms, access.path_term, access.marketplace_limit, table)
    columns = {
        name: relation.named_text(column)[0]
        for name, column in (("verbs", access.verbs), ("operations", access.operations), ("fields", access.fields))
        if column is not None
    }
    return ListText(
        filter=raw.filter,
        path_term=raw.path_term,
        marketplace_limit=raw.marketplace_limit,
        columns=MappingProxyType(columns),
        params=merge_parameters(access.params, *raw.params),
        page_reader=access.page_reader,
        hook=access.hook,
    )
