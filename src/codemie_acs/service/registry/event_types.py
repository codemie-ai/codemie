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

TRIGGER_EVENT_TYPES: Final[frozenset[str]] = frozenset(
    {
        "project.created",
        "project.ended",
        "project.changed",
        "project.deleted",
        "subject.created",
        "subject.deactivated",
        "subject.activated",
        "subject.changed",
        "subject.deleted",
        "object.created",
        "object.owner_changed",
        "object.changed",
        "object.deleted",
        "grant.created",
        "grant.grade_changed",
        "grant.changed",
        "grant.revoked",
        "override.created",
        "override.revoked",
        "override.changed",
        "override.deleted",
        "mode.created",
        "mode.changed",
        "mode.deleted",
        "member.created",
        "member.changed",
        "member.deleted",
        "assignment.created",
        "assignment.changed",
        "assignment.deleted",
        "role.created",
        "role.changed",
        "role.deleted",
        "role_permission.created",
        "role_permission.changed",
        "role_permission.deleted",
        "permission.created",
        "permission.changed",
        "permission.deleted",
        "operation.created",
        "operation.changed",
        "operation.deleted",
        "type_rule.created",
        "type_rule.changed",
        "type_rule.deleted",
        "system_authority.created",
        "system_authority.changed",
        "system_authority.deleted",
    }
)

WRITE_EVENT_TYPES: Final[frozenset[str]] = frozenset(
    {
        "cutover.started",
        "share_link.invalidated",
        "agreement.difference_found",
        "sync_error.repaired",
        "trigger.repaired",
        "partition.removed",
        "database.restored",
        "override_reason.erased",
        "project_name.erased",
    }
)

EVENT_TYPES: Final[frozenset[str]] = TRIGGER_EVENT_TYPES | WRITE_EVENT_TYPES

DECISION_MADE: Final = "decision.made"
LIST_FILTERED: Final = "list.filtered"
