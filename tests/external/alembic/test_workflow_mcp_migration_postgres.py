# Copyright 2026 EPAM Systems, Inc. ("EPAM")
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

"""Alembic revision that adds the workflow_mcp_servers projection table (EPMCDME-16640).

Runs the revision functions on a real Postgres connection in a fresh schema per test. Gated on
TEST_LOCAL_PG_URL (pytest.ini pins PG_URL to a dead port).
"""

from __future__ import annotations

import importlib.util
import json
import os
import uuid

import pytest
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text

from codemie.service.mcp.access_control import rebuild_workflow_rows

ALEMBIC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "src", "external", "alembic"))
VERSIONS_DIR = os.path.join(ALEMBIC_DIR, "versions")
MIGRATION_REVISION = "c3a9f1e5b7d2"
MIGRATION_FILENAME = f"{MIGRATION_REVISION}_add_workflow_mcp_servers.py"
PARENT_REVISION = "0ca7253bbad6"

_URL = os.environ.get("TEST_LOCAL_PG_URL", "")
_needs_pg = pytest.mark.skipif(not _URL, reason="TEST_LOCAL_PG_URL is not set: no database to run against")

_PRE_STATE = """
CREATE TABLE mcp_configs (id VARCHAR PRIMARY KEY, name VARCHAR NOT NULL);
CREATE TABLE workflows (id VARCHAR PRIMARY KEY, assistants JSONB, tools JSONB);
"""

LIVE = {"cfg-live"}


def _link(config_id, **kw):
    return {"name": "srv", "mcp_config_id": config_id, **kw}


FIXTURE = {
    "w-mixed": (
        [
            {"id": "n1", "mcp_servers": [_link("cfg-live"), _link("cfg-gone"), _link("cfg-gone", enabled=False)]},
            {"id": "n2", "mcp_servers": [_link("cfg-gone", use_custom_config=True)]},
            {"id": None, "mcp_servers": [_link(None)]},
            {"id": "n4", "assistant_id": "some-assistant"},
        ],
        [{"id": "t1", "mcp_server": _link("cfg-live")}, {"id": "t2", "mcp_server": _link("cfg-gone")}],
    ),
    "w-empty": ([], []),
}


def _load_migration():
    path = os.path.join(VERSIONS_DIR, MIGRATION_FILENAME)
    spec = importlib.util.spec_from_file_location("test_workflow_mcp_migration_module", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def migration():
    return _load_migration()


@pytest.fixture
def engine():
    schema = f"wfmcpmig16640_{uuid.uuid4().hex[:12]}"
    url = _URL.replace("postgresql://", "postgresql+psycopg2://", 1)
    admin = create_engine(url)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema},public"})
    try:
        with engine.begin() as conn:
            conn.execute(text(_PRE_STATE))
            conn.execute(text("INSERT INTO mcp_configs (id, name) VALUES ('cfg-live', 'live')"))
            for wid, (assistants, tools) in FIXTURE.items():
                conn.execute(
                    text("INSERT INTO workflows VALUES (:id, CAST(:a AS jsonb), CAST(:t AS jsonb))"),
                    {"id": wid, "a": json.dumps(assistants), "t": json.dumps(tools)},
                )
            conn.execute(text("INSERT INTO workflows VALUES ('w-bad', CAST('\"oops\"' AS jsonb), CAST('{}' AS jsonb))"))
            conn.execute(text("INSERT INTO workflows VALUES ('w-null', NULL, NULL)"))
            conn.execute(text("INSERT INTO workflows VALUES ('w-ref', '[{\"assistant_id\": \"x\"}]', '[]')"))
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


def _run(engine, fn):
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            return fn()


def _rows(engine):
    sql = (
        "SELECT workflow_id, node_kind, node_id, position, mcp_config_id, enabled, use_custom_config"
        " FROM workflow_mcp_servers ORDER BY workflow_id, node_kind, node_id NULLS FIRST, position"
    )
    with engine.connect() as conn:
        return [tuple(r) for r in conn.execute(text(sql))]


def _expected():
    out = []
    for wid, (assistants, tools) in FIXTURE.items():
        for r in rebuild_workflow_rows(assistants, tools, LIVE):
            out.append(
                (
                    wid,
                    r["node_kind"],
                    r["node_id"],
                    r["position"],
                    r["mcp_config_id"],
                    r["enabled"],
                    r["use_custom_config"],
                )
            )
    return sorted(out, key=lambda t: (t[0], t[1], t[2] or "", t[3]))


def test_revision_sits_on_the_previous_head(migration):
    assert migration.revision == MIGRATION_REVISION
    assert migration.down_revision == PARENT_REVISION


def test_alembic_chain_has_a_single_head_and_includes_this_revision():
    # Later migrations may extend the chain, so the head itself is not pinned.
    config = Config(os.path.join(ALEMBIC_DIR, "alembic.ini"))
    config.set_main_option("script_location", ALEMBIC_DIR)
    script = ScriptDirectory.from_config(config)
    heads = script.get_heads()
    assert len(heads) == 1
    assert MIGRATION_REVISION in {r.revision for r in script.walk_revisions(base="base", head=heads[0])}


@_needs_pg
def test_upgrade_creates_the_table_and_backfills_what_a_rebuild_gives(engine, migration):
    _run(engine, migration.upgrade)

    assert _rows(engine) == _expected()
    assert len(_rows(engine)) == 4  # n1 live, n2 custom (id cleared), null-id node, tool t1
    with engine.connect() as conn:
        idx = {
            r[0] for r in conn.execute(text("SELECT indexname FROM pg_indexes WHERE tablename='workflow_mcp_servers'"))
        }
    assert {"ix_workflow_mcp_servers_mcp_config_id", "ix_workflow_mcp_servers_workflow_id"} <= idx


@_needs_pg
def test_backfill_rerun_does_not_duplicate_rows(engine, migration):
    _run(engine, migration.upgrade)
    once = _rows(engine)

    _run(engine, migration.backfill_rows)

    assert _rows(engine) == once


@_needs_pg
def test_downgrade_drops_the_table(engine, migration):
    _run(engine, migration.upgrade)
    _run(engine, migration.downgrade)

    with engine.connect() as conn:
        assert conn.execute(text("SELECT to_regclass('workflow_mcp_servers')")).scalar() is None


@_needs_pg
def test_backfill_survives_non_string_config_ids(engine, migration):
    bad = [{"id": "n", "mcp_servers": [_link(["x"]), _link({"a": 1}), _link("cfg-live")]}]
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO workflows VALUES ('w-unhashable', CAST(:a AS jsonb), '[]')"), {"a": json.dumps(bad)}
        )

    _run(engine, migration.upgrade)

    with engine.connect() as conn:
        got = conn.execute(
            text("SELECT mcp_config_id FROM workflow_mcp_servers WHERE workflow_id = 'w-unhashable' ORDER BY position")
        ).all()
    assert [r[0] for r in got] == [None, None, "cfg-live"]


@_needs_pg
def test_backfill_reads_the_workflow_batch_for_update():
    import inspect

    assert "FOR UPDATE" in inspect.getsource(_load_migration().backfill_rows)
