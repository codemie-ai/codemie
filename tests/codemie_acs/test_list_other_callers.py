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

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from uuid import uuid5

import pytest
from sqlalchemy import ColumnElement, event, false, true
from sqlalchemy.engine import Engine
from sqlmodel import Session

from codemie.agents.tools.platform.platform_tool import GetAssistantsTool
from codemie.core.models import CreatedByUser
from codemie.rest_api.models.assistant import Assistant
from codemie.service.assistant.assistant_repository import AssistantRepository, AssistantScope
from codemie.service.assistant.list_access import default_list_access
from codemie.service.conversation_service import ConversationService
from codemie_acs.api import NO_HOOK, ListAccess
from tests.codemie_acs.login import load_user
from tests.codemie_acs.seed import ALPHA, BASE_TIME, BETA, NAMESPACE, Seeded, seed

OTHER_CREATOR = "M"
OTHER_ASSISTANT = "N"
OTHER_ASSISTANT_ID = str(uuid5(NAMESPACE, f"assistant:{OTHER_ASSISTANT}"))
PRIVATE = frozenset({"P", "S", "W", "K"})
EVERY_ASSISTANT = PRIVATE | {"GL", OTHER_ASSISTANT}

USERS_CASES: tuple[tuple[str, AssistantScope, frozenset[str]], ...] = (
    ("G", AssistantScope.VISIBLE_TO_USER, frozenset({"O"})),
    ("M", AssistantScope.VISIBLE_TO_USER, frozenset({"O", "M"})),
    ("PA", AssistantScope.VISIBLE_TO_USER, frozenset({"O"})),
    ("AD", AssistantScope.VISIBLE_TO_USER, frozenset({"O", "M"})),
    ("X", AssistantScope.VISIBLE_TO_USER, frozenset()),
    ("E", AssistantScope.VISIBLE_TO_USER, frozenset()),
    ("O", AssistantScope.CREATED_BY_USER, frozenset({"O"})),
    ("G", AssistantScope.CREATED_BY_USER, frozenset()),
    ("AD", AssistantScope.CREATED_BY_USER, frozenset()),
    ("G", AssistantScope.MARKETPLACE, frozenset({"O"})),
    ("AD", AssistantScope.MARKETPLACE, frozenset({"O"})),
    ("E", AssistantScope.MARKETPLACE, frozenset()),
    ("X", AssistantScope.ALL, frozenset({"O"})),
    ("E", AssistantScope.ALL, frozenset({"O"})),
    ("M", AssistantScope.ALL, frozenset({"O", "M"})),
    ("AD", AssistantScope.ALL, frozenset({"O", "M"})),
    ("X", AssistantScope.PROJECT_WITH_MARKETPLACE, frozenset({"O", "M"})),
    ("E", AssistantScope.PROJECT_WITH_MARKETPLACE, frozenset({"O", "M"})),
)

SEARCH_CASES: tuple[tuple[str, str, frozenset[str]], ...] = (
    ("G", "ACS", PRIVATE),
    ("G", "ACS S", frozenset({"S"})),
    ("M", "ACS", frozenset({"S", OTHER_ASSISTANT})),
    ("AD", "ACS", PRIVATE | {OTHER_ASSISTANT}),
    ("X", "ACS", frozenset()),
    ("E", "ACS", frozenset()),
)

TOOL_CASES: tuple[tuple[str, AssistantScope, str | None, frozenset[str]], ...] = (
    ("G", AssistantScope.PROJECT_WITH_MARKETPLACE, ALPHA, PRIVATE | {"GL"}),
    ("X", AssistantScope.PROJECT_WITH_MARKETPLACE, ALPHA, frozenset({"GL"})),
    ("M", AssistantScope.PROJECT_WITH_MARKETPLACE, BETA, frozenset({"GL", OTHER_ASSISTANT})),
    ("E", AssistantScope.PROJECT_WITH_MARKETPLACE, BETA, frozenset()),
    ("X", AssistantScope.VISIBLE_TO_USER, None, EVERY_ASSISTANT),
    ("X", AssistantScope.MARKETPLACE, None, EVERY_ASSISTANT),
    ("E", AssistantScope.VISIBLE_TO_USER, ALPHA, PRIVATE | {"GL"}),
)

SCOPES_WITH_ACCESS = (
    AssistantScope.VISIBLE_TO_USER,
    AssistantScope.CREATED_BY_USER,
    AssistantScope.MARKETPLACE,
    AssistantScope.PROJECT_WITH_MARKETPLACE,
    AssistantScope.ALL,
)


@pytest.fixture
def seeded(sync_engine) -> Seeded:
    seeded = seed(sync_engine)
    creator = seeded.users[OTHER_CREATOR]
    moment = BASE_TIME + timedelta(minutes=30)
    with Session(sync_engine) as session:
        session.add(
            Assistant(
                id=OTHER_ASSISTANT_ID,
                name=f"ACS {OTHER_ASSISTANT}",
                description=f"Assistant {OTHER_ASSISTANT}",
                system_prompt="You help.",
                project=BETA,
                creator=creator.id,
                created_by=CreatedByUser(id=creator.id, username=creator.username, name=creator.username),
                shared=False,
                is_global=False,
                created_date=moment,
                date=moment,
                update_date=moment,
            )
        )
        session.commit()
    return seeded


def _keys(seeded: Seeded, ids) -> set[str]:
    return {OTHER_ASSISTANT if id_ == OTHER_ASSISTANT_ID else seeded.assistant_key(id_) for id_ in ids}


class _NoAbilities:
    def user_abilities(self, rows):
        return [[] for _ in rows]

    def verbs(self, rows):
        raise AssertionError("the assistant list reads user abilities only")


def _access(
    filter_: ColumnElement[bool],
    path_term: ColumnElement[bool] | None = None,
    marketplace_limit: ColumnElement[bool] | None = None,
) -> ListAccess:
    return ListAccess(
        arms=(filter_,),
        path_term=false() if path_term is None else path_term,
        marketplace_limit=true() if marketplace_limit is None else marketplace_limit,
        verbs=None,
        operations=None,
        fields=None,
        params={},
        page_reader=_NoAbilities(),
        hook=NO_HOOK,
    )


def _filters(scope: AssistantScope, project: str | None = ALPHA) -> dict[str, str] | None:
    return {"project": project} if scope == AssistantScope.PROJECT_WITH_MARKETPLACE else None


@contextmanager
def _assistant_statements() -> Iterator[list[str]]:
    executed: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if "assistants" in statement:
            executed.append(statement)

    event.listen(Engine, "before_cursor_execute", record)
    try:
        yield executed
    finally:
        event.remove(Engine, "before_cursor_execute", record)


def test_get_users_gives_the_creators_of_today(seeded):
    by_id = {item.id: key for key, item in seeded.users.items()}

    for user, scope, creators in USERS_CASES:
        result = AssistantRepository().get_users(load_user(seeded.users[user]), scope)

        assert (len(result), {by_id[creator.id] for creator in result}) == (len(creators), creators), (user, scope)


def test_conversation_search_gives_the_assistants_of_today(seeded):
    for user, search, assistants in SEARCH_CASES:
        response = ConversationService.search_conversations(load_user(seeded.users[user]), search)

        found = [item.id for item in response.items if item.type == "assistant"]
        assert (len(found), _keys(seeded, found)) == (len(assistants), assistants), (user, search)


def test_get_assistants_tool_gives_the_assistants_of_today(seeded):
    for user, scope, project, assistants in TOOL_CASES:
        tool = GetAssistantsTool(user=load_user(seeded.users[user]))

        output = json.loads(tool.execute(scope=scope.value, project=project, minimal_response=True))

        found = _keys(seeded, [entry["id"] for entry in output["assistants"]])
        assert (output["total_count"], found) == (len(assistants), assistants), (user, scope, project)


def test_query_with_a_false_access_gives_an_empty_page(seeded):
    admin = load_user(seeded.users["AD"])

    for scope in SCOPES_WITH_ACCESS:
        result = AssistantRepository().query(admin, scope, filters=_filters(scope), access=_access(false()))

        assert (result["data"], result["pagination"]["total"]) == ([], 0), scope


@pytest.mark.parametrize(
    ("scope", "assistants"),
    [
        (AssistantScope.VISIBLE_TO_USER, PRIVATE | {OTHER_ASSISTANT}),
        (AssistantScope.CREATED_BY_USER, frozenset()),
        (AssistantScope.MARKETPLACE, frozenset({"GL"})),
        (AssistantScope.PROJECT_WITH_MARKETPLACE, PRIVATE | {"GL"}),
        (AssistantScope.ALL, EVERY_ASSISTANT),
    ],
    ids=[scope.value for scope in SCOPES_WITH_ACCESS],
)
def test_query_with_a_true_access_gives_the_whole_scope(scope, assistants, seeded):
    reader = load_user(seeded.users["X"])

    result = AssistantRepository().query(reader, scope, filters=_filters(scope), access=_access(true()))

    assert _keys(seeded, [item.id for item in result["data"]]) == assistants
    assert result["pagination"]["total"] == len(assistants)


@pytest.mark.parametrize("scope", [AssistantScope.VISIBLE_TO_USER, AssistantScope.PROJECT_WITH_MARKETPLACE])
def test_personal_project_part_is_the_path_term_of_the_access(scope, seeded):
    reader = load_user(seeded.users["X"])
    filters = {"project": seeded.personal_project("X")}
    access = _access(true(), path_term=Assistant.id.in_([seeded.assistant_id("S"), seeded.assistant_id("GL")]))

    result = AssistantRepository().query(reader, scope, filters=filters, access=access)

    expected = {"S"} if scope == AssistantScope.VISIBLE_TO_USER else {"S", "GL"}
    assert _keys(seeded, [item.id for item in result["data"]]) == expected
    assert result["pagination"]["total"] == len(expected)


@pytest.mark.parametrize("scope", [AssistantScope.VISIBLE_TO_USER, AssistantScope.PROJECT_WITH_MARKETPLACE])
def test_the_filter_of_the_access_also_bounds_the_personal_project_part(scope, seeded):
    reader = load_user(seeded.users["X"])
    filters = {"project": seeded.personal_project("X")}
    access = _access(Assistant.id == seeded.assistant_id("W"), path_term=Assistant.id == seeded.assistant_id("S"))

    result = AssistantRepository().query(reader, scope, filters=filters, access=access)

    assert result["data"] == []
    assert result["pagination"]["total"] == 0


@pytest.mark.parametrize(
    ("scope", "limit", "assistants"),
    [
        (AssistantScope.MARKETPLACE, True, frozenset()),
        (AssistantScope.MARKETPLACE, False, frozenset({"GL"})),
    ],
)
def test_marketplace_limit_for_an_external_user_follows_the_access(scope, limit, assistants, seeded):
    external = load_user(seeded.users["E"])
    access = _access(
        Assistant.is_global, marketplace_limit=default_list_access(external).marketplace_limit if limit else true()
    )

    result = AssistantRepository().query(external, scope, filters=_filters(scope, BETA), access=access)

    assert _keys(seeded, [item.id for item in result["data"]]) == assistants


@pytest.mark.parametrize("scope", SCOPES_WITH_ACCESS, ids=[scope.value for scope in SCOPES_WITH_ACCESS])
def test_query_reads_assistants_in_one_count_and_one_page_statement(scope, seeded):
    reader = load_user(seeded.users["O"])

    with _assistant_statements() as executed:
        result = AssistantRepository().query(reader, scope, filters=_filters(scope))

    assert result["pagination"]["total"] > 0
    assert len(executed) == 2
