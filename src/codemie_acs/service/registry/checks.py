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

import re
from collections import Counter
from collections.abc import Hashable, Iterable, Mapping
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import ColumnClause, ColumnElement
from sqlalchemy.sql.visitors import traverse

from codemie_acs.models import PERMISSION_CODE_PATTERN
from codemie_acs.vocabulary import ObjectType, PermissionClass

if TYPE_CHECKING:
    from codemie_acs.service.registry.entries import FieldProjection, OperationEntry, Registry, TypeRuleEntry

TYPED_CLASSES: Final = frozenset({PermissionClass.OBJECT, PermissionClass.OWNED_RECORD})
VERBLESS_OPERATIONS: Final[frozenset[tuple[str, str, ObjectType]]] = frozenset(
    {("conversation.read-by-link", "conversation:read", ObjectType.CONVERSATION)}
)


def _duplicates(kind: str, keys: Iterable[Hashable]) -> list[str]:
    return [f"it holds the {kind} {key!r} more than once" for key, count in Counter(keys).items() if count > 1]


def _code_problems(registry: Registry) -> list[str]:
    resources = set(registry.resources)
    problems = []
    for entry in registry.permissions:
        if re.fullmatch(PERMISSION_CODE_PATTERN, entry.code) is None:
            problems.append(f"the permission {entry.code!r} breaks the code format")
            continue
        resource = entry.code.split(":", 1)[0]
        if resource not in resources:
            problems.append(f"the permission {entry.code!r} is of the resource {resource!r}, which it does not list")
    return problems


def _reference_problems(registry: Registry) -> list[str]:
    role_codes = {entry.code for entry in registry.roles}
    permission_codes = {entry.code for entry in registry.permissions}
    problems = [
        f"it makes {entry.parent_code!r} the parent of the permission {entry.code!r} but does not hold it"
        for entry in registry.permissions
        if entry.parent_code is not None and entry.parent_code not in permission_codes
    ]
    for entry in registry.role_permissions:
        if entry.role_code not in role_codes:
            problems.append(f"it gives a permission to the role {entry.role_code!r}, which it does not hold")
        if entry.permission_code not in permission_codes:
            problems.append(
                f"it gives the role {entry.role_code!r} the permission {entry.permission_code!r}, "
                "which it does not hold"
            )
    problems.extend(
        f"it makes {entry.assign_permission_code!r} the assign permission of the role {entry.code!r} "
        "but does not hold it"
        for entry in registry.roles
        if entry.assign_permission_code is not None and entry.assign_permission_code not in permission_codes
    )
    return problems


def _operation_label(name: str, type_: ObjectType | None) -> str:
    return f"the operation {name!r}" if type_ is None else f"the operation {name!r} of the type {type_.value!r}"


def _shape_problems(entry: OperationEntry, permission_class: PermissionClass | None) -> list[str]:
    label = _operation_label(entry.name, entry.type)
    verbless = (entry.name, entry.permission_code, entry.type) in VERBLESS_OPERATIONS
    problems = []
    if (entry.type is None) != (entry.verb is None) and not verbless:
        problems.append(f"{label} must have a type and a verb, or neither")
    if permission_class is PermissionClass.OBJECT and (entry.type is None or entry.verb is None) and not verbless:
        problems.append(f"{label} has an object permission, so it needs a type and a verb")
    if permission_class is not None and permission_class not in TYPED_CLASSES and (entry.type or entry.verb):
        problems.append(f"{label} has a {permission_class.value} permission, so it takes no type and no verb")
    return problems


def _operation_problems(registry: Registry) -> list[str]:
    classes = registry.permission_classes
    typed = registry.typed
    problems = []
    for entry in registry.operations:
        label = _operation_label(entry.name, entry.type)
        if entry.permission_code not in classes:
            problems.append(f"{label} names the permission {entry.permission_code!r}, which the registry does not hold")
        if entry.type is not None and entry.type not in typed:
            problems.append(f"{label} is of a type with no type rule")
        problems.extend(_shape_problems(entry, classes.get(entry.permission_code)))
    return problems


def _route_shape_problems(registry: Registry) -> list[str]:
    problems = []
    for link in registry.route_links:
        label = f"the route '{link.method} {link.path}'"
        if not link.path.startswith("/"):
            problems.append(f"{label} has a path that does not start with '/'")
        if not link.operations:
            problems.append(f"{label} names no operation")
    return problems


def _named_operation_problems(registry: Registry) -> list[str]:
    known = {entry.key for entry in registry.operations}
    named = [
        *((f"the route '{link.method} {link.path}'", link.operations) for link in registry.route_links),
        *(
            (f"the key {entry.key!r} of the method table {entry.table!r}", entry.operations)
            for entry in registry.method_tables
        ),
    ]
    return [
        f"{owner} names {_operation_label(name, type_)}, which the registry does not hold"
        for owner, operations in named
        for name, type_ in operations
        if (name, type_) not in known
    ]


def _update_permission_problem(
    entry: FieldProjection, label: str, classes: Mapping[str, PermissionClass]
) -> str | None:
    permission = entry.update_permission
    if permission is None:
        return None
    if permission not in classes:
        return f"{label} names the update permission {permission!r}, which the registry does not hold"
    if classes[permission] is not PermissionClass.OBJECT or not permission.startswith(f"{entry.type.value}:update:"):
        return (
            f"{label} names the update permission {permission!r}, "
            f"which is not a field update permission of the type {entry.type.value!r}"
        )
    return None


def _projection_problems(registry: Registry) -> list[str]:
    classes = registry.permission_classes
    typed = registry.typed
    problems = []
    for entry in registry.projections:
        label = f"the projection {entry.field!r} of the type {entry.type.value!r}"
        if entry.type not in typed:
            problems.append(f"{label} is of a type with no type rule")
        permission_problem = _update_permission_problem(entry, label, classes)
        if permission_problem is not None:
            problems.append(permission_problem)
    return problems


def _type_rule_label(entry: TypeRuleEntry) -> str:
    return f"the type rule of the type {entry.type.value!r}"


def _column_label(column: ColumnClause) -> str:
    return column.name if column.table is None else f"{column.table.name}.{column.name}"


def _columns_of(expression: ColumnElement[Any]) -> list[ColumnClause]:
    columns: list[ColumnClause] = []
    traverse(expression, {}, {"column": columns.append})
    return columns


def _foreign_columns(entry: TypeRuleEntry) -> list[str]:
    return [
        f"{_type_rule_label(entry)} has the {name} over the column '{_column_label(node)}', "
        f"which is not of its table {entry.table.name!r}"
        for name, expression in entry.expressions()
        for node in _columns_of(expression)
        if not node.is_literal and node.table is not entry.table
    ]


def _registration_problems(registry: Registry) -> list[str]:
    resources = set(registry.resources)
    table_counts = Counter(entry.table.name for entry in registry.type_rules)
    problems = []
    for entry in registry.type_rules:
        label = _type_rule_label(entry)
        if not entry.verbs:
            problems.append(f"{label} has no verbs")
        if entry.resource not in resources:
            problems.append(f"{label} names the resource {entry.resource!r}, which the registry does not list")
        problems.extend(_foreign_columns(entry))
        if table_counts[entry.table.name] > 1:
            problems.append(f"{label} shares the table {entry.table.name!r} with another type rule")
    return problems


def registry_problems(registry: Registry) -> list[str]:
    return [
        *_duplicates("permission", (entry.code for entry in registry.permissions)),
        *_duplicates("operation", ((entry.name, entry.type) for entry in registry.operations)),
        *_duplicates("type rule", (entry.type for entry in registry.type_rules)),
        *_duplicates("role", (entry.code for entry in registry.roles)),
        *_duplicates(
            "role permission", ((entry.role_code, entry.permission_code) for entry in registry.role_permissions)
        ),
        *_duplicates("resource", registry.resources),
        *_duplicates("route", ((str(link.method), link.path) for link in registry.route_links)),
        *_duplicates("method table key", ((entry.table, entry.key) for entry in registry.method_tables)),
        *_duplicates("projection", ((entry.type.value, entry.field) for entry in registry.projections)),
        *_code_problems(registry),
        *_reference_problems(registry),
        *_operation_problems(registry),
        *_route_shape_problems(registry),
        *_named_operation_problems(registry),
        *_projection_problems(registry),
        *_registration_problems(registry),
    ]
