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

from __future__ import annotations

import ast
import inspect
import re
from datetime import datetime, timezone
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import MagicMock, patch

import alembic
import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import CheckConstraint, Engine, MetaData, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateIndex

from codemie.configs import config
from codemie_acs.bootstrap import is_acs_name
from codemie_acs.models import ACS_METADATA
from codemie_acs.repository.schema_sql import SCHEMA_PLACEHOLDER
from tests.codemie_acs.migration_steps import VERSIONS_DIR, migrate, migration_module

ACS_SQL_DIR = Path(__file__).resolve().parents[2] / "src" / "codemie_acs" / "repository" / "sql"
MODE_COLUMNS = [
    "mode",
    "mode_started_at",
    "epoch",
    "first_activating_epoch",
    "sync_started_at",
    "cutover_completed_at",
    "revert_period_ends_at",
    "native_first",
]
RUN_EPOCH_IN_DATABASE_NAME = re.compile(r"acs_t_(\d+)_")
MODE_MIGRATION = "acs_mode_table"
RELATION_MIGRATION = "acs_relation_tables"
RELATION_TABLES = {"acs_subject", "acs_project", "acs_member", "acs_grade_verb", "acs_object", "acs_grant"}
RELATION_ENUM_TYPES = {"acs_grade", "acs_verb", "acs_principal_kind", "acs_object_type"}
ROLE_MIGRATION = "acs_role_permission_tables"
ROLE_TABLES = {
    "acs_permission",
    "acs_type_rule",
    "acs_operation",
    "acs_role",
    "acs_role_permission",
    "acs_project_name",
    "acs_assignment",
    "acs_override_reason",
    "acs_override",
    "acs_sync_error",
    "acs_evidence_gap",
    "acs_registry_revision",
}
SYSTEM_AUTHORITY_MIGRATION = "acs_system_authority"
ROLE_ENUM_TYPES = {
    "acs_permission_class",
    "acs_operation_verb",
    "acs_role_permission_source",
    "acs_override_effect",
    "acs_sync_error_source",
    "acs_evidence_gap_rule",
}
MIGRATIONS = {
    MODE_MIGRATION: ({"acs_mode"}, set()),
    RELATION_MIGRATION: (RELATION_TABLES, RELATION_ENUM_TYPES),
    ROLE_MIGRATION: (ROLE_TABLES, ROLE_ENUM_TYPES),
    SYSTEM_AUTHORITY_MIGRATION: ({"acs_system_authority"}, set()),
}
EACH_MIGRATION = pytest.mark.parametrize("migration_name", list(MIGRATIONS))
LEGACY_TABLE_TRIGGERS = text(
    "SELECT c.relname, t.tgname, p.proname FROM pg_trigger t "
    "JOIN pg_class c ON c.oid = t.tgrelid "
    "JOIN pg_namespace n ON n.oid = c.relnamespace "
    "JOIN pg_proc p ON p.oid = t.tgfoid "
    "WHERE n.nspname = :s AND NOT t.tgisinternal"
)


def _string_constants(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def _mode_rows(engine) -> list[tuple]:
    with engine.connect() as conn:
        return conn.execute(text(f"SELECT {', '.join(MODE_COLUMNS)} FROM acs_mode")).all()


def _snapshot(engine: Engine) -> dict[str, object]:
    with engine.connect() as conn:
        tables = (
            conn.execute(
                text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = :s AND table_type = 'BASE TABLE' ORDER BY table_name"
                ),
                {"s": config.DEFAULT_DB_SCHEMA},
            )
            .scalars()
            .all()
        )
        tables = [name for name in tables if not is_acs_name(name)]
        columns = conn.execute(
            text(
                "SELECT table_name, column_name, data_type, is_nullable, column_default "
                "FROM information_schema.columns WHERE table_schema = :s ORDER BY table_name, ordinal_position"
            ),
            {"s": config.DEFAULT_DB_SCHEMA},
        ).all()
        columns = [column for column in columns if not is_acs_name(column[0])]
        counts = {t: conn.execute(text(f'SELECT count(*) FROM "{t}"')).scalar_one() for t in tables}
    return {"tables": tables, "columns": columns, "counts": counts}


def _tables(engine) -> set[str]:
    with engine.connect() as conn:
        return set(
            conn.execute(
                text("SELECT table_name FROM information_schema.tables WHERE table_schema = :s"),
                {"s": config.DEFAULT_DB_SCHEMA},
            )
            .scalars()
            .all()
        )


def _enum_types(engine) -> set[str]:
    with engine.connect() as conn:
        return set(
            conn.execute(
                text(
                    "SELECT t.typname FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace "
                    "WHERE t.typtype = 'e' AND n.nspname = :s"
                ),
                {"s": config.DEFAULT_DB_SCHEMA},
            )
            .scalars()
            .all()
        )


def _to_the_revision_of(name: str) -> None:
    migrate(command.downgrade, migration_module(name).revision)


def _to_the_revision_before(name: str) -> None:
    migrate(command.downgrade, migration_module(name).down_revision)


def test_upgrade_adds_one_legacy_row_started_in_this_run(sync_engine, acs_clone_database):
    rows = _mode_rows(sync_engine)

    assert len(rows) == 1
    (mode, started_at, epoch, first_activating, sync_started, cutover, revert_ends, native_first) = rows[0]
    run_epoch = int(RUN_EPOCH_IN_DATABASE_NAME.match(acs_clone_database).group(1))
    assert (mode, epoch, native_first) == ("legacy", 1, False)
    assert datetime.fromtimestamp(run_epoch, timezone.utc) <= started_at <= datetime.now(timezone.utc)
    assert (first_activating, sync_started, cutover, revert_ends) == (None, None, None, None)


def test_table_has_exactly_the_eight_columns(sync_engine):
    with sync_engine.connect() as conn:
        columns = (
            conn.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = :s AND table_name = 'acs_mode' ORDER BY ordinal_position"
                ),
                {"s": config.DEFAULT_DB_SCHEMA},
            )
            .scalars()
            .all()
        )

    assert columns == MODE_COLUMNS


def test_table_holds_at_most_one_row(sync_engine):
    with pytest.raises(IntegrityError):
        with sync_engine.begin() as conn:
            conn.execute(text("INSERT INTO acs_mode (mode, mode_started_at, epoch) VALUES ('legacy', now(), 2)"))

    assert len(_mode_rows(sync_engine)) == 1


def test_every_sql_source_is_copied_unchanged_into_a_migration():
    sources = sorted(ACS_SQL_DIR.glob("*.sql"))
    assert sources, f"no .sql sources under {ACS_SQL_DIR}"
    constants = {value for path in VERSIONS_DIR.glob("*.py") for value in _string_constants(path)}

    for source in sources:
        assert source.read_bytes().decode("utf-8") in constants, f"{source.name} is not copied byte for byte"


@EACH_MIGRATION
def test_downgrade_has_no_cascade_and_drops_only_its_tables_and_enum_types(sync_engine, migration_name):
    expected_tables, expected_enum_types = MIGRATIONS[migration_name]
    source = inspect.getsource(migration_module(migration_name).downgrade)
    _to_the_revision_of(migration_name)
    before = _snapshot(sync_engine)
    tables_before = _tables(sync_engine)
    enum_types_before = _enum_types(sync_engine)

    migrate(command.downgrade, migration_module(migration_name).down_revision)

    assert "cascade" not in source.lower()
    assert tables_before - _tables(sync_engine) == expected_tables
    assert enum_types_before - _enum_types(sync_engine) == expected_enum_types
    assert _snapshot(sync_engine) == before


@EACH_MIGRATION
def test_upgrade_changes_no_other_table_or_row(sync_engine, migration_name):
    expected_tables, expected_enum_types = MIGRATIONS[migration_name]
    _to_the_revision_before(migration_name)
    before = _snapshot(sync_engine)

    migrate(command.upgrade, migration_module(migration_name).revision)

    assert _snapshot(sync_engine) == before
    assert expected_tables <= _tables(sync_engine)
    assert expected_enum_types <= _enum_types(sync_engine)


def _acs_only(obj, name, type_, reflected, compare_to):
    if type_ == "table":
        return is_acs_name(name)
    parent = getattr(obj, "table", None)
    return parent is None or is_acs_name(parent.name)


def test_metadata_matches_the_upgraded_database(sync_engine):
    with sync_engine.connect() as conn:
        context = MigrationContext.configure(conn, opts={"include_object": _acs_only, "compare_type": True})

        diffs = compare_metadata(context, ACS_METADATA)

    assert [diff for diff in diffs if any(name in repr(diff) for name in ACS_METADATA.tables)] == []


def test_metadata_indexes_render_the_ddl_of_the_sql_source():
    sources = "".join(path.read_text(encoding="utf-8") for path in ACS_SQL_DIR.glob("*.sql")).replace(
        f"{SCHEMA_PLACEHOLDER}.", ""
    )
    indexes = [index for table in ACS_METADATA.tables.values() for index in table.indexes]

    assert indexes
    for index in indexes:
        assert f"{CreateIndex(index).compile(dialect=postgresql.dialect())};" in sources


def _table_ddl(sources: str, table: str) -> str:
    start = sources.index(f"CREATE TABLE {SCHEMA_PLACEHOLDER}.{table} (")
    return sources[start : sources.index("\n);", start)]


def test_metadata_checks_copy_the_sql_source_of_their_table():
    sources = "".join(path.read_text(encoding="utf-8") for path in ACS_SQL_DIR.glob("*.sql"))
    checks = [
        (table.name, constraint)
        for table in ACS_METADATA.tables.values()
        for constraint in table.constraints
        if isinstance(constraint, CheckConstraint)
    ]

    assert checks
    for table, check in checks:
        constraint = f"CONSTRAINT {check.name} CHECK ({check.sqltext})"
        assert (
            constraint in _table_ddl(sources, table)
            or f"ALTER TABLE {SCHEMA_PLACEHOLDER}.{table}\n    ADD {constraint};" in sources
        )


def test_metadata_is_not_the_shared_sqlmodel_metadata():
    from sqlmodel import SQLModel

    assert ACS_METADATA is not SQLModel.metadata
    assert "acs_mode" not in SQLModel.metadata.tables


def test_is_acs_name_tells_every_acs_table_from_others():
    assert all(is_acs_name(name) for name in ACS_METADATA.tables)
    assert not is_acs_name("assistants")
    assert not is_acs_name("table_migration_status")


def _env_include_object():
    path = Path(config.ALEMBIC_MIGRATIONS_DIR) / "env.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    function = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "include_object")
    namespace = {"is_acs_name": is_acs_name}
    exec(compile(ast.Module([function], []), str(path), "exec"), namespace)
    return namespace["include_object"]


def test_autogenerate_leaves_the_mode_table_alone():
    include_object = _env_include_object()

    assert include_object(None, "acs_mode", "table", True, None) is False
    assert include_object(None, "acs_assistants_id_hash", "index", True, None) is False
    assert include_object(None, "assistants", "table", True, None) is True
    assert include_object(None, "table_migration_status", "table", True, None) is False


def _load_env() -> None:
    spec = spec_from_file_location("acs_alembic_env_under_test", Path(config.ALEMBIC_MIGRATIONS_DIR) / "env.py")
    module = module_from_spec(spec)
    with patch.object(alembic, "context", MagicMock()):
        spec.loader.exec_module(module)


def _no_tables(name, type_, parent_names):
    return type_ != "table"


def test_autogenerate_leaves_the_acs_enum_types_alone(sync_engine):
    _load_env()
    with sync_engine.begin() as conn:
        conn.execute(text("CREATE TYPE unused_enum_probe AS ENUM ('a')"))

    with sync_engine.connect() as conn:
        diffs = compare_metadata(MigrationContext.configure(conn, opts={"include_name": _no_tables}), MetaData())

    dropped = {diff[1] for diff in diffs if diff[0] == "drop_enum"}
    assert "unused_enum_probe" in dropped
    assert dropped & (RELATION_ENUM_TYPES | ROLE_ENUM_TYPES) == set()
