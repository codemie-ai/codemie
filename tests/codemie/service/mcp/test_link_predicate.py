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

"""Truth table of the two MCP row rules and their SQL/Python twins (EPMCDME-16490).

`is_link` / `link_clause`: entries that must be valid in the catalogue.
`uses_catalogue_entry` / `uses_catalogue_clause`: entries that use a catalogue entry, custom copies included.
"""

import itertools

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlmodel import Session

from codemie.rest_api.models.assistant import Assistant, MCPServerDetails
from codemie.rest_api.models.mcp_server_rows import AssistantMcpServer, SkillMcpServer
from codemie.rest_api.models.skill import Skill
from codemie.service.mcp.access_control import is_link, uses_catalogue_entry
from codemie.service.mcp.link_predicate import link_clause, uses_catalogue_clause
from tests.codemie.rest_api.models.mcp_rows_pg_support import LIVE, pg_engine, requires_pg  # noqa: F401

COMBOS = list(itertools.product([True, False], [True, False], [True, False]))  # enabled, custom, has id
RULES = [(is_link, link_clause), (uses_catalogue_entry, uses_catalogue_clause)]
# (enabled, custom, has id) combinations each rule matches
EXPECTED = {
    is_link: {(True, False, True)},
    uses_catalogue_entry: {(True, False, True), (True, True, True)},
}


def _entry(index: int, enabled: bool, custom: bool, has_id: bool) -> dict:
    return {
        "name": f"s{index}",
        "enabled": enabled,
        "use_custom_config": custom,
        "mcp_config_id": LIVE if has_id else None,
    }


def _matched_names(session, row_cls, clause) -> set[str]:
    return {row[0] for row in session.exec(sa.select(row_cls.name).where(clause(row_cls))).all()}


@pytest.mark.parametrize("rule", [is_link, uses_catalogue_entry])
def test_python_rule_truth_table(rule):
    matched = {c for i, c in enumerate(COMBOS) if rule(MCPServerDetails.model_validate(_entry(i, *c)))}

    assert matched == EXPECTED[rule]


@pytest.mark.parametrize("row_cls", [AssistantMcpServer, SkillMcpServer])
def test_link_clause_compiles_to_the_three_conditions(row_cls):
    sql = str(link_clause(row_cls).compile(dialect=postgresql.dialect()))
    table = row_cls.__tablename__

    assert f"{table}.enabled" in sql
    assert f"{table}.mcp_config_id IS NOT NULL" in sql
    assert f"{table}.use_custom_config" in sql
    assert "NOT" in sql


@pytest.mark.parametrize("row_cls", [AssistantMcpServer, SkillMcpServer])
def test_uses_catalogue_clause_ignores_the_custom_flag(row_cls):
    sql = str(uses_catalogue_clause(row_cls).compile(dialect=postgresql.dialect()))
    table = row_cls.__tablename__

    assert f"{table}.enabled" in sql
    assert f"{table}.mcp_config_id IS NOT NULL" in sql
    assert "use_custom_config" not in sql


def _assert_rows_match_the_rules(session, row_cls, entries):
    for rule, clause in RULES:
        expected = {e["name"] for e in entries if rule(MCPServerDetails.model_validate(e))}
        assert len(expected) == len(EXPECTED[rule])
        assert _matched_names(session, row_cls, clause) == expected


@requires_pg
def test_assistant_rows_match_the_python_rules(pg_engine):  # noqa: F811
    entries = [_entry(i, *combo) for i, combo in enumerate(COMBOS)]
    with Session(pg_engine) as session:
        session.add(Assistant(id="a1", name="a1", description="d", system_prompt="p"))
        session.flush()
        for i, item in enumerate(entries):
            session.add(AssistantMcpServer(assistant_id="a1", position=i, **item))
        session.commit()

        _assert_rows_match_the_rules(session, AssistantMcpServer, entries)


@requires_pg
def test_skill_rows_match_the_python_rules(pg_engine):  # noqa: F811
    entries = [_entry(i, *combo) for i, combo in enumerate(COMBOS)]
    with Session(pg_engine) as session:
        skill = Skill(id="sk1", name="sk", description="d", content="c")
        session.add(skill)
        session.flush()
        for i, item in enumerate(entries):
            session.add(SkillMcpServer(skill_id=skill.id, position=i, **item))
        session.commit()

        _assert_rows_match_the_rules(session, SkillMcpServer, entries)
