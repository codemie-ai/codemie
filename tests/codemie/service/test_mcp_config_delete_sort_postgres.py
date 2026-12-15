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

"""MCP config delete guard and linked-count sort against Postgres (EPMCDME-16490, Task 11).

Delete: one transaction, config row locked, 409 with per-type counts while an enabled entry uses the config
(custom copies included), disabled rows removed, disabled custom copies lose only the id, an FK violation is a 409, any error deletes nothing, no version is created.
Sort: sum of linked assistants + skills before pagination, name tie-break, name order without counts.
"""

# ruff: noqa: F811  (the `pg_engine` fixture is imported from mcp_rows_pg_support)

from __future__ import annotations

import dataclasses
import threading
import time
import uuid
from unittest.mock import MagicMock, patch

import pytest
import yaml
from fastapi import status
from sqlalchemy import event, text
from sqlmodel import Session, select

from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.workflow_models.workflow_config import WorkflowConfig
from codemie.core.workflow_models.workflow_models import WorkflowMode
from codemie.repository.skill_repository import SkillRepository
from codemie.rest_api.models.assistant import Assistant, AssistantConfiguration
from codemie.rest_api.models.mcp_config import MCPConfig
from codemie.rest_api.models.skill import SkillVisibility
from codemie.service import mcp_config_service
from codemie.service.mcp_config_service import MCPConfigService
from tests.codemie.rest_api.models.mcp_rows_pg_support import (
    LIVE,
    LIVE_2,
    entry,
    pg_engine,  # noqa: F401 - fixture
    requires_pg,
)

pytestmark = requires_pg


def _add_assistant(entries=()) -> str:
    assistant = Assistant(
        name="assistant",
        description="d",
        system_prompt="p",
        llm_model_type="gpt-4o",
        project="proj-a",
        creator="owner",
        mcp_servers=list(entries),
    )
    assistant.save()
    return assistant.id


def _add_skill(entries=()) -> str:
    return SkillRepository.create(
        {
            "name": f"skill-{uuid.uuid4().hex[:8]}",
            "description": "d",
            "content": "c",
            "project": "proj-a",
            "visibility": SkillVisibility.PRIVATE,
            "created_by": {"id": "owner", "name": "owner", "username": "owner"},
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


def _config_exists(engine, config_id: str) -> bool:
    with engine.connect() as conn:
        return bool(conn.execute(text("SELECT 1 FROM mcp_configs WHERE id = :i"), {"i": config_id}).first())


def _rows(engine, table: str, columns: str = "name, enabled, use_custom_config, mcp_config_id") -> list[tuple]:
    with engine.connect() as conn:
        return [tuple(r) for r in conn.execute(text(f"SELECT {columns} FROM {table} ORDER BY name"))]


def _scalar(engine, sql: str):
    with engine.connect() as conn:
        return conn.execute(text(sql)).scalar()


def _delete_error(config_id: str) -> ExtendedHTTPException:
    with pytest.raises(ExtendedHTTPException) as exc:
        MCPConfigService.delete(config_id)
    return exc.value


def _with_overrides(monkeypatch, **overrides):
    """Replace fields of registry entries, keyed by response field."""
    types = tuple(
        dataclasses.replace(asset, **overrides.get(asset.response_field, {}))
        for asset in MCPConfigService.LINKED_ASSET_TYPES
    )
    monkeypatch.setattr(MCPConfigService, "LINKED_ASSET_TYPES", types)


_ALL_NULL = {"linked_assistants_count": None, "linked_skills_count": None, "linked_workflows_count": None}
_RETRY_MESSAGE = "MCP configuration was modified by another request while deleting. Nothing was deleted. Please retry."

# --- delete ----------------------------------------------------------------------------------------


def test_delete_removes_an_unlinked_config(pg_engine):
    assert MCPConfigService.delete(LIVE) == {"status": "deleted", "id": LIVE}

    assert not _config_exists(pg_engine, LIVE)
    assert _config_exists(pg_engine, LIVE_2)


def test_delete_unknown_config_is_404(pg_engine):
    assert _delete_error("nope").code == status.HTTP_404_NOT_FOUND


def test_delete_with_links_is_409_with_per_type_counts_and_changes_nothing(pg_engine):
    _add_assistant([entry("a", LIVE), entry("a-again", LIVE)])  # two rows, one assistant
    _add_assistant([entry("a", LIVE), entry("off", LIVE, enabled=False)])
    _add_skill([entry("s", LIVE), entry("copy", LIVE, custom=True, config={"command": "uvx"})])
    _add_workflow(assistants=[_wf_node("a1", entry("w", LIVE)), _wf_node("a2", entry("w", LIVE))])  # one workflow
    _add_workflow(assistants=[_wf_node("a1", entry("w", LIVE))], mode=WorkflowMode.AUTONOMOUS)
    _add_workflow(assistants=[_wf_node("a1", entry("w", LIVE), entry("w-off", LIVE_2, enabled=False))])
    before = (_rows(pg_engine, "assistant_mcp_servers"), _rows(pg_engine, "skill_mcp_servers"), _wf_rows(pg_engine))

    error = _delete_error(LIVE)

    assert error.code == status.HTTP_409_CONFLICT
    assert error.details == {"linked_assistants_count": 2, "linked_skills_count": 1, "linked_workflows_count": 3}
    assert "Assistants 2, Skills 1, Workflows 3" in error.message
    assert _config_exists(pg_engine, LIVE)
    after = (_rows(pg_engine, "assistant_mcp_servers"), _rows(pg_engine, "skill_mcp_servers"), _wf_rows(pg_engine))
    assert after == before


def _wf_rows(engine) -> list[tuple]:
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT node_id, enabled, use_custom_config, mcp_config_id FROM workflow_mcp_servers"))
        return sorted((tuple(r) for r in rows), key=repr)


@pytest.mark.parametrize("asset", ["assistant", "skill", "workflow"])
def test_a_single_link_of_any_type_blocks(pg_engine, asset):
    if asset == "workflow":
        _add_workflow(assistants=[_wf_node("a1", entry("x", LIVE))])
    else:
        (_add_assistant if asset == "assistant" else _add_skill)([entry("x", LIVE)])

    assert _delete_error(LIVE).code == status.HTTP_409_CONFLICT
    assert _config_exists(pg_engine, LIVE)


@pytest.mark.parametrize("asset", ["assistant", "skill", "workflow"])
def test_an_enabled_custom_copy_blocks_the_delete_and_keeps_its_id(pg_engine, asset):
    copy = entry("copy", LIVE, custom=True, config={"command": "uvx"})
    if asset == "workflow":
        _add_workflow(assistants=[_wf_node("a1", copy)])
    else:
        (_add_assistant if asset == "assistant" else _add_skill)([copy])

    error = _delete_error(LIVE)

    assert error.code == status.HTTP_409_CONFLICT
    assert error.details == {f"linked_{n}s_count": int(n == asset) for n in ("assistant", "skill", "workflow")}
    assert _config_exists(pg_engine, LIVE)
    assert _scalar(pg_engine, f"SELECT mcp_config_id FROM {asset}_mcp_servers") == LIVE


def test_delete_removes_disabled_rows_and_nulls_disabled_custom_copies(pg_engine):
    assistant_id = _add_assistant(
        [
            entry("off", LIVE, enabled=False),
            entry("copy-off", LIVE, custom=True, enabled=False, config={"command": "uvx"}),
            entry("other-link", LIVE_2),
            entry("bare", None, command="npx"),
        ]
    )
    _add_skill(
        [entry("off", LIVE, enabled=False), entry("copy", LIVE, custom=True, enabled=False, config={"command": "uvx"})]
    )
    _add_workflow(
        assistants=[
            _wf_node(
                "a1",
                entry("off", LIVE, enabled=False),
                entry("copy", LIVE, custom=True, enabled=False, config={"command": "uvx"}),
                entry("other-link", LIVE_2),
            )
        ]
    )

    MCPConfigService.delete(LIVE)

    assert not _config_exists(pg_engine, LIVE)
    assert _rows(pg_engine, "assistant_mcp_servers") == [
        ("bare", True, False, None),
        ("copy-off", False, True, None),
        ("other-link", True, False, LIVE_2),
    ]
    assert _rows(pg_engine, "skill_mcp_servers") == [("copy", False, True, None)]
    assert _wf_rows(pg_engine) == sorted([("a1", True, False, LIVE_2), ("a1", False, True, None)], key=repr)
    assert _scalar(pg_engine, f"SELECT count(*) FROM assistants WHERE id = '{assistant_id}'") == 1


def test_delete_creates_no_version_and_leaves_the_asset_untouched(pg_engine):
    assistant_id = _add_assistant(
        [entry("off", LIVE, enabled=False), entry("copy", LIVE, custom=True, enabled=False, config={"command": "uvx"})]
    )
    updated = _scalar(pg_engine, f"SELECT update_date FROM assistants WHERE id = '{assistant_id}'")

    MCPConfigService.delete(LIVE)

    with Session(pg_engine) as session:
        assert session.exec(select(AssistantConfiguration)).all() == []
    assert _scalar(pg_engine, f"SELECT update_date FROM assistants WHERE id = '{assistant_id}'") == updated


def test_removals_are_logged_with_asset_and_config_ids_only(pg_engine):
    assistant_id = _add_assistant(
        [
            entry("off", LIVE, enabled=False, arguments="SECRET-ARG"),
            entry("copy", LIVE, custom=True, enabled=False, config={"command": "uvx", "args": ["SECRET"]}),
        ]
    )

    with patch.object(mcp_config_service, "logger") as mock_logger:
        MCPConfigService.delete(LIVE)

    calls = mock_logger.info.call_args_list + mock_logger.warning.call_args_list
    lines = " ".join(str(c.args[0]) for c in calls)
    assert assistant_id in lines and LIVE in lines
    assert "SECRET" not in lines


def test_delete_locks_the_config_row_before_counting(pg_engine):
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(" ".join(statement.split()))

    event.listen(pg_engine, "before_cursor_execute", record)
    try:
        MCPConfigService.delete(LIVE)
    finally:
        event.remove(pg_engine, "before_cursor_execute", record)

    lock = next(s for s in statements if "FROM mcp_configs" in s and s.startswith("SELECT"))
    assert lock.endswith("FOR UPDATE")
    assert statements.index(lock) < next(i for i, s in enumerate(statements) if "assistant_mcp_servers" in s)


def test_a_writer_holding_the_config_share_lock_is_waited_for_and_its_link_blocks_the_delete(pg_engine):
    assistant_id = _add_assistant([])
    writer = pg_engine.connect()
    tx = writer.begin()
    writer.execute(text("SELECT id FROM mcp_configs WHERE id = :i FOR KEY SHARE"), {"i": LIVE})
    outcome: dict = {}

    def run():
        try:
            outcome["result"] = MCPConfigService.delete(LIVE)
        except ExtendedHTTPException as exc:
            outcome["error"] = exc

    thread = threading.Thread(target=run)
    thread.start()
    time.sleep(1.0)
    assert thread.is_alive(), "delete must wait for the writer's lock on the config row"
    writer.execute(
        text(
            "INSERT INTO assistant_mcp_servers (id, position, mcp_config_id, enabled, use_custom_config, name, options,"
            " assistant_id) VALUES (:id, 0, :c, true, false, 'late', '{}'::jsonb, :a)"
        ),
        {"id": str(uuid.uuid4()), "c": LIVE, "a": assistant_id},
    )
    tx.commit()
    writer.close()
    thread.join(timeout=15)

    assert "result" not in outcome
    assert outcome["error"].code == status.HTTP_409_CONFLICT
    assert outcome["error"].details == {
        "linked_assistants_count": 1,
        "linked_skills_count": 0,
        "linked_workflows_count": 0,
    }
    assert _config_exists(pg_engine, LIVE)


def test_an_fk_violation_at_the_end_is_a_409_and_deletes_nothing(pg_engine, monkeypatch):
    # The count says "no links" (stale), but a link row exists: RESTRICT rejects the config delete.
    _add_assistant([entry("link", LIVE), entry("off", LIVE, enabled=False)])

    def zero(session, ids):
        return dict.fromkeys(ids, 0)

    _with_overrides(
        monkeypatch,
        linked_assistants_count={"counter": lambda: zero},
        linked_skills_count={"counter": lambda: zero},
        linked_workflows_count={"counter": lambda: zero},
    )

    error = _delete_error(LIVE)

    assert error.code == status.HTTP_409_CONFLICT
    assert error.message == _RETRY_MESSAGE
    assert error.details == _ALL_NULL
    assert _config_exists(pg_engine, LIVE)
    # the "off" row was cleaned inside the failed transaction: it must be back
    assert _rows(pg_engine, "assistant_mcp_servers") == [("link", True, False, LIVE), ("off", False, False, LIVE)]


def test_a_non_fk_integrity_error_is_not_reported_as_a_concurrent_modification(pg_engine, monkeypatch):
    from sqlalchemy.exc import IntegrityError

    class _UniqueViolation(Exception):
        pgcode = "23505"

    def boom(session, config_id):
        raise IntegrityError("DELETE", {}, _UniqueViolation("duplicate key"))

    monkeypatch.setattr(MCPConfigService, "_clear_unused_rows", classmethod(lambda cls, s, c: boom(s, c)))

    with pytest.raises(IntegrityError):
        MCPConfigService.delete(LIVE)

    assert _config_exists(pg_engine, LIVE)


def test_a_stale_count_never_strips_the_id_from_an_enabled_custom_copy(pg_engine, monkeypatch):
    _add_assistant([entry("copy", LIVE, custom=True, config={"command": "uvx"})])

    def zero(session, ids):
        return dict.fromkeys(ids, 0)

    _with_overrides(monkeypatch, linked_assistants_count={"counter": lambda: zero})

    error = _delete_error(LIVE)

    assert error.code == status.HTTP_409_CONFLICT
    assert error.message == _RETRY_MESSAGE
    assert error.details == _ALL_NULL
    assert _rows(pg_engine, "assistant_mcp_servers") == [("copy", True, True, LIVE)]


def _guard_then(later):
    """Counter factory: zeros for the first (in-transaction guard) call, `later(ids)` afterwards."""
    calls: list[int] = []

    def counter(session, ids):
        calls.append(1)
        return dict.fromkeys(ids, 0) if len(calls) == 1 else later(ids)

    return lambda: counter


def test_an_fk_violation_recounts_and_reports_the_real_counts(pg_engine, monkeypatch):
    _add_assistant([entry("link", LIVE), entry("off", LIVE, enabled=False)])
    _with_overrides(monkeypatch, linked_assistants_count={"counter": _guard_then(lambda ids: dict.fromkeys(ids, 1))})

    error = _delete_error(LIVE)

    assert error.code == status.HTTP_409_CONFLICT
    assert error.details == {"linked_assistants_count": 1, "linked_skills_count": 0, "linked_workflows_count": 0}
    assert error.message == "Cannot delete MCP configuration in use: Assistants 1, Skills 0, Workflows 0"
    assert _config_exists(pg_engine, LIVE)
    assert _rows(pg_engine, "assistant_mcp_servers") == [("link", True, False, LIVE), ("off", False, False, LIVE)]


def test_an_fk_violation_with_an_unreadable_type_reports_all_null_never_a_mix(pg_engine, monkeypatch):
    _add_assistant([entry("link", LIVE), entry("off", LIVE, enabled=False)])

    def broken(ids):
        raise RuntimeError("count failed")

    _with_overrides(
        monkeypatch,
        linked_assistants_count={"counter": _guard_then(lambda ids: dict.fromkeys(ids, 1))},
        linked_skills_count={"counter": _guard_then(broken)},
    )

    error = _delete_error(LIVE)

    assert error.code == status.HTTP_409_CONFLICT
    assert error.details == _ALL_NULL
    assert error.message == _RETRY_MESSAGE
    assert _config_exists(pg_engine, LIVE)
    assert _rows(pg_engine, "assistant_mcp_servers") == [("link", True, False, LIVE), ("off", False, False, LIVE)]


def test_an_error_after_the_first_cleanup_deletes_nothing(pg_engine, monkeypatch):
    _add_assistant(
        [entry("off", LIVE, enabled=False), entry("copy", LIVE, custom=True, enabled=False, config={"command": "uvx"})]
    )
    _add_skill([entry("off", LIVE, enabled=False)])

    class _BrokenRowModel:
        def __getattr__(self, name):
            raise RuntimeError("skill row model failed")

    _with_overrides(monkeypatch, linked_skills_count={"row_model": _BrokenRowModel()})

    with pytest.raises(RuntimeError):
        MCPConfigService.delete(LIVE)

    assert _config_exists(pg_engine, LIVE)
    assert _rows(pg_engine, "assistant_mcp_servers") == [("copy", False, True, LIVE), ("off", False, False, LIVE)]
    assert _rows(pg_engine, "skill_mcp_servers") == [("off", False, False, LIVE)]


def test_a_failing_count_stops_the_delete_and_changes_nothing(pg_engine, monkeypatch):
    _add_assistant([entry("off", LIVE, enabled=False)])

    def broken():
        raise RuntimeError("count failed")

    _with_overrides(monkeypatch, linked_assistants_count={"counter": broken})

    with pytest.raises(RuntimeError):
        MCPConfigService.delete(LIVE)

    assert _config_exists(pg_engine, LIVE)
    assert _rows(pg_engine, "assistant_mcp_servers") == [("off", False, False, LIVE)]


# --- sort ------------------------------------------------------------------------------------------


def _configure(engine, names: dict[str, str]) -> None:
    """Rename existing configs and add the missing ones: {id: name}."""
    with Session(engine) as session:
        for config_id, name in names.items():
            config = session.get(MCPConfig, config_id)
            if config is None:
                session.add(MCPConfig(id=config_id, name=name, user_id="u1", is_public=True, is_active=True))
            else:
                config.name = name
        session.commit()


def _order(**kwargs) -> list[str]:
    kwargs.setdefault("include_counts", True)
    return [c.id for c in MCPConfigService.list_configs(user=MagicMock(), **kwargs).configs]


@pytest.fixture
def sorted_setup(pg_engine):
    """Link counts: cfg-a 1 (a custom copy; the disabled row is not counted), cfg-b 3, cfg-c 1,
    cfg-d 3 (one skill, two workflows), live and live-2 0."""
    _configure(
        pg_engine,
        {
            LIVE: "zz-live",
            LIVE_2: "zz-live-2",
            "cfg-a": "alpha",
            "cfg-b": "bravo",
            "cfg-c": "charlie",
            "cfg-d": "delta",
        },
    )
    _add_assistant([entry("x", "cfg-b")])
    _add_assistant([entry("x", "cfg-b"), entry("y", "cfg-c")])
    _add_skill([entry("x", "cfg-b"), entry("y", "cfg-d"), entry("off", "cfg-a", enabled=False)])
    _add_skill([entry("copy", "cfg-a", custom=True, config={"command": "uvx"})])
    _add_workflow(assistants=[_wf_node("w", entry("x", "cfg-d"), entry("y", "cfg-d"))])
    _add_workflow(assistants=[_wf_node("w", entry("x", "cfg-d"))], mode=WorkflowMode.AUTONOMOUS)
    return pg_engine


def test_sort_desc_by_sum_with_name_tie_break(sorted_setup):
    assert _order(sort_by_usage="desc") == ["cfg-b", "cfg-d", "cfg-a", "cfg-c", LIVE, LIVE_2]


def test_sort_asc_by_sum_with_name_tie_break(sorted_setup):
    assert _order(sort_by_usage="asc") == [LIVE, LIVE_2, "cfg-a", "cfg-c", "cfg-b", "cfg-d"]


def test_sort_applies_before_pagination_and_total_is_unchanged(sorted_setup):
    kwargs = {"user": MagicMock(), "per_page": 2, "include_counts": True, "sort_by_usage": "desc"}
    page0 = MCPConfigService.list_configs(page=0, **kwargs)
    page1 = MCPConfigService.list_configs(page=1, **kwargs)

    assert [c.id for c in page0.configs] == ["cfg-b", "cfg-d"]
    assert [c.id for c in page1.configs] == ["cfg-a", "cfg-c"]
    assert page0.total == page1.total == 6
    assert (page0.configs[0].linked_assistants_count, page0.configs[0].linked_skills_count) == (2, 1)
    assert page0.configs[1].linked_workflows_count == 2


def test_sort_respects_the_search_filter(sorted_setup):
    assert _order(sort_by_usage="desc", search="a") == ["cfg-b", "cfg-d", "cfg-a", "cfg-c"]


def test_without_a_sort_request_the_order_is_by_name(sorted_setup):
    assert _order() == ["cfg-a", "cfg-b", "cfg-c", "cfg-d", LIVE, LIVE_2]


def test_non_admin_sort_request_is_by_name_and_runs_no_count(sorted_setup):
    with patch.object(MCPConfigService, "_linked_counts") as counts:
        order = _order(sort_by_usage="desc", include_counts=False)

    assert order == ["cfg-a", "cfg-b", "cfg-c", "cfg-d", LIVE, LIVE_2]
    counts.assert_not_called()


def test_count_failure_falls_back_to_name_order(sorted_setup, monkeypatch):
    def broken():
        raise RuntimeError("count failed")

    _with_overrides(monkeypatch, linked_skills_count={"counter": broken})

    assert _order(sort_by_usage="desc") == ["cfg-a", "cfg-b", "cfg-c", "cfg-d", LIVE, LIVE_2]
