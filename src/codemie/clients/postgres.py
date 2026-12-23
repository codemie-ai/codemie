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

import asyncio
import atexit
import hashlib
import json
import os
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar

from pydantic.json import pydantic_encoder
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import Session, create_engine
from urllib.parse import quote_plus

from codemie.configs import config
from codemie.configs.logger import logger
from codemie_acs.context_api import forget_audit_settings, install_before_a_write


def _get_gcp_iam_token() -> str:
    import google.auth
    import google.auth.transport.requests

    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    credentials.refresh(google.auth.transport.requests.Request())
    return credentials.token


def _get_aws_rds_token(host: str | None = None, port: int | None = None, user: str | None = None) -> str:
    """An RDS token, signed for one endpoint and user: POSTGRES_HOST/PORT/USER unless given."""
    import boto3

    region = config.PG_AWS_RDS_REGION or config.AWS_DEFAULT_REGION
    client = boto3.client("rds", region_name=region)
    return client.generate_db_auth_token(
        DBHostname=host or config.POSTGRES_HOST,
        Port=port or config.POSTGRES_PORT,
        DBUsername=user or config.POSTGRES_USER,
        Region=region,
    )


def _get_azure_iam_token() -> str:
    from azure.identity import DefaultAzureCredential

    return DefaultAzureCredential().get_token("https://ossrdbms-aad.database.windows.net/.default").token


_IAM_TOKEN_PROVIDERS = {
    "gcp": _get_gcp_iam_token,
    "aws": _get_aws_rds_token,
    "azure": _get_azure_iam_token,
}


def _get_iam_token(host: str | None = None, port: int | None = None, user: str | None = None) -> str:
    """A token for PG_IAM_AUTH_PROVIDER; only AWS binds it to an endpoint (GCP and Azure tokens are not)."""
    provider = config.PG_IAM_AUTH_PROVIDER
    if provider not in _IAM_TOKEN_PROVIDERS:
        raise ValueError(f"Unsupported PG_IAM_AUTH_PROVIDER: {provider!r}")
    if provider == "aws":
        return _get_aws_rds_token(host=host, port=port, user=user)
    return _IAM_TOKEN_PROVIDERS[provider]()


def _register_iam_token_event(
    engine, host: str | None = None, port: int | None = None, user: str | None = None
) -> None:
    """Authenticate each new connection with a fresh IAM token, for POSTGRES_* unless another endpoint is given."""
    from sqlalchemy import event

    target = engine.sync_engine if hasattr(engine, "sync_engine") else engine

    @event.listens_for(target, "do_connect")
    def _inject_iam_token(dialect, conn_rec, cargs, cparams):
        cparams["password"] = _get_iam_token(host=host, port=port, user=user)


def _register_audit_listeners(engine) -> None:
    """Set the audit settings of each transaction just before its first write."""
    from sqlalchemy import event

    target = engine.sync_engine if hasattr(engine, "sync_engine") else engine
    event.listen(target, "begin", forget_audit_settings)
    event.listen(target, "before_cursor_execute", install_before_a_write)


class PostgresClient:
    _engines = {}
    _async_engines = {}
    _ledger_async_engines = {}
    _dedicated_async_engines = {}  # name -> {pid -> engine}
    _ledger_stream_slots: dict[int, asyncio.BoundedSemaphore] = {}
    initial_pid = os.getpid()

    @classmethod
    def _get_connection_string(cls, async_mode: bool = False):
        if config.PG_URL:
            url = config.PG_URL
            if async_mode:
                if not url.startswith("postgresql+asyncpg://"):
                    # Convert postgresql:// to postgresql+asyncpg://
                    url = url.replace("postgresql://", "postgresql+asyncpg://", 1)
                # asyncpg uses 'ssl=' instead of 'sslmode='
                # https://github.com/MagicStack/asyncpg/issues/737
                ssl_require = "ssl=require"
                if "sslmode=" in url:
                    url = url.replace("sslmode=require", ssl_require)
                    url = url.replace("sslmode=verify-full", ssl_require)
                    url = url.replace("sslmode=verify-ca", ssl_require)
                    url = url.replace("sslmode=prefer", "ssl=prefer")
                    url = url.replace("sslmode=allow", "ssl=allow")
                    url = url.replace("sslmode=disable", "ssl=false")
            return url

        user = quote_plus(config.POSTGRES_USER)
        host = config.POSTGRES_HOST
        port = config.POSTGRES_PORT
        database = quote_plus(config.POSTGRES_DB)
        driver = "+asyncpg" if async_mode else ""

        if config.PG_IAM_AUTH_PROVIDER:
            ssl_mode = "ssl" if async_mode else "sslmode"
            return f"postgresql{driver}://{user}@{host}:{port}/{database}?{ssl_mode}=require"

        password = quote_plus(config.POSTGRES_PASSWORD)
        return f"postgresql{driver}://{user}:{password}@{host}:{port}/{database}"

    @classmethod
    def get_libpq_url(cls) -> str:
        """A plain ``postgresql://`` URL for a driver that connects by itself rather than through an engine.

        With ``PG_IAM_AUTH_PROVIDER`` the configured URL carries no password, so a fresh IAM token is embedded.
        The token is valid for the connection about to be opened and must not be cached - build the URL per use.
        """
        url = make_url(cls._get_connection_string()).set(drivername="postgresql")
        if config.PG_IAM_AUTH_PROVIDER:
            url = url.set(password=_get_iam_token())
        # SQLAlchemy leaves spaces in credentials unescaped, which libpq rejects; a raw space is never valid here.
        return url.render_as_string(hide_password=False).replace(" ", "%20")

    @classmethod
    def get_engine(cls):
        """
        For each new process we create new engine, to not use parent engine to prevent errors
        """
        pid = os.getpid()
        if pid not in cls._engines:
            cls._engines[pid] = cls._create_sync_engine(
                pool_size=config.PG_POOL_SIZE if cls.initial_pid == pid else 2,
                max_overflow=config.PG_MAX_OVERFLOW,
            )
            atexit.register(cls.cleanup_engine)
        return cls._engines[pid]

    @classmethod
    def _create_sync_engine(cls, *, pool_size: int, max_overflow: int, pool_timeout: float | None = None):
        """One sync engine against the application database, with the audit listeners and IAM when configured."""
        pool_options = {"pool_timeout": pool_timeout} if pool_timeout is not None else {}
        engine = create_engine(
            url=cls._get_connection_string(),
            echo=False,
            pool_pre_ping=True,
            pool_size=pool_size,
            max_overflow=max_overflow,
            json_serializer=lambda v: json.dumps(v, default=pydantic_encoder),
            connect_args={"options": f"-c search_path={config.DEFAULT_DB_SCHEMA},public"},
            **pool_options,
        )
        _register_audit_listeners(engine)
        if config.PG_IAM_AUTH_PROVIDER:
            _register_iam_token_event(engine)
        return engine

    @classmethod
    def cleanup_engine(cls):
        pid = os.getpid()
        engine = cls._engines.pop(pid, None)
        if engine is not None:
            engine.dispose()

    @classmethod
    def create_dedicated_engine(cls, pool_size: int, pool_timeout: float = 30):
        """
        Create an isolated engine with its own connection pool.

        For callers that keep a connection checked out for the whole duration of a long
        running task — a session-level advisory lock held across a datasource reindex,
        for example. Such a caller must not draw from the shared application pool: it
        would pin connections for minutes and starve ordinary queries.

        The pool is capped (`max_overflow=0`) so this engine can never grow past the
        concurrency it was sized for. `pool_timeout` bounds the wait for a free connection
        (SQLAlchemy's default, 30 s, unless the caller needs a shorter bound).
        """
        engine = cls._create_sync_engine(pool_size=pool_size, max_overflow=0, pool_timeout=pool_timeout)
        atexit.register(engine.dispose)
        return engine

    @classmethod
    def get_async_engine(cls):
        """
        Get or create async engine for the current process.
        Uses asyncpg driver for true async PostgreSQL operations.
        """
        pid = os.getpid()
        if pid not in cls._async_engines:
            cls._async_engines[pid] = cls._create_async_engine(
                pool_size=config.PG_POOL_SIZE if cls.initial_pid == pid else 2
            )
            atexit.register(cls.cleanup_async_engine)
        return cls._async_engines[pid]

    @classmethod
    def cleanup_async_engine(cls):
        pid = os.getpid()
        cls._ledger_stream_slots.pop(pid, None)
        engine = cls._async_engines.pop(pid, None)
        if engine is not None:
            engine.sync_engine.dispose()

    @classmethod
    def get_shared_ledger_stream_slots(cls) -> asyncio.BoundedSemaphore:
        pid = os.getpid()
        if pid not in cls._ledger_stream_slots:
            pool_size = cls.get_async_engine().pool.size()
            cls._ledger_stream_slots[pid] = asyncio.BoundedSemaphore(max(1, pool_size // 2))
        return cls._ledger_stream_slots[pid]

    @classmethod
    def get_ledger_async_engine(cls):
        """The async engine spend-ledger reads run on: the application's unless SPEND_LEDGER_POOL_SIZE isolates them.

        EPMCDME-15537: prepared, not active. While a ledger read can take tens of seconds, a pool of
        its own (and the statement timeout it alone may carry) would turn slow figures into missing
        ones, so the default keeps sharing the application pool exactly as before.
        """
        if config.SPEND_LEDGER_POOL_SIZE <= 0:
            return cls.get_async_engine()
        pid = os.getpid()
        if pid not in cls._ledger_async_engines:
            statement_timeout_ms = config.SPEND_LEDGER_STATEMENT_TIMEOUT_MS
            statement_timeout = {"statement_timeout": str(statement_timeout_ms)} if statement_timeout_ms > 0 else None
            cls._ledger_async_engines[pid] = cls._create_async_engine(
                pool_size=config.SPEND_LEDGER_POOL_SIZE,
                pool_timeout=config.SPEND_LEDGER_POOL_TIMEOUT_SECONDS,
                extra_server_settings=statement_timeout,
            )
            atexit.register(cls.cleanup_ledger_async_engine)
        return cls._ledger_async_engines[pid]

    @classmethod
    def cleanup_ledger_async_engine(cls):
        pid = os.getpid()
        engine = cls._ledger_async_engines.pop(pid, None)
        if engine is not None:
            engine.sync_engine.dispose()

    @classmethod
    async def dispose_async_engines(cls) -> None:
        pid = os.getpid()
        cls._ledger_stream_slots.pop(pid, None)
        for engines in (cls._async_engines, cls._ledger_async_engines):
            engine = engines.pop(pid, None)
            if engine is None:
                continue
            try:
                await engine.dispose()
            except Exception as error:
                logger.warning(f"Async engine dispose failed: {type(error).__name__}")

    @classmethod
    def dedicated_async_engine(cls, name: str, pool_size: int, pool_timeout: float, **engine_kwargs):
        """A named async engine with a capped pool of its own, off the application pool.

        The caller sizes it and bounds the pool wait, so this client does not depend on the caller. Built once
        per name and process (a forked child builds its own); the first call's sizes win. `engine_kwargs` go to
        `create_async_engine` (for example `hide_parameters=True`).
        """
        pid = os.getpid()
        engines = cls._dedicated_async_engines.setdefault(name, {})
        if pid not in engines:
            engines[pid] = cls._create_async_engine(pool_size=pool_size, pool_timeout=pool_timeout, **engine_kwargs)
            atexit.register(cls.cleanup_dedicated_async_engines)
        return engines[pid]

    @classmethod
    async def dispose_dedicated_async_engine(cls, name: str) -> None:
        engine = cls._dedicated_async_engines.get(name, {}).pop(os.getpid(), None)
        if engine is not None:
            await engine.dispose()

    @classmethod
    def cleanup_dedicated_async_engines(cls):
        pid = os.getpid()
        for engines in cls._dedicated_async_engines.values():
            engine = engines.pop(pid, None)
            if engine is not None:
                engine.sync_engine.dispose()

    @classmethod
    def get_integration_gateway_audit_async_engine(cls, pool_size: int, pool_timeout: float):
        """The async engine gateway audit writes run on (decisions plus alerts in flight size it)."""
        return cls.dedicated_async_engine("integration_gateway_audit", pool_size, pool_timeout)

    @classmethod
    def _create_async_engine(
        cls,
        pool_size: int,
        pool_timeout: float | None = None,
        extra_server_settings: dict[str, str] | None = None,
        **engine_kwargs,
    ):
        """One capped asyncpg engine against the application database, IAM-authenticated when configured.

        `pool_timeout` is passed only when given, so an engine built without one keeps SQLAlchemy's
        own default rather than a copy of it here.
        """
        pool_options = {"pool_timeout": pool_timeout} if pool_timeout is not None else {}
        engine = create_async_engine(
            url=cls._get_connection_string(async_mode=True),
            echo=False,
            pool_pre_ping=True,
            pool_size=pool_size,
            max_overflow=0,
            json_serializer=lambda v: json.dumps(v, default=pydantic_encoder),
            connect_args={
                "server_settings": {
                    "search_path": f"{config.DEFAULT_DB_SCHEMA},public",
                    **(extra_server_settings or {}),
                }
            },
            **pool_options,
            **engine_kwargs,
        )
        _register_audit_listeners(engine)
        if config.PG_IAM_AUTH_PROVIDER:
            _register_iam_token_event(engine)
        return engine


def alembic_upgrade_postgres() -> None:
    """Run Alembic migrations to head. Safe to call from any entrypoint."""
    from alembic import command
    from alembic.config import Config

    alembic_cfg = Config(config.ALEMBIC_INI_PATH)
    alembic_cfg.set_main_option("script_location", str(config.ALEMBIC_MIGRATIONS_DIR))
    command.upgrade(alembic_cfg, "head")


def _enterprise_migration_lock_id(location_name: str) -> int:
    """Return a stable PostgreSQL advisory lock id for an enterprise migration location."""
    digest = hashlib.sha256(f"codemie_enterprise:{location_name}:migrations".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=True)


def alembic_upgrade_enterprise_postgres() -> None:
    """Run enabled enterprise Alembic migration locations to head."""
    from codemie.enterprise.loader import HAS_MCP_AUTH, enterprise_mcp_auth_alembic_locations

    if not (config.MCP_AUTH_ENABLED and config.MCP_AUTH_TMS_ENABLED):
        return

    if not HAS_MCP_AUTH:
        raise RuntimeError("enterprise MCP auth package is unavailable while MCP auth TMS is enabled")

    if enterprise_mcp_auth_alembic_locations is None:
        raise RuntimeError("enterprise MCP auth migrations are unavailable while MCP auth TMS is enabled")

    from alembic import command
    from alembic.config import Config

    engine = PostgresClient.get_engine()
    with enterprise_mcp_auth_alembic_locations() as locations:
        for location in locations:
            with engine.begin() as connection:
                connection.execute(
                    text("select pg_advisory_xact_lock(:lock_id)"),
                    {"lock_id": _enterprise_migration_lock_id(location.name)},
                )

                alembic_cfg = Config(config.ALEMBIC_INI_PATH)
                alembic_cfg.set_main_option("script_location", str(location.script_location))
                alembic_cfg.attributes["connection"] = connection
                alembic_cfg.attributes["schema_name"] = config.DEFAULT_DB_SCHEMA
                command.upgrade(alembic_cfg, "head")


# Ambient session published by `transactional_session()`. When set, nested `get_session()` calls
# (including the ones inside BaseModelWithSQLSupport.update()/save()) join this session instead of
# opening their own, so a caller can run several writes in a single transaction. Request-scoped and
# async-safe, following the same ContextVar pattern as rest_api.security.user_context.
_current_session: ContextVar[Session | None] = ContextVar("current_db_session", default=None)


def clear_ambient_session() -> None:
    """Drop the ambient `transactional_session()` session from the current context."""
    _current_session.set(None)


class _JoinedSession:
    """Proxy over an ambient session whose finalizers are no-ops.

    Handed out by `get_session()` while a `transactional_session()` is active so nested callers can
    `commit()`/`rollback()`/`close()` unchanged, while only the owner (`transactional_session`)
    actually finalizes the shared transaction. Every other attribute delegates to the real session.
    """

    def __init__(self, session: Session) -> None:
        self._session = session

    def commit(self) -> None:
        """No-op: only the owning transactional_session() commits the shared transaction."""

    def rollback(self) -> None:
        """No-op: only the owning transactional_session() rolls the shared transaction back."""

    def close(self) -> None:
        """No-op: the owning transactional_session() closes the underlying session."""

    def __getattr__(self, name):
        return getattr(self._session, name)


@contextmanager
def get_session(engine=None):
    """
    Context manager for database sessions.

    If a `transactional_session()` is active in the current context, joins it (as a
    `_JoinedSession` whose commit/rollback/close are no-ops) so the work participates in that
    single transaction. Otherwise opens and owns its own session, exactly as before.

    Args:
        engine: Engine for an owned session; defaults to `PostgresClient.get_engine()`.

    Yields:
        Session: SQLModel session for database operations.
    """
    ambient = _current_session.get()
    if ambient is not None:
        yield _JoinedSession(ambient)
        return

    with Session(engine or PostgresClient.get_engine()) as session:
        yield session


@contextmanager
def transactional_session():
    """Run several writes in one transaction: one commit on success, rollback on any exception.

    Publishes an ambient session so nested `get_session()` calls — including those inside
    `BaseModelWithSQLSupport.update()`/`save()` — transparently join it instead of committing
    independently. Re-entrant: nesting `transactional_session()` joins the outer transaction and
    leaves the commit/rollback to the outermost caller.

    Yields:
        Session: the owning session for the transaction.
    """
    ambient = _current_session.get()
    if ambient is not None:
        # Already inside a transaction; join it and let the outermost owner finalize.
        yield ambient
        return

    engine = PostgresClient.get_engine()
    with Session(engine) as session:
        token = _current_session.set(session)
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            _current_session.reset(token)


@asynccontextmanager
async def get_async_session():
    """
    Async context manager for database sessions.

    Yields:
        AsyncSession: SQLAlchemy async session for database operations.
    """
    async with AsyncSession(PostgresClient.get_async_engine()) as session:
        yield session


@asynccontextmanager
async def get_ledger_async_session():
    """
    Async context manager for spend-ledger read sessions.

    Yields:
        AsyncSession: a session on `PostgresClient.get_ledger_async_engine()` - the application
        pool unless SPEND_LEDGER_POOL_SIZE gives ledger reads one of their own.
    """
    async with AsyncSession(PostgresClient.get_ledger_async_engine()) as session:
        yield session


@asynccontextmanager
async def ledger_stream_slot():
    """Leave room in the application pool while ledger cursors wait for classification."""
    if config.SPEND_LEDGER_POOL_SIZE > 0:
        yield
    else:
        async with PostgresClient.get_shared_ledger_stream_slots():
            yield
