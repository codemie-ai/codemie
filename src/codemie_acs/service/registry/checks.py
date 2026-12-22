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
from collections.abc import Hashable, Iterable, Iterator, Mapping
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import ColumnClause, ColumnElement, TableClause
from sqlalchemy.sql.visitors import traverse

from codemie_acs.models import PERMISSION_CODE_PATTERN
from codemie_acs.service.registry.field_rules import FieldUpdateOperationError, field_update_operation
from codemie_acs.vocabulary import ObjectType, PermissionClass, Verb

if TYPE_CHECKING:
    from codemie_acs.service.registry.entries import (
        FieldProjection,
        OperationEntry,
        PermissionEntry,
        OwnedClassEntry,
        Registry,
        TypeRuleEntry,
    )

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


def _update_operation_problems(registry: Registry, entry: FieldProjection, label: str) -> list[str]:
    try:
        field_update_operation(registry.operations, entry)
    except FieldUpdateOperationError as error:
        return [f"{label} names the update permission {entry.update_permission!r}, which {error}"]
    return []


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
        elif entry.update_permission is not None:
            problems.extend(_update_operation_problems(registry, entry, label))
        elif entry.update_operation is not None and (entry.update_operation, entry.type) not in {
            (operation.name, operation.type) for operation in registry.operations if operation.verb is not None
        }:
            problems.append(
                f"{label} names the update operation {entry.update_operation!r}, "
                f"which is not an object operation of the type {entry.type.value!r}"
            )
    return problems


def _type_rule_label(entry: TypeRuleEntry) -> str:
    return f"the type rule of the type {entry.type.value!r}"


def _column_label(column: ColumnClause) -> str:
    return column.name if column.table is None else f"{column.table.name}.{column.name}"


def _columns_of(expression: ColumnElement[Any]) -> list[ColumnClause]:
    columns: list[ColumnClause] = []
    traverse(expression, {}, {"column": columns.append})
    return columns


def _foreign_columns(
    label: str, table: TableClause | None, table_name: str, expressions: Iterable[tuple[str, ColumnElement[Any]]]
) -> list[str]:
    return [
        f"{label} has the {name} over the column '{_column_label(node)}', which is not of its table {table_name!r}"
        for name, expression in expressions
        for node in _columns_of(expression)
        if not node.is_literal and (node.table is None or node.table is not table)
    ]


def _owned_class_label(entry: OwnedClassEntry) -> str:
    return f"the owned class of the table {entry.table.name!r}"


def _host_type_problems(entry: OwnedClassEntry, registry: Registry) -> list[str]:
    if entry.host_type is None or entry.host_type in registry.typed:
        return []
    return [f"{_owned_class_label(entry)} has a host of the type {entry.host_type.value!r}, which has no type rule"]


def _owned_operation_problems(registry: Registry) -> list[str]:
    classes = registry.permission_classes
    own_keys = {
        (entry.name, entry.type)
        for entry in registry.operations
        if classes.get(entry.permission_code) is PermissionClass.OWNED_RECORD
    }
    counts = Counter((name, entry.host_type) for entry in registry.owned_classes for name in entry.operations)
    problems = [
        f"{_operation_label(name, host_type)} is named by more than one owned class"
        for (name, host_type), count in counts.items()
        if count > 1
    ]
    for entry in registry.owned_classes:
        label = _owned_class_label(entry)
        if not entry.operations:
            problems.append(f"{label} names no operation")
        problems.extend(
            f"{label} names {_operation_label(name, entry.host_type)}, "
            "which is not an owned-record operation of its host type"
            for name in entry.operations
            if (name, entry.host_type) not in own_keys
        )
    return problems


def _owned_class_problems(registry: Registry) -> list[str]:
    return [
        problem
        for entry in registry.owned_classes
        for problem in (
            *_foreign_columns(_owned_class_label(entry), entry.table, entry.table.name, entry.expressions()),
            *_host_type_problems(entry, registry),
        )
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
        problems.extend(_foreign_columns(label, entry.table, entry.table.name, entry.expressions()))
        if table_counts[entry.table.name] > 1:
            problems.append(f"{label} shares the table {entry.table.name!r} with another type rule")
    return problems


def any_code(object_type: ObjectType, verb: Verb) -> str:
    return f"{object_type.value}:{verb.value}-any"


def is_untyped_admin_scope(entry: PermissionEntry) -> bool:
    return entry.permission_class is PermissionClass.ADMIN_SCOPE and entry.type is None and entry.verb is None


def _admin_entry_problems(entry: PermissionEntry, codes: set[str]) -> Iterator[str]:
    admin_scope = entry.permission_class is PermissionClass.ADMIN_SCOPE
    if admin_scope and entry.code in codes and (entry.type is None or entry.verb is None):
        yield f"the admin-scope permission {entry.code!r} has no type or no verb"
    if not admin_scope and (entry.type is not None or entry.verb is not None):
        yield f"the permission {entry.code!r} has a type or a verb but is not admin-scope"
    if entry.member_part and not is_untyped_admin_scope(entry):
        yield f"permission {entry.code!r} has the member marker but is not admin-scope with no type and no verb"
    if entry.type is None or entry.verb is None:
        return
    typed_code = any_code(entry.type, entry.verb)
    if typed_code != entry.code:
        yield f"the permission {entry.code!r} has the type and verb of {typed_code!r}"


def _admin_path_problems(registry: Registry) -> list[str]:
    codes = {any_code(object_type, verb) for object_type in registry.typed for verb in Verb}
    return [problem for entry in registry.permissions for problem in _admin_entry_problems(entry, codes)]


def _any_target_problem(label: str, code: str, target: PermissionEntry | None) -> str | None:
    prefix = f"{label} names the any permission {code!r}"
    if target is None:
        return f"{prefix}, which the registry does not hold"
    if target.permission_class is not PermissionClass.ADMIN_SCOPE:
        return f"{prefix}, which is not admin-scope"
    if target.type is not None or target.verb is not None:
        return f"{prefix}, which has a type or a verb"
    if target.member_part:
        return f"{prefix}, which has the member marker"
    return None


def _any_link_problems(registry: Registry) -> list[str]:
    classes = registry.permission_classes
    permissions = {entry.code: entry for entry in registry.permissions}
    problems = []
    for entry in registry.operations:
        code = entry.any_permission_code
        if code is None:
            continue
        label = _operation_label(entry.name, entry.type)
        own_class = classes.get(entry.permission_code)
        if own_class is not None and own_class is not PermissionClass.OWNED_RECORD:
            problems.append(
                f"{label} names the any permission {code!r} but its permission {entry.permission_code!r} is not own"
            )
        target_problem = _any_target_problem(label, code, permissions.get(code))
        if target_problem is not None:
            problems.append(target_problem)
    return problems


def _reader_problems(registry: Registry) -> list[str]:
    read_by_operation = {
        code
        for entry in registry.operations
        for code in (entry.permission_code, entry.any_permission_code)
        if code is not None
    }
    return [
        f"the admin-scope permission {entry.code!r} has no reader: no type and verb, no member marker, "
        "and no operation names it"
        for entry in registry.permissions
        if entry.permission_class is PermissionClass.ADMIN_SCOPE
        and not (entry.type is not None and entry.verb is not None)
        and not entry.member_part
        and entry.code not in read_by_operation
    ]


def _system_authority_problems(registry: Registry) -> list[str]:
    held = {entry.key for entry in registry.operations}
    problems = []
    for authority in registry.system_authorities:
        if not authority.modules:
            problems.append(f"the system authority {authority.label!r} names no module")
        problems.extend(
            f"the system authority {authority.label!r} lists "
            f"{_operation_label(key.name, key.type)}, which the registry does not hold"
            for key in authority.operations
            if key not in held
        )
    return problems


def registry_problems(registry: Registry) -> list[str]:
    return [
        *_duplicates("permission", (entry.code for entry in registry.permissions)),
        *_duplicates("operation", ((entry.name, entry.type) for entry in registry.operations)),
        *_duplicates("type rule", (entry.type for entry in registry.type_rules)),
        *_duplicates("owned class", (entry.table.name for entry in registry.owned_classes)),
        *_duplicates("role", (entry.code for entry in registry.roles)),
        *_duplicates(
            "role permission", ((entry.role_code, entry.permission_code) for entry in registry.role_permissions)
        ),
        *_duplicates("resource", registry.resources),
        *_duplicates("route", ((str(link.method), link.path) for link in registry.route_links)),
        *_duplicates("method table key", ((entry.table, entry.key) for entry in registry.method_tables)),
        *_duplicates("projection", ((entry.type.value, entry.field) for entry in registry.projections)),
        *_duplicates("system authority label", (entry.label for entry in registry.system_authorities)),
        *_code_problems(registry),
        *_reference_problems(registry),
        *_operation_problems(registry),
        *_route_shape_problems(registry),
        *_named_operation_problems(registry),
        *_projection_problems(registry),
        *_registration_problems(registry),
        *_owned_class_problems(registry),
        *_owned_operation_problems(registry),
        *_admin_path_problems(registry),
        *_any_link_problems(registry),
        *_reader_problems(registry),
        *_system_authority_problems(registry),
    ]
