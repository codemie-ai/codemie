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
from typing import Any

from codemie_acs.service.registry.entries import (
    FieldProjection,
    OperationEntry,
    OperationKey,
    OwnedClassEntry,
    Registry,
    SystemAuthorityEntry,
    TypeRuleEntry,
)
from codemie_acs.service.registry.operations import ADMIN_LIST_TYPES, NAMED_OPERATIONS
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.vocabulary import ObjectType, OperationVerb, PermissionClass, TargetKind, Verb


def shipped_registry() -> Registry:
    return SHIPPED_REGISTRY


def shipped_cache[**P, R](function: Callable[P, R]) -> Callable[P, R]:
    """Cache a function of the shipped registry, keyed on that registry and the arguments."""

    @functools.cache
    def cached(_registry: Registry, *args: Any, **kwargs: Any) -> R:
        return function(*args, **kwargs)

    @functools.wraps(function)
    def read(*args: P.args, **kwargs: P.kwargs) -> R:
        return cached(shipped_registry(), *args, **kwargs)

    return read


def operation_verb(target_type: ObjectType, name: str) -> OperationVerb | None:
    return shipped_registry().typed_operation_verbs.get(OperationKey(name, target_type))


def list_operation(target_type: ObjectType) -> str:
    return f"{target_type.value}.list"


def admin_list_type(name: str) -> ObjectType | None:
    return ADMIN_LIST_TYPES.get(name)


def named_operation(code: str) -> str | None:
    return NAMED_OPERATIONS.get(code)


def operation_entry(name: str, target_type: ObjectType | None) -> OperationEntry | None:
    entries = shipped_registry().operation_by_key
    return entries.get(OperationKey(name, target_type)) or entries.get(OperationKey(name, None))


def operation_class(name: str, target_type: ObjectType | None) -> PermissionClass | None:
    registry = shipped_registry()
    entry = registry.operation_by_key.get(OperationKey(name, target_type))
    return None if entry is None else registry.permission_classes[entry.permission_code]


def is_anonymous_permission(code: str) -> bool:
    return shipped_registry().permission_classes.get(code) is PermissionClass.ANONYMOUS


def system_authority(label: str) -> SystemAuthorityEntry | None:
    return shipped_registry().system_authority_by_label.get(label)


def role_permission_codes(role_code: str) -> frozenset[str]:
    return shipped_registry().role_permission_codes.get(role_code, frozenset())


def context_target(name: str) -> TargetKind | None:
    return shipped_registry().context_targets.get(name)


def registration_for(model: type) -> TypeRuleEntry | None:
    table = getattr(model, "__table__", None)
    return None if table is None else shipped_registry().registrations.get(table.name)


def owned_class_for(model: type) -> OwnedClassEntry | None:
    table = getattr(model, "__table__", None)
    return None if table is None else shipped_registry().owned_class_by_table.get(table.name)


def object_operation_verb(target_type: ObjectType, name: str) -> OperationVerb | None:
    return shipped_registry().object_operation_verbs.get(OperationKey(name, target_type))


def object_operation_names(target_type: ObjectType) -> tuple[str, ...]:
    return shipped_registry().object_operation_names[target_type]


def field_updates(target_type: ObjectType) -> tuple[tuple[FieldProjection, str], ...]:
    return shipped_registry().field_updates[target_type]


def granted_verb(verb: OperationVerb) -> Verb:
    return Verb(verb.value)


def operation_allowed(target_type: ObjectType, name: str, verbs: frozenset[Verb]) -> bool:
    verb = operation_verb(target_type, name)
    if verb is OperationVerb.ANY:
        return bool(verbs)
    return verb is not None and granted_verb(verb) in verbs
