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

"""The one-time fill of the stored cache-read cost of legacy stored rows (EPMCDME-18941), run by
`sort_keys_cli backfill-cache-read`.

A row of `session_model_groups` or `session_usage` stored before migration a1c1a0000024 has a stored cost
(`price_status` priced/partial, `priced_cost_usd` set) and a NULL `priced_cache_read_cost_usd`; its original rates
are gone, so the readers keep its cache-read live, capped at the stored cost. This fills it once at the current
effective rates (the session's price meta for the models it lists, else the catalog), capped at the stored cost:
`least(cache-read term, priced_cost_usd)`, rounded to 9 decimals. From then on it is frozen like the cost.

It writes only that column: never `priced_cost_usd`, `price_status`, `priced_meta_key` or `price_meta_failed_key`, and
never the sweep's '!reprice' (which would re-price the frozen cost). A row whose model the current rates cannot price
at all stays NULL (no figure to fill), and a rerun fills nothing it filled before. Sessions are walked in key order
after a cursor, `batch` to a transaction; the user rollup days of the sessions it filled are marked to rebuild. Such a
NULL row is selected again by every run that starts before it, so a run reports the last session it walked and the next
one can start after it (`after`, `--after`).
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

import asyncpg

from codemie.repository.cli_analytics.ports import RatesFor
from codemie.repository.cli_analytics.postgres.cost_key_sql import rates_params
from codemie.repository.cli_analytics.postgres.cost_row_sql import (
    DAY_PRICING_PARAMS,
    SESSION_USAGE_KEY_COLUMNS,
    _numbered,
    day_row_as_group,
    priced_row_exprs,
)
from codemie.repository.cli_analytics.postgres.dirty import touch_user_rollup_days
from codemie.repository.cli_analytics.postgres.session_rates import meta_params, price_meta_enabled

logger = logging.getLogger(__name__)

# A stored row whose cache-read is not stored yet (the reader's per-row rule, `priced_groups_cte(stored=True)`).
_LEGACY = (
    "{t}.price_status IN ('priced','partial') AND {t}.priced_cost_usd IS NOT NULL "
    "AND {t}.priced_cache_read_cost_usd IS NULL"
)

# The next `$1` sessions after the cursor `$2` with a legacy row in either table.
_NEXT_SESSIONS = f"""
SELECT session_id FROM (
    (SELECT session_id FROM session_model_groups m WHERE {_LEGACY.format(t="m")} AND session_id > $2
     ORDER BY session_id LIMIT $1)
    UNION
    (SELECT session_id FROM session_usage u WHERE {_LEGACY.format(t="u")} AND session_id > $2
     ORDER BY session_id LIMIT $1)
) s ORDER BY session_id LIMIT $1"""  # noqa: S608 - code constants; values are bound parameters

# The raw model names (the empty name for NULL) of the `$1` sessions' rows, whose rates the fill needs.
_MODEL_NAMES = """
SELECT model_name FROM session_model_groups WHERE session_id = ANY($1::text[])
UNION
SELECT coalesce(model, '') FROM session_usage WHERE session_id = ANY($1::text[])"""

FILL_PARAMS = (*DAY_PRICING_PARAMS, "session_ids")


def _fill_groups_sql() -> str:
    exprs = priced_row_exprs("g", "g.model_name")
    sql = (
        f"WITH p AS (SELECT g.session_id, g.model_name, {exprs.cache_read} AS cache_read "  # noqa: S608 - code constants and trusted fragments; values are bound parameters
        "FROM session_model_groups g "
        f"{exprs.rates_join} "
        f"WHERE g.session_id = ANY($session_ids::text[]) AND {_LEGACY.format(t='g')}) "
        "UPDATE session_model_groups m SET priced_cache_read_cost_usd = least(p.cache_read, m.priced_cost_usd) "
        "FROM p WHERE m.session_id = p.session_id AND m.model_name = p.model_name AND p.cache_read IS NOT NULL "
        f"AND {_LEGACY.format(t='m')} "
        "RETURNING m.session_id"
    )
    return _numbered(sql, FILL_PARAMS)


def _fill_days_sql() -> str:
    exprs = priced_row_exprs("g", "g.model_name")
    keys = ", ".join(f"d.{c}" for c in SESSION_USAGE_KEY_COLUMNS)
    picked = ", ".join(f"g.{c}" for c in SESSION_USAGE_KEY_COLUMNS)
    same_row = " AND ".join(f"u.{c} = p.{c}" for c in SESSION_USAGE_KEY_COLUMNS)
    sql = (
        f"WITH p AS (SELECT {picked}, {exprs.cache_read} AS cache_read "  # noqa: S608 - code constants and trusted fragments; values are bound parameters
        f"FROM (SELECT {keys}, {day_row_as_group('d')} FROM session_usage d "
        f"WHERE d.session_id = ANY($session_ids::text[]) AND {_LEGACY.format(t='d')}) g "
        f"{exprs.rates_join}) "
        "UPDATE session_usage u SET priced_cache_read_cost_usd = least(p.cache_read, u.priced_cost_usd) "
        f"FROM p WHERE {same_row} AND p.cache_read IS NOT NULL AND {_LEGACY.format(t='u')} "
        "RETURNING u.session_id"
    )
    return _numbered(sql, FILL_PARAMS)


# Both re-test the legacy rule on the row they update, so a row a writer stored meanwhile is left as it wrote it.
FILL_GROUPS_SQL = _fill_groups_sql()
FILL_DAYS_SQL = _fill_days_sql()


@dataclass
class CacheReadBackfill:
    filled: int  # rows filled, groups and day rows
    batches: int
    duration_s: float
    last: str | None = None  # the last session walked: `after` for the next run, None when no batch ran


async def _fill_batch(conn: asyncpg.Connection, rates: RatesFor, ids: list[str]) -> int:
    """Fill the legacy rows of the `ids` sessions in one transaction; the number of rows filled."""
    async with conn.transaction():
        names = [r["model_name"] for r in await conn.fetch(_MODEL_NAMES, ids)]
        enabled = await price_meta_enabled(conn)
        params = {**rates_params(list(rates(names).values())), **meta_params(enabled), "session_ids": ids}
        args = [params[name] for name in FILL_PARAMS]
        rows = [*await conn.fetch(FILL_GROUPS_SQL, *args), *await conn.fetch(FILL_DAYS_SQL, *args)]
        await touch_user_rollup_days(conn, [r["session_id"] for r in rows])
    return len(rows)


@dataclass(frozen=True)
class CacheReadBackfillRun:
    """How a backfill walks: `batch` sessions per transaction, `pause_ms` between batches, at most `max_batches`
    batches when given, only the sessions after `after` (key order)."""

    batch: int = 1000
    pause_ms: int = 0
    max_batches: int | None = None
    after: str = ""


_WHOLE_TABLE = CacheReadBackfillRun()


async def backfill_cache_read(
    conn: asyncpg.Connection, rates: RatesFor, run: CacheReadBackfillRun = _WHOLE_TABLE
) -> CacheReadBackfill:
    """Fill the stored cache-read of every legacy stored row of the sessions `run` walks. A filled row is no longer
    selected; a row the current rates cannot price is, by every run that starts before it, so a run stopped by
    `max_batches` is continued by passing its `last` as `after`."""
    started = time.monotonic()
    filled, batches, cursor = 0, 0, run.after
    while run.max_batches is None or batches < run.max_batches:
        ids = [r["session_id"] for r in await conn.fetch(_NEXT_SESSIONS, run.batch, cursor)]
        if not ids:
            break
        if batches and run.pause_ms:
            await asyncio.sleep(run.pause_ms / 1000)
        filled += await _fill_batch(conn, rates, ids)
        batches += 1
        cursor = ids[-1]
    done = CacheReadBackfill(filled, batches, time.monotonic() - started, cursor if batches else None)
    logger.info(f"cli_analytics: stored cache-read backfill: {filled} rows filled in {batches} batches")
    return done
