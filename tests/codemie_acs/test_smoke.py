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

from unittest.mock import MagicMock

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.dialects.postgresql.asyncpg import PGDialect_asyncpg
from sqlalchemy.exc import DBAPIError

from codemie.clients.postgres import PostgresClient
from codemie.configs import config

MINIMUM_SERVER_VERSION_NUM = 170000


def _alembic_head() -> str:
    cfg = Config(config.ALEMBIC_INI_PATH)
    cfg.set_main_option("script_location", str(config.ALEMBIC_MIGRATIONS_DIR))
    return ScriptDirectory.from_config(cfg).get_current_head()


def test_server_is_postgresql_17(sync_engine):
    with sync_engine.connect() as connection:
        version_num = int(connection.execute(text("SHOW server_version_num")).scalar_one())

    assert version_num >= MINIMUM_SERVER_VERSION_NUM


def test_alembic_version_is_head(sync_engine):
    with sync_engine.connect() as connection:
        version = connection.execute(
            text(f"SELECT version_num FROM {config.DEFAULT_DB_SCHEMA}.alembic_version")
        ).scalar_one()

    assert version == _alembic_head()


def test_codemie_acs_imports():
    import codemie_acs

    assert codemie_acs.__name__ == "codemie_acs"


@pytest.mark.asyncio
async def test_sync_and_async_engines_point_at_the_clone(sync_engine, async_engine):
    with PostgresClient.get_engine().connect() as connection:
        app_sync = connection.execute(text("SELECT current_database()")).scalar_one()
    with sync_engine.connect() as connection:
        fixture_sync = connection.execute(text("SELECT current_database()")).scalar_one()
    async with async_engine.connect() as connection:
        fixture_async = (await connection.execute(text("SELECT current_database()"))).scalar_one()
    async with PostgresClient.get_async_engine().connect() as connection:
        app_async = (await connection.execute(text("SELECT current_database()"))).scalar_one()

    assert app_sync == fixture_sync == fixture_async == app_async
    assert app_sync.startswith("acs_t_")
    assert not app_sync.endswith("_tpl")


STALE_EPOCH = 1


def _stale_connection(names, failing=()):
    connection = MagicMock()
    selection = MagicMock()
    selection.scalars.return_value = iter(names)
    statements = []

    def execute(statement, *args, **kwargs):
        sql = str(statement)
        if sql.startswith("SELECT"):
            return selection
        statements.append(sql)
        if any(name in sql for name in failing):
            raise DBAPIError("DROP DATABASE", None, Exception("must be owner"))
        return MagicMock()

    connection.execute.side_effect = execute
    return connection, statements


def test_drop_stale_databases_drops_only_names_matching_the_strict_pattern(drop_stale_databases):
    name = f"acs_t_{STALE_EPOCH}_deadbeef_7"
    injected = f'acs_t_{STALE_EPOCH}_deadbeef_7"; DROP DATABASE postgres; --'
    connection, statements = _stale_connection([name, injected, f"acs_t_{STALE_EPOCH}_x"])

    drop_stale_databases(connection)

    assert statements == [f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)']


def test_drop_stale_databases_skips_a_database_the_role_cannot_drop(drop_stale_databases):
    foreign = f"acs_t_{STALE_EPOCH}_deadbeef_1"
    own = f"acs_t_{STALE_EPOCH}_deadbeef_2"
    connection, statements = _stale_connection([foreign, own], failing=[foreign])

    drop_stale_databases(connection)

    assert statements == [
        f'DROP DATABASE IF EXISTS "{foreign}" WITH (FORCE)',
        f'DROP DATABASE IF EXISTS "{own}" WITH (FORCE)',
    ]


SOURCE_URL = "postgresql://acs@db.example.com:5432/postgres"


def _asyncpg_connect_ssl(url):
    _, options = PGDialect_asyncpg().create_connect_args(url)
    return options.get("ssl")


def test_async_database_url_keeps_sslmode_require(async_database_url):
    url = async_database_url(f"{SOURCE_URL}?sslmode=require")

    assert url.drivername == "postgresql+asyncpg"
    assert url.database == "acs_t_1_deadbeef_1"
    assert dict(url.query) == {"ssl": "require"}
    assert _asyncpg_connect_ssl(url) == "require"


def test_async_database_url_keeps_sslmode_verify_full(async_database_url):
    url = async_database_url(f"{SOURCE_URL}?sslmode=verify-full")

    assert dict(url.query) == {"ssl": "verify-full"}
    assert _asyncpg_connect_ssl(url) == "verify-full"


def test_async_database_url_drops_options_unrelated_to_transport_security(async_database_url):
    url = async_database_url(f"{SOURCE_URL}?application_name=acs&connect_timeout=5")

    assert not url.query
    assert _asyncpg_connect_ssl(url) is None


@pytest.mark.parametrize("option", ["sslrootcert=/ca.pem", "sslcert=/c.pem", "sslkey=/k.pem", "gssencmode=require"])
def test_async_database_url_rejects_security_options_asyncpg_cannot_take(async_database_url, option):
    name = option.split("=", 1)[0]

    with pytest.raises(ValueError, match=name):
        async_database_url(f"{SOURCE_URL}?sslmode=verify-full&{option}")


def test_async_database_url_rejects_an_unknown_sslmode(async_database_url):
    with pytest.raises(ValueError, match="sslmode='strict'"):
        async_database_url(f"{SOURCE_URL}?sslmode=strict")
