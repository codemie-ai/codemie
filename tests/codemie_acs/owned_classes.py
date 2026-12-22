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

from dataclasses import replace
from typing import Any, Final
from uuid import uuid4

import pytest
from sqlalchemy import Text, column, table
from sqlalchemy.dialects.postgresql import JSONB

from codemie.clients.postgres import get_session
from codemie.core.models import CreatedByUser
from codemie.rest_api.models.guardrail import Guardrail
from codemie.rest_api.models.settings import CredentialTypes, Settings, SettingType
from codemie.rest_api.models.usage.assistant_user_mapping import AssistantUserMapping
from codemie_acs.repository.legacy_tables import legacy_literal, settings
from codemie_acs.service import registry
from codemie_acs.service.registry.entries import GovernedHost, OwnedClassEntry, ProjectHost, Registry
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.vocabulary import ObjectType

GOVERNED_HOST_OPERATION: Final = "mapping.manage"
PROJECT_HOST_OPERATION: Final = "guardrail.manage"
HOST_LESS_OPERATION: Final = "personal-integration.delete"
HOST_LESS_OPERATION_WITH_NO_ANY: Final = "personal-integration.read"

guardrails = table(
    "guardrails",
    column("id", Text),
    column("created_by", JSONB),
    column("project_name", Text),
)
assistant_user_mapping = table(
    "assistant_user_mapping",
    column("id", Text),
    column("assistant_id", Text),
    column("user_id", Text),
)

GOVERNED_HOST_CLASS: Final = OwnedClassEntry(
    table=assistant_user_mapping,
    id_column=assistant_user_mapping.c.id,
    owner=assistant_user_mapping.c.user_id,
    operations=(GOVERNED_HOST_OPERATION,),
    host=GovernedHost(ObjectType.ASSISTANT, assistant_user_mapping.c.assistant_id),
)
PROJECT_HOST_CLASS: Final = OwnedClassEntry(
    table=guardrails,
    id_column=guardrails.c.id,
    owner=guardrails.c.created_by.op("->>", return_type=Text)(legacy_literal("id")),
    operations=("guardrail.read", PROJECT_HOST_OPERATION),
    host=ProjectHost(guardrails.c.project_name),
)
HOST_LESS_CLASS: Final = OwnedClassEntry(
    table=settings,
    id_column=settings.c.id,
    owner=settings.c.user_id,
    operations=(
        HOST_LESS_OPERATION_WITH_NO_ANY,
        "personal-integration.use",
        "personal-integration.update",
        HOST_LESS_OPERATION,
    ),
)
OWNED_REGISTRY: Final[Registry] = replace(
    SHIPPED_REGISTRY, owned_classes=(GOVERNED_HOST_CLASS, PROJECT_HOST_CLASS, HOST_LESS_CLASS)
)


def declare_owned_classes(monkeypatch: pytest.MonkeyPatch, owned_registry: Registry = OWNED_REGISTRY) -> None:
    monkeypatch.setattr(registry, "SHIPPED_REGISTRY", owned_registry)


class GovernedHostRecord:
    __table__ = assistant_user_mapping


class ProjectHostRecord:
    __table__ = guardrails


class HostLessRecord:
    __table__ = settings


def _saved(instance: Any) -> str:
    with get_session() as session:
        session.add(instance)
        session.commit()
        return instance.id


def save_governed_host_record(owner_id: str, assistant_id: str) -> str:
    return _saved(AssistantUserMapping(id=str(uuid4()), assistant_id=assistant_id, user_id=owner_id))


def save_project_host_record(owner_id: str, project_name: str) -> str:
    return _saved(
        Guardrail(
            id=str(uuid4()),
            project_name=project_name,
            created_by=CreatedByUser(id=owner_id, username="owner", name="Owner"),
        )
    )


def save_host_less_record(owner_id: str) -> str:
    return _saved(
        Settings(
            id=str(uuid4()),
            user_id=owner_id,
            project_name="personal",
            alias="personal integration",
            credential_type=CredentialTypes.JIRA,
            setting_type=SettingType.USER,
        )
    )
