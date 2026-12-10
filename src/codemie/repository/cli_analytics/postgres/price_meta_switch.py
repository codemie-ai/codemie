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


"""The price meta switch and the re-price queue of the stored cost (EPMCDME-17196, Step 3, B4): the queue predicates
(`PENDING_META_ON` / `PENDING_META_OFF`), the switch (`auto_enable_price_meta`, the operator's `disable_price_meta` /
`enable_price_meta`), the one-time `mark_partial_reprice`, and the queue's reads and compare-and-set writes
(`select_meta_batch`, `stamp_priced_meta`, `fail_priced_meta`) the refresher's re-price sweep (`meta_reprice`) uses.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from datetime import datetime, timedelta, UTC
from typing import NamedTuple

import asyncpg

from codemie.repository.cli_analytics.postgres.session_rates import PRICE_META_ENABLED_SQL, price_meta_enabled
from codemie.repository.cli_analytics.postgres.session_sort_keys import (
    _ACTIVE_SINCE,
    _DEFAULT_TIMEOUT_S,
    _wal_since,
    _wal_start,
    older_code_connected,
)

logger = logging.getLogger(__name__)

# The sessions whose stored cost is not priced with the version of their price meta yet (`price_meta_key` is the
# version of the stored meta, `priced_meta_key` the one the stored costs were priced with, `price_meta_failed_key` the
# one whose re-price failed deterministically; NULL is folded to '' so "no meta" and "catalog only" are equal). It is
# the one definition of the queue: the partial index `session_dims_price_meta_pending` (a1c1a0000023) is created with
# exactly this text, so the readers of the queue are served by it.
PENDING_META_ON = (
    "coalesce(price_meta_key,'') IS DISTINCT FROM coalesce(priced_meta_key,'') "
    "AND coalesce(price_meta_key,'') IS DISTINCT FROM price_meta_failed_key"
)
# The `priced_meta_key` of a session whose stored costs must be re-priced whatever its meta (a pricing rule changed).
REPRICE_MARK = "!reprice"
# The `price_meta_failed_key` prefix of a session whose re-price failed while the switch was off (catalog only): the
# failure leaves the switch-off queue, not the switch-on one, so the session is still re-priced with its meta once the
# switch turns on. A meta key is a hex digest, never this prefix.
OFF_FAILED_PREFIX = "!off:"
# The part of the queue worked while the switch is off: the sessions whose stored costs carry the '!reprice' mark and
# whose catalog re-price has not failed for their current meta version.
PENDING_META_OFF = (
    PENDING_META_ON + f" AND priced_meta_key = '{REPRICE_MARK}'"
    f" AND price_meta_failed_key IS DISTINCT FROM ('{OFF_FAILED_PREFIX}' || coalesce(price_meta_key,''))"
)


# The one-time mark of the shared rate chain (EPMCDME-17196, AR-7): before it a missing cache rate priced 0 and the row
# `partial`, so every session with any stored `partial` row (a day row of `session_usage` or a group of
# `session_model_groups`: the two can differ, e.g. route names or groups built from cost_daily or subagent totals),
# with or without a meta, is queued for the re-price sweep. Only the two queue columns are written (no `updated_at`, no
# cost); a session already marked is skipped.
MARK_PARTIAL_BATCH = 5_000
_NEXT_PARTIAL_SESSIONS = """SELECT session_id FROM (
    SELECT session_id FROM session_usage WHERE price_status = 'partial' AND session_id > $1
    UNION
    SELECT session_id FROM session_model_groups WHERE price_status = 'partial' AND session_id > $1
) p ORDER BY session_id LIMIT $2"""
_MARK_REPRICE = (
    f"UPDATE session_dims SET priced_meta_key = '{REPRICE_MARK}', price_meta_failed_key = NULL "  # noqa: S608 - a code constant; ids are bound
    "WHERE session_id = ANY($1::text[]) "
    f"AND (priced_meta_key IS DISTINCT FROM '{REPRICE_MARK}' OR price_meta_failed_key IS NOT NULL)"
)


class MarkResult(NamedTuple):
    marked: int  # sessions whose queue columns were written
    batches: int
    duration_s: float
    wal_bytes: int | None  # as `SortKeysResult.wal_bytes`


async def mark_partial_reprice(conn: asyncpg.Connection, batch: int = MARK_PARTIAL_BATCH) -> MarkResult:
    """Write the '!reprice' mark (and clear `price_meta_failed_key`) of every session with a stored `partial` row in
    `session_usage` or `session_model_groups`, `batch` sessions (by `session_id`) per transaction. A session already
    marked is not written again. Each statement is bounded by `_DEFAULT_TIMEOUT_S`."""
    started, wal = time.monotonic(), await _wal_start(conn)
    last, marked, batches = "", 0, 0
    while True:
        async with conn.transaction():
            rows = await conn.fetch(_NEXT_PARTIAL_SESSIONS, last, batch, timeout=_DEFAULT_TIMEOUT_S)
            if not rows:
                break
            ids = [r["session_id"] for r in rows]
            status = await conn.execute(_MARK_REPRICE, ids, timeout=_DEFAULT_TIMEOUT_S)
        marked += int(status.split()[-1])
        last = ids[-1]
        batches += 1
    return MarkResult(marked, batches, time.monotonic() - started, await _wal_since(conn, wal))


# The price meta switch (EPMCDME-17196, B4). Off by default; the refresher's sweep turns it on once no older code
# generation is connected, never after an operator's `disable-price-meta` (`price_meta_operator_disabled`).
# The fence (`older_code_connected`) only decides WHEN; it does not repair what a pod of the previous code wrote while
# it ran (`mark_recent_reprice`, called by the enable, does).
_PRICE_META_AUTO_ELIGIBLE = (
    "SELECT EXISTS (SELECT 1 FROM session_sort_keys_control "
    "WHERE NOT price_meta_enabled AND NOT price_meta_operator_disabled)"
)
_PRICE_META_AUTO_ENABLE = (
    "UPDATE session_sort_keys_control SET price_meta_enabled = true "
    "WHERE NOT price_meta_enabled AND NOT price_meta_operator_disabled"
)
_PRICE_META_DISABLE = (
    "UPDATE session_sort_keys_control SET price_meta_operator_disabled = true, price_meta_enabled = false"
)
_PRICE_META_ENABLE = "UPDATE session_sort_keys_control SET price_meta_operator_disabled = false"


# The sessions a pod of the previous code (a rolling deploy) may have left with a stale frozen cost: its group upsert
# updates the group tokens and never touches `priced_cost_usd` / `price_status`, so a group already priced keeps the
# cost of its OLD tokens as `priced` until its tokens change again (the new code compares the tokens with the row the
# old pod already updated). The deploy start time is not stored, so the sessions active in the last 6 hours stand in for
# "touched during the roll-out" (activity as the sort keys' `_ACTIVE_SINCE`: a session with neither activity column is
# active). Only a session that has a stored cost (a day or group row `priced` / `partial`) needs the mark.
_RECENT_ACTIVITY = timedelta(hours=6)
_NEXT_RECENT_COSTED_SESSIONS = f"""SELECT d.session_id FROM session_dims d
WHERE {_ACTIVE_SINCE.replace("$3", "$1")} AND d.session_id > $2
  AND (EXISTS (SELECT 1 FROM session_usage u WHERE u.session_id = d.session_id
               AND u.price_status IN ('priced', 'partial'))
       OR EXISTS (SELECT 1 FROM session_model_groups g WHERE g.session_id = d.session_id
                  AND g.price_status IN ('priced', 'partial')))
ORDER BY d.session_id LIMIT $3"""  # noqa: S608 - a code constant; values are bound


async def mark_recent_reprice(
    conn: asyncpg.Connection, batch: int = MARK_PARTIAL_BATCH, now: datetime | None = None
) -> MarkResult:
    """Write the '!reprice' mark (and clear `price_meta_failed_key`) of the sessions active in the last
    `_RECENT_ACTIVITY` that have a stored `priced` / `partial` cost, `batch` sessions (by `session_id`) per
    transaction, so the sweep re-prices what a pod of the previous code left stale. A session already marked is not
    written again. Each statement is bounded by `_DEFAULT_TIMEOUT_S`."""
    since = (now or datetime.now(UTC)) - _RECENT_ACTIVITY
    started, wal = time.monotonic(), await _wal_start(conn)
    last, marked, batches = "", 0, 0
    while True:
        async with conn.transaction():
            rows = await conn.fetch(_NEXT_RECENT_COSTED_SESSIONS, since, last, batch, timeout=_DEFAULT_TIMEOUT_S)
            if not rows:
                break
            ids = [r["session_id"] for r in rows]
            status = await conn.execute(_MARK_REPRICE, ids, timeout=_DEFAULT_TIMEOUT_S)
        marked += int(status.split()[-1])
        last = ids[-1]
        batches += 1
    return MarkResult(marked, batches, time.monotonic() - started, await _wal_since(conn, wal))


async def auto_enable_price_meta(conn: asyncpg.Connection) -> bool:
    """Turn the price meta switch on once no connection of an older code generation is open (older code prices
    without the meta and never stamps). Never after `disable_price_meta`; idempotent. True when this call turned it
    on. Before the enable it marks '!reprice' on the recently active sessions with a stored cost
    (`mark_recent_reprice`): an old pod leaves a priced group with the cost of its old tokens, which the fence cannot
    prevent (it only holds the enable back, and a pod with no open connection is not seen). The mark comes FIRST on
    purpose: the enable is the only statement that turns the condition off, so a crash or a failure between the two
    leaves the switch off and this function eligible again, and the next cycle repeats the (idempotent) mark; marking
    after the enable would be lost for good, as the enable returns True once. Marked sessions are re-priced from the
    catalog under the switch-off queue, and again with their meta once it is on. Not bounded here: the caller wraps the
    call in `asyncio.timeout` (the mark's batches are bounded one by one)."""
    if not await conn.fetchval(_PRICE_META_AUTO_ELIGIBLE) or await older_code_connected(conn):
        return False
    marked = await mark_recent_reprice(conn)
    turned_on = (await conn.execute(_PRICE_META_AUTO_ENABLE)).endswith(" 1")
    if turned_on:
        logger.info(
            "cli_analytics: the session price meta is enabled automatically: no older code is connected "
            f"({marked.marked} recently active session(s) queued for a re-price)"
        )
    return turned_on


_NEXT_META_SESSIONS = """SELECT session_id FROM session_dims
    WHERE (price_meta_key IS NOT NULL OR priced_meta_key IS NOT NULL) AND session_id > $1
    ORDER BY session_id LIMIT $2"""


async def disable_price_meta(conn: asyncpg.Connection, batch: int = MARK_PARTIAL_BATCH) -> MarkResult:
    """The revert: turn the switch off and record the operator's intent, then mark '!reprice' (and clear the failed
    key) on every session with a meta or a priced meta version, `batch` per transaction by `session_id`. The sweep,
    on `PENDING_META_OFF`, re-prices exactly those from the catalog and stamps NULL. Each statement is bounded by
    `_DEFAULT_TIMEOUT_S`."""
    started, wal = time.monotonic(), await _wal_start(conn)
    await conn.execute(_PRICE_META_DISABLE, timeout=_DEFAULT_TIMEOUT_S)
    logger.info("cli_analytics: the session price meta is disabled by the operator")
    last, marked, batches = "", 0, 0
    while True:
        async with conn.transaction():
            rows = await conn.fetch(_NEXT_META_SESSIONS, last, batch, timeout=_DEFAULT_TIMEOUT_S)
            if not rows:
                break
            ids = [r["session_id"] for r in rows]
            status = await conn.execute(_MARK_REPRICE, ids, timeout=_DEFAULT_TIMEOUT_S)
        marked += int(status.split()[-1])
        last = ids[-1]
        batches += 1
    return MarkResult(marked, batches, time.monotonic() - started, await _wal_since(conn, wal))


async def enable_price_meta(conn: asyncpg.Connection) -> None:
    """Clear the operator's `disable-price-meta`; the automatic enable then applies."""
    await conn.execute(_PRICE_META_ENABLE)
    logger.info("cli_analytics: the operator's disable of the session price meta is cleared")


async def count_pending_meta(conn: asyncpg.Connection) -> int:
    """How many sessions the sweep would re-price under the current switch (`PENDING_META_ON` / `PENDING_META_OFF`).
    Not bounded here: the caller wraps the call in `asyncio.timeout`."""
    queue = PENDING_META_ON if await price_meta_enabled(conn) else PENDING_META_OFF
    return int(await conn.fetchval(f"SELECT count(*) FROM session_dims WHERE {queue}"))  # noqa: S608


class MetaCandidate(NamedTuple):
    session_id: str
    price_meta_key: str | None  # as read: the compare-and-set of the stamp checks both keys are still these
    priced_meta_key: str | None
    locked: bool  # this transaction holds the session's advisory lock; False: another pod is re-pricing it


# The next sessions of the queue after `$1`, by session_id, without a row lock: correctness comes from the
# compare-and-set stamp. The LIMIT is applied in the subquery, so the advisory lock is tried for those rows only; a
# session another refresher pod holds comes back with `locked` false and is skipped.
_NEXT_META_BATCH = """SELECT c.session_id, c.price_meta_key, c.priced_meta_key,
       pg_try_advisory_xact_lock(hashtext(c.session_id)) AS locked
FROM (SELECT session_id, price_meta_key, priced_meta_key FROM session_dims
      WHERE {pending} AND session_id > $1 ORDER BY session_id LIMIT $2) c
ORDER BY c.session_id"""


async def select_meta_batch(conn: asyncpg.Connection, enabled: bool, after: str, limit: int) -> list[MetaCandidate]:
    """The next `limit` sessions of the queue matching the switch (`enabled`: `PENDING_META_ON`, else
    `PENDING_META_OFF`) after the cursor `after`. Not bounded here: the caller wraps the call in `asyncio.timeout`."""
    sql = _NEXT_META_BATCH.format(pending=PENDING_META_ON if enabled else PENDING_META_OFF)
    rows = await conn.fetch(sql, after, limit)
    return [MetaCandidate(r["session_id"], r["price_meta_key"], r["priced_meta_key"], r["locked"]) for r in rows]


class MetaStamp(NamedTuple):
    session_id: str
    target: str | None  # the `priced_meta_key` to write: the read `price_meta_key` (switch on) or NULL (off)
    read_meta_key: str | None
    read_priced_key: str | None


# The compare-and-set covers the switch too ($5, the switch the unit priced under): an operator's revert committed
# since the unit read it makes the stamp miss, so no meta cost is stamped past it (the session stays pending).
_STAMP_PRICED_META = f"""UPDATE session_dims d
SET priced_meta_key = s.target, price_meta_failed_key = NULL,
    updated_at = CASE WHEN d.priced_meta_key IS DISTINCT FROM s.target THEN now() ELSE d.updated_at END
FROM unnest($1::text[], $2::text[], $3::text[], $4::text[]) AS s (session_id, target, read_meta, read_priced)
WHERE d.session_id = s.session_id AND d.price_meta_key IS NOT DISTINCT FROM s.read_meta
  AND d.priced_meta_key IS NOT DISTINCT FROM s.read_priced
  AND ({PRICE_META_ENABLED_SQL}) = $5::boolean"""  # noqa: S608 - a code constant; values are bound
# A failed unit leaves the queue of the switch it ran under: on, `price_meta_failed_key = coalesce(price_meta_key, '')`
# (a session without a meta too); off, the same key behind `OFF_FAILED_PREFIX`, which only `PENDING_META_OFF`
# excludes. Compare-and-set on the keys read, so a newer meta is never marked failed.
#
# `$5`: the unit rewrote the session's stored costs from the catalog (a meta the bound rejected), so `updated_at` moves
# with the failed key, as the stamp moves it: Control Plane re-reads the days of a session by `max(updated_at)`. A
# failure that rolled the costs back (a database error, a timeout) leaves `updated_at` as it is.
_FAIL_PRICED_META = f"""UPDATE session_dims d
SET price_meta_failed_key = CASE WHEN $4::boolean THEN '' ELSE '{OFF_FAILED_PREFIX}' END || coalesce(s.read_meta, ''),
    updated_at = CASE WHEN $5::boolean THEN now() ELSE d.updated_at END
FROM unnest($1::text[], $2::text[], $3::text[]) AS s (session_id, read_meta, read_priced)
WHERE d.session_id = s.session_id AND d.price_meta_key IS NOT DISTINCT FROM s.read_meta
  AND d.priced_meta_key IS NOT DISTINCT FROM s.read_priced"""  # noqa: S608 - a code constant; values are bound


async def stamp_priced_meta(conn: asyncpg.Connection, stamps: Sequence[MetaStamp], enabled: bool) -> int:
    """The only writer of `priced_meta_key`: stamp each session with its `target`, clear its failed key and bump
    `updated_at` when the key changes, only where both keys are still the ones read and the switch is still `enabled`
    (compare-and-set). A meta written, or a switch flipped, since the read misses the stamp, so the session stays
    pending. Called by the sweep, last in a re-priced unit. Returns how many sessions were stamped. Not bounded here:
    the caller wraps the call in `asyncio.timeout`."""
    if not stamps:
        return 0
    status = await conn.execute(
        _STAMP_PRICED_META,
        [s.session_id for s in stamps],
        [s.target for s in stamps],
        [s.read_meta_key for s in stamps],
        [s.read_priced_key for s in stamps],
        enabled,
    )
    return int(status.rsplit(" ", 1)[-1])


async def fail_priced_meta(
    conn: asyncpg.Connection, stamps: Sequence[MetaStamp], enabled: bool, *, repriced: bool = False
) -> int:
    """Write `price_meta_failed_key` for sessions whose re-price failed deterministically under the switch `enabled`
    (compare-and-set on the keys read, as `stamp_priced_meta`): they leave that switch's queue until a new meta
    arrives; a failure with the switch off does not keep the session from its meta once the switch is on.
    `repriced`: the unit rewrote their stored costs from the catalog, so `updated_at` moves too. Not bounded here:
    the caller wraps the call in `asyncio.timeout`."""
    if not stamps:
        return 0
    status = await conn.execute(
        _FAIL_PRICED_META,
        [s.session_id for s in stamps],
        [s.read_meta_key for s in stamps],
        [s.read_priced_key for s in stamps],
        enabled,
        repriced,
    )
    return int(status.rsplit(" ", 1)[-1])
