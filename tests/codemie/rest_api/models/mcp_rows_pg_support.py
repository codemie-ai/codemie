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

"""Shared Postgres support for the MCP row writer and loader tests (EPMCDME-16490).

`pg_engine` makes a fresh schema per test with the tables the asset writers touch and points
`PostgresClient.get_engine()` at it. Gated on TEST_LOCAL_PG_URL (pytest.ini pins PG_URL to a dead port).
Import the fixture by name into the test module.
"""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlmodel import Session, SQLModel

from codemie.clients import postgres
from codemie.core.models import Application, CostCenter
from codemie.core.workflow_models.workflow_config import WorkflowConfig
from codemie.rest_api.models.assistant import Assistant, AssistantConfiguration
from codemie.rest_api.models.mcp_config import MCPConfig
from codemie.rest_api.models.mcp_server_rows import AssistantMcpServer, SkillMcpServer, WorkflowMcpServer
from codemie.rest_api.models.permission import Permission, ShareLink
from codemie.rest_api.models.skill import Skill
from codemie.rest_api.models.usage.assistant_clone_event import AssistantCloneEventSQL
from codemie.rest_api.models.usage.skill_user_interaction import SkillUserInteraction
from codemie.rest_api.models.user_management import UserDB

PG_URL = os.environ.get("TEST_LOCAL_PG_URL", "")
requires_pg = pytest.mark.skipif(not PG_URL, reason="TEST_LOCAL_PG_URL is not set: no database to run against")

LIVE = "cfg-live"
LIVE_2 = "cfg-live-2"

_TABLES = [
    UserDB.__table__,
    CostCenter.__table__,
    Application.__table__,
    MCPConfig.__table__,
    Assistant.__table__,
    AssistantConfiguration.__table__,
    AssistantCloneEventSQL.__table__,
    Skill.__table__,
    SkillUserInteraction.__table__,
    AssistantMcpServer.__table__,
    SkillMcpServer.__table__,
    WorkflowConfig.__table__,
    WorkflowMcpServer.__table__,
    # Assistant delete and the assistant list read `permissions` (sharing); its enum types live in schema `codemie`.
    ShareLink.__table__,
    Permission.__table__,
]


def _engine_url() -> str:
    return PG_URL.replace("postgresql://", "postgresql+psycopg2://", 1)


@pytest.fixture
def pg_engine(monkeypatch):
    schema = f"mcpw16490_{uuid.uuid4().hex[:12]}"
    admin = create_engine(_engine_url())
    try:
        with admin.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
    except IntegrityError:  # another xdist worker created it first
        pass
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        conn.execute(text("CREATE SCHEMA IF NOT EXISTS codemie"))
    engine = create_engine(_engine_url(), connect_args={"options": f"-csearch_path={schema},public"})
    try:
        try:
            SQLModel.metadata.create_all(engine, tables=_TABLES)
        except (IntegrityError, ProgrammingError):  # another xdist worker created the shared enum types first
            SQLModel.metadata.create_all(engine, tables=_TABLES)
        monkeypatch.setattr(postgres.PostgresClient, "get_engine", classmethod(lambda cls: engine))
        for config_id in (LIVE, LIVE_2):
            add_config(engine, config_id)
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


def add_config(engine, config_id: str) -> None:
    with Session(engine) as session:
        session.add(MCPConfig(id=config_id, name=config_id, user_id="u1", is_public=True, is_active=True))
        session.commit()


def entry(name: str, mcp_config_id: str | None = LIVE, *, enabled: bool = True, custom: bool = False, **extra) -> dict:
    return {"name": name, "enabled": enabled, "use_custom_config": custom, "mcp_config_id": mcp_config_id, **extra}


def submitted() -> list[dict]:
    """A list with every kind of entry the rows keep: link, disabled, custom copy, no id, extra options."""
    return [
        entry("link", LIVE, description="the link"),
        entry("off", LIVE_2, enabled=False),
        entry("copy", LIVE, custom=True, config={"command": "uvx", "args": ["srv"]}),
        entry("bare", None, command="npx", arguments="srv"),
    ]


def as_rows(entries: list[dict]) -> list[tuple]:
    """The (name, enabled, use_custom_config, mcp_config_id) tuples that `entries` store, in order."""
    return [(e["name"], e["enabled"], e["use_custom_config"], e["mcp_config_id"]) for e in entries]


def _rows(engine, table: str, fk: str, asset_id: str, columns: str) -> list[tuple]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(f"SELECT {columns} FROM {table} WHERE {fk} = :i ORDER BY position"), {"i": asset_id}
        ).all()
    return [tuple(r) for r in rows]


def assistant_rows(engine, assistant_id: str) -> list[tuple]:
    return _rows(
        engine, "assistant_mcp_servers", "assistant_id", assistant_id, "name, enabled, use_custom_config, mcp_config_id"
    )


def skill_rows(engine, skill_id: str) -> list[tuple]:
    return _rows(engine, "skill_mcp_servers", "skill_id", skill_id, "name, enabled, use_custom_config, mcp_config_id")


def assistant_row_ids(engine, assistant_id: str) -> list[tuple]:
    """Row ids with every stored column, to prove a writer left the rows untouched."""
    return _rows(engine, "assistant_mcp_servers", "assistant_id", assistant_id, "*")


def skill_row_ids(engine, skill_id: str) -> list[tuple]:
    return _rows(engine, "skill_mcp_servers", "skill_id", skill_id, "*")


def count_rows(engine, table: str) -> int:
    with engine.connect() as conn:
        return conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()


class Statements:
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
    def writes(self) -> list[str]:
        return [s for s in self.sql if s.startswith(("INSERT", "UPDATE", "DELETE"))]

    @property
    def row_writes(self) -> list[str]:
        return [s for s in self.writes if "mcp_servers" in s]

    def touching(self, table: str) -> list[str]:
        return [s for s in self.sql if table in s]
