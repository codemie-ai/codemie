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
from typing import Any, Final, NamedTuple

from sqlalchemy import ColumnClause, ColumnElement, TableClause

from codemie_acs.service.errors import RegistryInvalidError
from codemie_acs.service.registry.checks import is_untyped_admin_scope, registry_problems
from codemie_acs.vocabulary import ObjectType, OperationVerb, PermissionClass, TargetKind, Verb

CONTEXT_CLASSES: Final = frozenset(
    {
        PermissionClass.PLATFORM,
        PermissionClass.PROJECT,
        PermissionClass.PROJECT_NO_MEMBER_RULE,
        PermissionClass.CONVERSATION_ADMIN,
        PermissionClass.ANONYMOUS,
    }
)
NO_TARGET_CLASSES: Final = frozenset(
    {PermissionClass.PLATFORM, PermissionClass.CONVERSATION_ADMIN, PermissionClass.ANONYMOUS}
)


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
    type: ObjectType | None = None
    verb: Verb | None = None
    member_part: bool = False


@dataclass(frozen=True)
class OperationEntry:
    name: str
    permission_code: str
    type: ObjectType | None = None
    verb: OperationVerb | None = None
    any_permission_code: str | None = None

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
class GovernedHost:
    type: ObjectType
    id_column: ColumnClause = field(compare=False)


@dataclass(frozen=True)
class ProjectHost:
    project_column: ColumnClause = field(compare=False)


@dataclass(frozen=True)
class OwnedClassEntry:
    table: TableClause = field(compare=False)
    id_column: ColumnClause = field(compare=False)
    owner: ColumnElement = field(compare=False)
    operations: tuple[str, ...]
    host: GovernedHost | ProjectHost | None = None

    @property
    def host_type(self) -> ObjectType | None:
        return self.host.type if isinstance(self.host, GovernedHost) else None

    def expressions(self) -> list[tuple[str, ColumnElement[Any]]]:
        expressions: list[tuple[str, ColumnElement[Any]]] = [("id column", self.id_column), ("owner", self.owner)]
        if isinstance(self.host, GovernedHost):
            expressions.append(("host id column", self.host.id_column))
        elif isinstance(self.host, ProjectHost):
            expressions.append(("host project column", self.host.project_column))
        return expressions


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
    update_operation: str | None = None


@dataclass(frozen=True)
class SystemAuthorityEntry:
    label: str
    modules: tuple[str, ...]
    operations: tuple[OperationKey, ...] = ()


def _decided_in_a_context(permission: PermissionEntry) -> bool:
    return permission.permission_class in CONTEXT_CLASSES or is_untyped_admin_scope(permission)


def _context_target(permission: PermissionEntry) -> TargetKind:
    return TargetKind.NONE if permission.permission_class in NO_TARGET_CLASSES else TargetKind.PROJECT


@dataclass(frozen=True, eq=False)
class Registry:
    revision: int
    permissions: tuple[PermissionEntry, ...] = ()
    operations: tuple[OperationEntry, ...] = ()
    type_rules: tuple[TypeRuleEntry, ...] = ()
    owned_classes: tuple[OwnedClassEntry, ...] = ()
    roles: tuple[RoleEntry, ...] = ()
    role_permissions: tuple[RolePermissionEntry, ...] = ()
    resources: tuple[str, ...] = ()
    route_links: tuple[RouteLink, ...] = ()
    method_tables: tuple[MethodTableEntry, ...] = ()
    projections: tuple[FieldProjection, ...] = ()
    system_authorities: tuple[SystemAuthorityEntry, ...] = ()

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
    def context_targets(self) -> Mapping[str, TargetKind]:
        permissions = {entry.code: entry for entry in self.permissions}
        return MappingProxyType(
            {
                entry.name: _context_target(permissions[entry.permission_code])
                for entry in self.operations
                if entry.type is None and _decided_in_a_context(permissions[entry.permission_code])
            }
        )

    @cached_property
    def context_operations(self) -> tuple[str, ...]:
        return tuple(sorted(self.context_targets))

    @cached_property
    def registrations(self) -> Mapping[str, TypeRuleEntry]:
        return MappingProxyType({entry.table.name: entry for entry in self.type_rules})

    @cached_property
    def owned_class_by_table(self) -> Mapping[str, OwnedClassEntry]:
        return MappingProxyType({entry.table.name: entry for entry in self.owned_classes})

    @cached_property
    def typed(self) -> frozenset[ObjectType]:
        return frozenset(entry.type for entry in self.type_rules)
