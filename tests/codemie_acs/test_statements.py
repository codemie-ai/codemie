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

from codemie.rest_api.models.assistant import Assistant
from codemie_acs.repository import relation
from codemie_acs.repository.relation import TypeFacts
from codemie_acs.service import statements
from codemie_acs.vocabulary import ObjectType
from tests.codemie_acs.system_labels import TEST_LABEL
from tests.codemie_acs.statement_texts import statement_texts

SYSTEM_AUTHORITY_TABLE = "acs_system_authority"


def test_the_type_facts_follow_the_registration_of_each_type():
    facts = {target_type: statements.type_facts(target_type) for target_type in ObjectType}

    assert all(isinstance(fact, TypeFacts) for fact in facts.values())
    assert {target_type for target_type, fact in facts.items() if fact.type is not target_type} == set()
    assert {target_type for target_type, fact in facts.items() if not fact.has_project} == {ObjectType.CONVERSATION}
    assert {target_type for target_type, fact in facts.items() if fact.use_implies_view} == {
        ObjectType.SKILL,
        ObjectType.CONVERSATION,
    }


def test_the_list_pieces_read_no_system_authority_row():
    id_column = Assistant.__table__.c.id
    pieces = statements.list_statement(ObjectType.ASSISTANT, "assistant.list", id_column)
    texts = [relation.arm_text(arm, id_column) for arm in (*pieces.arms, pieces.named_user)]

    assert [SYSTEM_AUTHORITY_TABLE in text for text in texts] == [False] * len(texts)


def test_no_statement_text_holds_a_system_label_literal():
    texts = statement_texts()

    assert [key for key, text in texts.items() if TEST_LABEL in text or "registry-sync" in text] == []
