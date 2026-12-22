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

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from codemie.clients.postgres import get_session
from codemie.core.models import CreatedByUser, UserEntity
from codemie.core.workflow_models.workflow_config import WorkflowConfig
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.models.hosted_application import HostedApplications
from codemie.rest_api.models.index import IndexInfo
from codemie.rest_api.models.settings import CredentialTypes, Settings, SettingType
from codemie.rest_api.models.skill import Skill

OWNER_ID = "legacy-owner"
PROJECT = "legacy-project"


def _save(model_class: type, values: dict[str, Any]):
    with get_session() as session:
        instance = model_class(**values)
        session.add(instance)
        session.commit()
        session.refresh(instance)
        session.expunge(instance)
    return instance


def save_assistant(**overrides: Any) -> Assistant:
    values = {
        "id": str(uuid4()),
        "name": "legacy assistant",
        "description": "d",
        "system_prompt": "p",
        "project": PROJECT,
        "created_by": CreatedByUser(id=OWNER_ID, username="owner", name="Owner"),
    }
    return _save(Assistant, {**values, **overrides})


def save_index(**overrides: Any) -> IndexInfo:
    values = {
        "id": str(uuid4()),
        "repo_name": "legacy-index",
        "index_type": "code",
        "project_name": PROJECT,
        "created_by": CreatedByUser(id=OWNER_ID, username="owner", name="Owner"),
    }
    return _save(IndexInfo, {**values, **overrides})


def save_workflow(**overrides: Any) -> WorkflowConfig:
    values = {
        "id": str(uuid4()),
        "name": "legacy workflow",
        "description": "d",
        "project": PROJECT,
        "created_by": UserEntity(user_id=OWNER_ID, username="owner", name="Owner"),
    }
    return _save(WorkflowConfig, {**values, **overrides})


def save_setting(**overrides: Any) -> Settings:
    values = {
        "id": str(uuid4()),
        "user_id": OWNER_ID,
        "project_name": PROJECT,
        "alias": "legacy setting",
        "credential_type": CredentialTypes.JIRA,
        "setting_type": SettingType.PROJECT,
    }
    return _save(Settings, {**values, **overrides})


def save_skill(**overrides: Any) -> Skill:
    values = {
        "id": str(uuid4()),
        "name": "legacy skill",
        "description": "d",
        "content": "c",
        "project": PROJECT,
        "created_by": CreatedByUser(id=OWNER_ID, username="owner", name="Owner"),
    }
    return _save(Skill, {**values, **overrides})


def save_conversation(**overrides: Any) -> Conversation:
    values = {
        "id": str(uuid4()),
        "conversation_id": str(uuid4()),
        "user_id": OWNER_ID,
    }
    return _save(Conversation, {**values, **overrides})


def save_hosted_application(**overrides: Any) -> HostedApplications:
    now = datetime.now(UTC)
    values = {
        "id": uuid4(),
        "name": "legacy hosted application",
        "description": "d",
        "project": PROJECT,
        "created_by": CreatedByUser(id=OWNER_ID, username="owner", name="Owner"),
        "created_at": now,
        "updated_at": now,
    }
    return _save(HostedApplications, {**values, **overrides})
