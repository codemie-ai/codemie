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

"""Statement budget of assistant and skill loaders with MCP server rows (EPMCDME-16490).

Loaders that hand the servers on (chat load, list page, whole-table loaders) cost exactly one more
query, whatever the number of assets: the `selectin` load of the rows. Loaders whose objects only
change other columns opt out of that query and still never write the rows.
"""

# ruff: noqa: F811  (the `pg_engine` fixture is imported from mcp_rows_pg_support)

from __future__ import annotations

from unittest.mock import MagicMock

from sqlmodel import Session, select

from codemie.repository.skill_repository import SkillRepository
from codemie.rest_api.models.assistant import Assistant, Context, ContextType
from codemie.rest_api.models.mcp_rows import without_mcp_rows
from codemie.rest_api.models.skill import Skill
from codemie.rest_api.security.user import User
from codemie.service.assistant import datasource_cleanup
from codemie.service.assistant.assistant_repository import AssistantRepository
from codemie.service.marketplace_management.entity_adapter import AssistantAdapter
from tests.codemie.rest_api.models.mcp_rows_pg_support import (
    Statements,
    assistant_row_ids,
    entry,
    pg_engine,  # noqa: F401 - fixture
    requires_pg,
    skill_row_ids,
    submitted,
)

pytestmark = requires_pg

ASSISTANT_ROWS = "FROM assistant_mcp_servers"
SKILL_ROWS = "FROM skill_mcp_servers"


def _assistants(count: int, **fields) -> list[Assistant]:
    saved = []
    for i in range(count):
        assistant = Assistant(
            name=f"a{i}", description="d", system_prompt="p", project="demo", mcp_servers=submitted(), **fields
        )
        assistant.save()
        saved.append(assistant)
    return saved


def _selects(statements: Statements) -> list[str]:
    return [s for s in statements.sql if s.startswith("SELECT")]


# --- loaders that need the servers: one extra query ---------------------------------------------


def test_chat_load_of_an_assistant_costs_one_row_query(pg_engine):
    (assistant,) = _assistants(1)

    with Statements(pg_engine) as statements:
        loaded = Assistant.get_by_id(assistant.id)

    assert [s.name for s in loaded.mcp_servers] == [e["name"] for e in submitted()]
    assert len(_selects(statements)) == 2
    assert len(statements.touching(ASSISTANT_ROWS)) == 1


def test_list_page_costs_one_row_query_for_the_whole_page(pg_engine):
    _assistants(12)
    user = User(id="u1", username="u1", name="User One")

    with Statements(pg_engine) as statements:
        page = AssistantRepository().query(user, page=0, per_page=10, apply_scope=False)

    assert len(page["data"]) == 10
    assert all(len(a.mcp_servers) == len(submitted()) for a in page["data"])
    assert len(statements.touching(ASSISTANT_ROWS)) == 1
    assert len(_selects(statements)) == 3  # count, page, rows


def test_whole_table_loaders_cost_one_row_query(pg_engine):
    _assistants(25, is_global=True)

    with Statements(pg_engine) as statements:
        records = AssistantAdapter().list_records()
        everything = Assistant.get_all()

    assert len(records) == 25
    assert len(everything) == 25
    assert len(statements.touching(ASSISTANT_ROWS)) == 2  # one per loader, not one per assistant


def test_skill_loaders_cost_one_row_query(pg_engine):
    ids = [
        SkillRepository.create({"name": f"s{i}", "description": "d", "content": "c", "mcp_servers": submitted()}).id
        for i in range(5)
    ]

    with Statements(pg_engine) as statements:
        one = SkillRepository.get_by_id(ids[0])
        many = SkillRepository.get_by_ids(ids)

    assert len(one.mcp_servers) == len(many[4].mcp_servers) == len(submitted())
    assert len(statements.touching(SKILL_ROWS)) == 2


# --- loaders that never read the servers: no row query, rows untouched --------------------------


def test_datasource_cleanup_does_not_load_rows(pg_engine, monkeypatch):
    ctx = Context(context_type=ContextType.KNOWLEDGE_BASE, name="repo")
    (assistant,) = _assistants(1, context=[ctx])
    before = assistant_row_ids(pg_engine, assistant.id)
    monkeypatch.setattr(datasource_cleanup, "_same_key_still_exists", lambda *a: False)
    monkeypatch.setattr(datasource_cleanup.Context, "index_info_type", classmethod(lambda cls, ds: ctx.context_type))

    with Statements(pg_engine) as statements:
        assert (
            datasource_cleanup.detach_datasource_from_assistants(MagicMock(project_name="demo", repo_name="repo")) == 1
        )

    assert statements.touching("assistant_mcp_servers") == []
    assert assistant_row_ids(pg_engine, assistant.id) == before


def test_detach_skill_does_not_load_rows(pg_engine):
    (assistant,) = _assistants(1, skill_ids=["s1", "s2"])
    before = assistant_row_ids(pg_engine, assistant.id)

    with Statements(pg_engine) as statements:
        SkillRepository.remove_skill_from_all_assistants("s1")

    assert statements.touching("assistant_mcp_servers") == []
    assert assistant_row_ids(pg_engine, assistant.id) == before


def test_skill_reaction_counts_and_delete_do_not_load_rows(pg_engine):
    kept = SkillRepository.create({"name": "k", "description": "d", "content": "c", "mcp_servers": submitted()}).id
    gone = SkillRepository.create({"name": "g", "description": "d", "content": "c", "mcp_servers": submitted()}).id
    before = skill_row_ids(pg_engine, kept)

    with Statements(pg_engine) as statements:
        SkillRepository.update_reaction_counts(kept, 4, 2)
        SkillRepository.delete(gone)

    assert [s for s in statements.sql if SKILL_ROWS in s] == []
    assert skill_row_ids(pg_engine, kept) == before
    assert skill_row_ids(pg_engine, gone) == []  # the foreign key cascades


def test_opted_out_object_merged_later_keeps_rows(pg_engine):
    """An object loaded without its rows must never wipe them when it is saved."""
    (assistant,) = _assistants(1)
    before = assistant_row_ids(pg_engine, assistant.id)
    with Session(pg_engine) as session:
        partial = session.exec(
            select(Assistant).where(Assistant.id == assistant.id).options(without_mcp_rows(Assistant))
        ).one()

    partial.description = "edited"
    partial.update(validate=False)

    assert assistant_row_ids(pg_engine, assistant.id) == before
    assert Assistant.get_by_id(assistant.id).description == "edited"


def test_without_mcp_rows_works_for_skills(pg_engine):
    skill_id = SkillRepository.create({"name": "s", "description": "d", "content": "c", "mcp_servers": [entry("x")]}).id
    with Session(pg_engine) as session, Statements(pg_engine) as statements:
        session.get(Skill, skill_id, options=[without_mcp_rows(Skill)])

    assert [s for s in statements.sql if SKILL_ROWS in s] == []
