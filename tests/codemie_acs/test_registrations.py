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

import pytest
from sqlalchemy import ColumnElement
from sqlalchemy.dialects import postgresql

from codemie.core.workflow_models.workflow_config import WorkflowConfig
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.models.hosted_application import HostedApplications
from codemie.rest_api.models.index import IndexInfo
from codemie.rest_api.models.settings import Settings
from codemie.rest_api.models.skill import Skill
from codemie_acs.service.registry import registration_for
from codemie_acs.service.registry.entries import TypeRuleEntry
from codemie_acs.service.registry.type_rules import TYPE_RULES
from codemie_acs.vocabulary import ObjectType, Verb

RULES = {entry.type: entry for entry in TYPE_RULES}
ALL_VERBS = frozenset({Verb.VIEW, Verb.USE, Verb.EDIT, Verb.MANAGE})
EXPECTED = {
    ObjectType.ASSISTANT: ("assistant_id", "assistants"),
    ObjectType.DATA_SOURCE: ("index_id", "index_info"),
    ObjectType.WORKFLOW: ("workflow_id", "workflows"),
    ObjectType.INTEGRATION: ("setting_id", "settings"),
    ObjectType.SKILL: ("skill_id", "skills"),
    ObjectType.CONVERSATION: ("conversation_id", "conversations"),
    ObjectType.HOSTED_APPLICATION: ("app_id", "hosted_applications"),
}
MODELS = {
    ObjectType.ASSISTANT: Assistant,
    ObjectType.DATA_SOURCE: IndexInfo,
    ObjectType.WORKFLOW: WorkflowConfig,
    ObjectType.INTEGRATION: Settings,
    ObjectType.SKILL: Skill,
    ObjectType.CONVERSATION: Conversation,
    ObjectType.HOSTED_APPLICATION: HostedApplications,
}
RULE_VALUES = {
    ObjectType.ASSISTANT: (False, True, False),
    ObjectType.DATA_SOURCE: (False, False, False),
    ObjectType.WORKFLOW: (False, False, False),
    ObjectType.INTEGRATION: (False, False, False),
    ObjectType.SKILL: (False, False, False),
    ObjectType.CONVERSATION: (False, False, False),
    ObjectType.HOSTED_APPLICATION: (True, True, True),
}


def _expressions(entry: TypeRuleEntry) -> list[ColumnElement]:
    parts = (entry.id_column, entry.owner, entry.project, entry.row_condition, entry.suspended_flag)
    return [part for part in parts if part is not None]


@pytest.mark.parametrize("object_type", list(EXPECTED))
def test_id_parameter_and_table_of_each_type(object_type):
    id_param, table_name = EXPECTED[object_type]
    entry = RULES[object_type]

    assert entry.id_param == id_param
    assert entry.table.name == table_name
    assert entry.id_column.table is entry.table
    assert entry.id_column.name == "id"


def test_conversation_has_view_and_use_only():
    assert RULES[ObjectType.CONVERSATION].verbs == frozenset({Verb.VIEW, Verb.USE})


@pytest.mark.parametrize("object_type", [t for t in EXPECTED if t is not ObjectType.CONVERSATION])
def test_the_other_types_have_all_four_verbs(object_type):
    assert RULES[object_type].verbs == ALL_VERBS


@pytest.mark.parametrize("object_type", list(EXPECTED))
def test_expressions_compile_with_no_bind_parameter(object_type):
    for expression in _expressions(RULES[object_type]):
        assert expression.compile(dialect=postgresql.dialect()).params == {}


@pytest.mark.parametrize("object_type", list(EXPECTED))
def test_the_model_of_a_type_finds_its_registration_and_keys_its_rows_by_its_id_column(object_type):
    model = MODELS[object_type]

    assert registration_for(model) is RULES[object_type]
    assert [column.name for column in model.__table__.primary_key] == [RULES[object_type].id_column.name]


def test_each_registration_has_its_rule_values():
    values = {
        object_type: (
            entry.internal_only_on_every_path,
            entry.non_member_keeps_view_use,
            entry.suspended_flag is not None,
        )
        for object_type, entry in RULES.items()
    }

    assert values == RULE_VALUES
