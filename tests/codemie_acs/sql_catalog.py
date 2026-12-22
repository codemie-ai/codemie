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

import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection

import codemie_acs.repository
from codemie_acs.repository.schema_sql import SCHEMA_PLACEHOLDER, render
from tests.codemie_acs.conftest import _database_url

SOURCE_DIR = Path(codemie_acs.repository.__file__).with_name("sql")
SEEDED_TABLE = re.compile(rf"^INSERT INTO {re.escape(SCHEMA_PLACEHOLDER)}\.(\w+)", re.MULTILINE)

TABLES = """
SELECT c.relname AS name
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
CLOCK_FREE_COLUMNS = """
SELECT a.attname
FROM pg_attribute a
WHERE a.attrelid = to_regclass(:table) AND a.attnum > 0 AND NOT a.attisdropped
  AND format_type(a.atttypid, a.atttypmod) NOT LIKE 'timestamp%'
ORDER BY a.attnum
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
}


def source_files() -> list[Path]:
    return sorted(SOURCE_DIR.glob("*.sql"), key=lambda path: path.name)


def seeded_tables() -> list[str]:
    return sorted({table for path in source_files() for table in SEEDED_TABLE.findall(path.read_text())})


def seeded_rows(connection: Connection, schema: str) -> list[tuple]:
    rows = []
    for table in seeded_tables():
        qualified = f"{schema}.{table}"
        columns = ", ".join(connection.execute(text(CLOCK_FREE_COLUMNS), {"table": qualified}).scalars())
        query = text(f"SELECT {columns} FROM {qualified} ORDER BY {columns}")
        rows.extend((table, *row) for row in connection.execute(query))
    return rows


def describe(connection: Connection, schema: str) -> dict[str, list[tuple]]:
    connection.execute(text("SET search_path = pg_catalog"))
    catalog = {
        name: [tuple(row) for row in connection.execute(text(query), {"schema": schema})]
        for name, query in CATALOG.items()
    }
    return {**catalog, "rows": seeded_rows(connection, schema)}


def acs_objects_outside(connection: Connection, schema: str) -> list[tuple]:
    return [tuple(row) for row in connection.execute(text(ACS_OBJECTS_OUTSIDE), {"schema": schema})]


@contextmanager
def catalog_of_sources(admin: Connection, database: str, schema: str) -> Iterator[dict[str, list[tuple]]]:
    admin.execute(text(f'CREATE DATABASE "{database}"'))
    engine = create_engine(_database_url(database))
    try:
        with engine.begin() as connection:
            connection.execute(text(f"CREATE SCHEMA {schema}"))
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
