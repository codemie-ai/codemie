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
from dataclasses import KW_ONLY, dataclass, field
from functools import cached_property
from http import HTTPMethod
from types import MappingProxyType
from typing import Final, NamedTuple

from sqlalchemy import ColumnClause, ColumnElement, TableClause

from codemie_acs.service.errors import RegistryInvalidError
from codemie_acs.service.registry.checks import registry_problems
from codemie_acs.service.registry.field_rules import field_update_operation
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


def any_code(object_type: ObjectType, verb: Verb) -> str:
    return f"{object_type.value}:{verb.value}-any"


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

    @property
    def is_untyped_admin_scope(self) -> bool:
        return self.permission_class is PermissionClass.ADMIN_SCOPE and self.type is None and self.verb is None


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
class RetirementEntry:
    code: str
    successor_code: str | None = None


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
    return permission.permission_class in CONTEXT_CLASSES or permission.is_untyped_admin_scope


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
    retirements: tuple[RetirementEntry, ...] = ()

    def __post_init__(self) -> None:
        problems = registry_problems(self)
        if problems:
            raise RegistryInvalidError(problems)

    @cached_property
    def permission_classes(self) -> Mapping[str, PermissionClass]:
        return MappingProxyType({entry.code: entry.permission_class for entry in self.permissions})

    @cached_property
    def operation_by_key(self) -> Mapping[OperationKey, OperationEntry]:
        return MappingProxyType({entry.key: entry for entry in self.operations})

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
    def object_operation_names(self) -> Mapping[ObjectType, tuple[str, ...]]:
        return MappingProxyType(
            {
                object_type: tuple(sorted(key.name for key in self.object_operation_verbs if key.type is object_type))
                for object_type in ObjectType
            }
        )

    @cached_property
    def field_updates(self) -> Mapping[ObjectType, tuple[tuple[FieldProjection, str], ...]]:
        projections = sorted(self.projections, key=lambda entry: entry.field)
        return MappingProxyType(
            {
                object_type: tuple(
                    (entry, field_update_operation(self.operations, entry))
                    for entry in projections
                    if entry.type is object_type
                )
                for object_type in ObjectType
            }
        )

    @cached_property
    def role_permission_codes(self) -> Mapping[str, frozenset[str]]:
        return MappingProxyType(
            {
                role.code: frozenset(
                    entry.permission_code for entry in self.role_permissions if entry.role_code == role.code
                )
                for role in self.roles
            }
        )

    @cached_property
    def system_authority_by_label(self) -> Mapping[str, SystemAuthorityEntry]:
        return MappingProxyType({entry.label: entry for entry in self.system_authorities})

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

    @cached_property
    def any_codes(self) -> frozenset[str]:
        return frozenset(any_code(object_type, verb) for object_type in self.typed for verb in Verb)
