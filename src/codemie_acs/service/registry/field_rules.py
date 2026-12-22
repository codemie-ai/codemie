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

from collections.abc import Iterable
from typing import TYPE_CHECKING

from codemie_acs.vocabulary import FieldAccess, Verb

if TYPE_CHECKING:
    from codemie_acs.service.registry.entries import FieldProjection, OperationEntry


class FieldUpdateOperationError(ValueError):
    pass


def field_update_operation(operations: Iterable[OperationEntry], projection: FieldProjection) -> str:
    permission = projection.update_permission
    if permission is None:
        if projection.update_operation is None:
            raise FieldUpdateOperationError(f"the projection {projection.field!r} names no update operation")
        return projection.update_operation
    names = [
        entry.name
        for entry in operations
        if entry.type is projection.type and entry.verb is not None and entry.permission_code == permission
    ]
    if len(names) != 1:
        count = "no" if not names else "more than one"
        raise FieldUpdateOperationError(f"{count} object operation of the type {projection.type.value!r} carries")
    return names[0]


def field_access(projection: FieldProjection, verbs: frozenset[Verb], update_allowed: bool) -> FieldAccess:
    if projection.verb not in verbs:
        return FieldAccess.HIDDEN
    return FieldAccess.EDITABLE if update_allowed else FieldAccess.READ_ONLY
