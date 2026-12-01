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

"""Delete rule on every write of assistant and skill MCP server rows (EPMCDME-16490).

A custom copy whose catalogue id is gone is stored with a NULL id; any other entry (link or disabled)
whose catalogue id is gone is not stored; existing ids and entries without an id are untouched.
Gated on TEST_LOCAL_PG_URL (pytest.ini pins PG_URL to a dead port). Each test works in its own schema.
"""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, SQLModel, select

from codemie.clients import postgres
from codemie.clients.postgres import transactional_session
from codemie.repository.skill_repository import SkillRepository
from codemie.rest_api.models import mcp_rows
from codemie.rest_api.models.assistant import Assistant, AssistantConfiguration, MCPServerDetails
from codemie.rest_api.models.mcp_config import MCPConfig
from codemie.rest_api.models.mcp_server_rows import AssistantMcpServer, SkillMcpServer
from codemie.rest_api.models.skill import Skill
from codemie.rest_api.models.user_management import UserDB
from codemie.service.assistant.assistant_version_service import AssistantVersionService

_URL = os.environ.get("TEST_LOCAL_PG_URL", "")
pytestmark = pytest.mark.skipif(not _URL, reason="TEST_LOCAL_PG_URL is not set: no database to run against")

LIVE = "cfg-live"
GONE = "cfg-gone"  # never in the catalogue, like an id whose config was deleted


def _engine_url() -> str:
    return _URL.replace("postgresql://", "postgresql+psycopg2://", 1)


@pytest.fixture
def engine(monkeypatch):
    schema = f"mcpdel16490_{uuid.uuid4().hex[:12]}"
    admin = create_engine(_engine_url())
    try:
        with admin.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
    except IntegrityError:  # another xdist worker created it first
        pass
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(_engine_url(), connect_args={"options": f"-csearch_path={schema},public"})
    try:
        tables = [
            UserDB.__table__,
            MCPConfig.__table__,
            Assistant.__table__,
            AssistantConfiguration.__table__,
            Skill.__table__,
            AssistantMcpServer.__table__,
            SkillMcpServer.__table__,
        ]
        SQLModel.metadata.create_all(engine, tables=tables)
        monkeypatch.setattr(postgres.PostgresClient, "get_engine", classmethod(lambda cls: engine))
        _add_config(engine, LIVE)
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


def _add_config(engine, config_id: str) -> None:
    with Session(engine) as session:
        session.add(MCPConfig(id=config_id, name=config_id, user_id="u1"))
        session.commit()


def _entry(name: str, mcp_config_id: str | None, *, enabled: bool = True, custom: bool = False) -> dict:
    return {"name": name, "enabled": enabled, "use_custom_config": custom, "mcp_config_id": mcp_config_id}


def _mixed_entries() -> list[dict]:
    """Every case: live link, gone link, gone disabled, gone custom (enabled and not), no id, empty id."""
    return [
        _entry("live-link", LIVE),
        _entry("gone-link", GONE),
        _entry("gone-disabled", GONE, enabled=False),
        _entry("gone-custom", GONE, custom=True),
        _entry("gone-custom-off", GONE, enabled=False, custom=True),
        _entry("no-id", None),
        _entry("live-custom", LIVE, custom=True),
    ]


# What the rule stores for _mixed_entries(), in position order: (name, mcp_config_id)
_EXPECTED = [
    ("live-link", LIVE),
    ("gone-custom", None),
    ("gone-custom-off", None),
    ("no-id", None),
    ("live-custom", LIVE),
]


def _db_rows(engine, table: str, fk: str, asset_id: str) -> list[tuple]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(f"SELECT name, mcp_config_id FROM {table} WHERE {fk} = :i ORDER BY position"), {"i": asset_id}
        ).all()
    return [tuple(r) for r in rows]


def _assistant_rows(engine, assistant_id: str) -> list[tuple]:
    return _db_rows(engine, "assistant_mcp_servers", "assistant_id", assistant_id)


def _skill_rows(engine, skill_id: str) -> list[tuple]:
    return _db_rows(engine, "skill_mcp_servers", "skill_id", skill_id)


def _new_assistant(entries) -> Assistant:
    return Assistant(name="a", description="d", system_prompt="p", mcp_servers=entries)


def _reload_assistant(engine, assistant_id: str) -> Assistant:
    with Session(engine) as session:
        return session.exec(select(Assistant).where(Assistant.id == assistant_id)).one()


def _delete_config(engine, config_id: str) -> None:
    """Another writer removes the config and every row that pointed at it."""
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM assistant_mcp_servers WHERE mcp_config_id = :c"), {"c": config_id})
        conn.execute(text("DELETE FROM skill_mcp_servers WHERE mcp_config_id = :c"), {"c": config_id})
        conn.execute(text("DELETE FROM mcp_configs WHERE id = :c"), {"c": config_id})


class _Statements:
    """Records the SQL the engine runs while active."""

    def __init__(self, engine):
        self.engine = engine
        self.sql: list[str] = []

    def _record(self, conn, cursor, statement, parameters, context, executemany):
        self.sql.append(" ".join(statement.split()))

    def __enter__(self):
        event.listen(self.engine, "before_cursor_execute", self._record)
        return self

    def __exit__(self, *exc):
        event.remove(self.engine, "before_cursor_execute", self._record)

    @property
    def lock_queries(self) -> list[str]:
        return [s for s in self.sql if "FROM mcp_configs" in s]


# --- assistant write paths ---------------------------------------------------------------------


def test_create_applies_rule(engine):
    assistant = _new_assistant(_mixed_entries())
    assistant.save()

    assert _assistant_rows(engine, assistant.id) == _EXPECTED


def test_import_like_create_from_exported_dict_applies_rule(engine):
    exported = _new_assistant([]).model_dump(exclude={"id"})
    exported["mcp_servers"] = _mixed_entries()  # an export from another install: plain dicts

    imported = Assistant(**exported)
    imported.save()

    assert _assistant_rows(engine, imported.id) == _EXPECTED
    loaded = _reload_assistant(engine, imported.id)
    assert [(e.name, e.mcp_config_id) for e in loaded.mcp_servers] == _EXPECTED


def test_update_applies_rule(engine):
    assistant = _new_assistant([_entry("start", LIVE)])
    assistant.save()

    loaded = _reload_assistant(engine, assistant.id)
    loaded.mcp_servers = _mixed_entries()
    loaded.update()

    assert _assistant_rows(engine, assistant.id) == _EXPECTED


def test_rollback_from_snapshot_applies_rule(engine):
    assistant = _new_assistant([_entry("current", LIVE)])
    assistant.save()
    snapshot = AssistantConfiguration(
        assistant_id=assistant.id,
        version_number=1,
        description="old",
        system_prompt="old prompt",
        mcp_servers=[MCPServerDetails(**e) for e in _mixed_entries()],
    )

    live = _reload_assistant(engine, assistant.id)
    AssistantVersionService.update_assistant_config_fields(live, snapshot)
    live.update()

    assert _assistant_rows(engine, assistant.id) == _EXPECTED
    assert _reload_assistant(engine, assistant.id).system_prompt == "old prompt"


def test_stale_editor_update_after_config_deleted_applies_rule(engine):
    _add_config(engine, "cfg-doomed")
    assistant = _new_assistant(
        [
            _entry("link", "cfg-doomed"),
            _entry("disabled", "cfg-doomed", enabled=False),
            _entry("custom", "cfg-doomed", custom=True),
            _entry("other", LIVE),
        ]
    )
    assistant.save()
    stale = _reload_assistant(engine, assistant.id)  # an editor opened it before the delete

    _delete_config(engine, "cfg-doomed")
    stale.description = "edited"
    stale.update()  # no 500: the stale rows are re-inserted through the rule

    assert _assistant_rows(engine, assistant.id) == [("custom", None), ("other", LIVE)]
    assert _reload_assistant(engine, assistant.id).description == "edited"


def test_joined_transactional_session_applies_rule_at_outer_commit(engine):
    assistant = _new_assistant([_entry("start", LIVE)])
    assistant.save()

    with transactional_session():
        loaded = _reload_assistant(engine, assistant.id)
        loaded.mcp_servers = _mixed_entries()
        loaded.update()

    assert _assistant_rows(engine, assistant.id) == _EXPECTED


def test_entries_with_live_or_no_ids_are_untouched(engine):
    entries = [_entry("live", LIVE), _entry("none", None), _entry("empty", ""), _entry("off", LIVE, enabled=False)]
    assistant = _new_assistant(entries)
    assistant.save()

    assert _assistant_rows(engine, assistant.id) == [("live", LIVE), ("none", None), ("empty", None), ("off", LIVE)]


# --- skill write paths -------------------------------------------------------------------------


def test_skill_save_applies_rule(engine):
    skill = Skill(name="s", description="d", content="c", mcp_servers=_mixed_entries())
    skill.save()

    assert _skill_rows(engine, skill.id) == _EXPECTED


def test_skill_repository_dict_create_and_update_apply_rule(engine):
    created = SkillRepository.create({"name": "s", "description": "d", "content": "c", "mcp_servers": _mixed_entries()})
    assert _skill_rows(engine, created.id) == _EXPECTED

    SkillRepository.update(created.id, {"mcp_servers": [_entry("new-gone", GONE), _entry("kept", LIVE)]})
    assert _skill_rows(engine, created.id) == [("kept", LIVE)]


# --- failures and query budget -----------------------------------------------------------------


def test_rule_failure_fails_the_asset_write(engine, monkeypatch):
    def boom(session, ids):
        raise RuntimeError("catalogue check failed")

    monkeypatch.setattr(mcp_rows, "_existing_config_ids", boom)
    assistant = _new_assistant([_entry("link", LIVE)])

    with pytest.raises(RuntimeError, match="catalogue check failed"):
        assistant.save()

    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM assistants")).scalar_one() == 0


def test_row_insert_failure_fails_the_asset_write(engine, monkeypatch):
    # A config deleted between the check and the insert: the FK rejects the row, the asset is not written.
    monkeypatch.setattr(mcp_rows, "_existing_config_ids", lambda session, ids: set(ids))
    skill = Skill(name="s", description="d", content="c", mcp_servers=[_entry("link", GONE)])

    with pytest.raises(IntegrityError):
        skill.save()

    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM skills")).scalar_one() == 0


def test_live_ids_cost_one_lock_query_and_nothing_else(engine):
    _add_config(engine, "cfg-b")
    entries = [_entry("b", "cfg-b"), _entry("a", LIVE), _entry("a2", LIVE, custom=True)]
    assistant = _new_assistant(entries)
    assistant.id = str(uuid.uuid4())
    skill = Skill(name="s", description="d", content="c", mcp_servers=entries)
    skill.id = str(uuid.uuid4())
    with Session(engine) as session, _Statements(engine) as statements:
        session.add(assistant)
        session.add(skill)
        session.flush()
        session.commit()

    # one lock query per row class, ids sorted, nothing read besides it
    assert len(statements.lock_queries) == 2
    assert all("ORDER BY mcp_configs.id FOR KEY SHARE" in s for s in statements.lock_queries)
    non_writes = [s for s in statements.sql if not s.startswith(("INSERT", "BEGIN", "COMMIT"))]
    assert non_writes == statements.lock_queries


def test_lock_ids_are_sorted(engine, monkeypatch):
    seen: list[list[str]] = []
    original = mcp_rows._existing_config_ids

    def spy(session, ids):
        seen.append(list(ids))
        return original(session, ids)

    monkeypatch.setattr(mcp_rows, "_existing_config_ids", spy)
    _add_config(engine, "cfg-a")
    _new_assistant([_entry("x", LIVE), _entry("y", "cfg-a"), _entry("z", LIVE)]).save()

    assert seen == [["cfg-a", LIVE]]


def test_no_lock_query_when_no_row_has_an_id(engine):
    with _Statements(engine) as statements:
        _new_assistant([_entry("none", None), _entry("empty", "")]).save()

    assert statements.lock_queries == []


def test_rows_written_without_their_parent_follow_the_rule(engine):
    assistant = _new_assistant([_entry("stored", LIVE), _entry("copy", LIVE, custom=True)])
    assistant.save()

    with Session(engine) as session:  # a script touching rows directly, the parent never loaded
        session.add(AssistantMcpServer(assistant_id=assistant.id, position=5, name="added", mcp_config_id=GONE))
        for row in session.exec(select(AssistantMcpServer)).all():
            row.mcp_config_id = GONE
        session.commit()

    assert _assistant_rows(engine, assistant.id) == [("copy", None)]


def test_rule_logs_asset_and_config_ids_without_entry_content(engine, monkeypatch):
    messages: list[str] = []
    monkeypatch.setattr(mcp_rows.logger, "warning", lambda msg, *a, **k: messages.append(msg))
    entries = [
        {**_entry("gone-link", GONE), "arguments": "--token=secret-arg"},
        {**_entry("gone-custom", GONE, custom=True), "arguments": "--token=secret-arg"},
    ]
    assistant = _new_assistant(entries)
    assistant.save()

    assert len(messages) == 2
    assert all(assistant.id in m and GONE in m for m in messages)
    assert not any("secret-arg" in m or "gone-link" in m for m in messages)
