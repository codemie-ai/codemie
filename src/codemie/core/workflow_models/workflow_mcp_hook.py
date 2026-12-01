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

"""MCP projection rows for workflows (EPMCDME-16640).

`workflow_mcp_servers` is rebuilt from the workflow's assistants and tools inside the session that saves the
workflow, so the rows and the workflow commit or roll back together, whichever code path writes the workflow
(`save`, `update`, rollback, preconfigured, the LLM retirement job). `before_flush` decides the rows (and takes
the locks); `after_flush` writes them, because the workflow row must exist first and the row class has no
relationship that would order the inserts.

`workflow_config` imports this module last, which registers the listeners on every ORM session.
"""

from __future__ import annotations

from collections import Counter
from typing import Any
from uuid import uuid4

from sqlalchemy import delete, event, inspect as sa_inspect, insert
from sqlalchemy.orm import Session as OrmSession
from sqlmodel import select

from codemie.core.workflow_models.workflow_config import WorkflowConfig

_MCP_FIELDS = ("yaml_config", "assistants", "tools")
_MCP_PLAN_KEY = "workflow_mcp_rows_plan"
_MCP_ROW_COLUMNS = ("node_kind", "node_id", "position", "mcp_config_id", "enabled", "use_custom_config")


def _field_changed(workflow: WorkflowConfig, name: str) -> bool:
    return sa_inspect(workflow).attrs[name].history.has_changes()


def _mcp_rebuild_needed(workflow: WorkflowConfig, is_new: bool) -> bool:
    if is_new:
        return bool(workflow.yaml_config or workflow.assistants or workflow.tools)
    return any(_field_changed(workflow, name) for name in _MCP_FIELDS)


def _candidate_config_ids(workflow: WorkflowConfig) -> list[str]:
    ids: set[str] = set()
    for node in workflow.assistants or []:
        ids.update(s.mcp_config_id for s in node.mcp_servers or [] if s.mcp_config_id)
    for node in workflow.tools or []:
        if node.mcp_server is not None and node.mcp_server.mcp_config_id:
            ids.add(node.mcp_server.mcp_config_id)
    return sorted(ids)


def _stored_mcp_rows(session: OrmSession, workflow_id: str) -> Counter:
    from codemie.rest_api.models.mcp_server_rows import WorkflowMcpServer

    columns = [getattr(WorkflowMcpServer, name) for name in _MCP_ROW_COLUMNS]
    return Counter(
        tuple(row) for row in session.execute(select(*columns).where(WorkflowMcpServer.workflow_id == workflow_id))
    )


@event.listens_for(OrmSession, "before_flush")
def _plan_workflow_mcp_rows(session: OrmSession, flush_context: Any, instances: Any) -> None:  # noqa: ARG001 - SQLAlchemy event signature
    session.info.pop(_MCP_PLAN_KEY, None)
    new_ids = {id(obj) for obj in session.new}
    workflows = [obj for obj in (*session.new, *session.dirty) if isinstance(obj, WorkflowConfig)]
    for workflow in workflows:
        is_new = id(workflow) in new_ids
        if not workflow.id or not _mcp_rebuild_needed(workflow, is_new):
            continue
        if not is_new:
            # Serialises concurrent saves of one workflow; the config key locks below come second.
            session.execute(select(WorkflowConfig.id).where(WorkflowConfig.id == workflow.id).with_for_update())
        workflow.derive_columns_from_yaml_if_stale(is_new)
        from codemie.rest_api.models.mcp_rows import _existing_config_ids  # deferred: import cycle
        from codemie.service.mcp import access_control

        ids = _candidate_config_ids(workflow)
        existing = _existing_config_ids(session, ids) if ids else set()
        new_rows = access_control.rebuild_workflow_rows(workflow.assistants, workflow.tools, existing)
        stored = Counter() if is_new else _stored_mcp_rows(session, workflow.id)
        if Counter(tuple(row[name] for name in _MCP_ROW_COLUMNS) for row in new_rows) == stored:
            continue  # same rows: leave them (and their ids) alone
        session.info.setdefault(_MCP_PLAN_KEY, []).append((workflow.id, new_rows, not is_new))


@event.listens_for(OrmSession, "after_flush")
def _write_workflow_mcp_rows(session: OrmSession, flush_context: Any) -> None:  # noqa: ARG001 - SQLAlchemy event signature
    plan = session.info.pop(_MCP_PLAN_KEY, None)
    if not plan:
        return
    from codemie.rest_api.models.mcp_server_rows import WorkflowMcpServer

    table = WorkflowMcpServer.__table__
    for workflow_id, new_rows, replace in plan:
        if replace:
            session.execute(delete(table).where(table.c.workflow_id == workflow_id))
        if new_rows:
            session.execute(
                insert(table), [{"id": str(uuid4()), "workflow_id": workflow_id, **row} for row in new_rows]
            )
