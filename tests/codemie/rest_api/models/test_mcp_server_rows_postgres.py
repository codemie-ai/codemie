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

"""Postgres round trip of the real Assistant and Skill models with their MCP server rows (EPMCDME-16490).

Gated on TEST_LOCAL_PG_URL (pytest.ini pins PG_URL to a dead port). Each test works in its own schema.
"""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, SQLModel, select

from codemie.clients import postgres
from codemie.rest_api.models.assistant import Assistant, MCPServerDetails
from codemie.rest_api.models.mcp_config import MCPConfig
from codemie.rest_api.models.mcp_server_rows import AssistantMcpServer, SkillMcpServer
from codemie.rest_api.models.skill import Skill
from codemie.rest_api.models.user_management import UserDB
from tests.codemie.rest_api.models.test_mcp_server_rows import _full_entry

_URL = os.environ.get("TEST_LOCAL_PG_URL", "")
pytestmark = pytest.mark.skipif(not _URL, reason="TEST_LOCAL_PG_URL is not set: no database to run against")


def _engine_url() -> str:
    return _URL.replace("postgresql://", "postgresql+psycopg2://", 1)


@pytest.fixture
def engine(monkeypatch):
    schema = f"mcprows16490_{uuid.uuid4().hex[:12]}"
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
            Skill.__table__,
            AssistantMcpServer.__table__,
            SkillMcpServer.__table__,
        ]
        SQLModel.metadata.create_all(engine, tables=tables)
        monkeypatch.setattr(postgres.PostgresClient, "get_engine", classmethod(lambda cls: engine))
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


def _entries() -> list[MCPServerDetails]:
    return [
        _full_entry("first", mcp_config_id=None, use_custom_config=True),
        _full_entry("second", mcp_config_id=None, enabled=False),
        _full_entry("third", mcp_config_id=None, tools=None, settings=None, mcp_connect_auth_token=None),
    ]


def _reload(engine, model_cls, id_):
    with Session(engine) as session:
        return session.exec(select(model_cls).where(model_cls.id == id_)).one()


def test_assistant_round_trip_keeps_order_and_every_field(engine):
    entries = _entries()
    assistant = Assistant(name="a", description="d", system_prompt="p", mcp_servers=entries)
    assistant.save()

    loaded = _reload(engine, Assistant, assistant.id)

    assert loaded.mcp_servers == entries
    assert [e.name for e in loaded.mcp_servers] == ["first", "second", "third"]
    assert loaded.mcp_servers[0].settings.credential_values[0].value == "secret-value"
    assert loaded.mcp_servers[0].mcp_connect_auth_token.alias == "auth"
    assert loaded.mcp_servers[0].tools == ["t1", "t2"]
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT position, name FROM assistant_mcp_servers WHERE assistant_id = :i ORDER BY position"),
            {"i": assistant.id},
        ).all()
    assert [(r.position, r.name) for r in rows] == [(0, "first"), (1, "second"), (2, "third")]


def test_skill_round_trip_and_update_replaces(engine):
    skill = Skill(name="s", description="d", content="c", mcp_servers=_entries())
    skill.save()
    assert _reload(engine, Skill, skill.id).mcp_servers == _entries()

    skill.mcp_servers = list(reversed(_entries()))
    skill.update()

    loaded = _reload(engine, Skill, skill.id)
    assert [e.name for e in loaded.mcp_servers] == ["third", "second", "first"]
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM skill_mcp_servers")).scalar_one() == 3


def test_equal_list_keeps_row_ids_and_delete_cascades(engine):
    assistant = Assistant(name="a", description="d", system_prompt="p", mcp_servers=_entries())
    assistant.save()
    with Session(engine) as session:
        ids_before = sorted(session.exec(select(AssistantMcpServer.id)).all())

    loaded = _reload(engine, Assistant, assistant.id)
    loaded.mcp_servers = _entries()
    loaded.update()

    with Session(engine) as session:
        assert sorted(session.exec(select(AssistantMcpServer.id)).all()) == ids_before

    _reload(engine, Assistant, assistant.id).delete()
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM assistant_mcp_servers")).scalar_one() == 0
