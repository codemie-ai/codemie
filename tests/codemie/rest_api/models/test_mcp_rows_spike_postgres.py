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

"""Spike gate for MCP servers as rows (EPMCDME-16490), kept as a permanent suite.

One test per spike check (1)-(8) of the spec, run against throwaway models that use
`BaseModelWithSQLSupport` the way `Assistant` and `Skill` do. Each test runs in its own Postgres
schema (search_path), so xdist workers do not share tables. Without TEST_LOCAL_PG_URL every test is
skipped.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect as sa_inspect, text
from sqlmodel import Session

from codemie.clients import postgres
from codemie.clients.postgres import transactional_session
from tests.codemie.rest_api.models import mcp_rows_spike_models as models
from tests.codemie.rest_api.models.mcp_rows_spike_models import (
    SpikeConfig,
    SpikeEntry,
    SpikeParent,
    SpikeRow,
)

_URL = os.environ.get("TEST_LOCAL_PG_URL", "")
pytestmark = pytest.mark.skipif(not _URL, reason="TEST_LOCAL_PG_URL is not set: no database to run against")

_REPO_ROOT = Path(__file__).resolve().parents[4]
_TABLES = [SpikeConfig.__table__, SpikeParent.__table__, SpikeRow.__table__]
CONFIG_IDS = ["c1", "c2", "c3", "c4"]


def _engine_url() -> str:
    return _URL.replace("postgresql://", "postgresql+psycopg2://", 1)


def _make_engine(schema: str):
    return create_engine(_engine_url(), pool_size=5, connect_args={"options": f"-csearch_path={schema}"})


@pytest.fixture
def schema():
    return f"spike16490_{uuid.uuid4().hex[:12]}"


@pytest.fixture
def engine(schema, monkeypatch):
    admin = create_engine(_engine_url())
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = _make_engine(schema)
    try:
        SpikeParent.metadata.create_all(engine, tables=_TABLES)
        with Session(engine) as s:
            s.add_all([SpikeConfig(id=cid, name=cid) for cid in CONFIG_IDS])
            s.commit()
        monkeypatch.setitem(models.ENGINE, "engine", engine)
        monkeypatch.setattr(postgres.PostgresClient, "get_engine", classmethod(lambda cls: engine))
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


def _entry(name: str, config_id: str | None = None, **kw) -> SpikeEntry:
    return SpikeEntry(name=name, mcp_config_id=config_id, **kw)


def _db_rows(engine, parent_id: str) -> list[dict]:
    with engine.connect() as conn:
        result = conn.execute(
            text(
                f"SELECT id, position, name, mcp_config_id, enabled, use_custom_config, options, config "
                f"FROM {models.ROWS_TABLE} WHERE parent_id = :p ORDER BY position"
            ),
            {"p": parent_id},
        )
        return [dict(r._mapping) for r in result]


def _row_count(engine) -> int:
    with engine.connect() as conn:
        return conn.execute(text(f"SELECT count(*) FROM {models.ROWS_TABLE}")).scalar_one()


def _saved(name: str, entries: list[SpikeEntry]) -> SpikeParent:
    parent = SpikeParent(name=name, mcp_servers=entries)
    parent.save()
    return parent


# (1) computed property plus relationship coexist on a table=True class
def test_property_and_relationship_coexist_on_table_class():
    rel = sa_inspect(SpikeParent).relationships["mcp_server_rows"]
    assert rel.lazy == "selectin"
    assert rel.cascade.delete_orphan and rel.cascade.delete
    assert rel.passive_deletes is True
    assert "mcp_servers" in SpikeParent.model_computed_fields

    parent = SpikeParent(name="p", mcp_servers=[_entry("a", "c1"), {"name": "b", "description": "d"}])
    rows = list(parent.mcp_server_rows)
    assert [r.position for r in rows] == [0, 1]
    assert parent.mcp_servers == [_entry("a", "c1"), _entry("b", description="d")]
    assert parent.model_dump()["mcp_servers"] == [e.model_dump() for e in parent.mcp_servers]

    parent.mcp_servers = [_entry("a", "c1"), _entry("b", description="d")]
    assert list(parent.mcp_server_rows) == rows  # equal list: no-op, same row objects

    parent.mcp_servers = [_entry("b", description="d")]
    assert [r.name for r in parent.mcp_server_rows] == ["b"]
    assert parent.mcp_server_rows[0].position == 0


# (2) Parent(**x.model_dump()) round trips and writes nothing when not added
def test_copy_from_model_dump_round_trips_and_writes_nothing(engine):
    saved = _saved("p", [_entry("a", "c1"), _entry("b", "c2", enabled=False)])
    before = _db_rows(engine, saved.id)

    loaded = SpikeParent.get_by_id(saved.id)
    copy = SpikeParent(**loaded.model_dump())
    assert copy.mcp_servers == loaded.mcp_servers
    assert copy.id == loaded.id
    copy.mcp_servers = [_entry("z", "c3")]

    with Session(engine) as s:
        live = s.get(SpikeParent, saved.id)
        inner_copy = SpikeParent(**live.model_dump())
        inner_copy.mcp_servers = [_entry("y", "c4")]
        live.description = "touched"
        s.commit()
        assert inner_copy not in s

    assert _db_rows(engine, saved.id) == before
    assert _row_count(engine) == 2


# (3) save(), update() and delete() persist, replace and cascade the rows
def test_save_update_delete_persist_replace_and_cascade(engine):
    saved = _saved("p", [_entry("a", "c1", config={"k": 1}), _entry("b", command="run")])
    rows = _db_rows(engine, saved.id)
    assert [(r["position"], r["name"], r["mcp_config_id"]) for r in rows] == [(0, "a", "c1"), (1, "b", None)]
    assert rows[0]["config"] == {"k": 1} and rows[1]["config"] is None
    assert rows[1]["options"]["command"] == "run"

    loaded = SpikeParent.get_by_id(saved.id)
    loaded.mcp_servers = [_entry("c", "c3")]
    loaded.update()
    assert [(r["position"], r["name"]) for r in _db_rows(engine, saved.id)] == [(0, "c")]
    assert _row_count(engine) == 1

    SpikeParent.get_by_id(saved.id).delete()
    assert _row_count(engine) == 0

    other = _saved("q", [_entry("x", "c1")])
    with engine.begin() as conn:
        conn.execute(text(f"DELETE FROM {models.PARENTS_TABLE} WHERE id = :p"), {"p": other.id})
    assert _row_count(engine) == 0  # FK ON DELETE CASCADE


# (4) a detached instance read after the session closes still has mcp_servers
def test_detached_instance_still_has_mcp_servers(engine):
    entries = [_entry("a", "c1"), _entry("b", "c2")]
    saved = _saved("p", entries)
    assert sa_inspect(saved).detached
    assert saved.mcp_servers == entries

    loaded = SpikeParent.get_by_id(saved.id)
    assert sa_inspect(loaded).detached
    assert loaded.mcp_servers == entries
    assert [p.id for p in SpikeParent.get_by_ids([saved.id])] == [saved.id]
    assert SpikeParent.get_by_ids([saved.id])[0].mcp_servers == entries


# (5) stale detached copy: last full-copy write wins whole; other-column writers keep the rows
def test_stale_copy_wins_whole_and_other_column_writer_keeps_rows(engine):
    saved = _saved("p", [_entry("a", "c1"), _entry("b", "c2")])
    stale = SpikeParent.get_by_id(saved.id)
    stale_editor = SpikeParent.get_by_id(saved.id)

    fresh = SpikeParent.get_by_id(saved.id)
    fresh.mcp_servers = [_entry("c", "c3")]
    fresh.update()

    stale.description = "stale write"
    stale.update()
    rows = _db_rows(engine, saved.id)
    assert [(r["position"], r["name"], r["mcp_config_id"]) for r in rows] == [(0, "a", "c1"), (1, "b", "c2")]
    assert _row_count(engine) == 2

    stale_editor.mcp_servers = [_entry("e", "c4"), _entry("f")]
    stale_editor.update()
    rows = _db_rows(engine, saved.id)
    assert [(r["position"], r["name"]) for r in rows] == [(0, "e"), (1, "f")]
    assert _row_count(engine) == 2

    cleanup = SpikeParent.get_by_id(saved.id)
    cleanup.description = "datasource cleanup"
    cleanup.update()
    assert _db_rows(engine, saved.id) == rows  # same ids, same values


# (6) transactional_session: the joined session's commit does nothing; rows and the rule apply at the outer commit
def test_joined_session_applies_rows_and_rule_at_outer_commit(engine):
    # save() cannot run inside transactional_session() for any model (its refresh() runs before any
    # flush, as the joined commit is a no-op), so the new parent joins via the ambient session.
    existing = _saved("q", [_entry("a", "c1")])
    with transactional_session() as session:
        new = SpikeParent(
            name="p",
            mcp_servers=[
                _entry("link", "c1"),
                _entry("gone", "missing"),
                _entry("copy", "missing", use_custom_config=True),
            ],
        )
        new.id = "joined-new"
        session.add(new)
        loaded = SpikeParent.get_by_id(existing.id)
        loaded.mcp_servers = [_entry("b", "c2"), _entry("gone2", "missing")]
        loaded.update()
        session.flush()
        assert _db_rows(engine, "joined-new") == []  # flushed, but not visible before the outer commit
        assert [r["name"] for r in _db_rows(engine, existing.id)] == ["a"]

    assert [(r["name"], r["mcp_config_id"]) for r in _db_rows(engine, "joined-new")] == [
        ("link", "c1"),
        ("copy", None),
    ]
    assert [(r["name"], r["mcp_config_id"]) for r in _db_rows(engine, existing.id)] == [("b", "c2")]


_BARE_SCRIPT = """
import sys
from sqlalchemy import create_engine
from tests.codemie.rest_api.models import mcp_rows_spike_models as m

m.ENGINE["engine"] = create_engine(sys.argv[1], connect_args={"options": "-csearch_path=" + sys.argv[2]})
p = m.SpikeParent(
    name="script",
    mcp_servers=[
        m.SpikeEntry(name="link", mcp_config_id="c2"),
        m.SpikeEntry(name="gone", mcp_config_id="missing"),
        m.SpikeEntry(name="copy", mcp_config_id="missing", use_custom_config=True),
    ],
)
p.save()
print(p.id)
"""


# (7) a bare script that saves through the model gets the delete rule
def test_bare_script_save_applies_delete_rule(engine, schema):
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(_REPO_ROOT / "src"), str(_REPO_ROOT)])}
    result = subprocess.run(
        [sys.executable, "-c", _BARE_SCRIPT, _engine_url(), schema],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    parent_id = result.stdout.strip().splitlines()[-1]
    assert [(r["name"], r["mcp_config_id"]) for r in _db_rows(engine, parent_id)] == [("link", "c2"), ("copy", None)]


# (8) two batch writers with overlapping config ids do not deadlock
def test_overlapping_batch_writers_do_not_deadlock(engine):
    barrier = threading.Barrier(2, timeout=30)
    outcome: dict[str, object] = {}
    plans = {
        "w1": [["c1", "c2", "c3"], ["c4", "c3"]],
        "w2": [["c4", "c3", "c2"], ["c2", "c1"]],
    }

    def writer(name: str) -> None:
        try:
            with transactional_session() as session:
                session.execute(text("SET LOCAL lock_timeout = '10s'"))
                for i, ids in enumerate(plans[name]):
                    parent = SpikeParent(name=f"{name}-{i}", mcp_servers=[_entry(f"s{cid}", cid) for cid in ids])
                    parent.id = f"{name}-{i}"
                    session.add(parent)
                    session.flush()
                    if i == 0:
                        barrier.wait()  # both writers hold share locks on overlapping ids here
            outcome[name] = "ok"
        except Exception as exc:  # noqa: BLE001 - handed back to the test
            outcome[name] = exc

    threads = [threading.Thread(target=writer, args=(n,)) for n in plans]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert all(not t.is_alive() for t in threads)
    assert outcome == {"w1": "ok", "w2": "ok"}
    assert _row_count(engine) == 10
