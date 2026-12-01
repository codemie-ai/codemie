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

"""Re-sync of `workflow_mcp_servers` from stored workflows, and the audit run after the backfill (EPMCDME-16640).

The rows are normally kept current by the `before_flush` hook on `WorkflowConfig`. This module repairs rows that
drifted (a restore, a failed backfill, a bug) by applying the same rule, `rebuild_workflow_rows`, to every stored
workflow, and checks the result against the stored JSON with a query that does not use the rule.

Run by an admin through `POST /v1/admin/workflows/resync-mcp-rows` (see `docs/workflow-mcp-rows-resync.md`).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from uuid import uuid4

from sqlalchemy import Engine, delete, insert, text
from sqlalchemy.orm import Session
from sqlmodel import Session as SqlSession, select

from codemie.configs import logger
from codemie.core.workflow_models.workflow_config import WorkflowConfig
from codemie.core.workflow_models.workflow_mcp_hook import (
    _MCP_ROW_COLUMNS,
    _candidate_config_ids,
    _stored_mcp_rows,
)
from codemie.rest_api.models.mcp_rows import _existing_config_ids
from codemie.rest_api.models.mcp_server_rows import WorkflowMcpServer
from codemie.service.mcp import access_control


@dataclass(frozen=True)
class ResyncResult:
    rewritten: int
    unchanged: int
    skipped: int


@dataclass
class VerificationResult:
    pairs: int  # distinct (workflow, config) pairs in the table
    workflows: int  # distinct workflows with at least one config pair in the table
    mismatches: list[tuple[str, int, int]] = field(default_factory=list)  # (config_id, json_count, table_count)


def resync_workflow_mcp_rows(session: Session, dry_run: bool = False) -> ResyncResult:
    """Rebuild the rows of every workflow whose stored rows differ from the rule's output.

    Per workflow, lock order is the hook's: the workflow row FOR UPDATE, then its sorted config ids FOR KEY SHARE.
    Commits after each workflow so locks are held briefly. A workflow that fails is rolled back and counted as
    skipped, as is one deleted while the run was going.

    With `dry_run` nothing is locked or written: `rewritten` counts the workflows that a real run would rewrite.
    """
    workflow_ids = list(session.execute(select(WorkflowConfig.id).order_by(WorkflowConfig.id)).scalars())
    rewritten = unchanged = skipped = 0
    for workflow_id in workflow_ids:
        try:
            changed = _resync_one(session, workflow_id, dry_run)
            session.commit()
        except Exception:
            session.rollback()
            logger.error(f"Workflow MCP re-sync skipped workflow {workflow_id}", exc_info=True)
            skipped += 1
            continue
        if changed is None:
            skipped += 1
        elif changed:
            rewritten += 1
        else:
            unchanged += 1
    return ResyncResult(rewritten=rewritten, unchanged=unchanged, skipped=skipped)


def _workflow_id_query(workflow_id: str, lock: bool):
    query = select(WorkflowConfig.id).where(WorkflowConfig.id == workflow_id)
    return query.with_for_update() if lock else query


def _resync_one(session: Session, workflow_id: str, dry_run: bool = False) -> bool | None:
    locked = session.execute(_workflow_id_query(workflow_id, lock=not dry_run)).scalar_one_or_none()
    if locked is None:
        return None
    workflow = session.get(WorkflowConfig, workflow_id, populate_existing=True)
    ids = _candidate_config_ids(workflow)
    existing = _existing_config_ids(session, ids) if ids else set()
    new_rows = access_control.rebuild_workflow_rows(workflow.assistants, workflow.tools, existing)
    wanted = Counter(tuple(row[name] for name in _MCP_ROW_COLUMNS) for row in new_rows)
    if wanted == _stored_mcp_rows(session, workflow_id):
        return False
    if dry_run:
        return True
    table = WorkflowMcpServer.__table__
    session.execute(delete(table).where(table.c.workflow_id == workflow_id))
    if new_rows:
        session.execute(insert(table), [{"id": str(uuid4()), "workflow_id": workflow_id, **row} for row in new_rows])
    return True


# Plain JSON walk over the stored columns, deliberately not the rule: every MCP entry that names a config still in
# the catalogue, counted once per workflow. The table must agree per config.
verification_query = text(
    """
    SELECT entry.config_id, count(DISTINCT entry.workflow_id) AS workflows
    FROM (
        SELECT w.id AS workflow_id, s ->> 'mcp_config_id' AS config_id
        FROM workflows w
        CROSS JOIN LATERAL jsonb_array_elements(
            CASE WHEN jsonb_typeof(w.assistants) = 'array' THEN w.assistants ELSE '[]'::jsonb END) AS a
        CROSS JOIN LATERAL jsonb_array_elements(
            CASE WHEN jsonb_typeof(a -> 'mcp_servers') = 'array' THEN a -> 'mcp_servers' ELSE '[]'::jsonb END) AS s
        UNION ALL
        SELECT w.id, t -> 'mcp_server' ->> 'mcp_config_id'
        FROM workflows w
        CROSS JOIN LATERAL jsonb_array_elements(
            CASE WHEN jsonb_typeof(w.tools) = 'array' THEN w.tools ELSE '[]'::jsonb END) AS t
    ) AS entry
    JOIN mcp_configs c ON c.id = entry.config_id
    GROUP BY entry.config_id
    """
)

_TABLE_COUNTS = text(
    "SELECT mcp_config_id, count(DISTINCT workflow_id) FROM workflow_mcp_servers "
    "WHERE mcp_config_id IS NOT NULL GROUP BY mcp_config_id"
)
_TABLE_TOTALS = text(
    "SELECT count(*), count(DISTINCT workflow_id) FROM "
    "(SELECT DISTINCT workflow_id, mcp_config_id FROM workflow_mcp_servers WHERE mcp_config_id IS NOT NULL) p"
)


def verify_workflow_mcp_rows(session: Session) -> VerificationResult:
    """Per-config linked-workflow counts from the stored JSON versus the table, plus the table totals."""
    from_json = dict(session.execute(verification_query).all())
    from_table = dict(session.execute(_TABLE_COUNTS).all())
    pairs, workflows = session.execute(_TABLE_TOTALS).one()
    mismatches = [
        (config_id, from_json.get(config_id, 0), from_table.get(config_id, 0))
        for config_id in sorted(from_json.keys() | from_table.keys())
        if from_json.get(config_id, 0) != from_table.get(config_id, 0)
    ]
    return VerificationResult(pairs=pairs, workflows=workflows, mismatches=mismatches)


# Any constant works as long as it is only used here; it keeps two admin calls from rewriting rows at once.
_RESYNC_LOCK_ID = 1664000001


class ResyncAlreadyRunning(Exception):
    """Another re-sync holds the advisory lock."""


@dataclass
class ResyncReport:
    dry_run: bool
    result: ResyncResult
    verification: VerificationResult


def run_workflow_mcp_resync(dry_run: bool = False, engine: Engine | None = None) -> ResyncReport:
    """Re-sync every workflow and audit the table, with one run at a time.

    The lock lives on its own autocommit connection: the re-sync commits per workflow, and a session-level lock
    must stay on the connection that took it.
    """
    from codemie.clients.postgres import PostgresClient

    engine = engine or PostgresClient.get_engine()
    with engine.connect() as raw:
        lock_conn = raw.execution_options(isolation_level="AUTOCOMMIT")
        if not lock_conn.execute(text("SELECT pg_try_advisory_lock(:id)"), {"id": _RESYNC_LOCK_ID}).scalar():
            raise ResyncAlreadyRunning
        try:
            with SqlSession(engine) as session:
                result = resync_workflow_mcp_rows(session, dry_run=dry_run)
                verification = verify_workflow_mcp_rows(session)
        finally:
            lock_conn.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": _RESYNC_LOCK_ID})
    logger.info(
        f"Workflow MCP re-sync dry_run={dry_run}: rewritten={result.rewritten} unchanged={result.unchanged} "
        f"skipped={result.skipped}; audit pairs={verification.pairs} workflows={verification.workflows} "
        f"mismatches={len(verification.mismatches)}"
    )
    return ResyncReport(dry_run=dry_run, result=result, verification=verification)
