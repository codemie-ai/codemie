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

import itertools
import os
import re
import secrets
import time
from collections.abc import Mapping

import pytest
import pytest_asyncio
from alembic import command
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, Connection, Engine, make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

ACS_TEST_PG_URL = os.environ.get("ACS_TEST_PG_URL", "")
RUN_EPOCH = int(time.time())
RUN_ID = secrets.token_hex(4)
TEMPLATE_NAME = f"acs_t_{RUN_EPOCH}_{RUN_ID}_tpl"
STALE_AFTER_SECONDS = 6 * 3600
CONNECT_RETRY_SECONDS = 5
MINIMUM_SERVER_VERSION_NUM = 170000
CI_VALUES = {"1", "true", "yes"}
STALE_DATABASE_PATTERN = re.compile(r"acs_t_(\d+)_[0-9a-f]+_(?:tpl|src|\d+)")
ASYNCPG_SSL_MODES = frozenset({"disable", "allow", "prefer", "require", "verify-ca", "verify-full"})
ASYNCPG_UNSUPPORTED_OPTIONS = frozenset({"requiressl", "gssencmode", "channel_binding", "krbsrvname", "gsslib"})

os.environ["ENV"] = "acs-test"
if ACS_TEST_PG_URL:
    os.environ["PG_URL"] = (
        make_url(ACS_TEST_PG_URL).set(drivername="postgresql", database=TEMPLATE_NAME).render_as_string(False)
    )

from codemie.clients.postgres import PostgresClient
from codemie.configs import config
from codemie_acs.bootstrap import install
from tests.codemie_acs.capture import log_records
from tests.codemie_acs.migration_steps import alembic_config

install()

_state = {"skipped": 0}
_clone_counter = itertools.count(1)


def _in_ci() -> bool:
    return os.environ.get("CI", "").lower() in CI_VALUES


def _database_url(database: str, drivername: str = "postgresql") -> URL:
    return make_url(ACS_TEST_PG_URL).set(drivername=drivername, database=database)


def _asyncpg_query(query: Mapping[str, str | tuple[str, ...]]) -> dict[str, str]:
    options = dict(query)
    sslmode = options.pop("sslmode", None)
    unsupported = sorted(name for name in options if name.startswith("ssl") or name in ASYNCPG_UNSUPPORTED_OPTIONS)
    if unsupported:
        raise ValueError(
            f"ACS_TEST_PG_URL sets {', '.join(unsupported)}, which the asyncpg engine cannot take from the URL; "
            "pass certificates through PGSSLROOTCERT, PGSSLCERT and PGSSLKEY, which both drivers read"
        )
    if sslmode is None:
        return {}
    if sslmode not in ASYNCPG_SSL_MODES:
        raise ValueError(f"ACS_TEST_PG_URL has sslmode={sslmode!r}; use one of {', '.join(sorted(ASYNCPG_SSL_MODES))}")
    return {"ssl": sslmode}


def _async_database_url(database: str) -> URL:
    url = _database_url(database, drivername="postgresql+asyncpg")
    return url.set(query=_asyncpg_query(url.query))


def _reset_engine_caches() -> None:
    PostgresClient._engines.clear()
    PostgresClient._async_engines.clear()
    PostgresClient._ledger_async_engines.clear()
    PostgresClient._ledger_stream_slots.clear()


def _dispose_engines_synchronously() -> None:
    PostgresClient.cleanup_engine()
    PostgresClient.cleanup_async_engine()
    PostgresClient.cleanup_ledger_async_engine()


def _fail_or_skip(reason: str) -> None:
    if _in_ci():
        pytest.exit(reason, returncode=1)
    pytest.skip(reason)


def _connect_admin_engine() -> tuple[Engine, Connection]:
    if not ACS_TEST_PG_URL:
        _fail_or_skip("ACS_TEST_PG_URL is not set")
    try:
        _asyncpg_query(make_url(ACS_TEST_PG_URL).query)
    except ValueError as error:
        pytest.exit(str(error), returncode=1)
    engine = create_engine(
        _database_url(make_url(ACS_TEST_PG_URL).database or "postgres"), isolation_level="AUTOCOMMIT"
    )
    deadline = time.monotonic() + CONNECT_RETRY_SECONDS
    while True:
        try:
            connection = engine.connect()
            break
        except Exception as error:
            if time.monotonic() >= deadline:
                engine.dispose()
                _fail_or_skip(f"the PostgreSQL server in ACS_TEST_PG_URL is not reachable: {type(error).__name__}")
            time.sleep(0.25)
    return engine, connection


def _drop_stale_databases(connection: Connection) -> None:
    names = connection.execute(text("SELECT datname FROM pg_database WHERE datname LIKE 'acs\\_t\\_%'")).scalars()
    for name in list(names):
        match = STALE_DATABASE_PATTERN.fullmatch(name)
        if match and RUN_EPOCH - int(match.group(1)) > STALE_AFTER_SECONDS:
            try:
                connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
            except DBAPIError:
                continue


@pytest.fixture(scope="session", autouse=True)
def acs_template_database():
    admin_engine, admin = _connect_admin_engine()
    try:
        version_num = int(admin.execute(text("SHOW server_version_num")).scalar_one())
        if version_num < MINIMUM_SERVER_VERSION_NUM:
            pytest.exit(
                f"the ACS tests need PostgreSQL 17 or later, the server is {version_num}",
                returncode=1,
            )
        _drop_stale_databases(admin)
        admin.execute(text(f'CREATE DATABASE "{TEMPLATE_NAME}"'))
        try:
            config.PG_URL = _database_url(TEMPLATE_NAME).render_as_string(False)
            _reset_engine_caches()
            command.upgrade(alembic_config(), "head")
            _dispose_engines_synchronously()
            yield admin
        finally:
            _dispose_engines_synchronously()
            admin.execute(text(f'DROP DATABASE IF EXISTS "{TEMPLATE_NAME}" WITH (FORCE)'))
    finally:
        admin.close()
        admin_engine.dispose()


@pytest.fixture(autouse=True)
def acs_clone_database(acs_template_database):
    clone = f"acs_t_{RUN_EPOCH}_{RUN_ID}_{next(_clone_counter)}"
    acs_template_database.execute(text(f'CREATE DATABASE "{clone}" TEMPLATE "{TEMPLATE_NAME}"'))
    config.PG_URL = _database_url(clone).render_as_string(False)
    _reset_engine_caches()
    try:
        yield clone
    finally:
        PostgresClient.cleanup_engine()
        _reset_engine_caches()
        acs_template_database.execute(text(f'DROP DATABASE IF EXISTS "{clone}" WITH (FORCE)'))


@pytest_asyncio.fixture(autouse=True)
async def acs_dispose_async_engines(acs_clone_database):
    yield
    await PostgresClient.dispose_async_engines()


@pytest.fixture
def drop_stale_databases():
    return _drop_stale_databases


@pytest.fixture
def async_database_url(monkeypatch):
    def build(source_url: str, database: str = "acs_t_1_deadbeef_1") -> URL:
        monkeypatch.setitem(globals(), "ACS_TEST_PG_URL", source_url)
        return _async_database_url(database)

    return build


@pytest.fixture
def captured_logs():
    with log_records() as records:
        yield records


@pytest.fixture
def contexts(monkeypatch):
    from codemie_acs import api

    captured = []
    make_context = api.make_context

    def spy(*args, **kwargs):
        context = make_context(*args, **kwargs)
        captured.append(context)
        return context

    monkeypatch.setattr(api, "make_context", spy)
    return captured


@pytest.fixture
def sync_engine(acs_clone_database):
    engine = create_engine(
        _database_url(acs_clone_database),
        connect_args={"options": f"-c search_path={config.DEFAULT_DB_SCHEMA},public"},
    )
    yield engine
    engine.dispose()


@pytest_asyncio.fixture
async def async_engine(acs_clone_database):
    engine = create_async_engine(
        _async_database_url(acs_clone_database),
        connect_args={"server_settings": {"search_path": f"{config.DEFAULT_DB_SCHEMA},public"}},
    )
    yield engine
    await engine.dispose()


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    if report.skipped and not hasattr(report, "wasxfail"):
        _state["skipped"] += 1


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if _state["skipped"] > 0:
        session.exitstatus = 1
