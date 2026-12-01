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


"""compose_workflow_mcp_config_filter against real `workflow_mcp_servers` rows (EPMCDME-16640).

Gated on TEST_LOCAL_PG_URL (pytest.ini pins PG_URL to a dead port).
"""

# ruff: noqa: F811
from __future__ import annotations

import uuid

import pytest
from sqlmodel import Session, select

from codemie.core.exceptions import ValidationException
from codemie.core.workflow_models.workflow_config import WorkflowConfig
from codemie.rest_api.models.mcp_server_rows import WorkflowMcpServer
from codemie.service.filter.compose_filter_functions import compose_workflow_mcp_config_filter
from codemie.service.filter.filter_services import WorkflowFilter
from codemie.service.mcp.link_predicate import count_assets_using_config
from tests.codemie.rest_api.models.mcp_rows_pg_support import LIVE, LIVE_2, pg_engine, requires_pg  # noqa: F401

pytestmark = requires_pg


def _add_workflow(engine, name: str, *servers: tuple[str | None, bool, bool], project: str = "proj") -> str:
    """A workflow with one `workflow_mcp_servers` row per (config id, enabled, custom) tuple."""
    with Session(engine) as session:
        wf = WorkflowConfig(id=str(uuid.uuid4()), name=name, description="d", project=project)
        session.add(wf)
        session.commit()
        wf_id = wf.id
        for position, (config_id, enabled, custom) in enumerate(servers):
            session.add(
                WorkflowMcpServer(
                    workflow_id=wf_id,
                    node_kind="assistant",
                    node_id="a1",
                    position=position,
                    mcp_config_id=config_id,
                    enabled=enabled,
                    use_custom_config=custom,
                )
            )
        session.commit()
    return wf_id


def _ids(engine, filter_value) -> set[str]:
    query = compose_workflow_mcp_config_filter(
        select(WorkflowConfig), WorkflowConfig, ["assistants", "tools"], filter_value
    )
    with Session(engine) as session:
        return {wf.id for wf in session.exec(query).all()}


@pytest.fixture
def seeded(pg_engine):  # noqa: F811
    return {
        "linked": _add_workflow(pg_engine, "linked", (LIVE, True, False)),
        "other": _add_workflow(pg_engine, "other", (LIVE_2, True, False)),
        "disabled": _add_workflow(pg_engine, "disabled", (LIVE, False, False)),
        "custom": _add_workflow(pg_engine, "custom", (LIVE, True, True)),
        "custom-disabled": _add_workflow(pg_engine, "custom-disabled", (LIVE, False, True)),
        "none": _add_workflow(pg_engine, "none"),
        "both": _add_workflow(pg_engine, "both", (LIVE, True, False), (LIVE_2, True, False), project="proj2"),
    }


def test_returns_workflows_using_the_config_custom_copies_included(pg_engine, seeded):
    assert _ids(pg_engine, [LIVE]) == {seeded["linked"], seeded["custom"], seeded["both"]}


def test_any_of_several_ids_matches(pg_engine, seeded):
    expected = {seeded[name] for name in ("linked", "custom", "other", "both")}
    assert _ids(pg_engine, [LIVE, LIVE_2]) == expected


def test_unknown_ids_are_ignored(pg_engine, seeded):
    assert _ids(pg_engine, ["cfg-unknown"]) == set()
    assert _ids(pg_engine, [LIVE, "cfg-unknown"]) == {seeded["linked"], seeded["custom"], seeded["both"]}


def test_empty_list_leaves_query_unfiltered(pg_engine, seeded):
    assert _ids(pg_engine, []) == set(seeded.values())


def test_none_leaves_query_unfiltered(pg_engine, seeded):
    assert _ids(pg_engine, None) == set(seeded.values())


def test_single_string_is_accepted(pg_engine, seeded):
    assert _ids(pg_engine, LIVE) == {seeded["linked"], seeded["custom"], seeded["both"]}


def test_more_than_400_ids_is_rejected(pg_engine):
    with pytest.raises(ValidationException):
        _ids(pg_engine, [f"cfg-{i}" for i in range(401)])


def test_non_list_value_is_rejected(pg_engine):
    with pytest.raises(ValidationException):
        _ids(pg_engine, 5)


def test_combines_with_other_filters_through_workflow_filter(pg_engine, seeded):
    query = WorkflowFilter.add_sql_filters(
        select(WorkflowConfig), WorkflowConfig, {"mcp_config_ids": [LIVE], "project": "proj2"}
    )
    with Session(pg_engine) as session:
        assert {wf.id for wf in session.exec(query).all()} == {seeded["both"]}


def test_empty_list_through_workflow_filter_is_no_filter(pg_engine, seeded):
    unfiltered = WorkflowFilter.add_sql_filters(select(WorkflowConfig), WorkflowConfig, {})
    query = WorkflowFilter.add_sql_filters(select(WorkflowConfig), WorkflowConfig, {"mcp_config_ids": []})
    with Session(pg_engine) as session:
        expected = {wf.id for wf in session.exec(unfiltered).all()}
        assert expected
        assert {wf.id for wf in session.exec(query).all()} == expected


def test_total_matches_filtered_row_count(pg_engine, seeded):
    from sqlalchemy import func

    query = compose_workflow_mcp_config_filter(
        select(func.count()).select_from(WorkflowConfig), WorkflowConfig, [], [LIVE]
    )
    with Session(pg_engine) as session:
        assert session.exec(query).one() == 3


@pytest.mark.parametrize("config_id", [LIVE, LIVE_2])
def test_filter_result_equals_linked_workflows_count(pg_engine, seeded, config_id):
    with Session(pg_engine) as session:
        counts = count_assets_using_config(session, WorkflowMcpServer, WorkflowMcpServer.workflow_id, [config_id])
    assert len(_ids(pg_engine, [config_id])) == counts[config_id]
