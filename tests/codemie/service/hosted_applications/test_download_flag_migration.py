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

"""``permissions.can_download``: the per-person hosted download flag, absent for every older row."""

import os
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

from codemie.rest_api.models.permission import Permission
from tests.codemie.service.hosted_applications.conftest import MIGRATIONS, load_migration, sync_migration_connection

NAME = next(path.name for path in MIGRATIONS.glob("*_permissions_can_download.py"))


def test_model_column_defaults_to_false_and_is_not_null():
    column = Permission.__table__.c.can_download
    assert isinstance(column.type, sa.Boolean)
    assert column.nullable is False
    assert column.server_default is not None
    assert Permission.model_fields["can_download"].default is False


def test_revision_follows_the_platform_head():
    migration = load_migration(NAME)
    assert migration.down_revision == "b3c5d7e9f1a2"


def _admin_schema(url):
    from sqlalchemy import create_engine

    schema = "dl_flag_" + uuid4().hex
    admin = create_engine(url.replace("+asyncpg", "+psycopg2"))
    with admin.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    return admin, schema


def _drop(admin, schema):
    with admin.begin() as connection:
        connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    admin.dispose()


def _upgrade_and_downgrade(url, schema, with_table):
    migration = load_migration(NAME)
    with sync_migration_connection(url, schema) as connection:
        if with_table:
            connection.execute(text("CREATE TABLE permissions (id uuid PRIMARY KEY)"))
            connection.execute(text("INSERT INTO permissions (id) VALUES (gen_random_uuid())"))
            connection.commit()
        context = MigrationContext.configure(connection)
        migration.op = Operations(context)
        with context.begin_transaction():
            migration.upgrade()
            flags = (
                connection.execute(text("SELECT can_download FROM permissions")).scalars().all() if with_table else []
            )
            columns = connection.execute(
                text(
                    "SELECT is_nullable, column_default FROM information_schema.columns "
                    "WHERE table_schema = current_schema() AND table_name = 'permissions' "
                    "AND column_name = 'can_download'"
                )
            ).all()
            migration.downgrade()
            after = connection.execute(
                text(
                    "SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() "
                    "AND table_name = 'permissions' AND column_name = 'can_download'"
                )
            ).all()
    return flags, columns, after


def test_upgrade_adds_a_false_default_column_and_downgrade_drops_it():
    url = os.environ.get("HOSTED_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database")
    admin, schema = _admin_schema(url)
    try:
        flags, columns, after = _upgrade_and_downgrade(url, schema, with_table=True)
    finally:
        _drop(admin, schema)
    assert flags == [False]
    assert columns == [("NO", "false")]
    assert after == []


def test_upgrade_is_a_no_op_where_the_permissions_table_is_absent():
    url = os.environ.get("HOSTED_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database")
    admin, schema = _admin_schema(url)
    try:
        flags, columns, after = _upgrade_and_downgrade(url, schema, with_table=False)
    finally:
        _drop(admin, schema)
    assert (flags, columns, after) == ([], [], [])
