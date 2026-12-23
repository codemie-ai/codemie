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
from sqlalchemy import Engine, MetaData, text
from sqlalchemy.exc import IntegrityError

from codemie.configs import config
from codemie_acs.bootstrap import is_acs_name
from codemie_acs.models import ACS_METADATA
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
    "writer",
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
HISTORY_MIGRATION = "acs_history"
HISTORY_TABLES = {
    "acs_history_event",
    "acs_history_staging",
    "acs_history_digest",
    "acs_decision_event",
    "acs_delegated_use_event",
    "acs_writer_session",
}
ID_HASH_MIGRATION = "acs_id_hash_indexes"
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
    HISTORY_MIGRATION: (HISTORY_TABLES, {"acs_writer"}),
    ID_HASH_MIGRATION: (set(), set()),
}
STEPS_WITH_A_LOCK_TIMEOUT = (
    (HISTORY_MIGRATION, "upgrade"),
    (HISTORY_MIGRATION, "downgrade"),
    (ID_HASH_MIGRATION, "upgrade"),
    (ID_HASH_MIGRATION, "downgrade"),
)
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
        count_each_table = " UNION ALL ".join(f"SELECT '{t}', count(*) FROM \"{t}\"" for t in tables)
        counts = dict(conn.execute(text(count_each_table)).tuples().all())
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


def test_upgrade_adds_one_legacy_row_started_in_this_run(sync_engine, acs_clone_database):
    rows = _mode_rows(sync_engine)

    assert len(rows) == 1
    (mode, started_at, epoch, first_activating, sync_started, cutover, revert_ends, native_first, writer) = rows[0]
    run_epoch = int(RUN_EPOCH_IN_DATABASE_NAME.match(acs_clone_database).group(1))
    assert (mode, epoch, native_first) == ("legacy", 1, False)
    assert datetime.fromtimestamp(run_epoch, timezone.utc) <= started_at <= datetime.now(timezone.utc)
    assert (first_activating, sync_started, cutover, revert_ends, writer) == (None, None, None, None, None)


def test_table_has_exactly_the_mode_columns(sync_engine):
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


def test_each_grade_gives_its_verbs(sync_engine):
    with sync_engine.connect() as conn:
        rows = conn.execute(text("SELECT grade::text, verb::text FROM acs_grade_verb")).tuples().all()

    assert sorted(rows) == [
        ("EDIT", "EDIT"),
        ("EDIT", "USE"),
        ("EDIT", "VIEW"),
        ("MANAGE", "EDIT"),
        ("MANAGE", "MANAGE"),
        ("MANAGE", "USE"),
        ("MANAGE", "VIEW"),
        ("USE", "USE"),
        ("VIEW", "VIEW"),
        ("VIEW_USE", "USE"),
        ("VIEW_USE", "VIEW"),
    ]


def test_history_and_index_migrations_set_the_lock_timeout_before_any_change(monkeypatch):
    for name, step in STEPS_WITH_A_LOCK_TIMEOUT:
        module = migration_module(name)
        executed = []
        monkeypatch.setattr(module, "op", MagicMock(execute=executed.append))

        getattr(module, step)()

        assert executed[0] == "SET LOCAL lock_timeout = '5s'", (name, step)
        assert len(executed) > 1, (name, step)


def test_every_sql_source_is_copied_unchanged_into_a_migration():
    sources = sorted(ACS_SQL_DIR.glob("*.sql"))
    assert sources, f"no .sql sources under {ACS_SQL_DIR}"
    constants = {value for path in VERSIONS_DIR.glob("*.py") for value in _string_constants(path)}

    for source in sources:
        _license, sql = source.read_bytes().decode("utf-8").split("\n\n", 1)
        assert sql in constants, f"{source.name} is not copied byte for byte"


def _assert_downgrade_drops_only_its_own_objects(engine: Engine, name: str) -> None:
    expected_tables, expected_enum_types = MIGRATIONS[name]
    module = migration_module(name)
    migrate(command.downgrade, module.revision)
    before = _snapshot(engine)
    tables_before = _tables(engine)
    enum_types_before = _enum_types(engine)

    migrate(command.downgrade, module.down_revision)

    assert "cascade" not in inspect.getsource(module.downgrade).lower(), name
    assert tables_before - _tables(engine) == expected_tables, name
    assert enum_types_before - _enum_types(engine) == expected_enum_types, name
    assert _snapshot(engine) == before, name


def _assert_upgrade_changes_no_other_table_or_row(engine: Engine, name: str) -> None:
    expected_tables, expected_enum_types = MIGRATIONS[name]
    module = migration_module(name)
    migrate(command.upgrade, module.down_revision)
    before = _snapshot(engine)

    migrate(command.upgrade, module.revision)

    assert _snapshot(engine) == before, name
    assert expected_tables <= _tables(engine), name
    assert expected_enum_types <= _enum_types(engine), name


def test_each_migration_drops_and_adds_only_its_own_tables_and_enum_types(sync_engine):
    for name in reversed(MIGRATIONS):
        _assert_downgrade_drops_only_its_own_objects(sync_engine, name)
    for name in MIGRATIONS:
        _assert_upgrade_changes_no_other_table_or_row(sync_engine, name)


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
