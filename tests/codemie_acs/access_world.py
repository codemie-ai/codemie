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

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from itertools import product
from random import Random
from typing import Any

from sqlalchemy import insert, update
from sqlalchemy.engine import Connection

from codemie_acs.models import (
    acs_assignment,
    acs_grant,
    acs_member,
    acs_object,
    acs_operation,
    acs_override,
    acs_override_reason,
    acs_project,
    acs_project_name,
    acs_role,
    acs_role_permission,
    acs_subject,
)
from codemie_acs.service.registry import list_operation, object_operation_names
from codemie_acs.service.registry.entries import OperationKey
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.vocabulary import (
    Grade,
    ObjectType,
    OverrideEffect,
    PermissionClass,
    PrincipalKind,
    RolePermissionSource,
)
from tests.codemie_acs.access_rule import (
    PERMISSIONS,
    Assignment,
    GovernedObject,
    Grant,
    Operation,
    Override,
    Project,
    Subject,
    World,
)

NOW = datetime(2026, 6, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
GRANTOR = "grantor"
TYPES = (ObjectType.ASSISTANT, ObjectType.SKILL, ObjectType.WORKFLOW, ObjectType.CONVERSATION)
SUBJECTS = {
    "first": Subject(),
    "second": Subject(),
    "third": Subject(),
    "external": Subject(external=True),
    "inactive": Subject(active=False),
}
PROJECTS = {
    1: Project("alpha"),
    2: Project("beta"),
    3: Project("gamma", live=False),
    4: Project("gamma"),
}
ALL_CODES = list(PERMISSIONS)
OBJECT_CODES = [
    code
    for code, entry in PERMISSIONS.items()
    if entry.permission_class is PermissionClass.OBJECT or entry.type in TYPES
]


def _some[T](random: Random, items: list[T], chance: float) -> list[T]:
    return [item for item in items if random.random() < chance]


def _overrides(random: Random) -> Iterator[Override]:
    for subject in SUBJECTS:
        for code in random.sample(OBJECT_CODES, 30) + random.sample(ALL_CODES, 10):
            effect = random.choice(list(OverrideEffect))
            expires_at = random.choice([None, NOW - HOUR, NOW, NOW + HOUR])
            yield Override(subject, code, effect, expires_at, random.choice([None, None, NOW - HOUR]))


def _grants(random: Random, kinds: list[PrincipalKind]) -> Iterator[Grant]:
    for kind in random.choices(kinds, k=random.randint(0, 3)):
        user = random.choice(list(SUBJECTS)) if kind is PrincipalKind.USER else None
        yield Grant(kind, user, random.choice(list(Grade)))


def _objects(random: Random) -> Iterator[GovernedObject]:
    for target_type, number in product(TYPES, range(8)):
        project, kinds = random.choice(list(PROJECTS)), list(PrincipalKind)
        if target_type is ObjectType.CONVERSATION:
            project, kinds = None, [PrincipalKind.USER, PrincipalKind.EVERYONE]
        owner = random.choice([*SUBJECTS, GRANTOR])
        yield GovernedObject(target_type, f"object-{number}", project, owner, tuple(_grants(random, kinds)))


def _operations(random: Random) -> dict[OperationKey, Operation]:
    operations = {entry.key: Operation(entry.permission_code, entry.verb) for entry in SHIPPED_REGISTRY.operations}
    for target_type in TYPES:
        names = [name for name in object_operation_names(target_type) if name != list_operation(target_type)]
        for name in random.sample(names, 5):
            key = OperationKey(name, target_type)
            operations[key] = Operation(random.choice(ALL_CODES), operations[key].verb)
    return operations


def random_world(random: Random) -> World:
    roles = {
        f"role-{number}": frozenset(_some(random, OBJECT_CODES, 0.5) + _some(random, ALL_CODES, 0.3))
        for number in range(4)
    }
    assigned = _some(random, list(product(SUBJECTS, roles)), 0.4)
    return World(
        now=NOW,
        subjects=SUBJECTS,
        projects=PROJECTS,
        members=frozenset(_some(random, list(product(SUBJECTS, PROJECTS)), 0.4)),
        roles=roles,
        assignments=tuple(Assignment(*pair, random.choice([None, *PROJECTS])) for pair in assigned),
        overrides=tuple(_overrides(random)),
        objects=tuple(_objects(random)),
        operations=_operations(random),
    )


def write_world(connection: Connection, world: World) -> None:
    given = {"grantor_id": GRANTOR, "granted_at": NOW}
    grants = [(item, grant) for item in world.objects for grant in item.grants]
    overrides = [{"reason_id": f"reason-{number}", **item._asdict()} for number, item in enumerate(world.overrides)]
    role_permissions = [(role, code) for role, codes in world.roles.items() for code in codes]
    rows: list[tuple[Any, list[dict[str, Any]]]] = [
        (acs_subject, [{"id": id_, **item._asdict()} for id_, item in world.subjects.items()]),
        (acs_project_name, [{"project_key": key, "name": item.name} for key, item in world.projects.items()]),
        (acs_member, [{"subject_id": subject, "project_key": key} for subject, key in world.members]),
        (acs_role, [{"code": code, "display_name": code} for code in world.roles]),
        (
            acs_role_permission,
            [
                {"role_code": role, "permission_code": code, "source": RolePermissionSource.REGISTRY}
                for role, code in role_permissions
            ],
        ),
        (
            acs_assignment,
            [
                {"subject_id": item.subject, "role_code": item.role, "project_key": item.project, **given}
                for item in world.assignments
            ],
        ),
        (acs_override_reason, [{"id": item["reason_id"], "reason": "random"} for item in overrides]),
        (
            acs_override,
            [
                {"subject_id": item.pop("subject"), "permission_code": item.pop("permission"), **item, **given}
                for item in overrides
            ],
        ),
        (
            acs_object,
            [
                {"type": item.type, "id": item.id, "project_key": item.project, "owner_id": item.owner}
                for item in world.objects
            ],
        ),
        (
            acs_grant,
            [
                {
                    "object_type": item.type,
                    "object_id": item.id,
                    "principal_kind": grant.kind,
                    "principal_id": grant.user,
                    "grade": grant.grade,
                }
                for item, grant in grants
            ],
        ),
    ]
    for project in world.projects.values():
        connection.execute(insert(acs_project).values(ended_at=None if project.live else NOW))
    for table, values in rows:
        connection.execute(insert(table), values)
    for key, operation in world.operations.items():
        connection.execute(
            update(acs_operation)
            .where(
                acs_operation.c.name == key.name,
                acs_operation.c.type == key.type,
                acs_operation.c.permission_code != operation.permission,
            )
            .values(permission_code=operation.permission)
        )
