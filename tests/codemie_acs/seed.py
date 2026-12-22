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

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid5

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlmodel import Session

from codemie.configs import config
from codemie.core.models import Application, CreatedByUser
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.models.permission import ResourceType
from codemie.rest_api.models.user_management import UserDB, UserProject
from codemie.rest_api.security.user import User
from codemie.service.permission.named_grant_service import upsert_statement

ALPHA = "acs-alpha"
BETA = "acs-beta"
NAMESPACE = UUID("6f1c2a52-6a43-4c8e-9d0b-2b8f0a1e7c11")
BASE_TIME = datetime(2026, 1, 1, 12, 0, 0)
TEAMS_BOT = "TB"
CASE_GRANTEE = "C"


@dataclass(frozen=True)
class SeedUser:
    key: str
    email: str
    projects: tuple[str, ...] = ()
    admin_projects: tuple[str, ...] = ()
    is_admin: bool = False
    user_type: str = "regular"
    personal_project: str | None = None

    @property
    def id(self) -> str:
        return str(uuid5(NAMESPACE, f"user:{self.key}"))

    @property
    def username(self) -> str:
        return f"acs-{self.key.lower()}"


@dataclass(frozen=True)
class SeedAssistant:
    key: str
    shared: bool = False
    is_global: bool = False

    @property
    def id(self) -> str:
        return str(uuid5(NAMESPACE, f"assistant:{self.key}"))


USERS: tuple[SeedUser, ...] = (
    SeedUser("O", "owner@acs.test", projects=(ALPHA,)),
    SeedUser("M", "member@acs.test", projects=(ALPHA,)),
    SeedUser("PA", "project-admin@acs.test", admin_projects=(ALPHA,)),
    SeedUser("AD", "platform-admin@acs.test", is_admin=True),
    SeedUser("G", "grantee@acs.test", projects=(BETA,)),
    SeedUser("E", "external@acs.test", projects=(BETA,)),
    SeedUser("D", "deactivated@acs.test", projects=(BETA,)),
    SeedUser("R", "reactivated@acs.test", projects=(BETA,)),
    SeedUser("X", "no-grant@acs.test", projects=(BETA,)),
    SeedUser(CASE_GRANTEE, "Case.Grantee@acs.test", projects=(BETA,), personal_project="case.grantee@acs.test"),
    SeedUser(TEAMS_BOT, "teams-bot@acs.test", user_type="service_account"),
)

ASSISTANTS: tuple[SeedAssistant, ...] = (
    SeedAssistant("P"),
    SeedAssistant("S", shared=True),
    SeedAssistant("GL", is_global=True),
    SeedAssistant("W"),
    SeedAssistant("K"),
)

NAME_GRANTS: dict[str, tuple[str, ...]] = {
    "P": ("G", "E", "D", "R", CASE_GRANTEE),
    "S": ("G", "M"),
    "GL": ("G",),
}

OWNER = "O"
SHARE_LINK_ID = str(uuid5(NAMESPACE, "share-link:K"))
DANGLING_USER_ID = str(uuid5(NAMESPACE, "user:missing"))


@dataclass(frozen=True)
class Seeded:
    users: dict[str, SeedUser]
    assistants: dict[str, SeedAssistant]
    dangling_user_id: str
    missing_assistant_id: str

    def user_id(self, key: str) -> str:
        return self.users[key].id

    def assistant_id(self, key: str) -> str:
        return self.assistants[key].id

    def assistant_key(self, assistant_id: str) -> str | None:
        return next((key for key, item in self.assistants.items() if item.id == assistant_id), None)

    def personal_project(self, key: str) -> str:
        user = self.users[key]
        return user.personal_project or user.email


def _created_by(user: SeedUser) -> CreatedByUser:
    return CreatedByUser(id=user.id, username=user.username, name=user.username)


def _insert_users(session: Session) -> None:
    for user in USERS:
        session.add(
            UserDB(
                id=user.id,
                username=user.username,
                email=user.email,
                name=user.username,
                user_type=user.user_type,
                is_admin=user.is_admin,
                email_verified=True,
                date=BASE_TIME,
                update_date=BASE_TIME,
            )
        )
    session.flush()


def _insert_projects(session: Session) -> None:
    for name in (ALPHA, BETA):
        session.add(Application(id=name, name=name, project_type=Application.ProjectType.SHARED, date=BASE_TIME))
    for user in USERS:
        if user.user_type == "service_account":
            continue
        personal = user.personal_project or user.email
        session.add(
            Application(
                id=personal,
                name=personal,
                project_type=Application.ProjectType.PERSONAL,
                created_by=user.id,
                description=f"Personal Project for {user.email}",
                date=BASE_TIME,
            )
        )
        session.add(UserProject(user_id=user.id, project_name=personal, date=BASE_TIME))
        for project in user.projects:
            session.add(UserProject(user_id=user.id, project_name=project, date=BASE_TIME))
        for project in user.admin_projects:
            session.add(UserProject(user_id=user.id, project_name=project, is_project_admin=True, date=BASE_TIME))
    session.flush()


def _insert_assistants(session: Session) -> None:
    owner = next(user for user in USERS if user.key == OWNER)
    for index, item in enumerate(ASSISTANTS):
        moment = BASE_TIME + timedelta(minutes=index)
        session.add(
            Assistant(
                id=item.id,
                name=f"ACS {item.key}",
                description=f"Assistant {item.key}",
                system_prompt="You help.",
                project=ALPHA,
                creator=owner.id,
                created_by=_created_by(owner),
                shared=item.shared,
                is_global=item.is_global,
                created_date=moment,
                date=moment,
                update_date=moment,
            )
        )
    session.flush()


def _grant_by_name(session: Session) -> None:
    owner = next(user for user in USERS if user.key == OWNER)
    owner_user = _security_owner(owner)
    by_key = {user.key: user for user in USERS}
    for assistant_key, grantees in NAME_GRANTS.items():
        assistant = next(item for item in ASSISTANTS if item.key == assistant_key)
        statement = upsert_statement(
            ResourceType.ASSISTANT, assistant.id, owner_user, [by_key[key].id for key in grantees]
        )
        session.execute(statement)


def _security_owner(owner: SeedUser) -> User:
    return User(id=owner.id, username=owner.username, name=owner.username, email=owner.email)


def _grant_by_sql(session: Session) -> None:
    by_key = {user.key: user for user in USERS}
    assistants = {item.key: item for item in ASSISTANTS}
    owner = by_key[OWNER]
    created_by = _created_by(owner).model_dump_json()
    schema = config.DEFAULT_DB_SCHEMA
    session.execute(
        text(
            f"INSERT INTO {schema}.share_links (id, resource_type, resource_id, token, token_sha256, created_by, "
            "created_at) VALUES (:id, 'ASSISTANT', :resource_id, :token, :token_sha256, CAST(:created_by AS jsonb), "
            ":created_at)"
        ),
        {
            "id": SHARE_LINK_ID,
            "resource_id": assistants["K"].id,
            "token": "acs-share-link-k",
            "token_sha256": "acs-share-link-k-sha256",
            "created_by": created_by,
            "created_at": BASE_TIME,
        },
    )
    rows = [
        (assistants["W"].id, by_key["G"].id, "WRITE", "name", None),
        (assistants["K"].id, by_key["G"].id, "READ", "link", SHARE_LINK_ID),
        (assistants["P"].id, DANGLING_USER_ID, "READ", "name", None),
    ]
    for index, (resource_id, principal_id, level, source, link_id) in enumerate(rows):
        session.execute(
            text(
                f"INSERT INTO {schema}.permissions (id, date, update_date, resource_type, resource_id, "
                "principal_type, principal_id, permission_level, created_by, grant_source, source_link_id) "
                "VALUES (:id, :moment, :moment, 'ASSISTANT', :resource_id, 'USER', :principal_id, "
                f"CAST(:level AS {schema}.action), CAST(:created_by AS jsonb), :source, :link_id)"
            ),
            {
                "id": str(uuid5(NAMESPACE, f"permission:sql:{index}")),
                "moment": BASE_TIME,
                "resource_id": resource_id,
                "principal_id": principal_id,
                "level": level,
                "created_by": created_by,
                "source": source,
                "link_id": link_id,
            },
        )


def _change_grantees_after_grant(session: Session) -> None:
    by_key = {user.key: user for user in USERS}
    schema = config.DEFAULT_DB_SCHEMA
    session.execute(
        text(f"UPDATE {schema}.users SET user_type = :external WHERE id = :id"),
        {"external": config.EXTERNAL_USER_TYPE, "id": by_key["E"].id},
    )
    session.execute(text(f"UPDATE {schema}.users SET is_active = false WHERE id = :id"), {"id": by_key["D"].id})
    session.execute(text(f"UPDATE {schema}.users SET is_active = false WHERE id = :id"), {"id": by_key["R"].id})
    session.execute(text(f"UPDATE {schema}.users SET is_active = true WHERE id = :id"), {"id": by_key["R"].id})


def seed(sync_engine: Engine) -> Seeded:
    with Session(sync_engine) as session:
        _insert_users(session)
        _insert_projects(session)
        _insert_assistants(session)
        _grant_by_name(session)
        _grant_by_sql(session)
        _change_grantees_after_grant(session)
        session.commit()
    return Seeded(
        users={user.key: user for user in USERS},
        assistants={item.key: item for item in ASSISTANTS},
        dangling_user_id=DANGLING_USER_ID,
        missing_assistant_id=str(uuid5(NAMESPACE, "assistant:missing")),
    )
