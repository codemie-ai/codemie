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

import dataclasses
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import uuid5

import pytest
from fastapi.encoders import jsonable_encoder
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlmodel import Session

from codemie.core.ability import Action
from codemie.core.models import CreatedByUser
from codemie.rest_api.main import app
from codemie.rest_api.models.assistant import Assistant, AssistantSortBy
from codemie.rest_api.models.index import SortOrder
from codemie.rest_api.security.user import User
from codemie.service.assistant.assistant_repository import AssistantRepository, AssistantScope
from codemie_acs.api import ListAccess
from codemie_acs.rest_api.schemas import AcsMode
from codemie_acs.service.decision import PAGE_ALIAS, ROW_ATTRIBUTE
from codemie_acs.testing import acs_seam, seam_list_access
from tests.codemie.rest_api.models.mcp_rows_pg_support import Statements, entry
from tests.codemie_acs.login import as_user, load_user
from tests.codemie_acs.seed import ALPHA, BASE_TIME, NAMESPACE, OWNER, Seeded, seed

MODES = (AcsMode.ACTIVATING,)
ALL_VERBS = ["VIEW", "USE", "EDIT", "MANAGE"]
ALL_VERBS_SQL = "CAST(ARRAY['VIEW', 'USE', 'EDIT', 'MANAGE'] AS TEXT[])"
POSITION = "page_position"
ROW_NUMBER = "row_number() OVER (ORDER BY "
MCP_ROWS = "FROM assistant_mcp_servers"
EVERY_ACTION = [Action.READ, Action.WRITE, Action.DELETE]
LIST_SITE = "/v1/assistants"
READER = "X"
SEARCH = {"search": "zeta"}


@dataclass(frozen=True)
class Extra:
    key: str
    name: str
    description: str
    is_global: bool
    users: int
    likes: int
    mcp_servers: tuple[dict, ...] = ()

    @property
    def id(self) -> str:
        return str(uuid5(NAMESPACE, f"assistant:{self.key}"))


EXTRAS: tuple[Extra, ...] = (
    Extra("Z1", "Zeta bravo", "Plain", True, 5, 1),
    Extra("Z2", "Zeta alpha", "Plain", True, 9, 7),
    Extra("Z3", "Omega", "About zeta", True, 2, 3),
    Extra("Z4", "Zeta delta", "Plain", False, 7, 0, (entry("bare", None, command="npx", arguments="srv"),)),
    Extra("Z5", "Sigma", "With zeta inside", False, 3, 9),
    Extra("Z6", "Zeta charlie", "Plain", False, 1, 2),
)
EXTRA_KEYS = {item.id: item.key for item in EXTRAS}


@dataclass(frozen=True)
class OrderCase:
    name: str
    scope: AssistantScope
    expected: tuple[str, ...]
    filters: dict[str, str] | None = None
    sort_by: AssistantSortBy | None = None
    sort_order: SortOrder = SortOrder.DESC
    group_by_is_global: bool = True
    page: int = 0
    per_page: int = 100

    @property
    def arguments(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "filters": self.filters,
            "sort_by": self.sort_by,
            "sort_order": self.sort_order,
            "group_by_is_global": self.group_by_is_global,
            "page": self.page,
            "per_page": self.per_page,
        }


ORDER_CASES: tuple[OrderCase, ...] = (
    OrderCase(
        "search-sort-by-name",
        AssistantScope.MARKETPLACE,
        ("Z2", "Z1", "Z3"),
        filters=SEARCH,
        sort_by=AssistantSortBy.NAME,
        sort_order=SortOrder.ASC,
    ),
    OrderCase("search-no-sort", AssistantScope.VISIBLE_TO_USER, ("Z6", "Z4", "Z5"), filters=SEARCH),
    OrderCase("metric-sort", AssistantScope.MARKETPLACE, ("Z2", "Z1", "Z3", "GL"), sort_by=AssistantSortBy.USAGE),
    OrderCase(
        "metric-sort-over-search",
        AssistantScope.MARKETPLACE,
        ("Z1", "Z3", "Z2"),
        filters=SEARCH,
        sort_by=AssistantSortBy.LIKES,
        sort_order=SortOrder.ASC,
    ),
    OrderCase(
        "group-by-is-global-with-metric",
        AssistantScope.PROJECT_WITH_MARKETPLACE,
        ("Z4", "Z5", "Z6", "K", "W", "S", "P", "Z2", "Z1", "Z3", "GL"),
        filters={"project": ALPHA},
        sort_by=AssistantSortBy.USAGE,
    ),
    OrderCase(
        "no-group-by-is-global-with-metric",
        AssistantScope.PROJECT_WITH_MARKETPLACE,
        ("Z2", "Z4", "Z1", "Z5", "Z3", "Z6", "K", "W", "GL", "S", "P"),
        filters={"project": ALPHA},
        sort_by=AssistantSortBy.USAGE,
        group_by_is_global=False,
    ),
    OrderCase(
        "group-by-is-global-default-order",
        AssistantScope.PROJECT_WITH_MARKETPLACE,
        ("Z6", "Z5", "Z4", "K", "W", "S", "P", "Z2", "Z1", "Z3", "GL"),
        filters={"project": ALPHA},
    ),
    OrderCase("page-2", AssistantScope.VISIBLE_TO_USER, ("K", "W", "S"), page=1, per_page=3),
    OrderCase(
        "page-2-of-a-metric-sort",
        AssistantScope.MARKETPLACE,
        ("Z3", "GL"),
        sort_by=AssistantSortBy.USAGE,
        page=1,
        per_page=2,
    ),
)


@pytest.fixture
def seeded(sync_engine) -> Seeded:
    seeded = seed(sync_engine)
    creator = seeded.users[OWNER]
    with Session(sync_engine) as session:
        for index, item in enumerate(EXTRAS):
            moment = BASE_TIME + timedelta(minutes=10 + index)
            session.add(
                Assistant(
                    id=item.id,
                    name=item.name,
                    description=item.description,
                    system_prompt="You help.",
                    project=ALPHA,
                    creator=creator.id,
                    created_by=CreatedByUser(id=creator.id, username=creator.username, name=creator.username),
                    shared=False,
                    is_global=item.is_global,
                    unique_users_count=item.users,
                    unique_likes_count=item.likes,
                    mcp_servers=list(item.mcp_servers),
                    created_date=moment,
                    date=moment,
                    update_date=moment,
                )
            )
        session.commit()
    return seeded


@pytest.fixture
def client():
    return TestClient(app)


def _seam_access(user: User, mode: AcsMode, verbs: list[str] | None = None) -> ListAccess:
    with acs_seam(mode=mode, verbs=verbs):
        access = seam_list_access(user, Assistant, "assistant.list")
    assert access.verbs is not None
    return access


def _keys(seeded: Seeded, rows) -> tuple[str, ...]:
    return tuple(EXTRA_KEYS.get(row.id) or seeded.assistant_key(row.id) for row in rows)


@contextmanager
def _assistant_statements() -> Iterator[list[str]]:
    executed: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if "assistants" in statement:
            executed.append(" ".join(statement.split()))

    event.listen(Engine, "before_cursor_execute", record)
    try:
        yield executed
    finally:
        event.remove(Engine, "before_cursor_execute", record)


def _count_and_page(executed: list[str]) -> tuple[str, str]:
    assert len(executed) == 2
    count, page = executed
    assert count.startswith("SELECT count(*)")
    return count, page


def _page_parts(page: str) -> tuple[str, str, str]:
    head, opened, rest = page.partition(" FROM (SELECT ")
    inner, closed, tail = rest.rpartition(f") AS {PAGE_ALIAS}")
    assert opened and closed
    return head, inner, tail


@pytest.mark.parametrize("mode", MODES)
def test_activating_seam_page_has_verbs_outside_the_paged_subquery(mode, seeded):
    reader = load_user(seeded.users[READER])
    access = _seam_access(reader, mode)

    with _assistant_statements() as executed:
        result = AssistantRepository().query(reader, filters=SEARCH, page=1, per_page=2, access=access)

    count, page = _count_and_page(executed)
    head, inner, tail = _page_parts(page)
    filtered, _, ordered = inner.rpartition(" ORDER BY ")
    order, _, paging = ordered.partition(" LIMIT ")
    assert _keys(seeded, result["data"]) == ("Z5",)
    assert head.startswith(f"SELECT {PAGE_ALIAS}.id")
    assert head.endswith(f"{ALL_VERBS_SQL} AS anon_1")
    assert ALL_VERBS_SQL not in inner
    assert " WHERE " in filtered
    assert " ILIKE " in filtered.partition(" WHERE ")[2]
    assert order.startswith("CASE WHEN ")
    assert f"{ROW_NUMBER}{order}) AS {POSITION} FROM " in filtered
    assert " OFFSET " in paging
    assert tail == f" ORDER BY {PAGE_ALIAS}.{POSITION}"
    assert ALL_VERBS_SQL not in count
    assert ROW_NUMBER not in count
    assert " ILIKE " in count


@pytest.mark.parametrize("mode", [AcsMode.LEGACY])
def test_seam_page_without_verbs_keeps_the_shape_of_today(mode, seeded):
    reader = load_user(seeded.users[READER])
    with acs_seam(mode=mode):
        access = seam_list_access(reader, Assistant, "assistant.list")

    with _assistant_statements() as executed:
        result = AssistantRepository().query(reader, page=1, per_page=2, access=access)

    _, page = _count_and_page(executed)
    assert access.verbs is None
    assert page.startswith("SELECT assistants.id")
    assert " FROM (SELECT " not in page
    assert ROW_NUMBER not in page
    assert page.count(" LIMIT ") == 1
    assert len(result["data"]) == 2
    assert not any(hasattr(row, ROW_ATTRIBUTE) for row in result["data"])


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("case", ORDER_CASES, ids=[case.name for case in ORDER_CASES])
def test_page_with_verbs_gives_the_rows_and_the_order_of_the_page_of_today(mode, case, seeded):
    reader = load_user(seeded.users[READER])
    access = _seam_access(reader, mode)
    repository = AssistantRepository()

    today = repository.query(reader, **case.arguments, access=dataclasses.replace(access, verbs=None))
    with_verbs = repository.query(reader, **case.arguments, access=access)

    assert _keys(seeded, today["data"]) == case.expected
    assert [row.id for row in with_verbs["data"]] == [row.id for row in today["data"]]
    assert with_verbs["pagination"] == today["pagination"]
    assert jsonable_encoder(with_verbs) == jsonable_encoder(today)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("minimal_response", [False, True])
def test_http_json_of_a_page_with_verbs_is_the_json_of_today(mode, minimal_response, seeded, client):
    params = {"per_page": 100, "minimal_response": minimal_response}

    with as_user(load_user(seeded.users[OWNER])):
        today = client.get(LIST_SITE, params=params)
        with acs_seam(mode=mode, verbs=["view"]), _assistant_statements() as executed:
            with_verbs = client.get(LIST_SITE, params=params)

    assert f") AS {PAGE_ALIAS} ORDER BY " in _count_and_page(executed)[1]
    assert today.status_code == 200, today.text
    assert with_verbs.status_code == 200, with_verbs.text
    assert len(with_verbs.json()["data"]) == 7
    assert ROW_ATTRIBUTE not in with_verbs.text
    assert with_verbs.json() == today.json()


@pytest.mark.parametrize("mode", MODES)
def test_rows_with_verbs_keep_the_user_abilities_of_today(mode, seeded):
    owner = load_user(seeded.users[OWNER])
    reader = load_user(seeded.users[READER])
    repository = AssistantRepository()

    owned = repository.query(owner, access=_seam_access(owner, mode, verbs=["view"]))
    read = repository.query(reader, access=_seam_access(reader, mode))

    assert len(owned["data"]) == 7
    assert all(getattr(row, ROW_ATTRIBUTE) == ["VIEW"] for row in owned["data"])
    assert all(row.user_abilities == EVERY_ACTION for row in owned["data"])
    assert len(read["data"]) == 7
    assert all(getattr(row, ROW_ATTRIBUTE) == ALL_VERBS for row in read["data"])
    assert all(row.user_abilities == [] for row in read["data"])


@pytest.mark.parametrize("mode", MODES)
def test_page_with_verbs_costs_the_three_assistant_statements_of_today(mode, seeded):
    user = User(id="u1", username="u1", name="User One")
    access = _seam_access(user, mode)
    repository = AssistantRepository()
    arguments = {"page": 0, "per_page": 10, "apply_scope": False}

    with Statements(Assistant.get_engine()) as today:
        repository.query(user, **arguments, access=dataclasses.replace(access, verbs=None))
    with Statements(Assistant.get_engine()) as statements:
        page = repository.query(user, **arguments, access=access)

    with_servers = [row for row in page["data"] if row.mcp_servers]
    assert len(page["data"]) == 10
    assert [row.id for row in with_servers] == [EXTRAS[3].id]
    assert [server.name for server in with_servers[0].mcp_servers] == ["bare"]
    assert all(getattr(row, ROW_ATTRIBUTE) == ALL_VERBS for row in page["data"])
    assert len(statements.touching(MCP_ROWS)) == 1
    assert len(statements.touching("assistant")) == 3
    assert len(statements.sql) == len(today.sql)
