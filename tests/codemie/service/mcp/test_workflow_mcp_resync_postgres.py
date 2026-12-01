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

"""Re-sync of `workflow_mcp_servers` from the stored workflows and the post-migration audit (EPMCDME-16640).

Gated on TEST_LOCAL_PG_URL (pytest.ini pins PG_URL to a dead port). Each test works in its own schema.
"""

from __future__ import annotations

import json
import os
import uuid

import pytest
import yaml
from pydantic.json import pydantic_encoder
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, SQLModel

from codemie.clients import postgres
from codemie.core.workflow_models.workflow_config import WorkflowConfig
from codemie.rest_api.models.mcp_config import MCPConfig
from codemie.rest_api.models.mcp_server_rows import WorkflowMcpServer
from codemie.rest_api.models.user_management import UserDB
from codemie.service.mcp.workflow_mcp_resync import (
    _RESYNC_LOCK_ID,
    ResyncAlreadyRunning,
    ResyncResult,
    resync_workflow_mcp_rows,
    run_workflow_mcp_resync,
    verify_workflow_mcp_rows,
)

_URL = os.environ.get("TEST_LOCAL_PG_URL", "")
pytestmark = pytest.mark.skipif(not _URL, reason="TEST_LOCAL_PG_URL is not set: no database to run against")

LIVE = "cfg-live"
LIVE_2 = "cfg-live-2"
GONE = "cfg-gone"


def _engine_url() -> str:
    return _URL.replace("postgresql://", "postgresql+psycopg2://", 1)


@pytest.fixture
def engine(monkeypatch):
    schema = f"wfresync16640_{uuid.uuid4().hex[:12]}"
    admin = create_engine(_engine_url())
    try:
        with admin.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
    except IntegrityError:  # another xdist worker created it first
        pass
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(
        _engine_url(),
        connect_args={"options": f"-csearch_path={schema},public"},
        json_serializer=lambda v: json.dumps(v, default=pydantic_encoder),
    )
    try:
        SQLModel.metadata.create_all(
            engine,
            tables=[UserDB.__table__, MCPConfig.__table__, WorkflowConfig.__table__, WorkflowMcpServer.__table__],
        )
        monkeypatch.setattr(postgres.PostgresClient, "get_engine", classmethod(lambda cls: engine))
        with Session(engine) as session:
            for config_id in (LIVE, LIVE_2):
                session.add(MCPConfig(id=config_id, name=config_id, user_id="u1", is_public=True, is_active=True))
            session.commit()
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


def server(config_id: str | None = LIVE) -> dict:
    return {"name": f"srv-{config_id}", "mcp_config_id": config_id, "enabled": True, "use_custom_config": False}


def make_workflow(name: str, node_id: str, *servers: dict) -> WorkflowConfig:
    assistants = [{"id": node_id, "name": node_id, "model": "gpt", "mcp_servers": list(servers)}]
    return WorkflowConfig(
        name=name,
        description="d",
        assistants=assistants,
        tools=[],
        yaml_config=yaml.safe_dump({"assistants": assistants, "tools": [], "states": []}),
    )


def save(workflow: WorkflowConfig) -> str:
    workflow.save(refresh=True)
    return workflow.id


def rows(engine, workflow_id: str) -> list[tuple]:
    with engine.connect() as conn:
        found = conn.execute(
            text(
                "SELECT node_kind, node_id, position, mcp_config_id, enabled, use_custom_config "
                "FROM workflow_mcp_servers WHERE workflow_id = :i ORDER BY node_kind, node_id, position"
            ),
            {"i": workflow_id},
        ).all()
    return [tuple(r) for r in found]


def row_ids(engine, workflow_id: str) -> list[str]:
    with engine.connect() as conn:
        found = conn.execute(
            text("SELECT id FROM workflow_mcp_servers WHERE workflow_id = :i ORDER BY id"), {"i": workflow_id}
        ).all()
    return [r[0] for r in found]


def run_resync(engine) -> ResyncResult:
    with Session(engine) as session:
        return resync_workflow_mcp_rows(session)


def test_resync_rewrites_drifted_workflow_and_leaves_identical_one_untouched(engine):
    drifted = save(make_workflow("drifted", "a1", server(LIVE), server(LIVE_2)))
    same = save(make_workflow("same", "a2", server(LIVE)))
    same_ids = row_ids(engine, same)
    with engine.begin() as conn:  # simulate rows missing after a migration
        conn.execute(text("DELETE FROM workflow_mcp_servers WHERE workflow_id = :i AND position = 1"), {"i": drifted})

    result = run_resync(engine)

    assert result == ResyncResult(rewritten=1, unchanged=1, skipped=0)
    assert rows(engine, drifted) == [
        ("assistant", "a1", 0, LIVE, True, False),
        ("assistant", "a1", 1, LIVE_2, True, False),
    ]
    assert row_ids(engine, same) == same_ids


def test_resync_drops_rows_for_configs_no_longer_in_catalogue(engine):
    wf = save(make_workflow("wf", "a1", server(LIVE)))
    with engine.begin() as conn:  # a stale row the rule would not produce, plus an empty-table workflow
        conn.execute(
            text(
                "INSERT INTO workflow_mcp_servers (id, workflow_id, node_kind, node_id, position, enabled, "
                "use_custom_config) VALUES ('stale', :i, 'assistant', 'zzz', 0, true, false)"
            ),
            {"i": wf},
        )

    assert run_resync(engine).rewritten == 1
    assert rows(engine, wf) == [("assistant", "a1", 0, LIVE, True, False)]


def test_verification_reports_zero_diff_after_resync(engine):
    ok = save(make_workflow("ok", "a1", server(LIVE), server(LIVE_2)))
    other = save(make_workflow("other", "a2", server(LIVE)))
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM workflow_mcp_servers WHERE workflow_id = :i"), {"i": other})
        conn.execute(text("DELETE FROM workflow_mcp_servers WHERE workflow_id = :i AND position = 1"), {"i": ok})

    with Session(engine) as session:
        before = verify_workflow_mcp_rows(session)
    assert before.mismatches  # the audit sees the drift without going through the rule

    run_resync(engine)

    with Session(engine) as session:
        after = verify_workflow_mcp_rows(session)
    assert after.mismatches == []
    assert (after.pairs, after.workflows) == (3, 2)


def test_audit_ignores_configs_missing_from_catalogue(engine):
    save(make_workflow("wf", "a1", server(LIVE), server(GONE)))

    with Session(engine) as session:
        report = verify_workflow_mcp_rows(session)

    assert report.mismatches == []
    assert (report.pairs, report.workflows) == (1, 1)


def test_dry_run_writes_nothing_and_reports_what_a_real_run_would_rewrite(engine):
    drifted = save(make_workflow("drifted", "a1", server(LIVE), server(LIVE_2)))
    save(make_workflow("same", "a2", server(LIVE)))
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM workflow_mcp_servers WHERE workflow_id = :i AND position = 1"), {"i": drifted})
    before = rows(engine, drifted)

    report = run_workflow_mcp_resync(dry_run=True)

    assert report.dry_run is True
    assert report.result == ResyncResult(rewritten=1, unchanged=1, skipped=0)
    assert rows(engine, drifted) == before  # untouched
    assert report.verification.mismatches  # the audit still shows the drift

    real = run_workflow_mcp_resync()

    assert real.result == ResyncResult(rewritten=1, unchanged=1, skipped=0)
    assert real.verification.mismatches == []
    assert len(rows(engine, drifted)) == 2


def test_a_second_run_is_refused_while_the_lock_is_held_and_the_lock_is_released_afterwards(engine):
    save(make_workflow("wf", "a1", server(LIVE)))
    with engine.connect() as holder:
        holder = holder.execution_options(isolation_level="AUTOCOMMIT")
        assert holder.execute(text("SELECT pg_try_advisory_lock(:id)"), {"id": _RESYNC_LOCK_ID}).scalar()
        try:
            with pytest.raises(ResyncAlreadyRunning):
                run_workflow_mcp_resync()
        finally:
            holder.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": _RESYNC_LOCK_ID})

    assert run_workflow_mcp_resync().result.skipped == 0  # the refused call did not leave the lock behind
    assert run_workflow_mcp_resync().result.skipped == 0  # nor does a finished run
