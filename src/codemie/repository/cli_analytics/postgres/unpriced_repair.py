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

"""The repair of stored `unpriced` rows (EPMCDME-18941), run by the refresher (`RollupRefresher.refresh`) after its own
transactions, next to the price meta sweep.

A group or a day row whose model the refresher could not price is stored `unpriced` with a NULL cost, and a request
then prices it live: its cost follows the live catalog (0 once the model is gone). The stored price is frozen until
the row's tokens change, so a model that becomes priceable later (a LiteLLM fetch of the catch-up, an admin reload, a
restart) would not reach it. The repair remembers the model names the refresher stored without rates (and, once per
process, those already stored `unpriced`), asks the catch-up for them outside any transaction, and prices the
`unpriced` rows of the names that now resolve, in units of at most `REPAIR_BATCH` sessions, one short transaction each,
within a time budget per cycle. A unit that fails is taken again smaller until the failing session stands alone; the
pass skips that session, so it never holds the others back. Only `unpriced` rows are rewritten, and only when that
prices them; a `priced` or `partial` row keeps its frozen cost."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Iterable

import asyncpg

from codemie.repository.cli_analytics.ports import CatchUpCatalog, ModelRates, RatesFor
from codemie.repository.cli_analytics.postgres.cost_key_sql import rates_params
from codemie.repository.cli_analytics.postgres.cost_row_sql import (
    UNPRICED_DAY_REPAIR_SQL,
    UNPRICED_GROUP_REPAIR_SQL,
    UNPRICED_REPAIR_PARAMS,
)
from codemie.repository.cli_analytics.postgres.dirty import touch_user_rollup_days
from codemie.repository.cli_analytics.postgres.rates_version import EMPTY_RATES_VERSION
from codemie.repository.cli_analytics.postgres.session_derived import read_classifier_names
from codemie.repository.cli_analytics.postgres.session_rates import meta_params, price_meta_enabled
from codemie.repository.cli_analytics.postgres.session_sort_keys import derive_session_sort_keys

logger = logging.getLogger(__name__)

REPAIR_BUDGET_S = 10.0
REPAIR_BATCH = 50
MAX_FAILED_SESSIONS = 10  # skipped sessions after which a cycle stops: the cause is then likely not the sessions
REPAIR_STATEMENT_TIMEOUT_MS = 4_000
REPAIR_LOCK_TIMEOUT_MS = 2_000
REPAIR_CLIENT_TIMEOUT_S = 30.0
CATCH_UP_TIMEOUT_S = 60.0  # above the catch-up's own fetch limit
SEED_TIMEOUT_S = 30.0
MAX_PENDING = 1_000
PENDING_TTL_S = 86_400.0  # a name nothing priced for a day is given up (a typo, a model nobody prices)

_SEED_SQL = "SELECT DISTINCT model_name FROM session_model_groups WHERE price_status = 'unpriced' LIMIT $1"
_SESSIONS_SQL = """
SELECT DISTINCT session_id FROM session_model_groups
WHERE price_status = 'unpriced' AND model_name = ANY($1::text[]) AND session_id > $2
ORDER BY session_id LIMIT $3"""

# Control Plane re-reads the days of a session by `max(updated_at)`, as after a price meta stamp.
_MOVED_SQL = "UPDATE session_dims SET updated_at = now() WHERE session_id = ANY($1::text[])"


def _priced(rates: ModelRates) -> bool:
    return rates != ModelRates(rates.model)


def unpriced_names(resolved: dict[str, ModelRates]) -> list[str]:
    """The names of a batch's rates that price nothing: their rows were stored `unpriced` (unless a price meta
    priced them, which the repair then finds nothing to do for)."""
    return [name for name, rates in resolved.items() if name and not _priced(rates)]


class UnpricedRepair:
    """The repair's limits and the state it keeps across refresher cycles: the pending names and its position."""

    def __init__(
        self,
        *,
        budget_s: float = REPAIR_BUDGET_S,
        batch_size: int = REPAIR_BATCH,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.budget_s = budget_s
        self.batch_size = batch_size
        self._clock = clock
        self._limits = (
            f"SET LOCAL statement_timeout = {REPAIR_STATEMENT_TIMEOUT_MS}",
            f"SET LOCAL lock_timeout = {REPAIR_LOCK_TIMEOUT_MS}",
        )
        self.pending: dict[str, float] = {}  # model names stored `unpriced`, and when they were noted
        self._unit_size = batch_size  # halved when a unit fails, doubled back when one succeeds
        self._pass_failed = False  # the pass skipped a session: its names stay pending for another pass
        self.cursor = ""  # the position, by session_id, in the sessions of the names being repaired
        self._repairing: list[str] = []  # the names of the pass the cursor belongs to
        self._seeded = False
        self.untouched: set[str] = set()  # repaired sessions whose user rollup days a failed mark left out

    def note(self, names: Iterable[str]) -> None:
        """Remember names the refresher stored without rates; the oldest go first beyond `MAX_PENDING`."""
        now = self._clock()
        for name in names:
            if name:
                self.pending.setdefault(name, now)
        if len(self.pending) > MAX_PENDING:
            self.pending = dict(sorted(self.pending.items(), key=lambda item: item[1])[-MAX_PENDING:])

    async def after_refresh(
        self, conn: asyncpg.Connection, rates: RatesFor, version: str, catch_up: CatchUpCatalog | None
    ) -> int:
        """One cycle: seed once, ask the catch-up for the pending names, repair the ones that now resolve. Returns
        how many sessions were repaired. Never raises (the repair never fails the refresh; the next cycle retries),
        and does nothing under an empty catalog (`EMPTY_RATES_VERSION`)."""
        if self.budget_s <= 0 or version == EMPTY_RATES_VERSION:
            return 0
        try:
            await self._touch(conn, [])  # the days a failed mark left out, whether or not a name is due
            await self._seed(conn)
            names = self._due_names()
            if not names:
                return 0
            if catch_up is not None:
                try:
                    async with asyncio.timeout(CATCH_UP_TIMEOUT_S):
                        await catch_up(names)
                except Exception as exc:  # noqa: BLE001 - the names are repaired with the rates as they are
                    logger.warning(f"cli_analytics: the catch-up for unpriced model names failed: {exc!r}")
            priced = {name for name, r in rates(names).items() if _priced(r)}
            if self._repairing and set(self._repairing) <= priced:
                resolvable = self._repairing  # resume the unfinished pass
            else:  # a new pass, also when a fetched rate of the unfinished one has expired: its name stays pending
                self.cursor, self._pass_failed, self._repairing = "", False, []
                resolvable = sorted(priced)
            if not resolvable:
                return 0
            return await self._run(conn, rates, version, resolvable)
        except Exception as exc:  # noqa: BLE001 - the repair never fails the refresh; the next cycle retries
            logger.warning(f"cli_analytics: the repair of unpriced rows stopped: {type(exc).__name__}: {exc}")
            return 0

    def _due_names(self) -> list[str]:
        now = self._clock()
        self.pending = {name: at for name, at in self.pending.items() if now - at < PENDING_TTL_S}
        return sorted(self.pending)

    async def _seed(self, conn: asyncpg.Connection) -> None:
        """Once per process: the names already stored `unpriced`, before this process noted any."""
        if self._seeded:
            return
        self._seeded = True
        try:
            async with asyncio.timeout(SEED_TIMEOUT_S), conn.transaction():
                await conn.execute(f"SET LOCAL statement_timeout = {int(SEED_TIMEOUT_S * 1000)}")
                rows = await conn.fetch(_SEED_SQL, MAX_PENDING)
        except Exception as exc:  # noqa: BLE001 - only the names noted from now on are repaired
            logger.warning(f"cli_analytics: the stored unpriced model names were not read: {exc!r}")
            return
        self.note(r["model_name"] for r in rows)

    async def _run(self, conn: asyncpg.Connection, rates: RatesFor, version: str, names: list[str]) -> int:
        """Units until the sessions of `names` are done (see `_end_pass`) or the budget is spent (the pass resumes from
        the cursor next cycle). A failed unit is taken again at half its size, down to the failing session alone, which
        the pass skips. The size is kept across cycles, so a session that times out is isolated even when that takes
        more than one budget."""
        self._repairing = names
        deadline = self._clock() + self.budget_s
        repaired: list[str] = []
        failed = 0
        try:
            while self._clock() < deadline and failed < MAX_FAILED_SESSIONS:
                ids = await self._next_sessions(conn, names)
                if not ids:
                    self._end_pass(names)
                    break
                try:
                    repaired += await self._repair_unit(conn, rates, version, names, ids)
                except asyncpg.PostgresConnectionError:
                    raise  # says nothing about the sessions: the same unit is taken again next cycle
                except asyncpg.PostgresError as exc:
                    if len(ids) > 1:
                        self._unit_size = len(ids) // 2
                        continue
                    failed += 1
                    self._pass_failed = True
                    logger.warning(
                        f"cli_analytics: the unpriced rows of session_id={ids[0]!r} were not repaired, it is skipped "
                        f"until the next pass: {type(exc).__name__}: {exc}"
                    )
                else:
                    self._unit_size = min(self._unit_size * 2, self.batch_size)
                self.cursor = ids[-1]
        finally:
            await self._touch(conn, repaired)
        if repaired:
            logger.info(f"cli_analytics: repaired the unpriced rows of {len(repaired)} session(s)")
        return len(repaired)

    def _end_pass(self, names: list[str]) -> None:
        """The sessions of `names` are done: the names leave `pending`, unless the pass skipped a session; they then
        stay for another pass, until `PENDING_TTL_S`."""
        if not self._pass_failed:
            for name in names:
                self.pending.pop(name, None)
        self._repairing, self.cursor, self._pass_failed = [], "", False

    async def _next_sessions(self, conn: asyncpg.Connection, names: list[str]) -> list[str]:
        """The sessions of the next unit, none when the pass is done."""
        timeout = REPAIR_CLIENT_TIMEOUT_S
        async with conn.transaction():
            for statement in self._limits:
                await conn.execute(statement, timeout=timeout)
            rows = await conn.fetch(_SESSIONS_SQL, names, self.cursor, self._unit_size, timeout=timeout)
        return [r["session_id"] for r in rows]

    async def _repair_unit(
        self, conn: asyncpg.Connection, rates_for: RatesFor, version: str, names: list[str], ids: list[str]
    ) -> list[str]:
        """The sessions `ids` in one transaction; returns those of them with a row it priced."""
        timeout = REPAIR_CLIENT_TIMEOUT_S
        async with conn.transaction():
            for statement in self._limits:
                await conn.execute(statement, timeout=timeout)
            async with asyncio.timeout(timeout):
                enabled = await price_meta_enabled(conn)
            params = {
                **rates_params(list(rates_for(names).values())),
                **meta_params(enabled),
                "session_ids": ids,
                "repair_models": names,
            }
            args = [params[name] for name in UNPRICED_REPAIR_PARAMS]
            days = await conn.fetch(UNPRICED_DAY_REPAIR_SQL, *args, timeout=timeout)
            groups = await conn.fetch(UNPRICED_GROUP_REPAIR_SQL, *args, timeout=timeout)
            repaired = sorted({r["session_id"] for r in (*days, *groups)})
            if not repaired:
                return []
            await conn.execute(_MOVED_SQL, repaired, timeout=timeout)
            # The cost keys with the repaired rates; the groups keep their stored cost (their tokens are unchanged).
            classifier_names = await read_classifier_names(conn, repaired, timeout)
            await derive_session_sort_keys(
                conn, repaired, classifier_names, rates_for, version, timeout, price_now=True, meta_enabled=enabled
            )
        return repaired

    async def _touch(self, conn: asyncpg.Connection, sessions: list[str]) -> None:
        """Mark the user rollup days of the repaired sessions dirty; on a failure they are kept for the next cycle."""
        pending = sorted(set(sessions) | self.untouched)
        if not pending:
            return
        try:
            async with asyncio.timeout(REPAIR_CLIENT_TIMEOUT_S), conn.transaction():
                await touch_user_rollup_days(conn, pending)
            self.untouched = set()
        except Exception as exc:  # noqa: BLE001 - the rollup days are an optimisation of the reads
            self.untouched = set(pending[:MAX_PENDING])
            logger.warning(f"cli_analytics: user rollup days not marked for {len(pending)} repaired sessions: {exc!r}")
