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

import pytest
from alembic import command
from sqlalchemy import create_engine, text

from codemie.clients.postgres import PostgresClient
from codemie.configs import config
from codemie_acs.models import ACS_METADATA
from tests.codemie_acs.conftest import RUN_EPOCH, RUN_ID, _clone_counter, _database_url, _reset_engine_caches
from tests.codemie_acs.migration_steps import migrate, migration_module
from tests.codemie_acs.sql_catalog import ENUMS, TABLES, acs_objects_outside, catalog_of_sources, describe, differences

OTHER_SCHEMA = "acme"
FIRST_ACS_MIGRATION = "acs_mode_table"
LAST_ACS_MIGRATION = "acs_role_permission_tables"


def _database_name() -> str:
    return f"acs_t_{RUN_EPOCH}_{RUN_ID}_{next(_clone_counter)}"


@pytest.fixture
def other_schema_database(acs_template_database, monkeypatch):
    database = _database_name()
    acs_template_database.execute(text(f'CREATE DATABASE "{database}"'))
    engine = create_engine(_database_url(database), isolation_level="AUTOCOMMIT")
    with engine.connect() as connection:
        connection.execute(text(f"CREATE SCHEMA {OTHER_SCHEMA}"))
    monkeypatch.setattr(config, "DEFAULT_DB_SCHEMA", OTHER_SCHEMA)
    monkeypatch.setattr(config, "PG_URL", _database_url(database).render_as_string(False))
    _reset_engine_caches()
    try:
        yield engine
    finally:
        PostgresClient.cleanup_engine()
        _reset_engine_caches()
        engine.dispose()
        acs_template_database.execute(text(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)'))


@pytest.fixture
def migrated_in_other_schema(other_schema_database):
    migrate(command.stamp, migration_module(FIRST_ACS_MIGRATION).down_revision)
    migrate(command.upgrade, migration_module(LAST_ACS_MIGRATION).revision)
    return other_schema_database


def _catalog(engine) -> dict[str, list[tuple]]:
    with engine.connect() as connection:
        return describe(connection, OTHER_SCHEMA)


def test_every_acs_table_is_created_in_the_configured_schema_and_nowhere_else(migrated_in_other_schema):
    catalog = _catalog(migrated_in_other_schema)
    with migrated_in_other_schema.connect() as connection:
        outside = acs_objects_outside(connection, OTHER_SCHEMA)

    assert {row[0] for row in catalog["tables"]} == set(ACS_METADATA.tables)
    assert catalog["enums"]
    assert outside == []


def test_the_objects_in_the_configured_schema_agree_with_the_sources_rendered_for_it(
    migrated_in_other_schema, acs_template_database
):
    migrated = _catalog(migrated_in_other_schema)

    with catalog_of_sources(acs_template_database, _database_name(), OTHER_SCHEMA) as from_sources:
        assert from_sources["tables"]
        assert differences(migrated, from_sources) == {}


def test_the_downgrade_removes_every_acs_object_from_the_configured_schema(migrated_in_other_schema):
    migrate(command.downgrade, migration_module(FIRST_ACS_MIGRATION).down_revision)

    with migrated_in_other_schema.connect() as connection:
        tables = connection.execute(text(TABLES), {"schema": OTHER_SCHEMA}).all()
        enums = connection.execute(text(ENUMS), {"schema": OTHER_SCHEMA}).all()
        outside = acs_objects_outside(connection, OTHER_SCHEMA)

    assert (tables, enums, outside) == ([], [], [])
