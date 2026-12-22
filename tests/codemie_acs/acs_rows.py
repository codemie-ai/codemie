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
from datetime import UTC, datetime

from sqlalchemy import insert, update
from sqlalchemy.engine import Connection, Engine

from codemie_acs.models import acs_grant, acs_member, acs_object, acs_project, acs_subject, acs_type_rule
from codemie_acs.vocabulary import Grade, ObjectType, PrincipalKind
from tests.codemie_acs.seed import ALPHA, BETA, NAME_GRANTS, OWNER, Seeded

EXTERNAL_USERS = frozenset({"E"})
INACTIVE_USERS = frozenset({"D"})
SERVICE_ACCOUNT_TYPE = "service_account"


def write_type_rule(connection: Connection, object_type: ObjectType) -> None:
    connection.execute(insert(acs_type_rule).values(type=object_type))


def _lifetime(connection: Connection) -> int:
    return connection.execute(insert(acs_project).returning(acs_project.c.project_key)).scalar_one()


def _members(connection: Connection, project_key: int, subject_ids: Iterable[str]) -> None:
    for subject_id in subject_ids:
        connection.execute(insert(acs_member).values(project_key=project_key, subject_id=subject_id))


def _grant(
    connection: Connection,
    object_id: str,
    kind: PrincipalKind,
    principal_id: str | None = None,
    grade: Grade = Grade.VIEW_USE,
    object_type: ObjectType = ObjectType.ASSISTANT,
) -> None:
    connection.execute(
        insert(acs_grant).values(
            object_type=object_type,
            object_id=object_id,
            principal_kind=kind,
            principal_id=principal_id,
            grade=grade,
        )
    )


def _project_members(seeded: Seeded) -> dict[str, list[str]]:
    members: dict[str, list[str]] = {ALPHA: [], BETA: []}
    for key, user in seeded.users.items():
        for project in (*user.projects, *user.admin_projects):
            members[project].append(user.id)
        if user.user_type != SERVICE_ACCOUNT_TYPE:
            members[seeded.personal_project(key)] = [user.id]
    return members


def _permission_rows(seeded: Seeded) -> list[tuple[str, str]]:
    by_name = [
        (seeded.assistant_id(assistant), seeded.user_id(grantee))
        for assistant, grantees in NAME_GRANTS.items()
        for grantee in grantees
    ]
    by_sql = [
        (seeded.assistant_id("W"), seeded.user_id("G")),
        (seeded.assistant_id("K"), seeded.user_id("G")),
        (seeded.assistant_id("P"), seeded.dangling_user_id),
    ]
    return by_name + by_sql


def write_acs_rows(sync_engine: Engine, seeded: Seeded) -> dict[str, int]:
    subjects = {user.id for user in seeded.users.values()}
    owner_id = seeded.user_id(OWNER)
    with sync_engine.begin() as connection:
        for key, user in seeded.users.items():
            connection.execute(
                insert(acs_subject).values(id=user.id, active=key not in INACTIVE_USERS, external=key in EXTERNAL_USERS)
            )
        write_type_rule(connection, ObjectType.ASSISTANT)
        lifetimes: dict[str, int] = {}
        for project, member_ids in _project_members(seeded).items():
            lifetimes[project] = _lifetime(connection)
            _members(connection, lifetimes[project], member_ids)
        for item in seeded.assistants.values():
            connection.execute(
                insert(acs_object).values(
                    type=ObjectType.ASSISTANT, id=item.id, project_key=lifetimes[ALPHA], owner_id=owner_id
                )
            )
            if item.shared:
                _grant(connection, item.id, PrincipalKind.PROJECT)
            if item.is_global:
                _grant(connection, item.id, PrincipalKind.EVERYONE)
        for object_id, principal_id in _permission_rows(seeded):
            if principal_id in subjects and principal_id != owner_id:
                _grant(connection, object_id, PrincipalKind.USER, principal_id)
    return lifetimes


def end_lifetime(sync_engine: Engine, project_key: int) -> None:
    with sync_engine.begin() as connection:
        connection.execute(
            update(acs_project).where(acs_project.c.project_key == project_key).values(ended_at=datetime.now(UTC))
        )


def add_lifetime(sync_engine: Engine, subject_ids: Iterable[str]) -> int:
    with sync_engine.begin() as connection:
        project_key = _lifetime(connection)
        _members(connection, project_key, subject_ids)
    return project_key


def add_grant(
    sync_engine: Engine,
    object_id: str,
    kind: PrincipalKind,
    principal_id: str | None = None,
    grade: Grade = Grade.VIEW_USE,
    object_type: ObjectType = ObjectType.ASSISTANT,
) -> None:
    with sync_engine.begin() as connection:
        _grant(connection, object_id, kind, principal_id, grade, object_type)


def add_object(sync_engine: Engine, object_type: ObjectType, object_id: str, owner_id: str, project_key: int) -> None:
    with sync_engine.begin() as connection:
        connection.execute(
            insert(acs_object).values(type=object_type, id=object_id, project_key=project_key, owner_id=owner_id)
        )
