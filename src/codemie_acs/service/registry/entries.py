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
from dataclasses import KW_ONLY, dataclass, field, fields
from functools import cached_property
from http import HTTPMethod
from types import MappingProxyType
from typing import Any, NamedTuple

from sqlalchemy import ColumnClause, ColumnElement, TableClause

from codemie_acs.service.errors import RegistryInvalidError
from codemie_acs.service.registry.checks import registry_problems
from codemie_acs.vocabulary import ObjectType, OperationVerb, PermissionClass, Verb


class OperationKey(NamedTuple):
    name: str
    type: ObjectType | None


@dataclass(frozen=True)
class PermissionEntry:
    code: str
    permission_class: PermissionClass
    display_name: str
    parent_code: str | None = None
    bypasses_sharing: bool = False


@dataclass(frozen=True)
class OperationEntry:
    name: str
    permission_code: str
    type: ObjectType | None = None
    verb: OperationVerb | None = None

    @property
    def key(self) -> OperationKey:
        return OperationKey(self.name, self.type)


@dataclass(frozen=True)
class TypeRuleEntry:
    type: ObjectType
    _: KW_ONLY
    table: TableClause = field(compare=False)
    id_column: ColumnClause = field(compare=False)
    owner: ColumnElement = field(compare=False)
    id_param: str
    verbs: frozenset[Verb]
    use_implies_view: bool = False
    project: ColumnElement | None = field(default=None, compare=False)
    row_condition: ColumnElement | None = field(default=None, compare=False)
    internal_only_on_every_path: bool = False
    non_member_keeps_view_use: bool = False
    suspended_flag: ColumnElement[bool] | None = field(default=None, compare=False)

    @property
    def resource(self) -> str:
        return self.type.value

    def expressions(self) -> list[tuple[str, ColumnElement[Any]]]:
        return [
            (item.name.replace("_", " "), value)
            for item in fields(self)
            if isinstance(value := getattr(self, item.name), ColumnElement)
        ]


@dataclass(frozen=True)
class RoleEntry:
    code: str
    display_name: str
    assign_permission_code: str | None = None
    confined: bool = False


@dataclass(frozen=True)
class RolePermissionEntry:
    role_code: str
    permission_code: str


@dataclass(frozen=True)
class RouteLink:
    method: HTTPMethod
    path: str
    operations: tuple[OperationKey, ...]


@dataclass(frozen=True)
class MethodTableEntry:
    table: str
    key: str
    operations: tuple[OperationKey, ...]


@dataclass(frozen=True)
class FieldProjection:
    type: ObjectType
    field: str
    verb: Verb
    update_permission: str | None = None


@dataclass(frozen=True)
class Registry:
    revision: int
    permissions: tuple[PermissionEntry, ...] = ()
    operations: tuple[OperationEntry, ...] = ()
    type_rules: tuple[TypeRuleEntry, ...] = ()
    roles: tuple[RoleEntry, ...] = ()
    role_permissions: tuple[RolePermissionEntry, ...] = ()
    resources: tuple[str, ...] = ()
    route_links: tuple[RouteLink, ...] = ()
    method_tables: tuple[MethodTableEntry, ...] = ()
    projections: tuple[FieldProjection, ...] = ()

    def __post_init__(self) -> None:
        problems = registry_problems(self)
        if problems:
            raise RegistryInvalidError(problems)

    @cached_property
    def permission_classes(self) -> Mapping[str, PermissionClass]:
        return MappingProxyType({entry.code: entry.permission_class for entry in self.permissions})

    @cached_property
    def typed_operation_verbs(self) -> Mapping[OperationKey, OperationVerb | None]:
        return MappingProxyType({entry.key: entry.verb for entry in self.operations if entry.type is not None})

    @cached_property
    def object_operation_verbs(self) -> Mapping[OperationKey, OperationVerb]:
        return MappingProxyType(
            {
                entry.key: entry.verb
                for entry in self.operations
                if entry.type is not None
                and entry.verb is not None
                and self.permission_classes.get(entry.permission_code) is PermissionClass.OBJECT
            }
        )

    @cached_property
    def registrations(self) -> Mapping[str, TypeRuleEntry]:
        return MappingProxyType({entry.table.name: entry for entry in self.type_rules})

    @cached_property
    def typed(self) -> frozenset[ObjectType]:
        return frozenset(entry.type for entry in self.type_rules)
