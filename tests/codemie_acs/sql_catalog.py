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

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.dialects.postgresql import ENUM
from sqlalchemy.engine import Connection

import codemie_acs.repository
from codemie_acs.models import ACS_METADATA
from codemie_acs.repository.schema_sql import render
from tests.codemie_acs.conftest import _database_url

SOURCE_DIR = Path(codemie_acs.repository.__file__).with_name("sql")

TABLES = """
SELECT c.relname AS name, pg_get_partkeydef(c.oid)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = :schema AND c.relkind IN ('r', 'p') AND c.relname LIKE 'acs\\_%'
ORDER BY 1
"""
COLUMNS = """
SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull, a.attidentity,
       pg_get_expr(d.adbin, d.adrelid)
FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
WHERE n.nspname = :schema AND c.relkind IN ('r', 'p') AND c.relname LIKE 'acs\\_%'
  AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY 1, a.attnum
"""
CONSTRAINTS = """
SELECT c.relname, k.conname, pg_get_constraintdef(k.oid)
FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = :schema AND c.relname LIKE 'acs\\_%'
ORDER BY 1, 2
"""
INDEXES = """
SELECT tablename, indexname, indexdef FROM pg_indexes
WHERE schemaname = :schema AND tablename LIKE 'acs\\_%'
ORDER BY 1, 2
"""
ENUMS = """
SELECT t.typname, e.enumsortorder, e.enumlabel
FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace JOIN pg_enum e ON e.enumtypid = t.oid
WHERE n.nspname = :schema AND t.typname LIKE 'acs\\_%'
ORDER BY 1, 2
"""
FUNCTIONS = """
SELECT p.proname, pg_get_function_identity_arguments(p.oid), pg_get_functiondef(p.oid)
FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname = :schema AND p.proname LIKE 'acs\\_%'
ORDER BY 1, 2
"""
TRIGGERS = """
SELECT c.relname, t.tgname, pg_get_triggerdef(t.oid), t.tgdeferrable, t.tginitdeferred, t.tgenabled
FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = :schema AND NOT t.tgisinternal AND t.tgname LIKE 'acs\\_%'
ORDER BY 1, 2
"""
ACS_OBJECTS_OUTSIDE = """
SELECT n.nspname, c.relname
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relname LIKE 'acs\\_%' AND n.nspname <> :schema
UNION ALL
SELECT n.nspname, t.typname
FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
WHERE t.typname LIKE 'acs\\_%' AND t.typtype = 'e' AND n.nspname <> :schema
ORDER BY 1, 2
"""
CATALOG = {
    "tables": TABLES,
    "columns": COLUMNS,
    "constraints": CONSTRAINTS,
    "indexes": INDEXES,
    "enums": ENUMS,
    "functions": FUNCTIONS,
    "triggers": TRIGGERS,
}


def source_files() -> list[Path]:
    return sorted(SOURCE_DIR.glob("*.sql"), key=lambda path: path.name)


def describe(connection: Connection, schema: str) -> dict[str, list[tuple]]:
    connection.execute(text("SET search_path = pg_catalog"))
    return {
        name: [tuple(row) for row in connection.execute(text(query), {"schema": schema})]
        for name, query in CATALOG.items()
    }


def acs_objects_outside(connection: Connection, schema: str) -> list[tuple]:
    return [tuple(row) for row in connection.execute(text(ACS_OBJECTS_OUTSIDE), {"schema": schema})]


def _create_tables(connection: Connection, schema: str) -> None:
    connection.execute(text(f"SET LOCAL search_path = {schema}"))
    columns = [column for table in ACS_METADATA.tables.values() for column in table.columns]
    for enum_type in {column.type for column in columns if isinstance(column.type, ENUM)}:
        enum_type.create(connection)
    ACS_METADATA.create_all(connection)


@contextmanager
def catalog_of_sources(admin: Connection, database: str, schema: str) -> Iterator[dict[str, list[tuple]]]:
    admin.execute(text(f'CREATE DATABASE "{database}"'))
    engine = create_engine(_database_url(database))
    try:
        with engine.begin() as connection:
            connection.execute(text(f"CREATE SCHEMA {schema}"))
            _create_tables(connection, schema)
            for path in source_files():
                connection.execute(text(render(path.read_text(), schema)))
        with engine.connect() as connection:
            yield describe(connection, schema)
    finally:
        engine.dispose()
        admin.execute(text(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)'))


def differences(migrated: dict[str, list[tuple]], from_sources: dict[str, list[tuple]]) -> dict[str, tuple]:
    found = {}
    for name in from_sources:
        only_migrated = sorted(set(migrated[name]) - set(from_sources[name]))
        only_source = sorted(set(from_sources[name]) - set(migrated[name]))
        if only_migrated or only_source or migrated[name] != from_sources[name]:
            found[name] = (only_migrated, only_source)
    return found
