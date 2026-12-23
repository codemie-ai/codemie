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
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager

import pytest
import pytest_asyncio
from alembic import command
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import URL, Connection, Engine, make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

ACS_TEST_PG_URL = os.environ.get("ACS_TEST_PG_URL", "")
RUN_VARIABLE = "ACS_TEST_RUN"
RUN_EPOCH_TEXT, RUN_ID = os.environ.setdefault(RUN_VARIABLE, f"{int(time.time())}_{secrets.token_hex(4)}").split("_")
RUN_EPOCH = int(RUN_EPOCH_TEXT)
WORKER_NUMBER = int(os.environ.get("PYTEST_XDIST_WORKER", "gw0").removeprefix("gw"))
CLONES_PER_WORKER = 100_000
TEMPLATE_LOCK_KEY = 4277076
SESSION_OPTIONS = {"jit": "off", "synchronous_commit": "off"}
TEMPLATE_NAME = f"acs_t_{RUN_EPOCH}_{RUN_ID}_tpl"
REGISTRY_TEMPLATE_NAME = f"acs_t_{RUN_EPOCH}_{RUN_ID}_reg"
STALE_AFTER_SECONDS = 6 * 3600
CONNECT_RETRY_SECONDS = 5
MINIMUM_SERVER_VERSION_NUM = 170000
CI_VALUES = {"1", "true", "yes"}
STALE_DATABASE_PATTERN = re.compile(r"acs_t_(\d+)_[0-9a-f]+_(?:tpl|reg|\d+)")
ASYNCPG_SSL_MODES = frozenset({"disable", "allow", "prefer", "require", "verify-ca", "verify-full"})
ASYNCPG_UNSUPPORTED_OPTIONS = frozenset({"requiressl", "gssencmode", "channel_binding", "krbsrvname", "gsslib"})

os.environ["ENV"] = "acs-test"
if ACS_TEST_PG_URL:
    os.environ["PG_URL"] = (
        make_url(ACS_TEST_PG_URL).set(drivername="postgresql", database=TEMPLATE_NAME).render_as_string(False)
    )

from codemie.clients.postgres import PostgresClient
from codemie.configs import config
from codemie.rest_api.main import app
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service.hosted_applications import runtime
from codemie.service.user.authentication_service import clear_auth_token_cache
from codemie_acs.bootstrap import install
from codemie_acs.service.decision_log_pipeline import pipeline
from codemie_acs.service.decision_log_queue import DecisionLogQueue
from codemie_acs.service.decision_log_writer import DecisionLogWriter
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.service.registry.sync import sync
from tests.codemie_acs.capture import check_failure_records, log_records, metric_names
from tests.codemie_acs.evidence_rows import PartitionLock, make_partitions
from tests.codemie_acs.login import load_user
from tests.codemie_acs.migration_steps import alembic_config
from tests.codemie_acs.seed import ALPHA, OWNER, Seeded, seed

install()

_state = {"skipped": 0}
_clone_counter = itertools.count(WORKER_NUMBER * CLONES_PER_WORKER + 1)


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
    PostgresClient._dedicated_async_engines.clear()


async def _dispose_dedicated_async_engines() -> None:
    pid = os.getpid()
    for engines in PostgresClient._dedicated_async_engines.values():
        engine = engines.pop(pid, None)
        if engine is None:
            continue
        await engine.dispose()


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


def _require_supported_server(connection: Connection) -> None:
    version_num = int(connection.execute(text("SHOW server_version_num")).scalar_one())
    if version_num < MINIMUM_SERVER_VERSION_NUM:
        pytest.exit(f"the ACS tests need PostgreSQL 17 or later, the server is {version_num}", returncode=1)


def _drop_stale_databases(connection: Connection) -> None:
    names = connection.execute(text("SELECT datname FROM pg_database WHERE datname LIKE 'acs\\_t\\_%'")).scalars()
    for name in list(names):
        match = STALE_DATABASE_PATTERN.fullmatch(name)
        if match and RUN_EPOCH - int(match.group(1)) > STALE_AFTER_SECONDS:
            try:
                connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
            except DBAPIError:
                continue


@contextmanager
def _template_lock(connection: Connection) -> Iterator[None]:
    connection.execute(text("SELECT pg_advisory_lock(:key)"), {"key": TEMPLATE_LOCK_KEY})
    try:
        yield
    finally:
        connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": TEMPLATE_LOCK_KEY})


def _database_exists(connection: Connection, name: str) -> bool:
    query = text("SELECT EXISTS (SELECT 1 FROM pg_database WHERE datname = :name)")
    return bool(connection.execute(query, {"name": name}).scalar_one())


def _drop_database(connection: Connection, name: str) -> None:
    connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


def _build_database(connection: Connection, name: str, source: str, fill: Callable[[], None]) -> None:
    connection.execute(text(f'CREATE DATABASE "{name}" TEMPLATE "{source}"'))
    url = config.PG_URL
    config.PG_URL = _database_url(name).render_as_string(False)
    _reset_engine_caches()
    try:
        fill()
    except BaseException:
        _dispose_engines_synchronously()
        _drop_database(connection, name)
        raise
    finally:
        _dispose_engines_synchronously()
        config.PG_URL = url


def _build_once(connection: Connection, name: str, source: str, fill: Callable[[], None]) -> None:
    with _template_lock(connection):
        if not _database_exists(connection, name):
            _build_database(connection, name, source, fill)


def _drop_run_databases() -> None:
    engine = create_engine(
        _database_url(make_url(ACS_TEST_PG_URL).database or "postgres"), isolation_level="AUTOCOMMIT"
    )
    try:
        with engine.connect() as connection:
            names = connection.execute(text("SELECT datname FROM pg_database")).scalars().all()
            for name in names:
                if name.startswith(f"acs_t_{RUN_EPOCH}_{RUN_ID}_"):
                    _drop_database(connection, name)
    except DBAPIError:
        return
    finally:
        engine.dispose()


@pytest.fixture(scope="session", autouse=True)
def acs_template_database():
    admin_engine, admin = _connect_admin_engine()
    try:
        _require_supported_server(admin)
        if WORKER_NUMBER == 0:
            _drop_stale_databases(admin)
        _build_once(admin, TEMPLATE_NAME, "template1", lambda: command.upgrade(alembic_config(), "head"))
        yield admin
    finally:
        _dispose_engines_synchronously()
        admin.close()
        admin_engine.dispose()


class LazyClone:
    def __init__(self, admin: Connection, name: str) -> None:
        self.name = name
        self._admin = admin
        self._template = TEMPLATE_NAME
        self._lock = threading.Lock()
        self._created = False
        self._closed = False

    def create(self) -> None:
        with self._lock:
            if self._created or self._closed:
                return
            self._run(f'CREATE DATABASE "{self.name}" TEMPLATE "{self._template}"')
            self._created = True

    def start_with_registry(self) -> bool:
        if not self._created and self._template != REGISTRY_TEMPLATE_NAME:
            _build_once(self._admin, REGISTRY_TEMPLATE_NAME, TEMPLATE_NAME, lambda: sync(SHIPPED_REGISTRY))
            self._template = REGISTRY_TEMPLATE_NAME
        return self._template == REGISTRY_TEMPLATE_NAME

    def drop(self) -> None:
        with self._lock:
            self._closed = True
            if self._created:
                self._run(f'DROP DATABASE IF EXISTS "{self.name}" WITH (FORCE)')

    def _run(self, statement: str) -> None:
        with self._admin.connection.driver_connection.cursor() as cursor:
            cursor.execute(statement)


_active_clone: list[LazyClone] = []


def _set_session_options(driver: str, parameters: dict) -> None:
    if driver == "asyncpg":
        parameters["server_settings"] = {**(parameters.get("server_settings") or {}), **SESSION_OPTIONS}
        return
    given = parameters.get("options") or ""
    missing = [f"-c {name}={value}" for name, value in SESSION_OPTIONS.items() if f"-c {name}=" not in given]
    parameters["options"] = " ".join([given, *missing]).strip()


@event.listens_for(Engine, "do_connect")
def _prepare_connection(dialect, _record, _arguments, parameters) -> None:
    database = parameters.get("dbname") or parameters.get("database")
    for clone in _active_clone:
        if clone.name == database:
            clone.create()
            _set_session_options(dialect.driver, parameters)


def seed_shipped_registry() -> None:
    [clone] = _active_clone
    if not clone.start_with_registry():
        sync(SHIPPED_REGISTRY)


@pytest.fixture(autouse=True)
def acs_clone_database(acs_template_database):
    clone = LazyClone(
        acs_template_database,
        f"acs_t_{RUN_EPOCH}_{RUN_ID}_{next(_clone_counter)}",
    )
    config.PG_URL = _database_url(clone.name).render_as_string(False)
    _reset_engine_caches()
    _active_clone.append(clone)
    try:
        yield clone.name
    finally:
        PostgresClient.cleanup_engine()
        _reset_engine_caches()
        _active_clone.remove(clone)
        clone.drop()


@pytest.fixture(autouse=True)
def fresh_decision_log_pipeline(acs_clone_database, monkeypatch):
    monkeypatch.setattr(pipeline, "queue", DecisionLogQueue(config.ACS_DECISION_LOG_QUEUE_LIMIT))
    yield
    scheduler, pipeline._scheduler = pipeline._scheduler, None
    if scheduler is not None:
        scheduler.shutdown(wait=True)
    pipeline.stop()


@pytest_asyncio.fixture(autouse=True)
async def acs_dispose_async_engines(acs_clone_database):
    yield
    await PostgresClient.dispose_async_engines()
    await _dispose_dedicated_async_engines()


@pytest.fixture
def named_async_engine():
    return PostgresClient.dedicated_async_engine("fixture", 2, 5.0)


@pytest.fixture
def hosted_engine():
    return runtime.hosted_engine()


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
def alarms(captured_logs) -> Callable[[], list[str]]:
    return lambda: metric_names(captured_logs)


@pytest.fixture
def check_failures(captured_logs) -> Callable[[], list[str]]:
    return lambda: [record.message for record in check_failure_records(captured_logs)]


@pytest.fixture
def contexts(monkeypatch):
    from codemie_acs import context_api

    captured = []
    make_context = context_api.make_context

    def spy(*args, **kwargs):
        context = make_context(*args, **kwargs)
        captured.append(context)
        return context

    monkeypatch.setattr(context_api, "make_context", spy)
    return captured


@pytest.fixture
def sync_engine(acs_clone_database):
    engine = create_engine(
        _database_url(acs_clone_database),
        connect_args={"options": f"-c search_path={config.DEFAULT_DB_SCHEMA},public"},
    )
    yield engine
    engine.dispose()


@pytest.fixture
def partitioned(sync_engine: Engine) -> Engine:
    make_partitions(sync_engine)
    return sync_engine


@pytest.fixture
def queue() -> DecisionLogQueue:
    return DecisionLogQueue(100)


@pytest.fixture
def writer(partitioned: Engine, queue: DecisionLogQueue) -> DecisionLogWriter:
    return DecisionLogWriter(queue, partitioned)


@pytest.fixture
def blocked_partition(partitioned: Engine) -> Iterator[PartitionLock]:
    with PartitionLock(partitioned) as lock:
        yield lock


@pytest.fixture
def shipped_registry() -> None:
    seed_shipped_registry()


@pytest.fixture
def seeded(sync_engine) -> Seeded:
    return seed(sync_engine)


@pytest.fixture
def lifetimes(sync_engine, seeded):
    from tests.codemie_acs.acs_rows import write_acs_rows, write_admin_assignments, write_member_assignments

    written = write_acs_rows(sync_engine, seeded)
    write_admin_assignments(sync_engine, seeded, written[ALPHA])
    write_member_assignments(sync_engine, seeded)
    return written


@pytest.fixture
def owner(seeded: Seeded) -> User:
    return load_user(seeded.users[OWNER])


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest_asyncio.fixture
async def async_client():
    clear_auth_token_cache()
    assert authenticate not in app.dependency_overrides
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://acs.test") as http:
        yield http
    clear_auth_token_cache()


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


def pytest_sessionstart(session: pytest.Session) -> None:
    if hasattr(session.config, "workerinput") or session.config.option.collectonly:
        return
    try:
        engine, connection = _connect_admin_engine()
    except pytest.skip.Exception:
        return
    try:
        _require_supported_server(connection)
    finally:
        connection.close()
        engine.dispose()


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if hasattr(session.config, "workerinput"):
        return
    if _state["skipped"] > 0:
        session.exitstatus = 1
    if ACS_TEST_PG_URL and not session.config.option.collectonly:
        _drop_run_databases()
