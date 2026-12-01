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

"""Alembic revision that moves assistant and skill MCP servers to rows (EPMCDME-16490).

The revision functions run on a real Postgres connection, in a fresh schema per test that holds the
minimal pre-16490 state (the columns the revision reads or drops). Gated on TEST_LOCAL_PG_URL
(pytest.ini pins PG_URL to a dead port).
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import uuid

import pytest
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import Column, MetaData, String, Table, create_engine, text

from codemie.rest_api.models.mcp_server_rows import AssistantMcpServer, SkillMcpServer
from tests.codemie.rest_api.models.test_mcp_server_rows import _full_entry

ALEMBIC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "src", "external", "alembic"))
VERSIONS_DIR = os.path.join(ALEMBIC_DIR, "versions")
MIGRATION_REVISION = "e4c1a7b9d2f6"
MIGRATION_FILENAME = f"{MIGRATION_REVISION}_move_assistant_and_skill_mcp_servers_to_rows.py"
ROW_TABLES = ("assistant_mcp_servers", "skill_mcp_servers")

_URL = os.environ.get("TEST_LOCAL_PG_URL", "")
_needs_pg = pytest.mark.skipif(not _URL, reason="TEST_LOCAL_PG_URL is not set: no database to run against")

# Minimal pre-16490 state: the columns exactly as the earlier revisions left them.
_PRE_STATE = """
CREATE TABLE mcp_configs (id VARCHAR PRIMARY KEY, name VARCHAR NOT NULL, usage_count INTEGER NOT NULL);
CREATE TABLE assistants (id VARCHAR PRIMARY KEY, name VARCHAR NOT NULL, mcp_servers JSONB);
CREATE TABLE skills (id VARCHAR PRIMARY KEY, name VARCHAR NOT NULL, mcp_servers JSONB NOT NULL DEFAULT '[]');
CREATE TABLE assistant_configurations (id VARCHAR PRIMARY KEY, assistant_id VARCHAR NOT NULL, mcp_servers JSONB);
"""


def _load_migration():
    path = os.path.join(VERSIONS_DIR, MIGRATION_FILENAME)
    spec = importlib.util.spec_from_file_location("test_mcp_rows_migration_module", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def migration():
    return _load_migration()


@pytest.fixture
def engine():
    schema = f"mcpmig16490_{uuid.uuid4().hex[:12]}"
    url = _URL.replace("postgresql://", "postgresql+psycopg2://", 1)
    admin = create_engine(url)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema},public"})
    try:
        with engine.begin() as conn:
            conn.execute(text(_PRE_STATE))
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


def _entry(name, **kw) -> dict:
    return _full_entry(name, **kw).model_dump(mode="json")


def _insert(engine, table, asset_id, servers, raw: str | None = None):
    value = raw if raw is not None else (None if servers is None else json.dumps(servers))
    with engine.begin() as conn:
        conn.execute(
            text(f"INSERT INTO {table} (id, name, mcp_servers) VALUES (:id, :id, CAST(:v AS jsonb))"),
            {"id": asset_id, "v": value},
        )


def _add_configs(engine, *ids):
    with engine.begin() as conn:
        for config_id in ids:
            conn.execute(
                text("INSERT INTO mcp_configs (id, name, usage_count) VALUES (:id, :id, 7)"),
                {"id": config_id},
            )


def _json_column(engine, table) -> dict:
    with engine.connect() as conn:
        return dict(conn.execute(text(f"SELECT id, mcp_servers FROM {table} ORDER BY id")).all())


def _rows(engine, table, fk) -> list[dict]:
    sql = (
        f"SELECT {fk} AS asset_id, position, name, enabled, use_custom_config, mcp_config_id, options, config"
        f" FROM {table} ORDER BY {fk}, position"
    )
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql))]


def _columns(engine, table) -> dict:
    sql = (
        "SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns"
        " WHERE table_schema = current_schema() AND table_name = :t"
    )
    with engine.connect() as conn:
        return {r[0]: r[1:] for r in conn.execute(text(sql), {"t": table})}


def _usage_counts(conn) -> dict[str, int]:
    return dict(conn.execute(text("SELECT id, usage_count FROM mcp_configs")).all())


def _seed_clean(engine):
    _add_configs(engine, "cfg-1", "cfg-2")
    _insert(
        engine,
        "assistants",
        "a1",
        [
            _entry("one", mcp_config_id="cfg-1"),
            _entry("two", mcp_config_id="cfg-2", enabled=False, config=None),
            _entry("three", mcp_config_id=None, use_custom_config=True, settings=None, tools=None),
        ],
    )
    _insert(engine, "assistants", "a2", [])
    _insert(engine, "assistants", "a3", [_entry("dup", mcp_config_id="cfg-1"), _entry("dup", mcp_config_id="cfg-1")])
    _insert(engine, "skills", "s1", [_entry("skill-one", mcp_config_id="cfg-2")])
    _insert(engine, "skills", "s2", [])


# --- revision chain (no database) ---


def _script() -> ScriptDirectory:
    config = Config(os.path.join(ALEMBIC_DIR, "alembic.ini"))
    config.set_main_option("script_location", ALEMBIC_DIR)
    return ScriptDirectory.from_config(config)


def test_revision_chains_onto_an_existing_revision(migration):
    # Which revision it sits on changes whenever main gains a migration, so only the link itself is checked.
    assert migration.revision == MIGRATION_REVISION
    assert _script().get_revision(migration.down_revision) is not None


def test_alembic_chain_has_a_single_head_and_includes_this_revision():
    script = _script()
    heads = script.get_heads()
    assert len(heads) == 1
    assert MIGRATION_REVISION in {r.revision for r in script.walk_revisions(base="base", head=heads[0])}


# --- Postgres ---


@_needs_pg
def test_upgrade_downgrade_upgrade_restores_the_original_json(engine, migration):
    _seed_clean(engine)
    original = {t: _json_column(engine, t) for t in ("assistants", "skills")}

    _run(engine, migration.upgrade)
    first_rows = {t: _rows(engine, t, fk) for t, fk in zip(ROW_TABLES, ("assistant_id", "skill_id"))}
    _run(engine, migration.downgrade)

    assert {t: _json_column(engine, t) for t in ("assistants", "skills")} == original

    _run(engine, migration.upgrade)
    assert {t: _rows(engine, t, fk) for t, fk in zip(ROW_TABLES, ("assistant_id", "skill_id"))} == first_rows


@_needs_pg
def test_backfill_splits_every_entry_into_columns_options_and_config(engine, migration):
    _seed_clean(engine)

    _run(engine, migration.upgrade)

    rows = _rows(engine, "assistant_mcp_servers", "assistant_id")
    assert [(r["asset_id"], r["position"], r["name"]) for r in rows] == [
        ("a1", 0, "one"),
        ("a1", 1, "two"),
        ("a1", 2, "three"),
        ("a3", 0, "dup"),
        ("a3", 1, "dup"),
    ]
    one, two, three = rows[:3]
    full = _entry("one", mcp_config_id="cfg-1")
    assert (one["enabled"], one["use_custom_config"], one["mcp_config_id"]) == (True, False, "cfg-1")
    assert one["config"] == full["config"]
    assert one["options"] == {k: v for k, v in full.items() if k not in migration.DEDICATED_KEYS}
    assert (two["enabled"], two["config"]) == (False, None)
    assert (three["use_custom_config"], three["mcp_config_id"]) == (True, None)
    assert _rows(engine, "skill_mcp_servers", "skill_id")[0]["name"] == "skill-one"


@_needs_pg
def test_missing_flags_default_and_empty_config_becomes_null(engine, migration):
    _insert(engine, "assistants", "a1", [{"name": "bare"}, {"name": "empty-config", "config": {}}])

    _run(engine, migration.upgrade)

    bare, empty = _rows(engine, "assistant_mcp_servers", "assistant_id")
    assert (bare["enabled"], bare["use_custom_config"], bare["mcp_config_id"], bare["config"]) == (
        True,
        False,
        None,
        None,
    )
    assert bare["options"] == {}
    assert empty["config"] is None


@_needs_pg
@pytest.mark.parametrize(
    "raw, expected",
    [
        (False, False),
        ("false", False),
        ("False", False),
        ("no", False),
        ("off", False),
        ("0", False),
        (0, False),
        (0.0, False),
        (True, True),
        ("true", True),
        ("YES", True),
        ("1", True),
        (1, True),
    ],
)
def test_enabled_reads_the_bool_forms_the_old_model_accepted(engine, migration, raw, expected):
    _insert(engine, "assistants", "a1", [{"name": "x", "enabled": raw}])

    _run(engine, migration.upgrade)

    (row,) = _rows(engine, "assistant_mcp_servers", "assistant_id")
    assert row["enabled"] is expected


@_needs_pg
@pytest.mark.parametrize("raw, expected", [("true", True), ("1", True), (1, True), ("no", False), (0, False)])
def test_use_custom_config_reads_the_bool_forms_the_old_model_accepted(engine, migration, raw, expected):
    _insert(engine, "skills", "s1", [{"name": "x", "use_custom_config": raw}])

    _run(engine, migration.upgrade)

    (row,) = _rows(engine, "skill_mcp_servers", "skill_id")
    assert row["use_custom_config"] is expected


@_needs_pg
def test_a_flag_that_is_no_bool_form_skips_the_entry_like_the_old_read(engine, migration, caplog):
    entries = [
        {"name": "maybe", "enabled": "maybe"},
        {"name": "null-flag", "enabled": None},
        {"name": "list-flag", "use_custom_config": [True]},
        {"name": "two", "enabled": 2},
        {"name": "kept"},
    ]
    _insert(engine, "assistants", "a1", entries)

    with caplog.at_level(logging.INFO):
        _run(engine, migration.upgrade)

    rows = _rows(engine, "assistant_mcp_servers", "assistant_id")
    assert [(r["position"], r["name"]) for r in rows] == [(4, "kept")]
    assert "invalid_skipped=4" in caplog.text


@_needs_pg
def test_non_array_json_and_non_object_elements_are_skipped(engine, migration, caplog):
    _insert(engine, "assistants", "a-null", None)
    _insert(engine, "assistants", "a-json-null", None, raw="null")
    _insert(engine, "assistants", "a-object", None, raw='{"name": "x"}')
    _insert(engine, "assistants", "a-string", None, raw='"text"')
    _insert(engine, "assistants", "a-mixed", ["str", 5, None, [1], {"no": "name"}, {"name": "kept"}])
    _insert(engine, "skills", "s-object", None, raw='{"name": "x"}')

    with caplog.at_level(logging.INFO):
        _run(engine, migration.upgrade)

    rows = _rows(engine, "assistant_mcp_servers", "assistant_id")
    assert [(r["asset_id"], r["position"], r["name"]) for r in rows] == [("a-mixed", 5, "kept")]
    assert _rows(engine, "skill_mcp_servers", "skill_id") == []
    assert "invalid_skipped=5 non_array_assets=2" in caplog.text  # a-object, a-string; JSON null is not counted
    assert "skipped entry 4 of a-mixed" in caplog.text


@_needs_pg
def test_absent_config_ids_follow_the_delete_rule(engine, migration, caplog):
    _add_configs(engine, "cfg-live")
    _insert(
        engine,
        "assistants",
        "a1",
        [
            _entry("link-gone", mcp_config_id="cfg-gone"),
            _entry("disabled-gone", mcp_config_id="cfg-gone", enabled=False),
            _entry("custom-gone", mcp_config_id="cfg-gone", use_custom_config=True),
            _entry("disabled-custom-gone", mcp_config_id="cfg-gone", use_custom_config=True, enabled=False),
            _entry("link-live", mcp_config_id="cfg-live"),
            _entry("no-id", mcp_config_id=None),
        ],
    )
    _insert(engine, "skills", "s1", [_entry("skill-link-gone", mcp_config_id="cfg-gone")])

    with caplog.at_level(logging.INFO):
        _run(engine, migration.upgrade)

    rows = _rows(engine, "assistant_mcp_servers", "assistant_id")
    assert [(r["name"], r["mcp_config_id"]) for r in rows] == [
        ("custom-gone", None),
        ("disabled-custom-gone", None),
        ("link-live", "cfg-live"),
        ("no-id", None),
    ]
    assert _rows(engine, "skill_mcp_servers", "skill_id") == []
    log = caplog.text
    assert "assistant_mcp_servers" in log and "skill_mcp_servers" in log
    assert "a1" in log and "s1" in log and "cfg-gone" in log
    assert "dropped=2" in log and "id_cleared=2" in log


@_needs_pg
def test_backfill_rerun_does_not_duplicate_rows(engine, migration):
    _seed_clean(engine)
    _run(engine, migration.create_row_tables)
    _run(engine, migration.backfill_rows)
    once = {t: _rows(engine, t, fk) for t, fk in zip(ROW_TABLES, ("assistant_id", "skill_id"))}

    _run(engine, migration.backfill_rows)

    assert {t: _rows(engine, t, fk) for t, fk in zip(ROW_TABLES, ("assistant_id", "skill_id"))} == once


@_needs_pg
def test_upgrade_drops_the_three_columns_and_downgrade_restores_their_shape(engine, migration):
    _seed_clean(engine)
    before = {t: _columns(engine, t) for t in ("assistants", "skills", "mcp_configs")}

    _run(engine, migration.upgrade)
    assert "mcp_servers" not in _columns(engine, "assistants")
    assert "mcp_servers" not in _columns(engine, "skills")
    assert "usage_count" not in _columns(engine, "mcp_configs")

    _run(engine, migration.downgrade)
    after = {t: _columns(engine, t) for t in ("assistants", "skills", "mcp_configs")}
    assert after["assistants"] == before["assistants"]
    assert after["skills"] == before["skills"]
    assert after["mcp_configs"]["usage_count"] == ("integer", "NO", "0")
    with engine.connect() as conn:
        assert _usage_counts(conn) == {"cfg-1": 2, "cfg-2": 0}
        assert conn.execute(text("SELECT to_regclass('assistant_mcp_servers')")).scalar() is None
        assert conn.execute(text("SELECT to_regclass('skill_mcp_servers')")).scalar() is None


@_needs_pg
def test_downgrade_recomputes_usage_count_with_the_old_rule(engine, migration):
    """As the old code counted: assistants only, enabled entries with a catalogue id, custom copies included."""
    _add_configs(engine, "copy", "copy-off", "skill-only", "twice")
    copy = {"use_custom_config": True}
    _insert(engine, "assistants", "a1", [_entry("c", mcp_config_id="copy", **copy)])
    _insert(engine, "assistants", "a2", [_entry("c", mcp_config_id="copy-off", enabled=False, **copy)])
    _insert(
        engine, "assistants", "a3", [_entry("x", mcp_config_id="twice"), _entry("y", mcp_config_id="twice", **copy)]
    )
    _insert(engine, "skills", "s1", [_entry("s", mcp_config_id="skill-only"), _entry("t", mcp_config_id="twice")])

    _run(engine, migration.upgrade)
    _run(engine, migration.downgrade)

    with engine.connect() as conn:
        assert _usage_counts(conn) == {"copy": 1, "copy-off": 0, "skill-only": 0, "twice": 1}


@_needs_pg
def test_downgrade_turns_a_missing_or_non_array_list_into_an_empty_array(engine, migration):
    _insert(engine, "assistants", "a-null", None)
    _insert(engine, "assistants", "a-object", None, raw='{"name": "x"}')

    _run(engine, migration.upgrade)
    _run(engine, migration.downgrade)

    assert _json_column(engine, "assistants") == {"a-null": [], "a-object": []}


@_needs_pg
def test_assistant_configurations_is_untouched(engine, migration):
    _seed_clean(engine)
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO assistant_configurations VALUES ('v1', 'a1', CAST(:v AS jsonb))"),
            {"v": json.dumps([_entry("snap", mcp_config_id="cfg-deleted")])},
        )
    columns = _columns(engine, "assistant_configurations")
    with engine.connect() as conn:
        data = conn.execute(text("SELECT * FROM assistant_configurations")).all()

    for step in (migration.upgrade, migration.downgrade):
        _run(engine, step)
        assert _columns(engine, "assistant_configurations") == columns
        with engine.connect() as conn:
            assert conn.execute(text("SELECT * FROM assistant_configurations")).all() == data


@_needs_pg
def test_row_tables_match_the_row_models(engine, migration):
    _run(engine, migration.upgrade)

    def only_row_tables(obj, name, type_, reflected, compare_to):
        table = obj if type_ == "table" else getattr(obj, "table", None)
        return table is not None and table.name in ROW_TABLES

    # The full SQLModel metadata has FKs to tables outside this schema; compare the row models alone,
    # with stubs for the tables they reference.
    metadata = MetaData()
    for parent in ("assistants", "skills", "mcp_configs"):
        Table(parent, metadata, Column("id", String, primary_key=True))
    for model in (AssistantMcpServer, SkillMcpServer):
        model.__table__.to_metadata(metadata)

    with engine.connect() as conn:
        ctx = MigrationContext.configure(conn, opts={"include_object": only_row_tables, "compare_type": True})
        diffs = compare_metadata(ctx, metadata)
    assert diffs == []

    with engine.connect() as conn:
        fks = conn.execute(
            text(
                "SELECT conrelid::regclass::text, confrelid::regclass::text, confdeltype FROM pg_constraint"
                " WHERE contype = 'f' AND conrelid::regclass::text IN ('assistant_mcp_servers', 'skill_mcp_servers')"
                " ORDER BY 1, 2"
            )
        ).all()
    assert [tuple(f) for f in fks] == [
        ("assistant_mcp_servers", "assistants", "c"),
        ("assistant_mcp_servers", "mcp_configs", "r"),
        ("skill_mcp_servers", "mcp_configs", "r"),
        ("skill_mcp_servers", "skills", "c"),
    ]
