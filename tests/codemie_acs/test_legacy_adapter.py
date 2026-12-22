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
from sqlalchemy import text

from codemie.core.ability import Ability
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.security.user import User
from codemie_acs.legacy.adapter import LegacyAdapter, legacy_verbs
from codemie_acs.rest_api.schemas import AcsMode
from codemie_acs.service import facade
from codemie_acs.service.context import make_context
from codemie_acs.service.decision import Target, user_abilities
from codemie_acs.vocabulary import Verb
from tests.codemie_acs.login import load_user
from tests.codemie_acs.parity_cases import DETAIL_CASES
from tests.codemie_acs.seed import seed

SITE = "/v1/assistants/id/{assistant_id}"
IMPLEMENTATIONS = [("legacy", LegacyAdapter)]
LOGIN_CASES = [case for case in DETAIL_CASES if case.via_login]
BEDROCK = (
    '{"bedrock_agent_id": "a", "bedrock_agent_alias_id": "b", "bedrock_agent_name": "n", '
    '"bedrock_agent_version": "1", "bedrock_aws_settings_id": "s"}'
)


@pytest.fixture
def seeded(sync_engine):
    return seed(sync_engine)


def _login_user(seeded, key: str) -> User:
    seed_user = seeded.users[key]
    return User(
        id=seed_user.id,
        username=seed_user.username,
        name=seed_user.username,
        email=seed_user.email,
        project_names=list(seed_user.projects),
    )


def _check(user: User, assistant_id: str):
    return facade.check(
        make_context(user, "corr"), "assistant.read", Target("assistant", assistant_id), SITE, model=Assistant
    )


@pytest.mark.parametrize(("mode", "implementation"), IMPLEMENTATIONS)
@pytest.mark.parametrize("case", LOGIN_CASES, ids=[case.id for case in LOGIN_CASES])
def test_detail_case_gives_the_verdict_and_abilities_of_today(mode, implementation, case, seeded):
    user = _login_user(seeded, case.user)

    decision = _check(user, seeded.assistant_id(case.assistant))

    assert isinstance(facade.implementation(AcsMode(mode)), implementation)
    assert decision.found is True
    assert decision.allowed is case.verdict
    assert user_abilities(decision) == case.user_abilities
    assert decision.object.id == seeded.assistant_id(case.assistant)


def test_remote_entity_assistant_has_no_edit_like_today(seeded, sync_engine):
    with sync_engine.begin() as conn:
        conn.execute(
            text("UPDATE assistants SET bedrock = CAST(:b AS jsonb) WHERE id = :id"),
            {"b": BEDROCK, "id": seeded.assistant_id("P")},
        )
    owner = load_user(seeded.users["O"])

    decision = _check(owner, seeded.assistant_id("P"))

    today = [action.value for action in Ability(owner).list(Assistant.find_by_id(seeded.assistant_id("P")))]
    assert Verb.EDIT not in decision.verbs
    assert decision.allowed is True
    assert user_abilities(decision) == today
    assert "write" not in today


def test_adapter_looks_up_once_through_the_given_model(seeded):
    looked_up: list[str] = []

    class RecordingModel:
        find_by_id = staticmethod(lambda object_id: looked_up.append(object_id) or Assistant.find_by_id(object_id))
        lookup_select = Assistant.lookup_select
        lookup_row = Assistant.lookup_row

    context = make_context(load_user(seeded.users["O"]), "corr")
    target = Target("assistant", seeded.assistant_id("P"))

    decision = LegacyAdapter().check_object(context, "assistant.read", target, RecordingModel)

    assert looked_up == [seeded.assistant_id("P")]
    assert decision.object.id == seeded.assistant_id("P")


def test_legacy_verbs_map_today_s_actions(seeded):
    assistant = Assistant.find_by_id(seeded.assistant_id("P"))

    owner_verbs = legacy_verbs(load_user(seeded.users["O"]), assistant)
    grantee_verbs = legacy_verbs(load_user(seeded.users["G"]), assistant)
    stranger_verbs = legacy_verbs(load_user(seeded.users["X"]), assistant)

    assert owner_verbs == frozenset(Verb)
    assert grantee_verbs == frozenset({Verb.VIEW, Verb.USE})
    assert stranger_verbs == frozenset()
