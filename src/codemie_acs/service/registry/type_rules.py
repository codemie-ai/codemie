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

from sqlalchemy import ColumnElement, TableClause, Text, and_, func, not_

from codemie_acs.repository.legacy_tables import (
    assistants,
    conversations,
    hosted_applications,
    index_info,
    legacy_literal,
    settings,
    skills,
    workflows,
)
from codemie_acs.service.registry.entries import TypeRuleEntry
from codemie_acs.vocabulary import ObjectType, Verb

ALL_VERBS: Final = frozenset(Verb)
VIEW_AND_USE: Final = frozenset({Verb.VIEW, Verb.USE})
NON_PROJECT_CREDENTIAL_TYPES: Final = ("SCHEDULER", "WEBHOOK", "MS_TEAMS")


def _created_by(table: TableClause, key: str) -> ColumnElement[str]:
    return table.c.created_by.op("->>", return_type=Text)(legacy_literal(key))


_PROJECT_INTEGRATION = and_(
    settings.c.setting_type == legacy_literal("PROJECT"),
    not_(settings.c.credential_type.in_([legacy_literal(name) for name in NON_PROJECT_CREDENTIAL_TYPES])),
)

TYPE_RULES: Final[tuple[TypeRuleEntry, ...]] = (
    TypeRuleEntry(
        ObjectType.ASSISTANT,
        table=assistants,
        id_column=assistants.c.id,
        owner=func.coalesce(_created_by(assistants, "id"), assistants.c.creator),
        project=assistants.c.project,
        id_param="assistant_id",
        verbs=ALL_VERBS,
        non_member_keeps_view_use=True,
    ),
    TypeRuleEntry(
        ObjectType.DATA_SOURCE,
        table=index_info,
        id_column=index_info.c.id,
        owner=_created_by(index_info, "id"),
        project=index_info.c.project_name,
        id_param="index_id",
        verbs=ALL_VERBS,
    ),
    TypeRuleEntry(
        ObjectType.WORKFLOW,
        table=workflows,
        id_column=workflows.c.id,
        owner=_created_by(workflows, "user_id"),
        project=workflows.c.project,
        id_param="workflow_id",
        verbs=ALL_VERBS,
    ),
    TypeRuleEntry(
        ObjectType.INTEGRATION,
        table=settings,
        id_column=settings.c.id,
        owner=settings.c.user_id,
        project=settings.c.project_name,
        row_condition=_PROJECT_INTEGRATION,
        id_param="setting_id",
        verbs=ALL_VERBS,
    ),
    TypeRuleEntry(
        ObjectType.SKILL,
        use_implies_view=True,
        table=skills,
        id_column=skills.c.id,
        owner=_created_by(skills, "id"),
        project=skills.c.project,
        id_param="skill_id",
        verbs=ALL_VERBS,
    ),
    TypeRuleEntry(
        ObjectType.CONVERSATION,
        use_implies_view=True,
        table=conversations,
        id_column=conversations.c.id,
        owner=conversations.c.user_id,
        id_param="conversation_id",
        verbs=VIEW_AND_USE,
    ),
    TypeRuleEntry(
        ObjectType.HOSTED_APPLICATION,
        table=hosted_applications,
        id_column=hosted_applications.c.id,
        owner=_created_by(hosted_applications, "id"),
        project=hosted_applications.c.project,
        id_param="app_id",
        verbs=ALL_VERBS,
        internal_only_on_every_path=True,
        non_member_keeps_view_use=True,
        suspended_flag=hosted_applications.c.security_state == legacy_literal("suspended"),
    ),
)
