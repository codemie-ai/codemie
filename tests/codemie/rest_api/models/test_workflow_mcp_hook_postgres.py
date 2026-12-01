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

"""The `before_flush` hook on `WorkflowConfig` fills `workflow_mcp_servers` in the saving transaction (EPMCDME-16640).

Gated on TEST_LOCAL_PG_URL (pytest.ini pins PG_URL to a dead port). Each test works in its own schema.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest
import yaml
from pydantic.json import pydantic_encoder
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, SQLModel

from codemie.clients import postgres
from codemie.core.exceptions import ValidationException
from codemie.core.workflow_models.workflow_config import (
    BedrockFlowData,
    WorkflowConfig,
    WorkflowConfigTemplate,
    YamlConfigHistory,
)
from codemie.core.workflow_models.workflow_models import WorkflowErrorFormat, WorkflowMode
from codemie.rest_api.models.mcp_config import MCPConfig
from codemie.rest_api.models.mcp_server_rows import WorkflowMcpServer
from codemie.rest_api.models.user_management import UserDB
from codemie.service.workflow.workflow_version_service import WorkflowVersionService

_URL = os.environ.get("TEST_LOCAL_PG_URL", "")
pytestmark = pytest.mark.skipif(not _URL, reason="TEST_LOCAL_PG_URL is not set: no database to run against")

LIVE = "cfg-live"
LIVE_2 = "cfg-live-2"
GONE = "cfg-gone"  # never in the catalogue, like an id whose config was deleted
PRIVATE = "cfg-private"  # in the catalogue but not public: not usable by this author

_ROW_COLUMNS = "node_kind, node_id, position, mcp_config_id, enabled, use_custom_config"


def _engine_url() -> str:
    return _URL.replace("postgresql://", "postgresql+psycopg2://", 1)


@pytest.fixture
def engine(monkeypatch):
    schema = f"wfmcp16640_{uuid.uuid4().hex[:12]}"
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
        json_serializer=lambda v: json.dumps(v, default=pydantic_encoder),  # as PostgresClient does
    )
    try:
        SQLModel.metadata.create_all(
            engine,
            tables=[UserDB.__table__, MCPConfig.__table__, WorkflowConfig.__table__, WorkflowMcpServer.__table__],
        )
        monkeypatch.setattr(postgres.PostgresClient, "get_engine", classmethod(lambda cls: engine))
        for config_id in (LIVE, LIVE_2):
            add_config(engine, config_id)
        add_config(engine, PRIVATE, public=False)
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


def add_config(engine, config_id: str, public: bool = True) -> None:
    with Session(engine) as session:
        session.add(MCPConfig(id=config_id, name=config_id, user_id="u1", is_public=public, is_active=True))
        session.commit()


def server(config_id: str | None = LIVE, *, enabled: bool = True, custom: bool = False) -> dict:
    return {"name": f"srv-{config_id}", "mcp_config_id": config_id, "enabled": enabled, "use_custom_config": custom}


def assistant(node_id: str | None, *servers: dict) -> dict:
    return {"id": node_id, "name": node_id or "anon", "model": "gpt", "mcp_servers": list(servers)}


def make_yaml(assistants: list[dict], tools: list[dict] | None = None) -> str:
    return yaml.safe_dump({"assistants": assistants, "tools": tools or [], "states": []})


def make_workflow(assistants: list[dict], tools: list[dict] | None = None, **kwargs) -> WorkflowConfig:
    return WorkflowConfig(
        name=kwargs.pop("name", "wf"),
        description="d",
        assistants=assistants,
        tools=tools or [],
        yaml_config=make_yaml(assistants, tools),
        **kwargs,
    )


def rows(engine, workflow_id: str) -> list[tuple]:
    with engine.connect() as conn:
        found = conn.execute(
            text(
                f"SELECT {_ROW_COLUMNS} FROM workflow_mcp_servers WHERE workflow_id = :i "
                "ORDER BY node_kind, node_id, position"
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


def total(engine, table: str) -> int:
    with engine.connect() as conn:
        return conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()


def save(workflow: WorkflowConfig) -> str:
    workflow.save(refresh=True)
    return workflow.id


def test_create_writes_one_row_per_node_and_entry(engine):
    wf = make_workflow(
        [assistant("a1", server(LIVE), server(LIVE_2, enabled=False)), assistant("a2", server(LIVE))],
        [{"id": "t1", "tool": "x", "mcp_server": server(LIVE)}],
    )

    wf_id = save(wf)

    assert rows(engine, wf_id) == [
        ("assistant", "a1", 0, LIVE, True, False),
        ("assistant", "a1", 1, LIVE_2, False, False),
        ("assistant", "a2", 0, LIVE, True, False),
        ("tool", "t1", 0, LIVE, True, False),
    ]


def test_node_without_id_gets_a_row_and_assistant_id_reference_none(engine):
    wf_id = save(make_workflow([assistant(None, server(LIVE)), {"id": "ref", "assistant_id": "other-asst"}]))

    assert rows(engine, wf_id) == [("assistant", None, 0, LIVE, True, False)]


def test_update_replaces_rows(engine):
    wf_id = save(make_workflow([assistant("a1", server(LIVE))]))
    stored = WorkflowConfig.find_by_id(wf_id)
    stored.yaml_config = make_yaml([assistant("a1", server(LIVE_2))])
    stored.parse_execution_config()

    stored.update()

    assert rows(engine, wf_id) == [("assistant", "a1", 0, LIVE_2, True, False)]


def test_update_with_only_yaml_changed_is_parsed_by_the_hook(engine):
    wf_id = save(make_workflow([assistant("a1", server(LIVE))]))
    stored = WorkflowConfig.find_by_id(wf_id)
    stored.yaml_config = make_yaml([assistant("a1", server(LIVE_2))])

    stored.update()

    assert rows(engine, wf_id) == [("assistant", "a1", 0, LIVE_2, True, False)]


def test_explicit_and_implicit_parse_do_not_double_parse(engine):
    wf_id = save(make_workflow([assistant("a1", server(LIVE))]))
    stored = WorkflowConfig.find_by_id(wf_id)
    stored.yaml_config = make_yaml([assistant("a1", server(LIVE_2))])
    real_parse = WorkflowConfig.parse_execution_config
    calls = []

    def counting(self):
        calls.append(1)
        return real_parse(self)

    with patch.object(WorkflowConfig, "parse_execution_config", counting):
        stored.parse_execution_config()
        stored.update()

    assert len(calls) == 1
    assert rows(engine, wf_id) == [("assistant", "a1", 0, LIVE_2, True, False)]


def test_autonomous_workflow_gets_rows(engine):
    wf_id = save(make_workflow([assistant("a1", server(LIVE))], mode=WorkflowMode.AUTONOMOUS))

    assert rows(engine, wf_id) == [("assistant", "a1", 0, LIVE, True, False)]


def test_deleted_id_on_save_drops_link_and_disabled_and_custom_copy_loses_the_id(engine):
    wf_id = save(make_workflow([assistant("a1", server(GONE), server(GONE, custom=True), server(GONE, enabled=False))]))

    assert rows(engine, wf_id) == [("assistant", "a1", 1, None, True, True)]


def test_rollback_persists_restore_output_and_tolerates_deleted_id(engine):
    old_yaml = make_yaml([assistant("a1", server(LIVE_2)), assistant("a2", server(GONE))])
    wf_id = save(make_workflow([assistant("a1", server(LIVE))]))
    stored = WorkflowConfig.find_by_id(wf_id)
    stored.yaml_config_history = [YamlConfigHistory(yaml_config=old_yaml, date=datetime.now())]
    user = MagicMock()
    user.as_user_model.return_value = None

    with patch.object(WorkflowVersionService, "_validate_restored_workflow"):
        WorkflowVersionService.rollback_to_version(stored, 0, user)

    got = rows(engine, wf_id)
    assert ("assistant", "a1", 0, LIVE_2, True, False) in got
    assert all(r[3] != GONE for r in got)


def test_preconfigured_workflow_gets_rows(engine):
    from external.deployment_scripts import preconfigured_workflows as module

    assistants = [assistant("a1", server(LIVE))]
    template = MagicMock(spec=WorkflowConfigTemplate)
    template.name = "Tmpl"
    template.model_dump.return_value = {
        "name": "Flow",
        "description": "d",
        "project": "proj",
        "assistants": assistants,
        "tools": [],
        "yaml_config": make_yaml(assistants),
    }

    with (
        patch.object(module, "WorkflowConfigIndexService") as index,
        patch.object(module, "workflow_service") as service,
        patch.object(module, "patch_template_with_real_assistant_ids"),
        patch.object(module, "disable_unavailable_mcp_links", return_value=True),
    ):
        index.find_workflows_by_filters.return_value = []
        service.get_prebuilt_workflow_by_slug.return_value = template
        module.create_preconfigured_workflow("slug", "Flow", "proj")

    with engine.connect() as conn:
        wf_id = conn.execute(text("SELECT id FROM workflows WHERE name = 'Flow'")).scalar_one()
    assert rows(engine, wf_id) == [("assistant", "a1", 0, LIVE, True, False)]


def test_service_create_workflow_writes_rows(engine):
    from codemie.service.workflow_service import WorkflowService

    user = MagicMock()
    user.as_user_model.return_value = None

    with (
        patch("codemie.service.workflow_service.ensure_application_exists"),
        patch("codemie.service.workflow_service.WorkflowMonitoringService"),
    ):
        created = WorkflowService().create_workflow(make_workflow([assistant("a1", server(LIVE))]), user)

    assert rows(engine, created.id) == [("assistant", "a1", 0, LIVE, True, False)]


def test_hook_failure_fails_the_save_and_leaves_nothing(engine):
    wf = make_workflow([assistant("a1", server(LIVE))])

    with patch("codemie.service.mcp.access_control.rebuild_workflow_rows", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError, match="boom"):
            wf.save()

    assert total(engine, "workflows") == 0
    assert total(engine, "workflow_mcp_servers") == 0


def test_hook_failure_on_update_keeps_old_workflow_and_rows(engine):
    wf_id = save(make_workflow([assistant("a1", server(LIVE))]))
    stored = WorkflowConfig.find_by_id(wf_id)
    stored.yaml_config = make_yaml([assistant("a1", server(LIVE_2))])
    stored.parse_execution_config()

    with patch("codemie.service.mcp.access_control.rebuild_workflow_rows", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError):
            stored.update()

    assert rows(engine, wf_id) == [("assistant", "a1", 0, LIVE, True, False)]
    assert LIVE_2 not in WorkflowConfig.find_by_id(wf_id).yaml_config


def test_concurrent_saves_of_one_workflow_leave_no_duplicates(engine):
    wf_id = save(make_workflow([assistant("a1", server(LIVE), server(LIVE_2))]))
    errors: list[Exception] = []

    def worker(target: str):
        try:
            stored = WorkflowConfig.find_by_id(wf_id)
            stored.yaml_config = make_yaml([assistant("a1", server(target), server(LIVE_2))])
            stored.parse_execution_config()
            stored.update()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(t,)) for t in (LIVE, LIVE_2, LIVE, LIVE_2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    got = rows(engine, wf_id)
    assert len(got) == 2
    assert [r[2] for r in got] == [0, 1]


def test_config_delete_racing_a_save_never_raises_integrity_error(engine):
    add_config(engine, "cfg-racing")
    deleter = Session(engine)
    deleter.execute(text("DELETE FROM mcp_configs WHERE id = 'cfg-racing'"))  # uncommitted, holds the row lock
    outcome: dict = {}

    def saver():
        try:
            outcome["id"] = save(make_workflow([assistant("a1", server("cfg-racing"), server(LIVE))]))
        except Exception as exc:  # noqa: BLE001
            outcome["error"] = exc

    thread = threading.Thread(target=saver)
    thread.start()
    time.sleep(1.0)
    deleter.commit()
    deleter.close()
    thread.join(timeout=20)

    assert "error" not in outcome
    assert rows(engine, outcome["id"]) == [("assistant", "a1", 1, LIVE, True, False)]


def test_bedrock_save_writes_no_rows_and_skips_rebuild(engine):
    wf = WorkflowConfig(
        name="bedrock",
        description="d",
        bedrock=BedrockFlowData(bedrock_flow_id="f", bedrock_flow_alias_id="al", bedrock_aws_settings_id="s"),
    )

    with patch("codemie.service.mcp.access_control.rebuild_workflow_rows") as rebuild:
        wf_id = save(wf)

    rebuild.assert_not_called()
    assert rows(engine, wf_id) == []


def test_schema_url_update_changes_no_rows(engine):
    wf_id = save(make_workflow([assistant("a1", server(LIVE))]))
    before = row_ids(engine, wf_id)
    stored = WorkflowConfig.find_by_id(wf_id)
    stored.schema_url = "https://example.test/schema.svg"

    with patch("codemie.service.mcp.access_control.rebuild_workflow_rows") as rebuild:
        stored.update()

    rebuild.assert_not_called()
    assert row_ids(engine, wf_id) == before


def test_llm_retirement_write_changes_no_rows(engine):
    from codemie.service.llm_retirement_service import LLMRetirementService

    wf_id = save(make_workflow([assistant("a1", server(LIVE))]))
    before = row_ids(engine, wf_id)

    with Session(engine) as session:
        updated, _ = LLMRetirementService._retire_workflows(session, "gpt", "gpt-new")
        session.commit()

    assert updated == 1
    assert row_ids(engine, wf_id) == before
    assert WorkflowConfig.find_by_id(wf_id).assistants[0].model == "gpt-new"


def test_create_with_a_config_the_author_cannot_use_is_rejected_with_zero_rows(engine):
    from codemie.rest_api.routers.workflow import _persist_and_finalize_new_workflow

    payload = {
        "name": "wf",
        "description": "d",
        "assistants": [assistant("a1", server(PRIVATE))],
        "yaml_config": make_yaml([assistant("a1", server(PRIVATE))]),
    }
    request = MagicMock()
    request.model_dump.return_value = payload
    request.categories = None

    with pytest.raises(ValidationException):
        _persist_and_finalize_new_workflow(
            make_workflow([assistant("a1", server(PRIVATE))]),
            request,
            payload,
            MagicMock(),
            MagicMock(),
            WorkflowErrorFormat.STRING,
        )

    assert total(engine, "workflows") == 0
    assert total(engine, "workflow_mcp_servers") == 0


def _generate(engine, config_id: str):
    """Run the generator with persist=True on a result that names `config_id`; the graph and LLM are stubbed."""
    from codemie.core.workflow_models.workflow_models import CreateWorkflowRequest
    from codemie.service.workflow_generator_service import WorkflowGeneratorService

    result = CreateWorkflowRequest(
        name="Generated",
        description="d",
        project="demo",
        assistants=[assistant("a1", server(config_id))],
        yaml_config=make_yaml([assistant("a1", server(config_id))]),
    )
    graph = MagicMock()
    graph.run.return_value = {"result": result, "error": None, "validation_errors": []}
    user = MagicMock()
    user.id = "u1"
    user.name = "U"
    user.current_project = "demo"
    user.as_user_model.return_value = None
    with (
        patch("codemie.service.workflow_generator_service.WorkflowGeneratorGraph", return_value=graph),
        patch("codemie.service.workflow_generator_service.ToolsInfoService") as tools,
        patch("codemie.service.workflow_generator_service.llm_service"),
        patch("codemie.service.workflow_generator_service.GuardrailService"),
        patch("codemie.service.workflow_generator_service.emit_llm_token_metric"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow"),
        patch("codemie.service.workflow_service.ensure_application_exists"),
        patch("codemie.service.workflow_service.WorkflowMonitoringService"),
    ):
        tools.get_tools_info.return_value = []
        return WorkflowGeneratorService.generate(nl_query="t", user=user, persist=True)


def test_generator_persist_true_writes_rows(engine):
    response = _generate(engine, LIVE)

    assert rows(engine, response.workflow_id) == [("assistant", "a1", 0, LIVE, True, False)]


def test_generator_rejects_a_config_the_author_cannot_use_with_zero_rows(engine):
    with pytest.raises(ValidationException):
        _generate(engine, PRIVATE)

    assert total(engine, "workflows") == 0
    assert total(engine, "workflow_mcp_servers") == 0


def test_backfill_gives_the_same_rows_as_a_normal_save(engine):
    import importlib.util
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    path = (
        Path(__file__).resolve().parents[4] / "src/external/alembic/versions/c3a9f1e5b7d2_add_workflow_mcp_servers.py"
    )
    spec = importlib.util.spec_from_file_location("wf_mcp_migration_for_parity", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    fixtures = [
        make_workflow(
            [
                assistant("a1", server(LIVE), server(GONE), server(GONE, enabled=False)),
                assistant("a2", server(GONE, custom=True)),
                assistant(None, server(LIVE_2)),
                {"id": "ref", "assistant_id": "other-asst"},
            ],
            [
                {"id": "t1", "tool": "x", "mcp_server": server(LIVE)},
                {"id": "t2", "tool": "x", "mcp_server": server(GONE)},
            ],
            name="dirty",
        ),
        make_workflow([], name="empty"),
    ]
    ids = [save(wf) for wf in fixtures]
    saved = {wf_id: sorted(rows(engine, wf_id), key=repr) for wf_id in ids}

    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            migration.backfill_rows()

    assert saved[ids[0]]  # the fixture really produces rows
    assert {wf_id: sorted(rows(engine, wf_id), key=repr) for wf_id in ids} == saved
