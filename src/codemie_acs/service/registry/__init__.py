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

from typing import Final

from codemie_acs.service.registry.entries import OperationKey, TypeRuleEntry
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.vocabulary import ObjectType, OperationVerb, Verb

LISTED_TYPES: Final[frozenset[ObjectType]] = frozenset({ObjectType.ASSISTANT})


def operation_verb(target_type: ObjectType, name: str) -> OperationVerb | None:
    return SHIPPED_REGISTRY.typed_operation_verbs.get(OperationKey(name, target_type))


def registration_for(model: type) -> TypeRuleEntry | None:
    table = getattr(model, "__table__", None)
    return None if table is None else SHIPPED_REGISTRY.registrations.get(table.name)


def object_operation_verb(target_type: ObjectType, name: str) -> OperationVerb | None:
    return SHIPPED_REGISTRY.object_operation_verbs.get(OperationKey(name, target_type))


def granted_verb(verb: OperationVerb) -> Verb:
    return Verb(verb.value)


class UnknownOperationError(LookupError):
    pass


def required_verb(target_type: ObjectType, name: str) -> Verb | None:
    verb = operation_verb(target_type, name)
    if verb is None:
        raise UnknownOperationError(name)
    return None if verb is OperationVerb.ANY else granted_verb(verb)


def operation_allowed(target_type: ObjectType, name: str, verbs: frozenset[Verb]) -> bool:
    verb = operation_verb(target_type, name)
    if verb is OperationVerb.ANY:
        return bool(verbs)
    return verb is not None and granted_verb(verb) in verbs
