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

from typing import Any

from codemie_acs.service.registry.entries import Registry

type Row = dict[str, Any]


def permission_rows(registry: Registry) -> list[Row]:
    return [
        {
            "code": entry.code,
            "class": entry.permission_class,
            "parent_code": entry.parent_code,
            "display_name": entry.display_name,
            "bypasses_sharing": entry.bypasses_sharing,
            "type": entry.type,
            "verb": entry.verb,
            "member_part": entry.member_part,
        }
        for entry in registry.permissions
    ]


def type_rule_rows(registry: Registry) -> list[Row]:
    return [{"type": entry.type, "use_implies_view": entry.use_implies_view} for entry in registry.type_rules]


def operation_rows(registry: Registry) -> list[Row]:
    return [
        {
            "name": entry.name,
            "type": entry.type,
            "permission_code": entry.permission_code,
            "verb": entry.verb,
            "any_permission_code": entry.any_permission_code,
        }
        for entry in registry.operations
    ]


def role_rows(registry: Registry) -> list[Row]:
    return [
        {
            "code": entry.code,
            "display_name": entry.display_name,
            "assign_permission_code": entry.assign_permission_code,
            "confined": entry.confined,
        }
        for entry in registry.roles
    ]


def role_permission_rows(registry: Registry) -> list[Row]:
    return [
        {"role_code": entry.role_code, "permission_code": entry.permission_code} for entry in registry.role_permissions
    ]
