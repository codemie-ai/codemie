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
from uuid import uuid4

from sqlalchemy import ColumnElement, and_, delete, insert, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Connection, Engine

from codemie.clients.postgres import get_session
from codemie.core.models import Application
from codemie.rest_api.models.assistant import Assistant
from codemie_acs.models import (
    acs_assignment,
    acs_grant,
    acs_member,
    acs_object,
    acs_operation,
    acs_override,
    acs_override_reason,
    acs_permission,
    acs_project,
    acs_project_name,
    acs_role,
    acs_role_permission,
    acs_subject,
    acs_type_rule,
)
from codemie_acs.vocabulary import (
    Grade,
    ObjectType,
    OperationVerb,
    OverrideEffect,
    PermissionClass,
    PrincipalKind,
    RolePermissionSource,
)
from codemie_acs.service.registry.roles import ADMIN, BASELINE, DEFAULT_MEMBER, PROJECT_ADMIN
from tests.codemie_acs.conftest import seed_shipped_registry
from tests.codemie_acs.seed import ALPHA, BETA, NAME_GRANTS, OWNER, Seeded

EXTERNAL_USERS = frozenset({"E"})
INACTIVE_USERS = frozenset({"D"})
SERVICE_ACCOUNT_TYPE = "service_account"
GRANTOR = "grantor"
ASSISTANT_ID = "shared-assistant"
SERVERS = [{"name": "first", "enabled": True, "use_custom_config": False, "mcp_config_id": None, "command": "npx"}]
GRANTED_AT = datetime(2026, 1, 1, tzinfo=UTC)
RETIRED_AT = datetime(2026, 2, 1, tzinfo=UTC)


def save_assistant(project: str) -> None:
    with get_session() as session:
        session.add(Application(id=project, name=project, display_name=project))
        session.add(
            Assistant(
                id=ASSISTANT_ID,
                name="shared-assistant",
                description="d",
                system_prompt="p",
                project=project,
                mcp_servers=SERVERS,
            )
        )
        session.commit()


def write_type_rule(connection: Connection, object_type: ObjectType) -> None:
    connection.execute(postgresql.insert(acs_type_rule).values(type=object_type).on_conflict_do_nothing())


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


def add_subject(sync_engine: Engine, subject_id: str, *, active: bool = True, external: bool = False) -> None:
    with sync_engine.begin() as connection:
        connection.execute(insert(acs_subject).values(id=subject_id, active=active, external=external))


def add_member(sync_engine: Engine, project_key: int, subject_id: str) -> None:
    with sync_engine.begin() as connection:
        _members(connection, project_key, (subject_id,))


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


def add_object(
    sync_engine: Engine, object_type: ObjectType, object_id: str, owner_id: str, project_key: int | None
) -> None:
    with sync_engine.begin() as connection:
        connection.execute(
            insert(acs_object).values(type=object_type, id=object_id, project_key=project_key, owner_id=owner_id)
        )


def add_permission(
    sync_engine: Engine,
    code: str,
    permission_class: PermissionClass,
    *,
    retired: bool = False,
    member_part: bool = False,
) -> None:
    with sync_engine.begin() as connection:
        connection.execute(
            insert(acs_permission).values(
                {
                    acs_permission.c.code: code,
                    acs_permission.c["class"]: permission_class,
                    acs_permission.c.display_name: code,
                    acs_permission.c.retired_at: RETIRED_AT if retired else None,
                    acs_permission.c.member_part: member_part,
                }
            )
        )


def add_role(sync_engine: Engine, code: str, parts: Iterable[tuple[str, RolePermissionSource]]) -> None:
    with sync_engine.begin() as connection:
        connection.execute(insert(acs_role).values(code=code, display_name=code))
        for permission_code, source in parts:
            connection.execute(
                insert(acs_role_permission).values(role_code=code, permission_code=permission_code, source=source)
            )


def assign_permissions(
    sync_engine: Engine, subject_id: str, codes: Iterable[str], project_key: int | None = None
) -> str:
    role_code = f"holder-{uuid4()}"
    add_role(sync_engine, role_code, [(code, RolePermissionSource.REGISTRY) for code in codes])
    return add_assignment(sync_engine, subject_id, role_code, project_key)


def _the_operation(name: str, object_type: ObjectType | None) -> ColumnElement[bool]:
    of_type = acs_operation.c.type.is_(None) if object_type is None else acs_operation.c.type == object_type
    return and_(acs_operation.c.name == name, of_type)


def set_operation(
    sync_engine: Engine,
    name: str,
    object_type: ObjectType | None,
    *,
    permission_code: str | None = None,
    verb: OperationVerb | None = None,
) -> None:
    values = {
        column: value
        for column, value in ((acs_operation.c.permission_code, permission_code), (acs_operation.c.verb, verb))
        if value is not None
    }
    with sync_engine.begin() as connection:
        connection.execute(update(acs_operation).where(_the_operation(name, object_type)).values(values))


def delete_operation(sync_engine: Engine, name: str, object_type: ObjectType | None) -> None:
    with sync_engine.begin() as connection:
        connection.execute(delete(acs_operation).where(_the_operation(name, object_type)))


def set_permission_class(sync_engine: Engine, code: str, permission_class: PermissionClass) -> None:
    with sync_engine.begin() as connection:
        connection.execute(
            update(acs_permission)
            .where(acs_permission.c.code == code)
            .values({acs_permission.c["class"]: permission_class})
        )


def add_assignment(sync_engine: Engine, subject_id: str, role_code: str, project_key: int | None = None) -> str:
    with sync_engine.begin() as connection:
        return connection.execute(
            insert(acs_assignment)
            .values(
                subject_id=subject_id,
                role_code=role_code,
                project_key=project_key,
                grantor_id=GRANTOR,
                granted_at=GRANTED_AT,
            )
            .returning(acs_assignment.c.id)
        ).scalar_one()


def override_reason_id(override_id: str) -> str:
    return f"{override_id}-reason"


def add_override(
    sync_engine: Engine,
    subject_id: str,
    code: str,
    effect: OverrideEffect,
    *,
    expires_at: datetime | None = None,
    revoked_at: datetime | None = None,
) -> str:
    override_id = str(uuid4())
    with sync_engine.begin() as connection:
        reason_id = connection.execute(
            insert(acs_override_reason)
            .values(id=override_reason_id(override_id), reason=f"reason of {code}")
            .returning(acs_override_reason.c.id)
        ).scalar_one()
        connection.execute(
            insert(acs_override).values(
                id=override_id,
                subject_id=subject_id,
                permission_code=code,
                effect=effect,
                expires_at=expires_at,
                revoked_at=revoked_at,
                reason_id=reason_id,
                grantor_id=GRANTOR,
                granted_at=GRANTED_AT,
            )
        )
    return override_id


def add_project_name(sync_engine: Engine, project_key: int, name: str) -> None:
    with sync_engine.begin() as connection:
        connection.execute(insert(acs_project_name).values(project_key=project_key, name=name))


def write_member_assignments(sync_engine: Engine, seeded: Seeded) -> None:
    seed_shipped_registry()
    for key, user in seeded.users.items():
        if key in INACTIVE_USERS:
            continue
        for role_code in (BASELINE, DEFAULT_MEMBER):
            add_assignment(sync_engine, user.id, role_code)


def write_admin_assignments(sync_engine: Engine, seeded: Seeded, alpha_key: int) -> None:
    seed_shipped_registry()
    add_assignment(sync_engine, seeded.user_id("AD"), ADMIN)
    add_assignment(sync_engine, seeded.user_id("PA"), PROJECT_ADMIN, alpha_key)
