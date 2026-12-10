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


"""The price meta re-price sweep (EPMCDME-17196, Step 3, B4), run by the refresher (`RollupRefresher.refresh`) after
its own transaction commits: it re-prices the stored cost of the sessions whose price meta version is not the priced
one (the queue of `price_meta_switch` matching the switch), in units of at most `META_REPRICE_BATCH` sessions, one
transaction each under short limits, within a time budget per refresher cycle. Per unit: the day rows, the model groups
and the cost key with the effective rates, a bound check, then the compare-and-set stamp; after the units the user
rollup days of the re-priced sessions are marked dirty. Failures are isolated by class (`_reprice_unit`)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field

import asyncpg

from codemie.repository.cli_analytics.ports import RatesFor
from codemie.repository.cli_analytics.postgres.cost_key_sql import rates_params
from codemie.repository.cli_analytics.postgres.cost_row_sql import (
    SESSION_DAY_PRICING_PARAMS,
    SESSION_DAY_PRICING_SQL,
)
from codemie.repository.cli_analytics.postgres.dirty import touch_user_rollup_days
from codemie.repository.cli_analytics.postgres.price_meta_switch import (
    MetaCandidate,
    MetaStamp,
    auto_enable_price_meta,
    fail_priced_meta,
    select_meta_batch,
    stamp_priced_meta,
)
from codemie.repository.cli_analytics.postgres.rates_version import EMPTY_RATES_VERSION
from codemie.repository.cli_analytics.postgres.session_derived import read_classifier_names
from codemie.repository.cli_analytics.postgres.session_rates import meta_params, price_meta_enabled, warn_bounded
from codemie.repository.cli_analytics.postgres.session_sort_keys import session_model_names, update_session_sort_keys

logger = logging.getLogger(__name__)

META_REPRICE_BUDGET_S = 20.0
META_REPRICE_BATCH = 50
META_STATEMENT_TIMEOUT_MS = 4_000
META_LOCK_TIMEOUT_MS = 2_000
META_CLIENT_TIMEOUT_S = 30.0
# The automatic enable's whole call: its three short statements plus, once, the batched mark of the recently active
# sessions (`mark_recent_reprice`); a mark cut short keeps its committed batches and the next cycle goes on.
META_ENABLE_TIMEOUT_S = 150.0
# Re-priced sessions kept for the next day mark after a failed one, as the refresher keeps its own.
_MAX_UNTOUCHED = 10_000
# Failures the sweep leaves pending and retries next cycle, the unit rolled back whole (55P03, 40001, 40P01).
_TRANSIENT = (
    asyncpg.exceptions.LockNotAvailableError,
    asyncpg.exceptions.SerializationError,
    asyncpg.exceptions.DeadlockDetectedError,
)
# A test seam: awaited with (conn, stage, session ids) at the start of every attempt ("read") and before the stamp
# ("stamp"). None in production.
_REPRICE_PROBE: Callable[[asyncpg.Connection, str, list[str]], Awaitable[None]] | None = None

# The raw model names (the empty name for NULL) of every stored day row of the `$1` sessions: the day pass prices them
# all.
_SESSION_MODEL_NAMES = (
    "SELECT DISTINCT coalesce(model, '') AS model_name FROM session_usage WHERE session_id = ANY($1::text[])"
)


async def _probe(conn: asyncpg.Connection, stage: str, ids: list[str]) -> None:
    if _REPRICE_PROBE is not None:
        await _REPRICE_PROBE(conn, stage, ids)


def _stamp(candidate: MetaCandidate, enabled: bool) -> MetaStamp:
    """The stamp of a re-priced session: its read `price_meta_key` with the switch on, NULL (the catalog) off."""
    return MetaStamp(
        candidate.session_id,
        candidate.price_meta_key if enabled else None,
        candidate.price_meta_key,
        candidate.priced_meta_key,
    )


@dataclass
class MetaRepriceResult:
    stamped: int = 0  # sessions re-priced and stamped
    failed: dict[str, int] = field(default_factory=dict)  # sessions given the failed key, by reason
    transient: int = 0  # units rolled back by a transient failure, left pending
    units: int = 0
    spent: bool = False  # the budget ran out with work left
    touched: list[str] = field(default_factory=list)  # sessions whose stored cost was re-priced (user rollup days)
    bounded_rows: int = 0


class MetaRepriceSweep:
    """The sweep's limits and the state it keeps across refresher cycles: its position in the queue and the
    re-priced sessions whose user rollup days a failed mark left out."""

    def __init__(
        self,
        *,
        budget_s: float = META_REPRICE_BUDGET_S,
        batch_size: int = META_REPRICE_BATCH,
        statement_timeout_ms: int = META_STATEMENT_TIMEOUT_MS,
        lock_timeout_ms: int = META_LOCK_TIMEOUT_MS,
    ) -> None:
        """`budget_s`: the time budget per `after_refresh` (0 turns the sweep off); `batch_size` the unit size;
        `statement_timeout_ms` / `lock_timeout_ms` the limits of a unit's transaction."""
        self.budget_s = budget_s
        self.batch_size = batch_size
        self._limits = (
            f"SET LOCAL statement_timeout = {int(statement_timeout_ms)}",
            f"SET LOCAL lock_timeout = {int(lock_timeout_ms)}",
        )
        self.cursor = ""  # the position in the queue, by session_id, kept across cycles
        self.untouched: set[str] = set()  # re-priced sessions whose user rollup days a failed mark left out

    async def after_refresh(self, conn: asyncpg.Connection, rates: RatesFor, version: str) -> None:
        """The refresher's step after its own transaction: the automatic enable of the switch, then one budget of the
        sweep. Never raises (the sweep never fails the refresh; the next cycle retries), and does nothing under an
        empty catalog (`EMPTY_RATES_VERSION`), as the sort-key automatic enable."""
        if self.budget_s <= 0 or version == EMPTY_RATES_VERSION:
            return
        try:
            async with asyncio.timeout(META_ENABLE_TIMEOUT_S):  # the enable's statements and its one-time mark
                await auto_enable_price_meta(conn)
            await self.run(conn, rates, version, budget_s=self.budget_s, batch_size=self.batch_size)
        except Exception as exc:  # noqa: BLE001 - the sweep never fails the refresh; the next cycle retries
            logger.warning(f"cli_analytics: the price meta re-price sweep stopped: {type(exc).__name__}: {exc}")

    async def run(
        self, conn: asyncpg.Connection, rates: RatesFor, version: str, *, budget_s: float, batch_size: int
    ) -> MetaRepriceResult:
        """Re-price the queue matching the switch, one unit of at most `batch_size` sessions per transaction, until the
        queue is done or `budget_s` has passed (checked between units and before every halved attempt). The user
        rollup days of the sessions re-priced by committed units are marked even when a later unit raises."""
        result = MetaRepriceResult()
        if version == EMPTY_RATES_VERSION:
            return result
        deadline = time.monotonic() + budget_s
        wrapped = self.cursor == ""
        try:
            while time.monotonic() < deadline:
                had_work = await self._reprice_unit(conn, rates, version, batch_size, deadline, result)
                if result.spent:
                    break
                if not had_work:
                    if wrapped:
                        break
                    self.cursor, wrapped = "", True  # the end of the queue: once more from its start
        finally:
            # committed units have stamped their sessions out of the queue: their days are marked whatever follows
            await self._touch_repriced(conn, result.touched)
        for reason, sessions in sorted(result.failed.items()):
            logger.warning(f"cli_analytics: price meta re-price failed: reason={reason} sessions={sessions}")
        warn_bounded(result.bounded_rows, result.failed.get("bounded", 0))
        return result

    # The unit's state, passed down from `run`.
    async def _reprice_unit(  # noqa: PLR0913
        self,
        conn: asyncpg.Connection,
        rates: RatesFor,
        version: str,
        batch_size: int,
        deadline: float,
        result: MetaRepriceResult,
    ) -> bool:
        """One unit in one transaction; False when the queue had nothing after the cursor."""
        start = self.cursor
        done = MetaRepriceResult()
        try:
            async with conn.transaction():
                for statement in self._limits:
                    await conn.execute(statement, timeout=META_CLIENT_TIMEOUT_S)
                async with asyncio.timeout(META_CLIENT_TIMEOUT_S):
                    enabled = await price_meta_enabled(conn)  # once for the unit
                async with asyncio.timeout(META_CLIENT_TIMEOUT_S):
                    batch = await select_meta_batch(conn, enabled, start, batch_size)
                if not batch:
                    return False
                self.cursor = batch[-1].session_id
                mine = [c for c in batch if c.locked]
                if mine:
                    await self._reprice_isolating(conn, rates, mine, enabled, version, deadline, done)
        except _TRANSIENT as exc:
            result.transient += 1
            result.units += 1
            logger.info(f"cli_analytics: a price meta re-price unit is retried later: {type(exc).__name__}")
            return True
        result.units += 1
        result.stamped += done.stamped
        result.touched += done.touched
        result.bounded_rows += done.bounded_rows
        for reason, sessions in done.failed.items():
            result.failed[reason] = result.failed.get(reason, 0) + sessions
        if done.spent:  # unfinished: the cursor resumes from this unit next cycle
            self.cursor, result.spent = start, True
        return True

    # The unit's state, passed down the halving.
    async def _reprice_isolating(  # noqa: PLR0913
        self,
        conn: asyncpg.Connection,
        rates: RatesFor,
        batch: Sequence[MetaCandidate],
        enabled: bool,
        version: str,
        deadline: float,
        done: MetaRepriceResult,
    ) -> None:
        """Re-price `batch` in a savepoint; on a failure classify it: transient propagates (the unit rolls back whole),
        a statement timeout (57014) or any other database error halves the batch until the failing session stands
        alone, which gets the failed key (reason `timeout` or `error`). As `session_sort_keys._derive_isolating`."""
        if time.monotonic() >= deadline:
            done.spent = True
            return
        try:
            async with conn.transaction():
                stamped, bounded, bounded_rows = await _reprice_batch(conn, rates, batch, enabled, version)
        except _TRANSIENT:
            raise
        except asyncpg.PostgresError as exc:
            if len(batch) == 1:
                reason = "timeout" if isinstance(exc, asyncpg.exceptions.QueryCanceledError) else "error"
                async with asyncio.timeout(META_CLIENT_TIMEOUT_S):
                    await fail_priced_meta(conn, [_stamp(batch[0], enabled)], enabled)
                done.failed[reason] = done.failed.get(reason, 0) + 1
                return
            middle = len(batch) // 2
            await self._reprice_isolating(conn, rates, batch[:middle], enabled, version, deadline, done)
            await self._reprice_isolating(conn, rates, batch[middle:], enabled, version, deadline, done)
            return
        done.stamped += stamped
        done.touched += [c.session_id for c in batch]
        done.bounded_rows += bounded_rows
        if bounded:
            done.failed["bounded"] = done.failed.get("bounded", 0) + bounded

    async def _touch_repriced(self, conn: asyncpg.Connection, sessions: list[str]) -> None:
        """Mark the user rollup days of the re-priced sessions dirty, in a short transaction of its own; on a failure
        the sessions are kept and tried again with the next cycle's."""
        pending = sorted(set(sessions) | self.untouched)
        if not pending:
            return
        try:
            async with asyncio.timeout(META_CLIENT_TIMEOUT_S), conn.transaction():
                await touch_user_rollup_days(conn, pending)
            self.untouched = set()
        except Exception as exc:  # noqa: BLE001 - the rollup days are an optimisation of the reads; retried next cycle
            self.untouched = set(pending[:_MAX_UNTOUCHED])
            logger.warning(
                f"cli_analytics: user rollup days not marked for {len(pending)} re-priced session(s): {exc!r}"
            )


async def _reprice_batch(
    conn: asyncpg.Connection, rates_for: RatesFor, batch: Sequence[MetaCandidate], enabled: bool, version: str
) -> tuple[int, int, int]:
    """The four stored values of the sessions of `batch` with the effective rates of the switch `enabled`: the day
    rows (all of them), the model groups (`price_now`, re-priced even with unchanged tokens) and the cost key; then
    the bound check and the stamp, last. Returns (stamped, bounded sessions, bounded rows)."""
    ids = [c.session_id for c in batch]
    timeout = META_CLIENT_TIMEOUT_S
    await _probe(conn, "read", ids)
    day_names = [r["model_name"] for r in await conn.fetch(_SESSION_MODEL_NAMES, ids, timeout=timeout)]
    names = [*await session_model_names(conn, ids, timeout), *day_names]
    rates = rates_for(list(dict.fromkeys(names)))
    params = {**rates_params(list(rates.values())), **meta_params(enabled), "session_ids": ids}
    rows = await conn.fetch(
        SESSION_DAY_PRICING_SQL, *(params[name] for name in SESSION_DAY_PRICING_PARAMS), timeout=timeout
    )
    bounded = {r["session_id"]: int(r["bounded_rows"]) for r in rows}
    classifier_names = await read_classifier_names(conn, ids, timeout)
    async with asyncio.timeout(timeout):
        await update_session_sort_keys(
            conn, ids, classifier_names, rates, version, price_now=True, meta_enabled=enabled, reprice=True
        )
    failed = [_stamp(c, enabled) for c in batch if c.session_id in bounded]
    async with asyncio.timeout(timeout):
        await fail_priced_meta(conn, failed, enabled, repriced=True)  # their costs were rewritten from the catalog
    await _probe(conn, "stamp", ids)
    stamps = [_stamp(c, enabled) for c in batch if c.session_id not in bounded]
    async with asyncio.timeout(timeout):
        stamped = await stamp_priced_meta(conn, stamps, enabled)
    return stamped, len(failed), sum(bounded.values())
