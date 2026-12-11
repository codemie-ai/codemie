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

"""The Postgres `AuditSink`: one all-or-nothing transaction per call on a pool of its own.

The deadline governs every step up to sending COMMIT: the pool wait, BEGIN and the INSERT run under
`deadline - COMMIT_FLOOR_SECONDS`, and a write that runs past it rolls back without committing. A COMMIT once
sent is awaited through `asyncio.shield`, so its outcome is the result and a cancelled caller does not abandon it.
Failures are reported by error type name only: `AuditWriteError` when strict, a warning log line otherwise.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from codemie.clients.postgres import PostgresClient
from codemie.configs import logger
from codemie.repository.integration_gateway_audit_repository import IntegrationGatewayAuditRepository
from codemie.service.integration_gateway.decide import DECIDE_BUDGET_SECONDS
from codemie.service.integration_gateway.seams import AuditRecord

COMMIT_FLOOR_SECONDS = 0.05
"""Time kept back for COMMIT: with less than this left, no connection is opened and nothing is committed."""

ALERT_MAX_IN_FLIGHT = 2
"""Alert writes allowed in flight at once; the audit pool has a connection for each of these."""


class AuditWriteError(Exception):
    """A strict audit write did not commit. The message is the underlying error's type name only."""


class PostgresAuditSink:
    def __init__(
        self,
        engine: Any = None,
        repository: IntegrationGatewayAuditRepository | None = None,
        *,
        pool_size: int | None = None,
    ):
        """`engine` defaults to the dedicated audit engine of `pool_size` connections (required then), resolved on
        first write; building it connects nothing."""
        if engine is None and pool_size is None:
            raise ValueError("pool_size is required when no engine is given")
        self._engine = engine
        self._pool_size = pool_size
        self._repository = repository or IntegrationGatewayAuditRepository()

    def _resolve_engine(self) -> Any:
        if self._engine is None:
            self._engine = PostgresClient.get_integration_gateway_audit_async_engine(
                pool_size=self._pool_size, pool_timeout=DECIDE_BUDGET_SECONDS
            )
        return self._engine

    @property
    def repository(self) -> IntegrationGatewayAuditRepository:
        return self._repository

    def connect(self) -> Any:
        """A new, not yet started connection of the audit engine."""
        return self._resolve_engine().connect()

    async def record(self, records: Sequence[AuditRecord], *, strict: bool, deadline: float) -> None:
        try:
            await self._write(records, deadline)
        except Exception as exc:
            error = type(exc).__name__
            if strict:
                raise AuditWriteError(error) from None
            logger.warning("integration gateway audit write failed error=%s", error)

    async def _write(self, records: Sequence[AuditRecord], deadline: float) -> None:
        check_budget(deadline)
        conn = self.connect()
        trans = await insert_before_floor(
            conn,
            deadline,
            lambda timeout_ms: self._repository.insert(conn, records, statement_timeout_ms=timeout_ms),
            start=True,
        )
        # COMMIT is sent from here on: shield it and its close, so a cancelled caller still lets them finish.
        await asyncio.shield(_commit_and_close(conn, trans))


def check_budget(deadline: float) -> float:
    """The time left before the commit floor; none left raises `TimeoutError`."""
    budget = deadline - COMMIT_FLOOR_SECONDS - time.monotonic()
    if budget <= 0:
        raise TimeoutError
    return budget


async def insert_before_floor(
    conn: Any, deadline: float, insert: Callable[[int], Awaitable[None]], *, start: bool
) -> Any:
    """Run (start, when `start`,) BEGIN and `insert(statement_timeout_ms)` under `deadline - COMMIT_FLOOR_SECONDS`;
    return the open transaction, ready for COMMIT. On any failure, a started connection is abandoned (rolled back and
    closed) and the error raised; COMMIT is never sent with less than the floor left."""
    budget = check_budget(deadline)
    started = not start
    trans = None
    try:
        async with asyncio.timeout(budget):
            if start:
                await conn.start()
                started = True
            trans = await conn.begin()
            timeout_ms = max(1, int((deadline - COMMIT_FLOOR_SECONDS - time.monotonic()) * 1000))
            await insert(timeout_ms)
        if deadline - time.monotonic() < COMMIT_FLOOR_SECONDS:
            raise TimeoutError
    except BaseException:
        if started:
            await abandon(conn, trans)
        raise
    return trans


async def _commit_and_close(conn: Any, trans: Any) -> None:
    """The COMMIT's outcome is the result: a close failure after it is logged, never raised."""
    try:
        await trans.commit()
    finally:
        try:
            await conn.close()
        except Exception as exc:  # noqa: BLE001 - only its type name is logged
            logger.warning("integration gateway audit close failed error=%s", type(exc).__name__)


async def abandon(conn: Any, trans: Any) -> None:
    """Roll back and return the connection, each step bounded by the commit floor; a failure here is not the
    write's error. A connection whose rollback did not finish is invalidated rather than handed back dirty."""
    try:
        if trans is not None and not await bounded("rollback", trans.rollback()):
            await bounded("invalidate", conn.invalidate())
    finally:
        await bounded("close", conn.close())


async def bounded(step: str, awaitable: Any) -> bool:
    try:
        async with asyncio.timeout(COMMIT_FLOOR_SECONDS):
            await awaitable
    except Exception as exc:  # noqa: BLE001 - the write already failed; only its type name is logged
        logger.warning("integration gateway audit %s failed error=%s", step, type(exc).__name__)
        return False
    return True
