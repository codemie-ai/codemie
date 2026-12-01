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

"""Linked-assets counts on the MCP row tables, against Postgres (EPMCDME-16490).

Structure ported from EPMCDME-15629; the assets are saved through the models, so their MCP servers
land in `assistant_mcp_servers` / `skill_mcp_servers`. Counts are global (viewer visibility is
ignored), count distinct assets with a row using the config (enabled, catalogue id, custom copies included)
and never read the version snapshots.
"""

# ruff: noqa: F811  (the `pg_engine` fixture is imported from mcp_rows_pg_support)

from __future__ import annotations

import uuid
from unittest.mock import MagicMock

import yaml
from sqlalchemy import text
from sqlmodel import Session

from codemie.core.workflow_models.workflow_config import WorkflowConfig
from codemie.core.workflow_models.workflow_models import WorkflowMode
from codemie.repository.skill_repository import SkillRepository
from codemie.rest_api.models.assistant import Assistant, AssistantConfiguration, MCPServerDetails
from codemie.rest_api.models.skill import SkillVisibility
from codemie.rest_api.security.user import User
from codemie.service import mcp_config_service
from codemie.service.assistant.assistant_repository import AssistantRepository
from codemie.service.mcp_config_service import MCPConfigService, _count_workflow_links
from tests.codemie.rest_api.models.mcp_rows_pg_support import (
    LIVE,
    LIVE_2,
    Statements,
    add_config,
    entry,
    pg_engine,  # noqa: F401 - fixture
    requires_pg,
)

pytestmark = requires_pg

UNUSED = "cfg-unused"
VIEWER = User(id="viewer", project_names=["proj-a"])


def _add_assistant(entries=(), *, creator="owner", project="proj-a", shared=False, is_global=False) -> str:
    assistant = Assistant(
        name="assistant",
        description="d",
        system_prompt="p",
        llm_model_type="gpt-4o",
        project=project,
        creator=creator,
        shared=shared,
        is_global=is_global,
        mcp_servers=list(entries),
    )
    assistant.save()
    return assistant.id


def _add_skill(entries=(), *, creator="owner", project="proj-a", visibility=SkillVisibility.PRIVATE) -> str:
    return SkillRepository.create(
        {
            "name": f"skill-{uuid.uuid4().hex[:8]}",
            "description": "d",
            "content": "c",
            "project": project,
            "visibility": visibility,
            "created_by": {"id": creator, "name": creator, "username": creator},
            "mcp_servers": list(entries),
        }
    ).id


def _add_workflow(*, assistants=(), tools=(), mode=WorkflowMode.SEQUENTIAL) -> str:
    """Save a workflow; the `before_flush` hook fills its `workflow_mcp_servers` rows."""
    assistants, tools = list(assistants), list(tools)
    workflow = WorkflowConfig(
        name="wf",
        description="d",
        project="proj-a",
        mode=mode,
        assistants=assistants,
        tools=tools,
        yaml_config=yaml.safe_dump({"assistants": assistants, "tools": tools, "states": []}),
    )
    workflow.save(refresh=True)
    return workflow.id


def _wf_node(node_id: str, *entries: dict) -> dict:
    return {"id": node_id, "name": node_id, "model": "gpt", "mcp_servers": list(entries)}


def _kinds(config_id: str) -> dict[str, list[dict]]:
    """One list per kind of entry the rows keep for `config_id`."""
    return {
        "link": [entry("link", config_id)],
        "duplicate": [entry("a", config_id), entry("b", config_id)],
        "disabled": [entry("off", config_id, enabled=False)],
        "custom": [entry("copy", config_id, custom=True, config={"command": "uvx"})],
        "custom_disabled": [entry("copy-off", config_id, custom=True, enabled=False, config={"command": "uvx"})],
        "no_id": [entry("bare", None, command="npx")],
    }


def _assistant_counts(engine, ids):
    with Session(engine) as session:
        return AssistantRepository().count_linked_by_mcp_config(session, ids)


def _skill_counts(engine, ids):
    with Session(engine) as session:
        return SkillRepository.count_linked_by_mcp_config(session, ids)


def _workflow_counts(engine, ids):
    with Session(engine) as session:
        return _count_workflow_links(session, ids)


def test_assistant_counts_users_of_a_config_and_each_assistant_once(pg_engine):
    for entries in _kinds(LIVE).values():
        _add_assistant(entries)
    _add_assistant([entry("other", LIVE_2)])
    _add_assistant([])
    add_config(pg_engine, UNUSED)

    assert _assistant_counts(pg_engine, [LIVE, LIVE_2, UNUSED]) == {LIVE: 3, LIVE_2: 1, UNUSED: 0}


def test_skill_counts_users_of_a_config_and_each_skill_once(pg_engine):
    for entries in _kinds(LIVE).values():
        _add_skill(entries)
    _add_skill([entry("other", LIVE_2)])
    add_config(pg_engine, UNUSED)

    assert _skill_counts(pg_engine, [LIVE, LIVE_2, UNUSED]) == {LIVE: 3, LIVE_2: 1, UNUSED: 0}


def test_workflow_counts_users_of_a_config_and_each_workflow_once(pg_engine):
    for entries in _kinds(LIVE).values():
        _add_workflow(assistants=[_wf_node("a1", *entries)])
    # two nodes, one workflow
    _add_workflow(assistants=[_wf_node("a1", entry("x", LIVE)), _wf_node("a2", entry("y", LIVE))])
    _add_workflow(assistants=[_wf_node("a1", entry("other", LIVE_2))])
    _add_workflow()
    add_config(pg_engine, UNUSED)

    assert _workflow_counts(pg_engine, [LIVE, LIVE_2, UNUSED]) == {LIVE: 4, LIVE_2: 1, UNUSED: 0}


def test_workflow_counts_a_link_in_a_tool_node_and_in_an_autonomous_workflow(pg_engine):
    _add_workflow(tools=[{"id": "t1", "tool": "x", "mcp_server": entry("t", LIVE)}])
    _add_workflow(assistants=[_wf_node("a1", entry("x", LIVE))], mode=WorkflowMode.AUTONOMOUS)

    assert _workflow_counts(pg_engine, [LIVE]) == {LIVE: 2}


def test_empty_id_list_runs_no_query(pg_engine):
    with Statements(pg_engine) as stmts:
        assert _assistant_counts(pg_engine, []) == {}
        assert _skill_counts(pg_engine, []) == {}
        assert _workflow_counts(pg_engine, []) == {}

    assert stmts.sql == []


def test_assistant_counts_ignore_viewer_visibility(pg_engine):
    link = [entry("link", LIVE)]
    _add_assistant(link, creator="viewer")
    _add_assistant(link, creator="other", project="proj-a", shared=True)
    _add_assistant(link, creator="other", project="proj-a", shared=False)  # someone else's private
    _add_assistant(link, creator="other", project="proj-b", shared=True)  # other project
    _add_assistant(link, creator="other", project="proj-b", is_global=True, shared=True)  # marketplace

    assert _assistant_counts(pg_engine, [LIVE]) == {LIVE: 5}


def test_skill_counts_ignore_viewer_visibility(pg_engine):
    link = [entry("link", LIVE)]
    _add_skill(link, creator="viewer", visibility=SkillVisibility.PRIVATE)
    _add_skill(link, creator="other", project="proj-x", visibility=SkillVisibility.PUBLIC)
    _add_skill(link, creator="other", project="proj-a", visibility=SkillVisibility.PROJECT)
    _add_skill(link, creator="other", project="proj-a", visibility=SkillVisibility.PRIVATE)
    _add_skill(link, creator="other", project="proj-b", visibility=SkillVisibility.PROJECT)

    assert _skill_counts(pg_engine, [LIVE]) == {LIVE: 5}


def test_version_snapshots_are_not_counted(pg_engine):
    assistant_id = _add_assistant([])
    AssistantConfiguration(
        assistant_id=assistant_id,
        version_number=1,
        description="v1",
        system_prompt="p",
        mcp_servers=[MCPServerDetails(**entry("link", LIVE))],
    ).save()

    assert _assistant_counts(pg_engine, [LIVE]) == {LIVE: 0}


def test_one_grouped_query_per_asset_type(pg_engine):
    _add_assistant([entry("link", LIVE), entry("link-2", LIVE_2)])
    _add_skill([entry("link", LIVE)])
    _add_workflow(assistants=[_wf_node("a1", entry("link", LIVE))])

    responses = [_response(LIVE), _response(LIVE_2)]
    with Statements(pg_engine) as stmts:
        MCPConfigService._apply_linked_counts(responses)

    selects = [s for s in stmts.sql if s.startswith("SELECT")]
    assert len(selects) == 3
    assistant_sql, skill_sql, workflow_sql = selects
    for sql, table in (
        (assistant_sql, "assistant_mcp_servers"),
        (skill_sql, "skill_mcp_servers"),
        (workflow_sql, "workflow_mcp_servers"),
    ):
        assert table in sql
        assert "count(DISTINCT" in sql and "GROUP BY" in sql
        assert "jsonb_array_elements" not in sql


def test_list_and_details_agree_for_admins(pg_engine):
    _add_assistant([entry("link", LIVE)])
    _add_assistant([entry("link", LIVE), entry("other", LIVE_2)])
    _add_skill([entry("link", LIVE)])
    _add_workflow(assistants=[_wf_node("a1", entry("link", LIVE))], mode=WorkflowMode.AUTONOMOUS)

    listed = {c.id: c for c in MCPConfigService.list_configs(user=VIEWER, include_counts=True).configs}
    details = MCPConfigService.get_by_id(LIVE, user=VIEWER, include_counts=True)

    def counts(response):
        return (response.linked_assistants_count, response.linked_skills_count, response.linked_workflows_count)

    assert counts(details) == (2, 1, 1)
    assert counts(listed[LIVE]) == (2, 1, 1)
    assert counts(listed[LIVE_2]) == (1, 0, 0)
    assert not hasattr(details, "usage_count") and not hasattr(listed[LIVE], "usage_count")


def test_counts_are_null_without_the_count_parameter(pg_engine):
    _add_assistant([entry("link", LIVE)])

    listed = MCPConfigService.list_configs(user=VIEWER, include_counts=False).configs
    details = MCPConfigService.get_by_id(LIVE, user=VIEWER, include_counts=False)

    assert {(c.linked_assistants_count, c.linked_skills_count, c.linked_workflows_count) for c in listed} == {
        (None, None, None)
    }
    assert (details.linked_assistants_count, details.linked_skills_count, details.linked_workflows_count) == (
        None,
        None,
        None,
    )


def test_a_failed_count_is_null_and_does_not_poison_the_other_or_the_caller(pg_engine, monkeypatch):
    _add_skill([entry("link", LIVE)])
    _add_workflow(assistants=[_wf_node("a1", entry("link", LIVE))])

    def _broken(self, session, config_ids):
        session.exec(text("SELECT 1 / 0"))

    monkeypatch.setattr(AssistantRepository, "count_linked_by_mcp_config", _broken)
    monkeypatch.setattr(mcp_config_service, "logger", MagicMock())

    with Session(pg_engine) as caller:
        caller.exec(text("SELECT 1"))
        responses = [_response(LIVE)]
        MCPConfigService._apply_linked_counts(responses)
        assert caller.exec(text("SELECT 2")).scalar_one() == 2

    assert responses[0].linked_assistants_count is None
    assert responses[0].linked_skills_count == 1
    assert responses[0].linked_workflows_count == 1
    mcp_config_service.logger.warning.assert_called_once()


def _response(config_id: str):
    return MCPConfigService.get_by_id(config_id, user=VIEWER, include_counts=False)
