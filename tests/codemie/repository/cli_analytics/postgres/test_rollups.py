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

"""Control flow of the rollup refresher: claims, batches, isolation, deferrals and drops."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from contextlib import asynccontextmanager
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import asyncpg
import pytest

from codemie.repository.cli_analytics.postgres import dirty, meta_reprice, price_meta_switch, rollups, session_derived
from codemie.repository.cli_analytics.postgres.rates_version import EMPTY_RATES_VERSION
from codemie.repository.cli_analytics.postgres.dirty import RollupFamily
from codemie.repository.cli_analytics.postgres.agent_call_attribution import AGENT_CALL_TOOLS, carried_agent_ids
from codemie.repository.cli_analytics.postgres.fork_attribution import (
    executed_agent_call_span,
    executed_tool_span,
    executed_tool_start,
)
from codemie.repository.cli_analytics.postgres.inline_skill_attribution import _PAIRED_REQUESTS
from codemie.repository.cli_analytics.postgres.request_routes import REQUEST_ROUTES
from codemie.repository.cli_analytics.postgres.real_work_sql import real_work_filter
from codemie.repository.cli_analytics.postgres.rollups import RECOMPUTE, RollupRefresher
from codemie.repository.cli_analytics.postgres.session_activity import DERIVE_SQL
from codemie.repository.cli_analytics.postgres.session_sort_keys import _UNSTAMP
from codemie.repository.cli_analytics.vocabulary import (
    ACTIVITY_HOOK_TYPES,
    BUILTIN_COMMAND_NAMES,
    DIMENSION_HOOK_TYPES,
    START_HOOK_TYPES,
    LINES_METRICS,
    PASTED_CONTENT_TAG_SQL,
    SENTINEL_PREFIX_RAW,
    SENTINEL_PREFIX_TRIMMED,
    EventKind,
    SpanKind,
)


class QueueConnection:
    """A queue of `rollup_dirty` keys served in batches; records executed statements."""

    def __init__(self, queued: int, batch_size: int) -> None:
        self.queued = queued
        self.batch_size = batch_size
        self.executed: list[str] = []
        self.executed_args: list[tuple] = []
        self.timeouts: dict[str, float | None] = {}
        self.transactions = 0

    async def fetch(self, sql: str, limit: object, timeout: float | None = None) -> list[dict[str, object]]:
        if sql != rollups._READ_KEYS:  # the session_dims rows the derived update reads: none here
            self.timeouts[sql] = timeout
            return []
        n = min(self.queued, limit)
        self.queued -= n
        return [{"day": date(2026, 9, 1), "session_id": f"s{i}", "kinds": 15, "version": 1} for i in range(n)]

    async def fetchrow(self, sql):
        if sql == rollups._READ_ALONE_KEY:
            return None
        return {"n": self.queued, "age": 12.5 if self.queued else None}

    async def fetchval(self, sql, timeout=None):  # the price meta switch of the sort-key write: off
        return False

    async def execute(self, sql, *args, timeout=None):
        self.executed.append(sql)
        self.executed_args.append(args)
        self.timeouts[sql] = timeout
        return "INSERT 0 42"

    @asynccontextmanager
    async def _tx(self):
        self.transactions += 1
        yield

    def transaction(self):
        return self._tx()


class Engine:
    def __init__(self, conn: QueueConnection) -> None:
        self.conn = conn

    @asynccontextmanager
    async def acquire(self, timeout=None):
        yield self.conn


@pytest.mark.asyncio
async def test_refresh_works_the_queue_down_in_batches():
    conn = QueueConnection(queued=250, batch_size=100)

    total = await RollupRefresher(Engine(conn), batch_size=100).refresh()  # type: ignore[arg-type]

    assert total == 250
    assert conn.transactions == 9  # per batch: the transaction, the savepoint of the start-day read and the day mark


@pytest.mark.asyncio
async def test_refresh_with_an_empty_queue_opens_no_transaction():
    conn = QueueConnection(queued=0, batch_size=100)

    assert await RollupRefresher(Engine(conn), batch_size=100).refresh() == 0  # type: ignore[arg-type]
    assert conn.transactions == 0


@pytest.mark.asyncio
async def test_refresh_stops_when_its_time_budget_is_spent():
    conn = QueueConnection(queued=10_000, batch_size=100)
    ticks = iter([0.0, 5.0, 11.0, 99.0])

    # Only the refresher's clock is replaced: `asyncio.timeout` (which bounds its savepoints) reads the real one.
    with patch.object(rollups, "time", SimpleNamespace(monotonic=lambda: next(ticks))):
        total = await RollupRefresher(Engine(conn), batch_size=100, max_run_seconds=10).refresh()  # type: ignore[arg-type]

    assert total == 200


@pytest.mark.asyncio
async def test_a_batch_recomputes_every_family_then_releases_its_keys_in_one_transaction():
    conn = QueueConnection(queued=5, batch_size=100)

    assert await RollupRefresher(Engine(conn), batch_size=100).refresh_batch(conn) == 5  # type: ignore[arg-type]

    assert conn.transactions == 3  # the batch's, and the savepoints of the start-day read and the day mark
    assert conn.executed[0].startswith("SET LOCAL statement_timeout")
    assert conn.executed[-3:] == [rollups._LOCK_CLAIMED_KEYS, rollups._RELEASE_KEYS, rollups._RESTAMP_KEYS]
    assert "r.version = k.version" in rollups._RELEASE_KEYS  # only keys not marked again meanwhile
    # the stored activity facts of the batch's sessions are derived after the last family, then the stamps of the
    # rewritten sessions are dropped (no rates were injected), before the keys are released
    # ... after the start days of the batch's sessions are counted for the user rollup, the last write before them
    assert conn.executed[-4] == dirty.TOUCH_USER_ROLLUP_DAYS
    assert conn.executed_args[-4][0] == [f"s{n}" for n in range(5)]
    assert conn.executed[-5] == _UNSTAMP
    assert conn.executed[-6] == DERIVE_SQL
    assert conn.executed[-6 - len(RECOMPUTE) : -6] == RECOMPUTE


@pytest.mark.asyncio
async def test_stored_sort_keys_are_written_after_the_activity_facts_when_rates_are_injected():
    from codemie.repository.cli_analytics.ports import ModelRates
    from codemie.repository.cli_analytics.postgres.session_sort_keys import MODEL_NAMES_SQL, SORT_KEYS_SQL

    conn = QueueConnection(queued=5, batch_size=100)
    refresher = RollupRefresher(Engine(conn), batch_size=100)  # type: ignore[arg-type]
    asked: list[list[str]] = []
    refresher.set_rates(lambda: "v-now", lambda names: asked.append(list(names)) or {"m": ModelRates(model="m")})

    assert await refresher.refresh_batch(conn) == 5  # type: ignore[arg-type]

    assert conn.executed[-5] == SORT_KEYS_SQL
    assert conn.executed[-6] == DERIVE_SQL
    # the rates are asked for the raw names of the batch's token groups (none here); the stamp is the current version
    assert MODEL_NAMES_SQL in conn.timeouts and asked == [[]]
    assert conn.executed_args[-5][3] == "v-now"


@pytest.mark.asyncio
async def test_a_failing_sort_key_derivation_neither_fails_the_batch_nor_leaves_a_trusted_stamp():
    conn = QueueConnection(queued=3, batch_size=100)
    refresher = RollupRefresher(Engine(conn), batch_size=100)  # type: ignore[arg-type]

    def broken_rates(names):
        raise RuntimeError("catalog unreachable")

    refresher.set_rates(lambda: "v-now", broken_rates)

    with patch.object(rollups.logger, "warning") as warning:
        assert await refresher.refresh_batch(conn) == 3  # type: ignore[arg-type]

    # the rollup keys are still released in the same batch ...
    assert conn.executed[-3:] == [rollups._LOCK_CLAIMED_KEYS, rollups._RELEASE_KEYS, rollups._RESTAMP_KEYS]
    # ... the derivation ran in a savepoint of its own (as the user rollup's day mark does), and the sessions it could
    # not rewrite lost their stamp
    assert conn.transactions == 4  # the batch's, the start-day read's, the derivation's and the day mark's
    unstamp = [(sql, args) for sql, args in zip(conn.executed, conn.executed_args) if "rates_version = NULL" in sql]
    assert len(unstamp) == 1 and unstamp[0][1][0] == ["s0", "s1", "s2"]
    message = warning.call_args.args[0]
    assert "were not written" in message and "catalog unreachable" in message


@pytest.mark.asyncio
async def test_a_refresher_built_without_rates_unstamps_the_sessions_it_rewrites():
    # the backfill command's refresher never calls set_rates: the day rows it rewrites must not keep a trusted stamp
    conn = QueueConnection(queued=3, batch_size=100)
    refresher = RollupRefresher(Engine(conn), batch_size=100)  # type: ignore[arg-type]

    assert await refresher.refresh_batch(conn) == 3  # type: ignore[arg-type]

    unstamp = [(sql, args) for sql, args in zip(conn.executed, conn.executed_args) if "rates_version = NULL" in sql]
    assert len(unstamp) == 1 and unstamp[0][1][0] == ["s0", "s1", "s2"]
    assert conn.executed[-3:] == [rollups._LOCK_CLAIMED_KEYS, rollups._RELEASE_KEYS, rollups._RESTAMP_KEYS]


def test_the_sort_key_gate_is_the_union_of_the_bits_that_change_its_sources():
    assert rollups._SORT_KEY_BITS == rollups._LOG | rollups._USAGE | rollups._SPANS | rollups._SESSION


def test_request_grouping_reads_as_far_as_usage_rows_mark_the_neighbour_day() -> None:
    # One constant: the recompute groups a request's lines within the reach of a day's edges, and a
    # usage_requests row within the same reach of midnight marks the neighbouring day.
    assert rollups.USAGE_REQUEST_REACH is dirty.USAGE_REQUEST_REACH
    assert timedelta(hours=1) == dirty.USAGE_REQUEST_REACH
    assert rollups._GROUP_REACH == "interval '3600 seconds'"  # 1 h = 3600 s
    assert (
        f"u.ts >= r.id_lo - {rollups._GROUP_REACH} AND u.ts < r.id_hi + {rollups._GROUP_REACH}"
        in rollups._BUILD_REQUESTS
    )


def test_an_identifier_pair_is_looked_for_across_midnight_within_the_shared_reach() -> None:
    # A pair by identifier on two days: tier 1 pairs records up to 1 h (USAGE_REQUEST_REACH)
    # past either side of midnight, in both directions; tier 2 keeps 5 s. No second literal of the reach.
    sql = rollups._BUILD_REQUESTS
    reach, match = rollups._GROUP_REACH, rollups._MATCH
    # both candidate sets, transcript requests and OTel records, reach 1 h past the day's edges
    assert f"{rollups._DAY_LO} - {reach} AS id_lo, {rollups._DAY_HI} + {reach} AS id_hi" in sql
    assert "HAVING max(u.ts) >= r.id_lo AND max(u.ts) < r.id_hi" in sql
    assert "l.ts >= r.id_lo AND l.ts < r.id_hi" in sql
    tier_1 = sql.split("t1 AS (", 1)[1].split("\n),", 1)[0]
    # each record within 1 h of the other one's day: both lie within 1 h of the midnight between them
    assert f"b.ts >= {rollups._utc('a.t_day')} - {reach} AND b.ts < {rollups._utc('a.t_day + 1')} + {reach}" in tier_1
    assert f"a.ts >= {rollups._utc('b.o_day')} - {reach} AND a.ts < {rollups._utc('b.o_day + 1')} + {reach}" in tier_1
    assert match not in tier_1
    # tier 2 stays within the day widened by 5 s, on both sides
    tier_2 = sql.split("\nc AS (", 1)[1].split("\n),", 1)[0]
    assert "a.ts >= a.lo AND a.ts < a.hi AND b.ts >= b.lo AND b.ts < b.hi" in tier_2
    assert f"b.ts >= a.ts - {match} AND b.ts <= a.ts + {match}" in tier_2
    # an OTel record paired with a transcript request of the neighbour day is no unmatched row of its own day
    unmatched = sql.rsplit("UNION ALL", 1)[1]
    assert "WHERE b.o_day = b.day" in unmatched
    assert (
        "NOT EXISTS (SELECT 1 FROM p WHERE p.day = b.day AND p.session_id = b.session_id AND p.oid = b.oid)"
        in unmatched
    )
    assert "SELECT day, session_id, tid, oid FROM t1" in sql
    assert "3600" not in sql.replace(reach, "")  # the reach has one literal, the shared constant's


def test_client_text_is_bounded_before_it_becomes_a_key_column() -> None:
    # attrs / usage[] text and uncapped columns that reach a primary-key column of cost_daily or
    # session_usage* are skipped above _MAX_KEY_BYTES (256) bytes ('' = unknown, as every other key path), never
    # truncated.
    bound = rollups._MAX_KEY_BYTES
    assert bound == 256
    requests = rollups._BUILD_REQUESTS
    for value in ("l.attrs->>'speed'", "l.attrs->>'agent.name'", "u.user_email"):
        assert f"CASE WHEN octet_length({value}) <= {bound} THEN {value} END" in requests, value
    assert "l.attrs->>'speed' = 'normal'" not in requests  # only the bounded value is normalised
    totals = rollups._TOTALS_ROWS
    for key in ("model", "speed", "inference_geo", "scope_kind", "scope_name"):
        value = f"e.item->>'{key}'"
        assert f"CASE WHEN octet_length({value}) <= {bound} THEN {value} END" in totals, key
    # an agent id too long for a key column is no subagent (as in subagent_invocations): its totals are skipped
    assert f"octet_length(coalesce(h.agent_id, '')) <= {bound}" in totals
    assert "left(" not in requests + totals


def test_request_derived_rows_of_the_agent_disqualify_its_totals() -> None:
    # Once raw retention purges an agent's usage_requests, the session_usage rows built from them
    # (kept on session retention) still disqualify its totals, which would otherwise count the tokens twice.
    no_request_rows = (
        "NOT EXISTS (SELECT 1 FROM session_usage su WHERE su.session_id = v.session_id AND su.agent_id = v.agent_id "
        "AND coalesce(su.attrs->>'token_source', '') <> 'subagent_usage')"
    )
    rule = rollups._totals_are_a_source("v.session_id", "v.agent_id")
    assert no_request_rows in rule
    assert "FROM usage_requests u" in rule and "FROM log_events l" in rule  # the two raw-record tests stay
    assert rule in rollups._TOTALS_ROWS  # inserted only when a source
    # and a stored totals row that no longer qualifies is deleted on whatever day it is (delete-only)
    assert f"NOT ({rollups._totals_are_a_source('t.session_id', 't.agent_id')})" in rollups._SESSION_USAGE[1]


def test_every_rollup_table_is_recomputed():
    targets = {s.split()[2] for s in RECOMPUTE if s.lstrip().startswith("INSERT INTO")}
    targets -= {t for t in targets if t.startswith("_")}  # per-recompute temp tables, not rollups

    assert targets == {
        "cost_daily",
        "lines_daily",
        "active_time_daily",
        "turns_daily",
        "tool_facts_daily",
        "session_files_daily",
        "invocations_hourly",
        "session_skills",
        "session_dims",
        "session_usage",
        "session_usage_hourly",
        "subagent_invocations",
    }


def test_usage_tables_are_recomputed_per_day_and_hour() -> None:
    # session_usage per (day, session); session_usage_hourly deletes the session's hours
    # of the day and regroups the same requests by their UTC hour. Row contents are proven live.
    targets = {s.split()[2] for s in RECOMPUTE if s.lstrip().startswith("INSERT INTO")}
    hourly_deletes = [s for s in RECOMPUTE if s.lstrip().startswith("DELETE FROM session_usage_hourly ")]
    hourly_inserts = [s for s in RECOMPUTE if s.lstrip().startswith("INSERT INTO session_usage_hourly ")]

    assert {"session_usage", "session_usage_hourly"} <= targets
    assert len(hourly_deletes) == 1 and len(hourly_inserts) == 1
    assert "t.session_id = k.session_id" in hourly_deletes[0]
    assert f"t.hour >= {rollups._DAY_LO} AND t.hour < {rollups._DAY_HI}" in hourly_deletes[0]
    group_by = hourly_inserts[0].rsplit("GROUP BY", 1)[1]
    assert "date_trunc('hour', r.ts, 'UTC')" in group_by
    # Built from the requests, never from the daily table nor from subagent totals (no invented hour).
    assert "FROM _cli_requests r" in hourly_inserts[0]
    assert "session_usage " not in hourly_inserts[0].split("(", 1)[1]
    assert "hook_events" not in hourly_inserts[0]


def test_cost_daily_insert_lists_the_ten_key_columns_and_split_cache() -> None:
    # cost_daily's key is the original five columns plus the five new identity columns, and the
    # 5m/1h cache split is written too. It groups by exactly those ten. Row contents are proven live.
    inserts = [s for s in RECOMPUTE if s.lstrip().startswith("INSERT INTO cost_daily ")]
    assert len(inserts) == 1
    columns = [c.strip() for c in inserts[0].split("(", 1)[1].split(")", 1)[0].split(",")]
    key = [
        "day",
        "session_id",
        "user_email",
        "model_name",
        "query_source",
        "speed",
        "inference_geo",
        "scope_kind",
        "scope_name",
        "agent_type",
    ]

    assert columns[:10] == key
    assert {"cache_creation_5m_tokens", "cache_creation_1h_tokens"} <= set(columns[10:])
    assert len(columns) == len(set(columns)) == 10 + 8  # 6 original measures + the 5m/1h split
    group_by = inserts[0].rsplit("GROUP BY", 1)[1]
    assert [g.strip() for g in group_by.split(",")] == [str(i) for i in range(1, 11)]


@pytest.mark.asyncio
async def test_mark_dirty_marks_one_day_per_statement_with_the_refresh_time_budget():
    # One statement over a multi-week range would outlast a dashboard's 30 s limit and mark nothing.
    conn = QueueConnection(queued=0, batch_size=1)

    marked = await RollupRefresher(Engine(conn), batch_size=1).mark_dirty(date(2026, 9, 1), date(2026, 9, 3))  # type: ignore[arg-type]

    assert marked == 3 * 42
    assert conn.executed.count(rollups._MARK_RANGE) == 3
    assert conn.executed.count(rollups._REFRESH_STATEMENT_TIMEOUT) == 3
    assert conn.timeouts[rollups._MARK_RANGE] >= 300


@pytest.mark.asyncio
async def test_backlog_is_the_queue_size_and_oldest_age():
    assert await RollupRefresher(Engine(QueueConnection(3, 1)), batch_size=1).backlog() == (3, 12.5)  # type: ignore[arg-type]
    assert await RollupRefresher(Engine(QueueConnection(0, 1)), batch_size=1).backlog() == (0, None)  # type: ignore[arg-type]


def test_constants_in_sql_are_quoted():
    assert rollups._text_array(("it's",)) == "ARRAY['it''s']::text[]"


@pytest.mark.asyncio
async def test_recompute_statements_get_the_refresh_budget_not_the_pools_statement_limit():
    conn = QueueConnection(queued=1, batch_size=100)

    await RollupRefresher(Engine(conn), batch_size=100).refresh_batch(conn)  # type: ignore[arg-type]

    # The pool's client-side limit (statement timeout + 5 s) would otherwise cancel them first.
    assert all(conn.timeouts[statement] >= 300 for statement in RECOMPUTE)
    # ... and the read of the derived-column update, the last statement before the keys are released
    assert conn.timeouts[session_derived._READ] == rollups._REFRESH_CLIENT_TIMEOUT_S


def test_expired_keys_are_deleted_in_the_order_ingest_marks_them():
    drop = " ".join(rollups._DROP_EXPIRED_KEYS.split())
    assert "ORDER BY day, session_id FOR UPDATE" in drop


def test_keys_are_locked_in_the_order_ingest_marks_them_before_any_is_released():
    # Ingest upserts rollup_dirty rows sorted by (day, session_id); locking them in another
    # order could deadlock with it.
    lock = " ".join(rollups._LOCK_CLAIMED_KEYS.split())
    assert lock.endswith("ORDER BY d.day, d.session_id FOR UPDATE OF d")


class PoisonQueue:
    """rollup_dirty as the refresher sees it, with one key whose recompute always fails.

    Keys carry the columns the refresher keeps its timeout state in (`timeouts`, `alone`) and a
    due time; `now` is the clock tests patch into the refresher. Any number of refreshers (pods)
    can share one queue.
    """

    def __init__(self, sessions: list[str], poison: str, error: Exception | None = None, kinds: int = 15) -> None:
        self.queue = {s: {**self._key(s), "kinds": kinds} for s in sessions}
        self.loaded_kinds: list[int] = []
        self.poison = poison
        self.error = error or asyncpg.exceptions.NumericValueOutOfRangeError("bigint out of range")
        self.loaded: list[str] = []
        self.dropped: list[str] = []
        self.recomputed: list[str] = []
        self.deferred: list[str] = []
        self.failed_attempts = 0
        self.now = 0.0  # the refreshers' clock (time.monotonic), when a test patches it in
        self.slow_seconds = 0.0  # how long a failing recompute takes before it fails
        self.remarked_on_failure = False  # ingest marks the failing key again meanwhile

    @staticmethod
    def _key(session: str, version: int = 1) -> dict:
        day = date(2026, 9, 1)
        return {
            "day": day,
            "session_id": session,
            "kinds": 15,
            "version": version,
            "timeouts": 0,
            "alone": False,
            "due": 0.0,
        }

    def _due(self, alone: bool) -> list[dict]:
        return [k for k in self.queue.values() if k["alone"] == alone and k["due"] <= self.now]

    async def fetch(self, sql: str, limit: object, timeout: float | None = None) -> list[dict[str, object]]:
        if sql != rollups._READ_KEYS:  # the session_dims rows the derived update reads: none here
            return []
        return self._due(alone=False)[:limit]

    async def fetchrow(self, sql, *args):  # _READ_ALONE_KEY
        due = self._due(alone=True)
        return due[0] if due else None

    async def execute(self, sql, *args, timeout=None):
        if sql == rollups._LOAD_KEYS:
            self.loaded = list(args[1])
            self.loaded_kinds = list(args[2])
        elif sql in RECOMPUTE and self.poison in self.loaded:
            self.failed_attempts += 1
            self.now += self.slow_seconds
            if self.remarked_on_failure:
                key = self.queue[self.poison]
                self.queue[self.poison] = {**key, "version": key["version"] + 1}
            raise self.error
        elif sql == rollups._FLAG_ALONE:
            for session in args[1]:
                if session in self.queue:
                    self.queue[session] = {**self.queue[session], "alone": True}
        elif sql == rollups._DEFER_KEY:
            key = self.queue.pop(args[1])  # to the back of the queue
            timeouts = key["timeouts"] + 1
            self.queue[args[1]] = {**key, "timeouts": timeouts, "alone": True, "due": self.now + timeouts * args[2]}
            self.deferred.append(args[1])
        elif sql == rollups._RELEASE_KEYS:
            self.recomputed += self.loaded
            for session in self.loaded:
                self.queue.pop(session, None)
        elif sql == rollups._DROP_KEY:
            if self.queue.pop(args[1], None) is None:
                return "DELETE 0"
            self.dropped.append(args[1])
        return "DELETE 1"

    @asynccontextmanager
    async def _tx(self):
        loaded = self.loaded
        try:
            yield
        except BaseException:
            self.loaded = loaded
            raise

    def transaction(self):
        return self._tx()


@pytest.mark.parametrize(
    "error",
    [
        asyncpg.exceptions.NumericValueOutOfRangeError("bigint out of range"),
        asyncpg.exceptions.ProgramLimitExceededError("index row size exceeds btree maximum"),
    ],
)
@pytest.mark.asyncio
async def test_a_key_whose_data_cannot_be_recomputed_is_dropped_and_the_rest_are_refreshed(error):
    # Each fails again on the same data: retried as one batch, they would freeze every rollup.
    sessions = [f"s{i}" for i in range(10)]
    conn = PoisonQueue(sessions, poison="s6", error=error)

    with patch.object(rollups, "logger") as logger:
        await RollupRefresher(Engine(conn), batch_size=100).refresh()  # type: ignore[arg-type]

    assert sorted(conn.recomputed) == sorted(set(sessions) - {"s6"})
    assert conn.dropped == ["s6"]
    assert conn.queue == {}
    assert "s6" in logger.error.call_args.args[0]


STATEMENT_TIMEOUT = asyncpg.exceptions.QueryCanceledError("canceling statement due to statement timeout")


@pytest.mark.asyncio
async def test_a_key_that_times_out_waits_at_the_back_of_the_queue_instead_of_being_dropped():
    # A timeout may be passing load: the key is retried later, and the rest are refreshed now.
    sessions = [f"s{i}" for i in range(10)]
    conn = PoisonQueue(sessions, poison="s6", error=STATEMENT_TIMEOUT)

    with patch.object(rollups, "logger") as logger:
        await RollupRefresher(Engine(conn), batch_size=100).refresh()  # type: ignore[arg-type]

    assert sorted(conn.recomputed) == sorted(set(sessions) - {"s6"})
    assert (conn.dropped, conn.deferred, list(conn.queue)) == ([], ["s6"], ["s6"])
    # Key by key after the batch timed out: two slow attempts, not one per halving.
    assert conn.failed_attempts == 2
    assert "s6" in logger.warning.call_args.args[0]


@pytest.mark.asyncio
async def test_a_key_that_keeps_timing_out_is_dropped_after_three_timeouts_in_a_row():
    conn = PoisonQueue(["s1", "s2"], poison="s1", error=STATEMENT_TIMEOUT)
    refresher = RollupRefresher(Engine(conn), batch_size=100)  # type: ignore[arg-type]

    with patch.object(rollups, "logger"):
        await refresher.refresh()
        await refresher.refresh()  # not due yet: nothing is tried
        assert (conn.dropped, conn.deferred, conn.failed_attempts) == ([], ["s1"], 2)
        for _ in range(2):
            conn.now += 3600  # due again
            await refresher.refresh()

    assert (conn.dropped, conn.deferred) == (["s1"], ["s1", "s1"])  # dropped at the third, not deferred


@pytest.mark.asyncio
async def test_a_key_recomputed_in_time_starts_counting_its_timeouts_again():
    conn = PoisonQueue(["s1"], poison="s1", error=STATEMENT_TIMEOUT)
    refresher = RollupRefresher(Engine(conn), batch_size=100)  # type: ignore[arg-type]

    with patch.object(rollups, "logger"):
        for poison in ("s1", "s1", "none", "s1", "s1"):  # the load passed once in between
            conn.poison = poison
            conn.now += 3600
            conn.queue.setdefault("s1", PoisonQueue._key("s1", version=2))
            await refresher.refresh()

    assert conn.dropped == []


@pytest.mark.asyncio
async def test_what_a_timeout_teaches_is_shared_by_every_pod():
    # A statement timeout (5 min) arrives after a run's deadline (2 min), and the next run is often
    # another pod's: it must take the batch's keys one at a time, not claim the batch again.
    sessions = [f"s{i}" for i in range(10)]
    conn = PoisonQueue(sessions, poison="s6", error=STATEMENT_TIMEOUT)
    conn.slow_seconds = 300
    pod_a, pod_b = (RollupRefresher(Engine(conn), batch_size=100, max_run_seconds=120) for _ in range(2))  # type: ignore[arg-type]

    with patch.object(rollups, "logger"), patch.object(rollups, "time", SimpleNamespace(monotonic=lambda: conn.now)):
        assert await pod_a.refresh() == 0  # the batch timed out: its keys are left to take one at a time
        assert await pod_b.refresh() == 6  # s0..s5 one by one, then s6 times out alone
        assert await pod_a.refresh() == 3  # s7..s9; s6 is not due for 10 minutes
        for pod in (pod_b, pod_a):  # due again, twice: its third timeout in a row drops it
            conn.now += 3600
            await pod.refresh()

    assert sorted(conn.recomputed) == sorted(set(sessions) - {"s6"})
    assert (conn.deferred, conn.dropped, conn.queue) == (["s6", "s6"], ["s6"], {})
    assert conn.failed_attempts == 1 + 3  # the batch once, then s6 alone three times


@pytest.mark.asyncio
async def test_a_key_marked_again_is_still_dropped_after_its_third_timeout_in_a_row():
    # A slow session is usually active: ingest marks it again while its recompute runs.
    conn = PoisonQueue(["s1"], poison="s1", error=STATEMENT_TIMEOUT)
    conn.remarked_on_failure = True
    refresher = RollupRefresher(Engine(conn), batch_size=100)  # type: ignore[arg-type]

    with patch.object(rollups, "logger") as logger:
        for _ in range(3):
            conn.now += 3600
            await refresher.refresh()

    assert (conn.dropped, conn.queue) == (["s1"], {})
    assert logger.error.call_count == 1


@pytest.mark.asyncio
async def test_a_transient_failure_drops_nothing_and_leaves_the_keys_for_the_next_run():
    conn = PoisonQueue(["s1", "s2"], poison="s1", error=asyncpg.exceptions.DeadlockDetectedError("deadlock"))

    with pytest.raises(asyncpg.exceptions.DeadlockDetectedError):
        await RollupRefresher(Engine(conn), batch_size=100).refresh()  # type: ignore[arg-type]

    assert conn.dropped == []
    assert set(conn.queue) == {"s1", "s2"}


def test_rollup_families_name_all_six_bits() -> None:
    names = (rollups._LOG, rollups._DIMS, rollups._SPANS, rollups._METRICS, rollups._USAGE, rollups._SESSION)

    assert names == (1, 2, 4, 8, 16, 32)
    assert all(type(bit) is int for bit in names)
    assert (int(RollupFamily.USAGE_FACTS), int(RollupFamily.SESSION)) == (rollups._USAGE, rollups._SESSION)


def _target_table(statement: str) -> str:
    match = re.match(r"\s*(?:INSERT INTO|DELETE FROM|UPDATE)\s+(\w+)", statement)
    assert match, statement
    return match.group(1)


def test_each_statement_gates_on_its_trigger_bits() -> None:
    # Every statement of RECOMPUTE is gated on exactly the bits of one _TRIGGER_BITS entry of its
    # table (`<table>` or `<table>/<qualifier>`), and every entry gates some statement.
    used: set[str] = set()
    for statement in RECOMPUTE:
        table = _target_table(statement)
        entries = {k: v for k, v in rollups._TRIGGER_BITS.items() if k == table or k.startswith(table + "/")}
        bits = 0
        for gate in re.findall(r"kinds & (\d+)", statement):  # every `kinds & <n>` the gate tests
            bits |= int(gate)
        matching = [k for k, v in entries.items() if v == bits]
        assert matching, f"{table}: gate bits {bits} match no _TRIGGER_BITS entry {entries}"
        used.update(matching)
    assert used == set(rollups._TRIGGER_BITS)


def test_request_matching_runs_before_every_token_table() -> None:
    # cost_daily and session_usage* read the matched requests from the temp table
    # _cli_requests: it is built first, for every key carrying LOG_FACTS or USAGE_FACTS.
    targets = [_target_table(statement) for statement in RECOMPUTE]
    build = targets.index("_cli_requests")
    readers = [i for i, t in enumerate(targets) if t == "cost_daily" or t.startswith("session_usage")]

    assert readers and all(build < i for i in readers)
    assert targets.count("_cli_requests") == 1
    gates = {int(g) for g in re.findall(r"kinds & (\d+)", RECOMPUTE[build])}
    assert gates == {rollups._LOG | rollups._USAGE}
    assert rollups._LOG | rollups._USAGE == 1 | 16
    assert rollups._TRIGGER_BITS["_cli_requests"] == rollups._LOG | rollups._USAGE


@pytest.mark.asyncio
async def test_the_requests_table_is_created_like_the_keys_table_before_the_recompute() -> None:
    # Transaction-scoped: created once per connection, emptied at every commit, never shared.
    conn = QueueConnection(queued=1, batch_size=100)

    await RollupRefresher(Engine(conn), batch_size=100).refresh_batch(conn)  # type: ignore[arg-type]

    create = rollups._CREATE_REQUESTS
    assert create.startswith("CREATE TEMP TABLE IF NOT EXISTS _cli_requests ")
    assert create.endswith("ON COMMIT DELETE ROWS")
    assert conn.executed.index(rollups._CREATE_KEYS) < conn.executed.index(create) < conn.executed.index(RECOMPUTE[0])


@pytest.mark.parametrize("kinds", [16, 32, 48])
@pytest.mark.asyncio
async def test_a_key_carrying_only_the_usage_or_session_bits_is_claimed_and_released(kinds: int) -> None:
    # Control flow on a fake queue; that no rollup row changes is proved live (Task 10), not here.
    conn = PoisonQueue(["s1"], poison="none", kinds=kinds)

    total = await RollupRefresher(Engine(conn), batch_size=100).refresh()  # type: ignore[arg-type]

    assert total == 1
    assert conn.loaded_kinds == [kinds]
    assert conn.recomputed == ["s1"]  # reached the release statement
    assert conn.queue == {}


def _gate_bits(statement: str) -> int:
    bits = 0
    for gate in re.findall(r"kinds & (\d+)", statement):
        bits |= int(gate)
    return bits


class GateQueue(PoisonQueue):
    """PoisonQueue that also records which RECOMPUTE statements select rows for the loaded key: a
    statement runs for a key when one of its `kinds & <n> <> 0` tests passes for the key's mask."""

    def __init__(self, kinds: int) -> None:
        super().__init__(["s1"], poison="none", kinds=kinds)
        self.ran: list[str] = []

    async def execute(self, sql: str, *args: object, timeout: float | None = None) -> str:
        if sql in RECOMPUTE and any(int(n) & self.loaded_kinds[0] for n in re.findall(r"kinds & (\d+) <> 0", sql)):
            self.ran.append(sql)
        return await super().execute(sql, *args, timeout=timeout)


@pytest.mark.parametrize(("kinds", "runs"), [(1, True), (4, True), (8, True), (32, True), (2, False)])
@pytest.mark.asyncio
async def test_session_statements_follow_dimensions_and_run_for_bits_1_4_8_32(kinds: int, runs: bool) -> None:
    # The SESSION statements read the rollups and run after DIMENSIONS, for the session of
    # every key with bit 1, 4, 8 or 32. A key with bit 32 only (e.g. a session_attributes record of a
    # session with no rollups) runs them too; DIMENSIONS alone (bit 2) runs none. SQL results are live.
    session = [s for s in RECOMPUTE if _gate_bits(s) & rollups._SESSION]
    dimensions = [
        i for i, s in enumerate(RECOMPUTE) if _target_table(s) == "session_dims" and _gate_bits(s) == rollups._DIMS
    ]
    assert session
    assert len(dimensions) == 1
    assert all(RECOMPUTE.index(s) > dimensions[0] for s in session)
    assert all(_gate_bits(s) == 1 | 4 | 8 | 32 for s in session)
    conn = GateQueue(kinds)

    total = await RollupRefresher(Engine(conn), batch_size=100).refresh()  # type: ignore[arg-type]

    assert total == 1 and conn.queue == {}
    assert [s for s in session if s in conn.ran] == (session if runs else [])


@pytest.mark.asyncio
async def test_recompute_updates_derived_columns_after_session_statements() -> None:
    # feature_id and delivery_framework are derived from what the SESSION statements just
    # wrote, so the derived update runs after every RECOMPUTE statement and before the keys are
    # released, for the sessions of the keys with bit 1, 4, 8 or 32 (not DIMENSIONS alone, not '').
    conn = QueueConnection(queued=0, batch_size=100)
    keys = [
        {"day": date(2026, 9, 1), "session_id": "s2", "kinds": 32, "version": 1},
        {"day": date(2026, 9, 1), "session_id": "s1", "kinds": 4, "version": 1},
        {"day": date(2026, 9, 2), "session_id": "s1", "kinds": 1, "version": 1},
        {"day": date(2026, 9, 1), "session_id": "s3", "kinds": 2, "version": 1},
        {"day": date(2026, 9, 1), "session_id": "", "kinds": 8, "version": 1},
    ]
    calls: list[tuple[object, ...]] = []

    async def derived(
        connection: object, session_ids: list[str], classify: Callable[[list[str]], str] | None, timeout: float
    ) -> None:
        calls.append((connection, session_ids, classify, timeout, len(conn.executed)))

    def classify(skill_names: list[str]) -> str:
        return "Pure chat"

    refresher = RollupRefresher(Engine(conn), batch_size=100, classify=classify)  # type: ignore[arg-type]
    with patch.object(rollups, "update_session_derived", derived):
        assert await refresher.recompute(conn, keys) == 5  # type: ignore[arg-type]

    assert len(calls) == 1
    connection, session_ids, handed, timeout, position = calls[0]
    assert connection is conn and handed is classify
    assert timeout == rollups._REFRESH_CLIENT_TIMEOUT_S  # the refresh budget, as every other statement
    assert session_ids == ["s1", "s2"]
    assert conn.executed[position - len(RECOMPUTE) : position] == RECOMPUTE  # after the SESSION statements
    assert conn.executed[position:] == [
        DERIVE_SQL,  # every session of the keys, whatever the kind (but not the empty id)
        _UNSTAMP,  # no rates were injected: the rewritten sessions lose their stored sort keys' stamp
        dirty.TOUCH_USER_ROLLUP_DAYS,  # the start days of the keys' sessions, for the user rollup
        rollups._LOCK_CLAIMED_KEYS,
        rollups._RELEASE_KEYS,
        rollups._RESTAMP_KEYS,
    ]
    assert conn.executed_args[position] == (["s1", "s2", "s3"],)


def test_subagent_invocations_is_upserted_by_session() -> None:
    # subagent_invocations is keyed (session_id, agent_id) and upserted (never DELETE + INSERT)
    # by the SESSION family, for the session of every key with bit 1, 4, 8 or 32 (1|4|8|32 = 45), after
    # every rollup and DIMENSIONS in the same transaction. Row contents are proven live (Task 17).
    targets = [_target_table(s) for s in RECOMPUTE]
    statements = [s for s in RECOMPUTE if _target_table(s) == "subagent_invocations"]
    rollup_tables = {
        "_cli_requests",
        "cost_daily",
        "session_usage",
        "session_usage_hourly",
        "lines_daily",
        "active_time_daily",
        "turns_daily",
        "tool_facts_daily",
        "session_files_daily",
        "invocations_hourly",
        "session_skills",
    }

    assert len(statements) == 1
    upsert = statements[0]
    assert upsert.lstrip().startswith("INSERT INTO subagent_invocations ")
    assert "ON CONFLICT (session_id, agent_id) DO UPDATE SET" in upsert
    assert _gate_bits(upsert) == 1 | 4 | 8 | 32 == 45
    assert rollups._TRIGGER_BITS["subagent_invocations"] == 45
    position = RECOMPUTE.index(upsert)
    assert all(i < position for i, t in enumerate(targets) if t in rollup_tables)
    dimensions = [i for i, s in enumerate(RECOMPUTE) if targets[i] == "session_dims" and _gate_bits(s) == 2]
    assert dimensions and dimensions[0] < position


# A (day, session) pair is a fallback pair when its UTC day has no span of kind TOOL (1),
# TOOL_EXECUTION (2) or INTERACTION (3); the test is on span_kind, never on span_name.
_NO_SPAN_OF_KIND = (
    "NOT EXISTS (SELECT 1 FROM spans s WHERE s.session_id = k.session_id AND s.span_kind IN (1, 2, 3) "
    f"AND s.ts >= {rollups._DAY_LO} AND s.ts < {rollups._DAY_HI})"
)


def test_span_facts_statements_read_hooks_for_pairs_without_tool_or_interaction_spans() -> None:
    # Each SPAN_FACTS INSERT keeps its spans branch and gains hook_events branches. Tool calls, turns, files
    # and agents run only on a fallback pair; skills run on every pair, each invocation counted once.
    # Row contents are proven live (Task 17).
    inserts = {
        _target_table(s): s
        for s in RECOMPUTE
        if s.lstrip().startswith("INSERT INTO") and _gate_bits(s) & rollups._SPANS
    }
    # table -> (hook branches, hook event types it reads)
    fallback = {
        "turns_daily": (1, ("agent.prompt.submit",)),
        # tool_facts_daily has 2 hook branches: tool_calls/agent_count are blanket-gated; skill_count
        # has its own branch, gated by the per-invocation dedup check instead of the blanket
        # _NO_SPAN_OF_KIND, so an inline slash-command skill still counts on a day with other,
        # unrelated tool spans.
        "tool_facts_daily": (2, ("agent.tool.start", "agent.subagent.start", "agent.skill.dispatch")),
        "session_files_daily": (1, ("agent.tool.start",)),
        # kinds 1, 2 and 3; kind 1 success reads agent.tool.end. Kind 2 (skill) is gated by the
        # per-invocation dedup check, not the blanket one — see blanket_gated below.
        "invocations_hourly": (
            3,
            ("agent.tool.start", "agent.tool.end", "agent.subagent.start", "agent.skill.dispatch"),
        ),
    }
    # how many times each table's hook branches use the blanket _NO_SPAN_OF_KIND gate: the branches
    # gated by it, plus one in each skill branch, where a Skill agent.tool.start without a tool_use_id
    # falls back to it inside _SKILL_HOOK_NOT_DUPED.
    blanket_gated_branches = {
        "turns_daily": 1,
        "tool_facts_daily": 2,
        "session_files_daily": 1,
        "invocations_hourly": 3,
    }

    for table, (branches, events) in fallback.items():
        insert = inserts[table]
        assert " spans s" in insert or " spans t" in insert, table  # a pair with spans keeps them
        assert insert.count("JOIN hook_events h ON") == branches, table
        assert insert.count(_NO_SPAN_OF_KIND) == blanket_gated_branches[table], table
        # span_name only scopes the denied-call gate to Claude Code spans
        assert "span_name" not in re.sub(r"starts_with\(\w+\.span_name, 'claude_code\.'\)", "", insert), table
        for event in events:
            assert f"'{event}'" in insert, (table, event)
        assert _gate_bits(insert) == rollups._TRIGGER_BITS[table]

    # the skill-only hook branches use the per-invocation dedup gate instead of the blanket one: an
    # agent.tool.start is checked against the TOOL span of its own call (by tool_use_id, within the window
    # other evidence in this file joins on), an agent.subagent.start against the initiator of its fork
    # (a counted Skill call by agentId, or a slash command by prompt_id); agent.skill.dispatch always counts.
    assert inserts["tool_facts_daily"].count(rollups._SKILL_HOOK_NOT_DUPED) == 1
    assert inserts["invocations_hourly"].count(rollups._SKILL_HOOK_NOT_DUPED) == 1

    # success = agent.tool.end of the same session and tool_use_id, on the start's day; '' never pairs.
    kind_1 = inserts["invocations_hourly"]
    assert "x.session_id = k.session_id AND x.event_type = 'agent.tool.end' AND x.tool_use_id = h.tool_use_id" in kind_1
    assert "ON h.tool_use_id <> ''" in kind_1
    # File flags come from agent.tool.start's file_path (stored in attrs) and follow the tool name.
    files = inserts["session_files_daily"]
    assert "h.attrs->'file_path'" in files
    assert "h.tool_name = ANY(" in files
    # tool_facts_daily's skill_count and kind 2 count one set of hook events: an agent.tool.start, a slash
    # command's dispatch or the first start of a fork, with a skill name, not counted by another initiator; the
    # start only with evidence its call ran.
    assert (
        f"(({rollups._IS_TOOL_START} AND {executed_tool_start('h', 'Skill')}) OR {rollups._IS_DISPATCH} "
        f"OR {rollups._IS_FIRST_SUBAGENT_START}) "
        f"AND {rollups._hook_key('h.skill_name')} AND {rollups._SKILL_HOOK_NOT_DUPED}"
    ) == rollups._COUNTED_SKILL_HOOK
    assert (
        f"SELECT k.day, k.session_id, 0, 0, count(*)\n        {rollups._in_day('h', 'hook_events')}\n"
        f"        WHERE k.kinds & {rollups._SPANS} <> 0 AND k.session_id <> '' AND {rollups._COUNTED_SKILL_HOOK}\n"
    ) in inserts["tool_facts_daily"]
    assert f"WHERE k.kinds & {rollups._SPANS} <> 0 AND {rollups._COUNTED_SKILL_HOOK}\n" in kind_1
    # kind 3 (agent) excludes a fork of a skill — skill-tagged, started by a Skill call or paired with a slash
    # command — it is a skill, never also an agent, mirroring tool_facts_daily's agent_count FILTER.
    assert (
        f"{rollups._IS_FIRST_SUBAGENT_START} AND NOT {rollups._SKILL_TAG_READ}\n"
        f"      AND NOT {rollups._IS_SKILL_FORK} AND NOT {rollups._FORK_OF_DISPATCH} "
        f"AND {rollups._hook_key('h.agent_type')}" in kind_1
    )
    # agent_count takes the same bounded agent_type as kind 3
    assert (
        f"AND NOT {rollups._IS_SKILL_FORK} AND NOT {rollups._FORK_OF_DISPATCH}\n"
        f"                                 AND {rollups._hook_key('h.agent_type')})"
    ) in inserts["tool_facts_daily"]


def test_subagent_start_with_skill_name_counts_as_skill_not_agent() -> None:
    """An agent.subagent.start with skill_name counts into skill_count, not agent_count — never both."""
    inserts = {
        _target_table(s): s
        for s in RECOMPUTE
        if s.lstrip().startswith("INSERT INTO") and _gate_bits(s) & rollups._SPANS
    }
    tool_facts = inserts["tool_facts_daily"]
    assert (
        f"{rollups._IS_FIRST_SUBAGENT_START} AND NOT {rollups._SKILL_TAG_READ}\n"
        f"                                 AND NOT {rollups._IS_SKILL_FORK}" in tool_facts
    )
    assert rollups._COUNTED_SKILL_HOOK in tool_facts
    # the skill-tag rule reads Claude Code events only: another client's tagged start stays an agent
    assert rollups._SKILL_TAG_READ == (
        "(coalesce(h.skill_name, '') <> '' AND coalesce(h.attrs->>'platform', 'claude-code') = 'claude-code')"
    )


def test_session_files_daily_gates_is_written_is_edited_on_success() -> None:
    """is_written/is_edited require a CONFIRMED successful call, never just the call itself: a
    denied or failed Write/Edit must not count as a file touched (EPMCDME-15583). Row contents
    are proven live (Task 17); this locks the generated SQL's success-gating conditions."""
    inserts = {
        _target_table(s): s
        for s in RECOMPUTE
        if s.lstrip().startswith("INSERT INTO") and _gate_bits(s) & rollups._SPANS
    }
    files = inserts["session_files_daily"]
    # Span branch: only a matching execution span with success = 'true' counts, not a bare call.
    assert files.count("AND e.success = 'true'") == 2
    assert f"x.span_kind = {rollups._EXEC} AND x.tool_use_id = s.tool_use_id" in files
    # Hook-fallback branch: only agent.tool.end (never the bare agent.tool.start) counts.
    assert files.count("AND e.ended") == 2
    assert "x.event_type = 'agent.tool.end' AND x.tool_use_id = h.tool_use_id" in files


def test_session_files_daily_never_tests_read_tool_name() -> None:
    """A Read tool call (successful or failed) must not count as a file write or edit
    (EPMCDME-15448): is_written/is_edited only check tool_name = ANY(WRITE_TOOLS/EDIT_TOOLS), and
    'Read' is in neither list, so its outcome is never even consulted - unlike Write/Edit, there
    is no success/failure branch to get wrong here."""
    inserts = {
        _target_table(s): s
        for s in RECOMPUTE
        if s.lstrip().startswith("INSERT INTO") and _gate_bits(s) & rollups._SPANS
    }
    files = inserts["session_files_daily"]
    assert "'Read'" not in files
    assert rollups._text_array(("Read",)) not in files


def test_sentinel_exact_is_the_first_prompt_list_only() -> None:
    from codemie.repository.cli_analytics.vocabulary import SENTINEL_EXACT

    assert SENTINEL_EXACT == ("/clear", "/resume", "/compact", "/exit", "/quit")


def _session_dims_upsert() -> str:
    return next(s for s in RECOMPUTE if s.lstrip().startswith("INSERT INTO session_dims AS sd"))


def test_clean_prompt_strips_the_pasted_tags_then_trims_the_blank_characters() -> None:
    assert rollups._clean_prompt("x") == (
        "btrim(regexp_replace(x, " + rollups._literal(PASTED_CONTENT_TAG_SQL) + ", '', 'g'), E' \\t\\r\\n\\u00a0')"
    )
    assert rollups._clean_prompt("h.prompt_body") == rollups._CLEAN_PROMPT


def test_first_prompt_sentinels_apply_to_the_cleaned_prompt_only() -> None:
    ok = rollups._PROMPT_OK
    assert "btrim(h.prompt_body)" not in ok
    assert "c.cp <> ''" in ok
    assert "lower(c.cp) <> ALL(" in ok
    for prefix in SENTINEL_PREFIX_TRIMMED:
        assert f"NOT starts_with(c.cp, {rollups._literal(prefix)})" in ok
    assert "regexp_replace" not in ok
    for prefix in SENTINEL_PREFIX_RAW:
        assert f"NOT starts_with(h.prompt_body, {rollups._literal(prefix)})" in ok
        assert f"NOT starts_with(c.cp, {rollups._literal(prefix)})" in ok


def test_session_dims_upsert_aggregates_the_cleaned_first_prompt() -> None:
    upsert = _session_dims_upsert()
    assert "(array_agg(c.cp ORDER BY h.ts, h.ingest_seq) FILTER (WHERE " in upsert
    assert "array_agg(h.prompt_body" not in upsert
    # the cleaning runs once per hook row, in the LATERAL join, however many times the filter and the value read it
    assert f"CROSS JOIN LATERAL (SELECT {rollups._CLEAN_PROMPT} AS cp) c" in upsert
    assert upsert.count("regexp_replace") == 1
    # the raw column keeps the empty-prompt filter, the cleaned value is only what is stored
    assert f"h.prompt_body <> '' AND {rollups._PROMPT_OK}" in upsert


def test_earliest_value_defaults_to_the_column() -> None:
    assert rollups._earliest("cwd").startswith("(array_agg(h.cwd ORDER BY h.ts, h.ingest_seq) FILTER (")


def test_merged_first_prompt_is_merged_like_every_earliest_column() -> None:
    assert rollups._earliest_merged("first_prompt") == (
        "CASE WHEN sd.started_at < EXCLUDED.started_at "
        "THEN coalesce(nullif(sd.first_prompt, ''), nullif(EXCLUDED.first_prompt, '')) "
        "ELSE coalesce(nullif(EXCLUDED.first_prompt, ''), nullif(sd.first_prompt, '')) END"
    )
    assert rollups._earliest_merged("branch") == (
        "CASE WHEN sd.started_at < EXCLUDED.started_at THEN coalesce(sd.branch, EXCLUDED.branch) "
        "ELSE coalesce(EXCLUDED.branch, sd.branch) END"
    )


def test_auto_prompt_rule_for_turns_reads_the_raw_prompt() -> None:
    assert "regexp_replace" not in rollups._IS_AUTO_PROMPT
    assert "ltrim(h.prompt_body, E' \\t\\r\\n')" in rollups._IS_AUTO_PROMPT
    assert "\\u00a0" not in rollups._IS_AUTO_PROMPT


def test_real_turn_excludes_auto_prompts_commands_and_injected_messages_without_a_model_request() -> None:
    # The whole fragment, so a changed connective, a dropped filter or a wider window fails here: three NOT EXISTS
    # lookups (never a JOIN that could count a span twice), every one bounded by session and 1 h of the span's ts.
    w = "interval '3600 seconds'"
    near = "s.session_id AND {a}.ts >= s.ts - " + w + " AND {a}.ts <= s.ts + " + w
    manual = (
        "EXISTS (SELECT 1 FROM log_events cm WHERE cm.session_id = r.session_id "
        "AND cm.span_id IS NOT DISTINCT FROM r.span_id "
        "AND cm.trace_id IS NOT DISTINCT FROM nullif(r.trace_id, ''::bytea) "
        f"AND cm.ts >= r.ts AND cm.ts <= r.ts + {w} "
        "AND cm.event_name = 'compaction' AND cm.attrs->>'trigger' = 'manual')"
    )
    no_request = (
        f"NOT EXISTS (SELECT 1 FROM log_events r WHERE r.session_id = {near.format(a='r')} "
        "AND r.span_id = s.span_id AND (r.event_kind IN (1, 6) "
        f"AND (r.query_source IS DISTINCT FROM 'compact' OR {manual})))"
    )
    expected = (
        # an auto prompt: the span's user_prompt has the prompt_id of a Claude Code agent.prompt.submit hook that
        # starts with <task-notification> or <agent-message after leading whitespace
        f"NOT EXISTS (SELECT 1 FROM log_events l WHERE l.session_id = {near.format(a='l')} "
        "AND l.span_id = s.span_id AND l.event_kind = 2 "
        f"AND l.prompt_id IS NOT NULL AND EXISTS (SELECT 1 FROM hook_events h WHERE h.session_id = {near.format(a='h')} "
        "AND h.event_type = 'agent.prompt.submit' AND h.prompt_id = l.prompt_id "
        "AND (coalesce(h.attrs->>'platform', 'claude-code') = 'claude-code' "
        "AND (starts_with(ltrim(h.prompt_body, E' \\t\\r\\n'), '<task-notification>') "
        "OR starts_with(ltrim(h.prompt_body, E' \\t\\r\\n'), '<agent-message'))))) "
        # a slash command with no api_request (1) or api_error (6) on the same span
        f"AND NOT EXISTS (SELECT 1 FROM log_events l WHERE l.session_id = {near.format(a='l')} "
        "AND l.span_id = s.span_id AND l.event_kind = 2 "
        f"AND btrim(l.command_name) <> '' AND {no_request}) "
        # an injected message: a Claude Code span whose prompt (no command) has no request and no prompt hook of
        # its own, in a session with prompt hooks carrying a prompt_id
        "AND NOT EXISTS (SELECT 1 FROM log_events l WHERE starts_with(s.span_name, 'claude_code.') "
        f"AND l.session_id = {near.format(a='l')} AND l.span_id = s.span_id AND l.event_kind = 2 "
        "AND l.prompt_id IS NOT NULL AND coalesce(btrim(l.command_name), '') = '' "
        f"AND {no_request} "
        f"AND NOT EXISTS (SELECT 1 FROM hook_events h WHERE h.session_id = {near.format(a='h')} "
        "AND h.event_type = 'agent.prompt.submit' AND h.prompt_id = l.prompt_id) "
        f"AND EXISTS (SELECT 1 FROM hook_events h WHERE h.session_id = {near.format(a='h')} "
        "AND h.event_type = 'agent.prompt.submit' AND h.prompt_id IS NOT NULL))"
    )
    assert " ".join(rollups._REAL_TURN.split()) == expected


def test_turns_daily_branches_apply_the_turn_rule() -> None:
    inserts = {
        _target_table(s): s
        for s in RECOMPUTE
        if s.lstrip().startswith("INSERT INTO") and _gate_bits(s) & rollups._SPANS
    }
    span_branch, hook_branch = inserts["turns_daily"].split("UNION ALL")
    assert rollups._REAL_TURN in span_branch
    assert f"s.span_kind = {rollups._INTERACTION}" in span_branch
    # a hook-only day counts every agent.prompt.submit but an auto prompt; a NULL prompt_body still counts
    assert rollups._NO_SPAN_OF_KIND in hook_branch
    assert f"AND {rollups._IS_AUTO_PROMPT} IS NOT TRUE" in hook_branch
    assert "starts_with(ltrim(h.prompt_body, E' \\t\\r\\n'), '<task-notification>')" in hook_branch
    assert "starts_with(ltrim(h.prompt_body, E' \\t\\r\\n'), '<agent-message')" in hook_branch
    assert "coalesce(h.attrs->>'platform', 'claude-code') = 'claude-code'" in hook_branch
    assert "/clear" not in hook_branch
    assert "btrim(h.prompt_body) <> ''" not in hook_branch
    assert "'1 hour'" not in inserts["turns_daily"]


def test_mark_range_yields_the_ingest_bits_per_source() -> None:
    sql = rollups._MARK_RANGE
    inner = sql.split("FROM (", 1)[1]
    branches = {b.split("FROM", 1)[1].split()[0]: b for b in inner.split("UNION ALL")}
    # usage_requests: LOG 1 + USAGE 16 + SESSION 32 (the session bit only for a non-empty session_id)
    assert set(branches) >= {"usage_requests", "log_events", "hook_events", "spans", "metric_points"}
    assert "1 | 16 | CASE WHEN session_id <> '' THEN 32" in branches["usage_requests"]
    # hooks: the six fallback types mark bit 4 on `day` and on (ts - 1 h)::date
    for hook_type in (
        "agent.prompt.submit",
        "agent.tool.start",
        "agent.tool.end",
        "agent.tool.error",
        "agent.skill.dispatch",
        "agent.subagent.start",
    ):
        assert f"'{hook_type}'" in sql
    assert "((ts - interval '1 hour') AT TIME ZONE 'UTC')::date" in sql
    # spans: own day, and for tool, execution and interaction spans (kinds 1, 2, 3) the day of ts - 1 h too,
    # as dirty_keys marks them: a span in the first hour after the range still queues the range's last day
    shifted_spans = [b for b in inner.split("UNION ALL") if " FROM spans" in b and "ts - interval '1 hour'" in b]
    assert len(shifted_spans) == 1
    assert f"SELECT ((ts - interval '1 hour') AT TIME ZONE 'UTC')::date, session_id, {rollups._SPANS} FROM spans" in (
        " ".join(shifted_spans[0].split())
    )
    assert f"WHERE {rollups._RANGE_SHIFTED} AND span_kind IN (1, 2, 3)" in " ".join(shifted_spans[0].split())
    assert "'agent.subagent.usage'" in sql
    # an agent.tool.end carrying a numeric lines_added marks METRIC_FACTS 8 on its day, as dirty_keys marks it
    hook_own_day = next(b for b in inner.split("UNION ALL") if " FROM hook_events" in b and "2 | 32" in b)
    assert (
        "| CASE WHEN event_type = 'agent.tool.end' AND jsonb_typeof(attrs->'lines_added') = 'number' THEN 8 ELSE 0 END"
        in " ".join(hook_own_day.split())
    )
    # requested mask: default includes 16 and 32
    assert rollups._ALL_BITS & 16 and rollups._ALL_BITS & 32
    assert "& $3" in sql
    # Neighbour days, as ingest marks them (dirty.py): a usage_requests row within 1 h of
    # midnight, an api_request within 1 h with a non-empty request_id or within 5 s without one, mark the day
    # on the other side with the same bits as their own day (1 | 16 | 32).
    by_table: dict[str, list[str]] = {}
    for branch in inner.split("UNION ALL"):
        by_table.setdefault(branch.split("FROM", 1)[1].split()[0], []).append(branch)
    reach, match = rollups._GROUP_REACH, rollups._MATCH
    usage_neighbour = rollups._neighbour_day(reach)
    api_neighbour = rollups._neighbour_day(f"CASE WHEN request_id <> '' THEN {reach} ELSE {match} END")
    assert [b for b in by_table["usage_requests"] if usage_neighbour in b] != []
    api_branch = next(b for b in by_table["log_events"] if api_neighbour in b)
    assert "1 | 16 | CASE WHEN session_id <> '' THEN 32 ELSE 0 END" in api_branch
    assert "event_kind = 1" in api_branch  # EventKind.API_REQUEST
    # the rule of dirty._mark_near_midnight: bounds inclusive, the day before or after
    day_start = "((ts AT TIME ZONE 'UTC')::date::timestamp AT TIME ZONE 'UTC')"
    assert usage_neighbour == (
        f"CASE WHEN ts - {day_start} <= {reach} THEN (ts AT TIME ZONE 'UTC')::date - 1 "
        f"WHEN {day_start} + interval '1 day' - ts <= {reach} THEN (ts AT TIME ZONE 'UTC')::date + 1 END"
    )
    # a skill initiator within 1 h of midnight (a slash-command dispatch, a Skill agent.tool.start or
    # agent.tool.end, a Skill TOOL span) also queues the neighbouring day's SPAN_FACTS, as dirty_keys marks
    # it: its fork may start there
    neighbour_day = (
        f"CASE WHEN ts - {day_start} <= interval '1 hour' THEN (ts AT TIME ZONE 'UTC')::date - 1 "
        f"WHEN {day_start} + interval '1 day' - ts <= interval '1 hour' THEN (ts AT TIME ZONE 'UTC')::date + 1 END"
    )
    assert rollups._SKILL_INITIATOR_HOOK == (
        "(event_type = 'agent.skill.dispatch' "
        "OR (event_type IN ('agent.tool.start', 'agent.tool.end') AND tool_name = 'Skill'))"
    )
    hook_next = [b for b in by_table["hook_events"] if neighbour_day in b]
    assert len(hook_next) == 1 and rollups._SKILL_INITIATOR_HOOK in hook_next[0]
    assert f"SELECT {neighbour_day}, session_id, {rollups._SPANS} FROM hook_events" in hook_next[0]
    span_next = [b for b in by_table["spans"] if neighbour_day in b]
    assert len(span_next) == 1 and "AND span_kind = 1 AND skill_name <> ''" in span_next[0]
    assert f"SELECT {neighbour_day}, session_id, {rollups._SPANS} FROM spans" in span_next[0]
    # a finished Agent or Skill call of any client on the range's days or the day after queues the day before it
    names = ", ".join(f"'{name}'" for name in (*AGENT_CALL_TOOLS, "Skill"))
    expected_hook = f"(event_type IN ('agent.tool.end', 'agent.tool.error') AND tool_name IN ({names}))"
    assert expected_hook == rollups._FINISHED_DISPATCH_HOOK
    hook_before = [b for b in by_table["hook_events"] if rollups._FINISHED_DISPATCH_HOOK in b and "::date - 1," in b]
    assert len(hook_before) == 1
    assert " ".join(hook_before[0].split()) == (
        f"SELECT (ts AT TIME ZONE 'UTC')::date - 1, session_id, {rollups._SPANS} FROM hook_events "
        "WHERE ts >= ($1::date::timestamp AT TIME ZONE 'UTC') AND ts < (($2::date + 2)::timestamp AT TIME ZONE 'UTC') "
        f"AND session_id <> '' AND {rollups._FINISHED_DISPATCH_HOOK}"
    )
    # so does a TOOL_EXECUTION span, the gate's other evidence
    span_before = [b for b in by_table["spans"] if "::date - 1," in b]
    assert len(span_before) == 1
    assert " ".join(span_before[0].split()) == (
        f"SELECT (ts AT TIME ZONE 'UTC')::date - 1, session_id, {rollups._SPANS} FROM spans "
        "WHERE ts >= ($1::date::timestamp AT TIME ZONE 'UTC') AND ts < (($2::date + 2)::timestamp AT TIME ZONE 'UTC') "
        "AND span_kind = 2"
    )
    # turns: api_request, user_prompt and api_error rows mark SPAN_FACTS on their day and on the neighbour day
    # within 1 h (bounds inclusive); agent.prompt.submit marks both neighbours within 1 h too
    turn_neighbour = rollups._neighbour_day("interval '3600 seconds'")
    log_own = " ".join(
        next(b for b in by_table["log_events"] if "(ts AT TIME ZONE 'UTC')::date, session_id" in b).split()
    )
    # session-less rows get no turn bits, at ingest and here alike
    assert "| CASE WHEN event_kind IN (1, 2, 6) AND session_id <> '' THEN 4 ELSE 0 END" in log_own
    log_turn = " ".join(next(b for b in by_table["log_events"] if turn_neighbour in b).split())
    assert "session_id, 4 | CASE WHEN session_id <> '' THEN 32 ELSE 0 END FROM log_events" in log_turn
    assert "AND session_id <> '' AND event_kind IN (1, 2, 6)" in log_turn
    hook_turn = " ".join(next(b for b in by_table["hook_events"] if turn_neighbour in b).split())
    assert "session_id, 4 FROM hook_events" in hook_turn
    assert "AND session_id <> '' AND event_type = 'agent.prompt.submit'" in hook_turn
    # clamped to raw retention ($4, NULL without it) and to years 1-9999; a row far from midnight queues no neighbour
    assert "WHERE raw.day BETWEEN '0001-01-01' AND '9999-12-31' AND ($4::date IS NULL OR raw.day >= $4::date)" in sql


def test_mark_range_names_the_started_agents_of_an_agent_call_by_the_shared_rule() -> None:
    """The range twin of the ingest marking (AGENT_CALL_DAYS_SQL): the calls with a start, end, error or stop row
    on the range are found once, the call rows of their sessions are read once, every id any of them carries (the
    shared `carried_agent_ids`) is joined to the calls through MATERIALIZED sets, so hook_events, indexed on
    (session_id, ts) only, is never probed per call or per id, and the starts of those ids are queued. The start is
    there so a start landing on the range after an already-ingested stop or end (out of order) still requeues the
    call it resolves, as agent_call_keys does at ingest; on its own a start still names no agent. A Skill end keeps
    its own rule."""
    sql = " ".join(rollups._MARK_RANGE.split())
    head, tail = sql.split(" INSERT INTO rollup_dirty ", 1)
    calls, rest = head.split(", call_rows AS MATERIALIZED ")
    call_rows, rest = rest.split(", named AS MATERIALIZED ")
    named, starts = rest.split(", named_starts AS MATERIALIZED ")
    # the calls: Claude Code rows of AGENT_CALL_TOOLS (start, end or error) or a stop, with a tool_use_id, on range
    assert calls.startswith(
        "WITH calls AS MATERIALIZED ( SELECT DISTINCT session_id AS s, tool_use_id AS t FROM hook_events"
    )
    assert rollups._RANGE in calls and "tool_use_id <> ''" in calls
    assert "coalesce(attrs->>'platform', 'claude-code') = 'claude-code'" in calls
    assert (
        "event_type IN ('agent.tool.start', 'agent.tool.end', 'agent.tool.error') AND tool_name IN ('Agent')" in calls
    )
    assert "OR event_type = 'agent.subagent.stop'" in calls
    # the call rows: every source of the shared rule, the rows of any day, read once by the sessions found; no
    # tool_use_id lookup (an array built from a CTE is no constant, so it is no hashed lookup: 40 s for 12 000 calls)
    assert carried_agent_ids("c") in call_rows
    assert "c.session_id = ANY(ARRAY(SELECT DISTINCT s FROM calls))" in call_rows
    assert "c.tool_use_id = ANY" not in call_rows and "calls" not in call_rows.replace("FROM calls", "")
    # the ids are joined to the calls between two MATERIALIZED sets: a probe of hook_events per call scanned the
    # whole session each time (4 s for a session of 11 000 rows and 200 calls)
    assert "FROM call_rows r CROSS JOIN LATERAL unnest(r.ids) AS a(id)" in named
    assert "EXISTS (SELECT 1 FROM calls WHERE calls.s = r.s AND calls.t = r.t)" in named
    assert "hook_events" not in named
    # the starts of the sessions are read once, then matched to the ids, never probed per id
    assert (
        "FROM hook_events f WHERE f.session_id = ANY(ARRAY(SELECT DISTINCT s FROM named)) "
        "AND f.event_type = 'agent.subagent.start'" in starts
    )
    assert (
        "FROM named_starts f WHERE EXISTS (SELECT 1 FROM named WHERE named.s = f.session_id "
        "AND named.id = f.agent_id)" in tail
    )
    assert "FROM hook_events f WHERE f.session_id = ANY" not in tail
    # the old rule read an Agent end's tool_response alone: gone. The Skill end keeps its rule on its own branch
    assert "AND e.tool_name = 'Skill' UNION ALL" in tail
    assert "e.tool_name IN ('Skill', 'Agent')" not in tail
    assert not hasattr(rollups, "_NAMED_SUBAGENT_ID")
    # no 'Agent' literal outside the one rule's own tool list: the agent-call tools are AGENT_CALL_TOOLS
    assert "tool_name = 'Agent'" not in sql


@pytest.mark.asyncio
async def test_mark_dirty_never_queues_a_day_past_raw_retention() -> None:
    # today 2026-09-29 - 30 days of raw retention = 2026-08-30; a range starting 2026-08-28 starts there
    args: list[tuple[object, ...]] = []

    class Recording(QueueConnection):
        async def execute(self, sql: str, *a: object, timeout: float | None = None) -> str:
            if sql == rollups._MARK_RANGE:
                args.append(a)
            return await super().execute(sql, *a, timeout=timeout)

    conn = Recording(queued=0, batch_size=1)
    refresher = RollupRefresher(Engine(conn), batch_size=1, raw_retention_days=30, clock=lambda: date(2026, 9, 29))  # type: ignore[arg-type]

    marked = await refresher.mark_dirty(date(2026, 8, 28), date(2026, 9, 1))

    assert [a[0] for a in args] == [date(2026, 8, 30), date(2026, 8, 31), date(2026, 9, 1)]
    assert marked == 3 * 42
    assert all(a[2] == rollups._ALL_BITS for a in args)
    # the neighbour days are clamped at the same edge: 2026-09-29 - 30 days = 2026-08-30
    assert all(a[3] == date(2026, 8, 30) for a in args)


@pytest.mark.asyncio
async def test_mark_dirty_without_raw_retention_clamps_no_neighbour_day() -> None:
    args: list[tuple[object, ...]] = []

    class Recording(QueueConnection):
        async def execute(self, sql: str, *a: object, timeout: float | None = None) -> str:
            if sql == rollups._MARK_RANGE:
                args.append(a)
            return await super().execute(sql, *a, timeout=timeout)

    conn = Recording(queued=0, batch_size=1)
    await RollupRefresher(Engine(conn), batch_size=1).mark_dirty(date(2026, 9, 1), date(2026, 9, 1))  # type: ignore[arg-type]

    assert args == [(date(2026, 9, 1), date(2026, 9, 1), rollups._ALL_BITS, None)]


def test_otel_usage_rows_of_the_session_disqualify_subagent_totals() -> None:
    # session_usage rows built from OTel records (matched, service or OTel-only requests) carry
    # attrs.otel_requests; while they exist on any day and any agent, totals would count the same tokens twice.
    guard = rollups._otel_usage_exists("v.session_id")
    assert guard == (
        "NOT EXISTS (SELECT 1 FROM session_usage su2 WHERE su2.session_id = v.session_id "
        "AND su2.attrs ? 'otel_requests')"
    )
    rule = rollups._totals_are_a_source("v.session_id", "v.agent_id")
    assert guard in rule
    assert "FROM usage_requests u" in rule and "FROM log_events l" in rule  # the three earlier clauses stay
    assert "su.agent_id = v.agent_id" in rule
    assert rule in rollups._TOTALS_ROWS
    stale_delete = rollups._SESSION_USAGE[1]
    assert rollups._otel_usage_exists("t.session_id") in stale_delete


def test_session_usage_counts_otel_requests_including_matched_ones() -> None:
    insert = " ".join(" ".join(rollups._SESSION_USAGE[2:]).split())
    # a matched request (transcript tokens, OTel cost) counts too, so the filter names all three kinds
    assert "r.req_kind IN ('matched', 'service', 'otel_only')" in insert
    assert "jsonb_build_object('otel_requests', sum(x.otel))" in insert
    assert "bool_and(x.totals)" in insert and rollups._TOTALS_ATTRS in insert
    assert "'otel_requests', 'otel" not in insert  # otel_requests is a count, never a token_source value


def test_the_otel_requests_marker_is_set_only_when_the_row_has_otel_requests() -> None:
    # Without `WHEN sum(x.otel) > 0` every non-totals row would carry {"otel_requests": 0}; that marks the
    # session as OTel-counted, disqualifies all its subagent totals and the stale-totals DELETE removes them.
    insert = " ".join(" ".join(rollups._SESSION_USAGE[2:]).split())
    assert (
        f"CASE WHEN bool_and(x.totals) THEN {rollups._TOTALS_ATTRS} "
        "WHEN sum(x.otel) > 0 THEN jsonb_build_object('otel_requests', sum(x.otel)) END FROM ("
    ) in insert
    # totals rows contribute no OTel request, so a totals-only group never gets the marker
    totals = " ".join(rollups._TOTALS_ROWS.split())
    assert "NULL::bigint, NULL::bigint, true, 0 FROM (" in totals


def _int32(value: str) -> str:
    return f"CASE WHEN {value} BETWEEN -2147483648 AND 2147483647 THEN {value} END"


def test_sums_written_to_int_columns_of_the_usage_tables_are_bounded() -> None:
    # api_calls and the two web request counts are int columns, and one request may carry up to 10^9 of
    # each: three requests of a key would overflow the INSERT (class 22) and the key would be dropped with
    # every rollup of its transaction. A sum past the column is written as NULL instead.
    daily = " ".join(" ".join(rollups._SESSION_USAGE[2:]).split())
    hourly = " ".join(" ".join(rollups._SESSION_USAGE_HOURLY).split())
    assert rollups._fits("x") == _int32("x")

    for value in ("sum(x.api_calls)", "sum(x.web_search_requests)", "sum(x.web_fetch_requests)"):
        assert _int32(value) in daily, value
        assert daily.count(value) == 2, value  # only inside the bound: once in its test, once as its value
    for value in ("sum(r.web_search_requests)", "sum(r.web_fetch_requests)", "count(*)"):
        assert _int32(value) in hourly, value
        assert hourly.count(value) == 2, value


def test_subagent_totals_come_from_the_latest_event_that_carries_them() -> None:
    # An agent.subagent.usage event without usage[] rows (absent, not an array, empty, no object in it)
    # is no totals event: were it chosen as the latest, the rows written from an earlier event would be
    # deleted with nothing to insert in their place.
    carries_totals = rollups._has_totals("h.attrs")
    assert carries_totals == (
        "EXISTS (SELECT 1 FROM jsonb_array_elements(CASE WHEN jsonb_typeof(h.attrs->'usage') = 'array' "
        "THEN h.attrs->'usage' END) i (item) WHERE jsonb_typeof(i.item) = 'object')"
    )
    latest_event = " ".join(rollups._TOTALS_ROWS.split("FROM (", 1)[1].split(") v", 1)[0].split())
    assert f"WHERE {carries_totals} ORDER BY h.session_id, coalesce(h.agent_id, ''), h.ts DESC" in latest_event
    # the stale-row delete compares with the day of the same event
    assert f"AND {carries_totals} ORDER BY h.ts DESC" in rollups._latest_totals_day("t.session_id", "t.agent_id")
    assert rollups._latest_totals_day("t.session_id", "t.agent_id") in rollups._SESSION_USAGE[1]


def test_a_transcript_request_is_written_only_on_its_own_day() -> None:
    # A day reads transcript requests up to 1 h past its edges to group and pair them. The matched and
    # the transcript-only rows are then kept only when the request's own UTC day is the key's day:
    # without the filter a request near midnight is written on both days and counted twice.
    sql = rollups._BUILD_REQUESTS
    assert "(tr.ts AT TIME ZONE 'UTC')::date AS t_day" in sql
    matched, transcript, _unmatched = (" ".join(b.split()) for b in sql.rsplit("\n)\n", 1)[1].split("UNION ALL"))
    assert "'matched'" in matched and matched.endswith("WHERE a.t_day = a.day")
    assert "'transcript'" in transcript
    assert "FROM t a WHERE a.t_day = a.day AND NOT EXISTS (SELECT 1 FROM p WHERE" in transcript


def test_the_fingerprint_compares_the_raw_model_and_the_token_counts() -> None:
    # Tier 2 pairs a transcript request with an OTel record that has no shared identifier. The OTel
    # model is compared with the transcript's raw model (the normalised one never equals it); a wrong
    # comparison pairs nothing, and the request is then written twice: as transcript and as service row.
    tier_2 = " ".join(rollups._BUILD_REQUESTS.split("\nc AS (", 1)[1].split("\n),", 1)[0].split())
    assert "AND b.model = a.model_raw AND" in tier_2
    assert "b.model = a.model " not in tier_2
    for otel, transcript in (
        ("b.input_tokens", "coalesce(a.input_tokens, 0)"),
        ("b.cache_read_tokens", "coalesce(a.cache_read_tokens, 0)"),
        ("b.cache_creation_tokens", "coalesce(a.cache_5m, 0) + coalesce(a.cache_1h, 0)"),
    ):
        assert f"coalesce({otel}, 0) = {transcript}" in tier_2, otel
    # The output is equal for every request, a partial one included: a partial request cannot take the exact
    # match of a final one; leftover partials go to tier 3.
    assert "AND coalesce(b.output_tokens, 0) = coalesce(a.output_tokens, 0) AND" in tier_2
    assert "CASE" not in tier_2 and "b.output_tokens, 0) >=" not in tier_2
    assert "a.partial OR" not in tier_2


def test_a_leftover_partial_request_is_paired_by_a_third_tier() -> None:
    # A partial transcript request (a placeholder output) that tiers 1 and 2 left unpaired takes the OTel
    # record of its model within 30 s on its UTC day whatever the input and cache totals, so the request is not written
    # twice (transcript row with the placeholder + service row with the full OTel tokens).
    sql = rollups._BUILD_REQUESTS
    assert rollups._MATCH_PARTIAL == "interval '30 seconds'"
    tier_3 = " ".join(sql.split("\nc3 AS (", 1)[1].split("\n),", 1)[0].split())
    assert f"b.ts >= a.ts - {rollups._MATCH_PARTIAL} AND b.ts <= a.ts + {rollups._MATCH_PARTIAL}" in tier_3
    # the same bounds, id rule and raw model as tier 2
    assert "a.ts >= a.lo AND a.ts < a.hi AND b.ts >= b.lo AND b.ts < b.hi" in tier_3
    assert "AND (a.request_id IS NULL OR b.request_id IS NULL) AND b.model = a.model_raw AND" in tier_3
    # partial with a positive output, the OTel output at least its own; no input or cache comparison
    assert (
        "AND a.partial AND coalesce(a.output_tokens, 0) > 0 AND coalesce(b.output_tokens, 0) >= a.output_tokens"
        in tier_3
    )
    # one UTC day, and the class filter: a main-thread request takes only a conversation record (never a
    # side call or a subagent's), a subagent's never the main thread's (an empty query_source passes both ways)
    assert "AND a.t_day = b.o_day" in tier_3
    assert (
        "AND CASE WHEN coalesce(a.agent_id, '') = '' "
        "THEN coalesce(b.query_source, '') IN ('', 'repl_main_thread', 'sdk') "
        "ELSE coalesce(b.query_source, '') = '' OR b.query_source LIKE 'agent:%' END"
    ) in tier_3
    # the ranking columns: totals equal, agent name equal; the walk orders by them before the gap
    assert "AS totals_equal" in tier_3 and "AS name_match" in tier_3
    assert "a.agent_type = b.agent_name" in tier_3 and "substring(b.query_source FROM '[^:]*$')" in tier_3
    assert "ORDER BY d.totals_equal DESC, d.name_match DESC, d.gap, d.oid" in " ".join(sql.split())
    assert "ORDER BY d.gap, d.oid" in " ".join(sql.split())  # tier 2 keeps the nearest
    # neither side may be in a pair of tier 1 or 2
    for side, key in (("x", "tid"), ("y", "oid")):
        assert (
            f"WHERE NOT EXISTS (SELECT 1 FROM p2 q WHERE q.day = {side}.day AND q.session_id = {side}.session_id "
            f"AND q.{key} = {side}.{key}) OFFSET 0" in tier_3
        )
    # one session's pairings (the reader's request routes and paired requests) cut both tiers by a hashed NOT IN,
    # linear over its requests
    for statement in (REQUEST_ROUTES, _PAIRED_REQUESTS):
        flat = " ".join(statement.split())
        for paired in ("t1", "p2"):
            for side, key in (("x", "tid"), ("y", "oid")):
                assert (
                    f"WHERE ({side}.day, {side}.session_id, {side}.{key}) "
                    f"NOT IN (SELECT day, session_id, {key} FROM {paired}) OFFSET 0"
                ) in flat
        assert "NOT EXISTS (SELECT 1 FROM t1 q" not in flat and "NOT EXISTS (SELECT 1 FROM p2 q" not in flat
    # one to one like tier 2, then the tier-3 pairs join `p`, which the matched/transcript/unmatched rows read
    assert "\nwalk3 (day, session_id, n, used, tid, oid) AS (" in sql
    assert "FROM d3 d WHERE d.day = q.day" in " ".join(sql.split())
    p2 = " ".join(sql.split("\np2 AS (", 1)[1].split("\n),", 1)[0].split())
    assert p2 == (
        "SELECT day, session_id, tid, oid FROM t1 UNION ALL SELECT day, session_id, tid, oid FROM d "
        "WHERE t_edges = 1 AND o_edges = 1 UNION ALL SELECT day, session_id, tid, oid FROM walk WHERE oid IS NOT NULL"
    )
    final = " ".join(sql.split("\np AS (", 1)[1].split("\n)", 1)[0].split())
    assert final == (
        "SELECT day, session_id, tid, oid FROM p2 UNION ALL SELECT day, session_id, tid, oid FROM d3 "
        "WHERE t_edges = 1 AND o_edges = 1 UNION ALL SELECT day, session_id, tid, oid FROM walk3 WHERE oid IS NOT NULL"
    )


def test_a_matched_partial_request_takes_the_larger_output() -> None:
    # A request without a stop_reason is a partial transcript snapshot: output is greatest(transcript, OTel).
    # A final request, and a transcript-only row (a lower bound), keep the transcript value.
    # An API-error row (is_api_error) has no stop_reason and no output, but it is never partial.
    assert (
        "(max(nullif(u.stop_reason, '')) IS NULL AND NOT coalesce(bool_or(u.is_api_error), false)) AS partial"
        in rollups._BUILD_REQUESTS
    )
    parts = rollups._BUILD_REQUESTS.split("-- A matched request takes", 1)[1].split("UNION ALL")
    matched, transcript = " ".join(parts[0].split()), " ".join(parts[1].split())
    assert "CASE WHEN a.partial THEN greatest(a.output_tokens, b.output_tokens) ELSE a.output_tokens END" in matched
    assert "greatest(a.output_tokens" not in transcript
    assert "a.input_tokens, a.output_tokens, a.cache_read_tokens" in transcript


def test_a_transcript_request_run_on_a_route_is_keyed_by_the_route() -> None:
    # The plugin stores LiteLLM's x-litellm-model-name as `model`: a matched or transcript-only request whose
    # model differs from model_raw, contains '/' and normalises to model_raw up to a trailing 8-digit date on either
    # side keys cost_daily by it, so it is priced at its own deployment; any other request keeps the OTel name
    # (matched) or model_raw (transcript-only).
    parts = rollups._BUILD_REQUESTS.split("-- A matched request takes", 1)[1].split("UNION ALL")
    matched, transcript = " ".join(parts[0].split()), " ".join(parts[1].split())

    def normalized(column: str) -> str:
        stripped = (
            f"regexp_replace(regexp_replace(regexp_replace(regexp_replace(regexp_replace(regexp_replace({column}, "
            "'(anthropic\\.claude-[a-z0-9.-]*?)-v1$', '\\1', 'i'), "
            "'^(bedrock/([a-z0-9-]+\\.)?anthropic\\.|vertex_ai/|anthropic/(anthropic\\.)?)', '', 'i'), "
            "'^(bedrock/)?(converse|invoke)/', '', 'i'), "
            "'^([a-z0-9-]+\\.)?anthropic\\.', '', 'i'), '(\\d{8})-v\\d+:\\d+$', '\\1'), "
            "'@(\\d{8})$', '-\\1')"
        )
        # the dotted version of a claude-* id is dashed last, after the steps above
        return (
            f"CASE WHEN {stripped} ~* '^claude-' "
            f"THEN regexp_replace({stripped}, '(?<=\\d)\\.(?=\\d)', '-', 'g') ELSE {stripped} END"
        )

    routed = (
        "CASE WHEN a.model <> a.model_raw AND strpos(a.model, '/') > 0"
        f" THEN regexp_replace({normalized('a.model')}, '-\\d{{8}}$', '')"
        f" = regexp_replace({normalized('a.model_raw')}, '-\\d{{8}}$', '') ELSE false END"
    )
    assert (
        f"'matched', coalesce(a.model, ''), CASE WHEN {routed} THEN a.model ELSE coalesce(b.model, '') END," in matched
    )
    assert (
        f"'transcript', coalesce(a.model, ''), CASE WHEN {routed} THEN a.model ELSE coalesce(a.model_raw, '') END,"
        in transcript
    )
    # session_dims.models, rebuilt from cost_daily, lists a model run on several routes once
    assert (
        "SELECT CASE WHEN regexp_replace(regexp_replace(regexp_replace(regexp_replace(regexp_replace(regexp_replace(c.model_name, "
        "'(anthropic\\.claude-[a-z0-9.-]*?)-v1$', '\\1', 'i'), "
        "'^(bedrock/([a-z0-9-]+\\.)?anthropic\\.|vertex_ai/|anthropic/(anthropic\\.)?)', '', 'i')"
        in rollups._COUNTER_JOINS
    )
    assert "GROUP BY c.model_name) x) AS models" not in " ".join(rollups._COUNTER_JOINS.split())
    # a summary's models and primary model are stored under the normalised name too; the fallback is unchanged
    counters = dict(rollups._COUNTERS_FROM_ROLLUPS)
    element = "(e.v #>> '{}')"
    assert counters["models"].startswith(
        "CASE WHEN sm.ts IS NOT NULL THEN CASE WHEN jsonb_typeof(sm.attrs->'models') = 'array' THEN coalesce(("
        "SELECT jsonb_agg(x.v ORDER BY x.pos) FROM (SELECT n.v, min(n.pos) AS pos FROM ("
        f"SELECT CASE WHEN jsonb_typeof(e.v) = 'string' THEN to_jsonb({normalized(element)}) ELSE e.v END"
    )
    assert counters["models"].endswith(" ELSE fb.models END")
    summary_primary = (
        "CASE WHEN jsonb_typeof(sm.attrs->'primary_model') = 'string' THEN nullif(sm.attrs->>'primary_model', '') END"
    )
    assert counters["primary_model"] == (
        f"CASE WHEN sm.ts IS NOT NULL THEN {normalized(summary_primary)} ELSE fb.models->>0 END"
    )


def test_a_request_group_naming_more_than_one_route_has_no_route() -> None:
    # A transcript request group's model is its one route (a name with '/') over a plain name; when its rows name
    # more than one route it has none and takes the largest plain name (NULL when no row is plain), so it is keyed
    # by the OTel name of its paired record, else by model_raw; with no route the largest name.
    from codemie.repository.cli_analytics.postgres import inline_skill_attribution
    from codemie.repository.cli_analytics.postgres.route_identity import group_model

    assert group_model("m") == (
        "CASE WHEN min(m) FILTER (WHERE strpos(m, '/') > 0) <> max(m) FILTER (WHERE strpos(m, '/') > 0)"
        " THEN max(m) FILTER (WHERE strpos(m, '/') = 0)"
        " ELSE coalesce(max(m) FILTER (WHERE strpos(m, '/') > 0), max(m)) END"
    )
    assert f"{group_model('u.model')} AS model" in rollups._BUILD_REQUESTS
    # the session detail lists a request by the same group model, through the pairing it shares with the dispatches
    assert f"{group_model('u.model')} AS model" in inline_skill_attribution._PAIRING


def _plugin_model(raw: str) -> str:
    """The affixes of rollups._MODEL_AFFIXES applied the way the SQL applies them."""
    name = raw.lower().strip()
    for affix in rollups._MODEL_AFFIXES:
        name = re.sub(affix, "", name)
    return name


def test_an_otel_request_without_a_transcript_pair_is_stored_under_the_normalised_model() -> None:
    # A matched or transcript-only request takes the plugin's normalised `model`. A service or OTel-only
    # request has only the OTel name, which carries the date suffix: written as it is, one model would
    # have two `model` values in session_usage and its totals would be split.
    for raw, model in (
        ("claude-haiku-4-5-20251001", "claude-haiku-4-5"),
        ("claude-sonnet-5", "claude-sonnet-5"),
        # each step runs once, in the plugin's order: the date goes before the version, so this one keeps it
        ("us.anthropic.claude-opus-5-5-20260101-v1:0", "claude-opus-5-5-20260101"),
        ("vertex/claude-opus-5-5@20260101", "claude-opus-5-5"),
        ("anthropic.claude-sonnet-4-6@1", "claude-sonnet-4-6"),
        (" Claude-Opus-5-5_20260101 ", "claude-opus-5-5"),
    ):
        assert _plugin_model(raw) == model, raw
    normalised = rollups._normalised_model("b.model")
    assert normalised.startswith("regexp_replace(" * len(rollups._MODEL_AFFIXES))
    assert "regexp_replace(lower(b.model), '^[[:space:]]+|[[:space:]]+$', '', 'g')" in normalised
    assert [normalised.index(f"'{affix}'") for affix in rollups._MODEL_AFFIXES] == sorted(
        normalised.index(f"'{affix}'") for affix in rollups._MODEL_AFFIXES
    )
    # `model` is normalised, `model_name` (the cost_daily key) keeps the OTel name
    unmatched = rollups._BUILD_REQUESTS.rsplit("UNION ALL", 1)[1]
    assert f"coalesce({normalised}, ''), coalesce(b.model, '')," in unmatched
    assert rollups._BUILD_REQUESTS.count(normalised) == 1


def test_the_summary_time_and_commands_are_stored_only_from_a_summary() -> None:
    # The reader counts a session's slash commands from session_dims.commands when summary_ts is set
    # and from its OTel records otherwise. Both columns therefore come from a summary alone, and a
    # stored summary is replaced only by one that is not older.
    values = dict(rollups._COUNTER_VALUES)
    assert values["summary_ts"] == "sm.ts"
    assert values["commands"] == (
        "CASE WHEN sm.ts IS NOT NULL THEN CASE WHEN jsonb_typeof(sm.attrs->'commands') = 'array' "
        "THEN sm.attrs->'commands' END ELSE NULL::jsonb END"
    )
    wins, fallback = rollups._SUMMARY_WINS, rollups._FALLBACK_RUNS
    assert "EXCLUDED.summary_ts >= sd.summary_ts" in wins
    summary_ts = (
        f"summary_ts = CASE WHEN {wins} THEN coalesce(EXCLUDED.summary_ts, sd.summary_ts) "
        f"WHEN {fallback} THEN sd.summary_ts ELSE sd.summary_ts END"
    )
    commands = (
        f"commands = CASE WHEN {wins} OR {fallback} THEN coalesce(EXCLUDED.commands, sd.commands) ELSE sd.commands END"
    )
    assert rollups._counter_set("summary_ts") == summary_ts
    assert rollups._counter_set("commands") == commands
    upsert = rollups._SESSION_DIMS
    assert upsert in RECOMPUTE
    columns = [c.strip() for c in upsert.split("(", 1)[1].split(")", 1)[0].split(",")]
    assert {"summary_ts", "commands"} <= set(columns)
    assert summary_ts in upsert and commands in upsert


def test_a_partial_summary_never_inherits_a_fallback_tool_counter() -> None:
    # A fallback tool count includes subagents; a harvester adds the subagent counts to a summary's,
    # so a summary that omits the field must not keep the fallback value. Contract check only: no
    # PostgreSQL here, so the row-level outcomes are unverified.
    wins, fallback, purged = rollups._SUMMARY_WINS, rollups._FALLBACK_RUNS, rollups._PURGED_TAIL
    kept = "CASE WHEN (sd.attrs->>'tool_counters' = 'summary_only') THEN sd.{c} END"
    for column in ("tool_calls", "tool_errors", "tools"):
        on_summary = f"coalesce(EXCLUDED.{column}, {kept.format(c=column)})"  # present wins, NULL keeps proven only
        old = f"coalesce(EXCLUDED.{column}, sd.{column})"
        tail = fallback if column == "tool_calls" else f"({fallback} AND NOT {purged})"
        expected = f"{column} = CASE WHEN {wins} THEN {on_summary} WHEN {tail} THEN {old} ELSE sd.{column} END"
        assert rollups._counter_set(column) == expected  # fallback branch and older summary unchanged
    # other counters keep the plain coalesce on a summary win
    assert rollups._counter_set("turns") == (
        f"turns = CASE WHEN {wins} OR {fallback} THEN coalesce(EXCLUDED.turns, sd.turns) ELSE sd.turns END"
    )
    assert rollups._counter_set("tool_results") == (
        f"tool_results = CASE WHEN {wins} OR ({fallback} AND NOT {purged}) "
        "THEN coalesce(EXCLUDED.tool_results, sd.tool_results) ELSE sd.tool_results END"
    )
    # the marker is written with a summary win, never from a client attrs key, and signals the rule
    assert "'tool_counters', 'summary_only'" in rollups._session_dims_set("attrs")
    assert "tool_counters" in rollups._NOT_ATTRS
    # a first INSERT with a summary gets the marker too (its values are summary or NULL), none without one
    insert_attrs = dict(rollups._SESSION_DIMS_VALUES)["attrs"]
    assert "'tool_counters', CASE WHEN sm.ts IS NOT NULL THEN 'summary_only' END" in insert_attrs
    # the update copies no marker from EXCLUDED.attrs: only a winning summary sets it, an older one cannot
    update_attrs = rollups._session_dims_set("attrs")
    assert "- 'counters_source' - 'tool_counters'" in update_attrs
    assert update_attrs.index("- 'tool_counters'") < update_attrs.index(f"CASE WHEN {wins} THEN jsonb_build_object")


def test_a_client_number_is_cast_only_with_a_bounded_fraction() -> None:
    # The text of a client number is cast to numeric, which holds at most 16,383 digits after the point:
    # a longer fraction would raise on the cast (class 22) and the key would be dropped with its rollups.
    assert rollups._MAX_FRACTION_DIGITS == 30
    number = "'^[0-9]{1,9}([.][0-9]{1,30})?$'"
    assert rollups._whole_number("v", 9) == f"CASE WHEN v ~ {number} THEN trunc(v::numeric)::bigint END"
    # 10^9 has ten digits: a duration of at most nine is read
    assert rollups._attr_ms("l", "duration_ms") == rollups._whole_number("(l.attrs->>'duration_ms')", 9)
    assert rollups._json_count("sm.attrs", "turns", 9) == rollups._whole_number("(sm.attrs->>'turns')", 9)
    # and no statement of the recompute matches an open-ended fraction before such a cast
    assert [st for st in (*RECOMPUTE, rollups._BUILD_REQUESTS) if "[0-9]+)?$" in st] == []
    assert [st for st in (*RECOMPUTE, rollups._BUILD_REQUESTS) if number in st] != []


def test_a_computed_subagent_duration_is_never_negative() -> None:
    # Without a duration in the usage event it is ended_at - started_at, and the two come from
    # different client-dated events (a start, a stop, a request). An end before the start gives NULL,
    # which keeps a stored value, not a negative number.
    duration = dict(rollups._SUBAGENT_VALUES)["duration_ms"]
    computed = rollups._ms_between("tm.ended_at", "tm.started_at")
    assert duration.endswith(f", CASE WHEN tm.ended_at >= tm.started_at THEN {computed} END)")
    assert duration.count(computed) == 1  # the difference is taken only inside the guard
    assert duration in rollups._SUBAGENT_INVOCATIONS


def test_agent_and_skill_counts_need_run_evidence_in_tool_facts_and_invocation_rollups() -> None:
    # A Claude Code TOOL span of an Agent or Skill call with no execution span and no agent.tool.end/.error of that
    # tool with the same tool_use_id is a denied call: it must not add to tool_facts_daily or invocations_hourly.
    tool_facts = " ".join(" ".join(s.split()) for s in RECOMPUTE if "INSERT INTO tool_facts_daily" in s)
    assert f"count(*) FILTER (WHERE s.subagent_type <> '' AND {executed_agent_call_span('s')})" in tool_facts
    assert f"count(*) FILTER (WHERE s.skill_name <> '' AND {executed_tool_span('s', 'Skill')})" in tool_facts
    invocations = " ".join(" ".join(s.split()) for s in RECOMPUTE if "INSERT INTO invocations_hourly" in s)
    assert f"AND t.subagent_type <> '' AND {executed_agent_call_span('t')}" in invocations
    assert f"AND t.skill_name <> '' AND {executed_tool_span('t', 'Skill')}" in invocations
    # both pieces of evidence are looked for from 1 hour before the call to 1 day after it, the end of that tool only,
    # and only a Claude Code span is gated
    gate = executed_tool_span("s", "Skill")
    assert gate.startswith("(NOT starts_with(s.span_name, 'claude_code.') OR ")
    assert "AND x.ts >= s.ts - interval '1 hour' AND x.ts < s.ts + interval '1 day')" in gate
    assert "AND s_r.tool_name = 'Skill' AND s_r.tool_use_id = s.tool_use_id" in gate
    assert "AND s_r.ts >= s.ts - interval '1 hour' AND s_r.ts < s.ts + interval '1 day'))" in gate


def test_kind_4_rollup_excludes_builtin_commands() -> None:
    """Verify that the kind-4 INSERT statement excludes built-in command names.

    The rollup statement includes the exclusion predicate using _text_array(BUILTIN_COMMAND_NAMES),
    which expands at import time to the static SQL array literal ARRAY['model', 'exit', 'quit'].
    """
    from codemie.repository.cli_analytics.vocabulary import BUILTIN_COMMAND_NAMES

    # The RECOMPUTE statement contains the kind-4 SQL with the exclusion predicate
    recompute_sql = "\n".join(RECOMPUTE)

    # Verify the exclusion predicate is present for built-in commands
    # The predicate uses _text_array which expands to ARRAY[...] literal at import time
    expected_array = rollups._text_array(BUILTIN_COMMAND_NAMES)
    predicate = f"l.command_name <> ALL({expected_array})"

    assert (
        predicate in recompute_sql
    ), f"Kind-4 INSERT WHERE clause must exclude built-in commands with predicate: {predicate}"

    # Also verify it's in the right location (the kind=4 branch for log_events)
    invocations_sql = next(s for s in RECOMPUTE if s.lstrip().startswith("INSERT INTO invocations_hourly"))
    (kind_4_section,) = [
        section for section in invocations_sql.split("UNION ALL") if "k.session_id, 4, l.command_name," in section
    ]
    assert predicate in kind_4_section, "Predicate must be in the kind-4 log_events section"

    # Verify the exact built-in names are in the expansion
    assert "'model'" in expected_array
    assert "'exit'" in expected_array
    assert "'quit'" in expected_array
    assert "'compact'" not in expected_array  # compact is a real command, not built-in


def test_a_computed_session_duration_is_never_negative() -> None:
    # Same guard as the subagent duration_ms above, applied to the session-level duration_ms this
    # fix introduced: ended_at (a provisional summary combined with later raw activity) could
    # otherwise precede activity_started_at on clock skew, giving a negative number instead of NULL
    # (EPMCDME-15584 MR !4532 review, CR-001).
    computed = rollups._ms_between(rollups._ENDED_AT, rollups._ACTIVITY_STARTED_AT)
    assert (
        f"CASE WHEN ({rollups._ENDED_AT}) >= ({rollups._ACTIVITY_STARTED_AT}) THEN {computed} END"
    ) == rollups._DURATION_MS
    assert dict(rollups._COUNTER_VALUES)["duration_ms"] == rollups._DURATION_MS


def test_a_malformed_is_final_value_defaults_to_final_instead_of_raising() -> None:
    # ::boolean only accepts a fixed set of literal spellings; _booleans() normalizes a canonical
    # "true"/"false" string into a real jsonb boolean but leaves anything else (a different
    # representation, a malformed attrs blob) untouched, so a bare cast on that raw text would raise
    # and fail the whole session's recompute. Guard the cast itself (EPMCDME-15584 MR !4532 review,
    # CR-002): anything that isn't literally "true"/"false" after lower() defaults to final (true),
    # the same safety choice already made for an absent is_final.
    assert (
        f"CASE WHEN {rollups._IS_FINAL_TEXT} IN ('true', 'false') THEN {rollups._IS_FINAL_TEXT}::boolean ELSE true END"
    ) == rollups._IS_FINAL_SUMMARY
    assert "::boolean" not in rollups._IS_FINAL_TEXT  # the cast only ever happens inside the guard


def test_session_title_is_a_latest_value_text_field_kept_out_of_attrs() -> None:
    assert "session_title" in rollups._COMMON_TEXT
    assert "session_title" in rollups._VALUE_KEYS
    assert "session_title" in rollups._NOT_ATTRS


def test_session_title_is_trimmed_cut_to_200_characters_and_empty_is_null() -> None:
    values = dict(rollups._SESSION_DIMS_VALUES)
    assert values["session_title"] == "left(nullif(btrim(lv.v->>'session_title', E' \\t\\r\\n\\u00a0'), ''), 200)"
    assert sum(1 for column, _ in rollups._SESSION_DIMS_VALUES if column == "session_title") == 1


def test_a_blank_session_title_never_becomes_the_latest_value() -> None:
    assert "e.key IN ('session_title', 'platform')" in rollups._LATEST_VALUES
    assert "btrim(e.value #>> '{}', E' \\t\\r\\n\\u00a0') = ''" in rollups._LATEST_VALUES


@pytest.mark.asyncio
async def test_a_failing_day_mark_does_not_fail_the_batch_and_its_sessions_are_marked_with_the_next():
    class Refusing(QueueConnection):
        refuse = True

        async def execute(self, sql, *args, timeout=None):
            if sql == dirty.TOUCH_USER_ROLLUP_DAYS and self.refuse:
                raise RuntimeError("lock not available")
            return await super().execute(sql, *args, timeout=timeout)

    conn = Refusing(queued=2, batch_size=100)
    refresher = RollupRefresher(Engine(conn), batch_size=100)  # type: ignore[arg-type]

    with patch.object(rollups.logger, "warning") as warning:
        assert await refresher.refresh_batch(conn) == 2  # type: ignore[arg-type]

    assert conn.executed[-3:] == [rollups._LOCK_CLAIMED_KEYS, rollups._RELEASE_KEYS, rollups._RESTAMP_KEYS]
    assert "user rollup days not marked" in warning.call_args.args[0]

    conn.refuse, conn.queued = False, 1  # the next batch holds s0 again; s1 is carried over from the failed mark
    assert await refresher.refresh_batch(conn) == 1  # type: ignore[arg-type]
    marks = [args[0] for sql, args in zip(conn.executed, conn.executed_args) if sql == dirty.TOUCH_USER_ROLLUP_DAYS]
    assert marks == [["s0", "s1"]]
    assert refresher._untouched == set()


def _dims_statement() -> str:
    return next(s for s in RECOMPUTE if "INSERT INTO session_dims AS sd" in s and "last_event_at" in s)


def test_a_session_starts_at_its_first_start_hook_but_ends_at_its_last_real_activity_hook():
    # A lifecycle hook stamped by a reopen (session start/end, notification) must not move the end of the session,
    # and a session end must not start it: a lone end of a session that never ran (Copilot Chat's expired pre-warmed
    # session) is not the start of the chat that reuses the id minutes later.
    sql = _dims_statement()
    dims = rollups._text_array(DIMENSION_HOOK_TYPES)
    start = rollups._text_array(START_HOOK_TYPES)
    activity = rollups._text_array(ACTIVITY_HOOK_TYPES)
    assert "agent.session.end" not in START_HOOK_TYPES and len(START_HOOK_TYPES) == len(DIMENSION_HOOK_TYPES) - 1
    assert f"min(h.ts) FILTER (WHERE h.event_type = ANY({start}))" in sql
    assert f"min(h.ts) FILTER (WHERE h.event_type = ANY({dims}))" not in sql
    assert f"max(h.ts) FILTER (WHERE h.event_type = ANY({activity}))" in sql
    assert f"max(h.ts) FILTER (WHERE h.event_type = ANY({dims}))" not in sql
    assert "last_event_at = GREATEST(sd.last_event_at, EXCLUDED.last_event_at)" in sql


def test_the_fallback_range_starts_at_any_record_and_ends_at_real_activity_only():
    # The start side counts every raw record (an api_request may precede the first hook); the end side leaves out
    # lifecycle hooks, Claude Code's own startup records and the built-in commands a reopen types (`/exit`).
    raw = rollups._RAW_RANGE
    for alias, table in (
        ("h", "hook_events"),
        ("u", "usage_requests"),
        ("l", "log_events"),
        ("s", "spans"),
        ("m", "metric_points"),
    ):
        # a session end is not a start: the hook source leaves it out of its start side
        end = " AND h.event_type <> 'agent.session.end'" if table == "hook_events" else ""
        assert (
            f"(SELECT min({alias}.ts) FROM {table} {alias} WHERE {alias}.session_id = k.session_id{end}) AS lo" in raw
        )
    activity = rollups._text_array(ACTIVITY_HOOK_TYPES)
    assert f"FROM hook_events h WHERE h.session_id = k.session_id AND h.event_type = ANY({activity})) AS hi" in raw
    assert "FROM usage_requests u WHERE u.session_id = k.session_id) AS hi" in raw
    commands = rollups._text_array(BUILTIN_COMMAND_NAMES)
    log_end = f"FROM log_events l WHERE l.session_id = k.session_id{real_work_filter('log_events', 'l')}) AS hi"
    assert log_end in raw
    assert f"AND l.event_kind <> {int(EventKind.OTHER)} AND coalesce(l.command_name, '') <> ALL({commands})" in log_end
    span_end = f"FROM spans s WHERE s.session_id = k.session_id{real_work_filter('spans', 's')}) AS hi"
    assert span_end in raw
    assert f"AND s.span_kind <> {int(SpanKind.OTHER)}" in span_end
    # Only lines of code count at the end, and only a nonzero delta (an active_time point is sent while a reopen is
    # typed into; a zero-value point only says "lines are known", EPMCDME-16496 AC4).
    metrics = rollups._text_array(LINES_METRICS)
    metric_end = (
        f"FROM metric_points m WHERE m.session_id = k.session_id{real_work_filter('metric_points', 'm')}) AS hi"
    )
    assert metric_end in raw
    assert f"AND m.metric_name = ANY({metrics}) AND m.value <> 0" in metric_end


def test_a_start_stored_from_a_lone_session_end_is_replaced_by_the_first_start_hook():
    sql = _dims_statement()

    assert "started_at = " + rollups._MERGED_START in sql
    assert "WHEN EXCLUDED.started_at IS NULL THEN sd.started_at" in rollups._MERGED_START
    assert "ELSE LEAST(sd.started_at, EXCLUDED.started_at) END" in rollups._MERGED_START
    # only when the stored instant is that of an end hook and of no start hook of the session
    assert "e.event_type = 'agent.session.end'" in rollups._STORED_START_IS_A_LONE_END
    assert f"e.event_type = ANY({rollups._text_array(START_HOOK_TYPES)})" in rollups._STORED_START_IS_A_LONE_END


# --- price_meta: the latest valid meta of a session, kept in its own column (the cost columns stay empty) ---


def _insert_columns(statement: str) -> list[str]:
    return [c.strip() for c in statement.split("(", 1)[1].split(")", 1)[0].split(",")]


def test_price_meta_is_a_session_dims_column_kept_out_of_attrs() -> None:
    assert "price_meta" in rollups._SESSION_DIMS_COLUMNS
    assert "price_meta" in rollups._NOT_ATTRS
    assert "price_meta" in rollups._VALUE_KEYS
    assert f"lv.v - {rollups._text_array(rollups._VALUE_KEYS)}" in dict(rollups._SESSION_DIMS_VALUES)["attrs"]
    assert "'price_meta'" in rollups._text_array(rollups._VALUE_KEYS)


def test_price_meta_is_written_once_in_the_insert_and_the_conflict_set_in_the_same_position() -> None:
    upsert = rollups._SESSION_DIMS
    columns = _insert_columns(upsert)
    assert columns.count("price_meta") == 1
    assert dict(rollups._SESSION_DIMS_VALUES)["price_meta"] == "lv.v->'price_meta'"
    conflict = upsert.split("ON CONFLICT", 1)[1]
    assert conflict.count("price_meta =") == 1
    set_columns = [c for c in columns if f"\n{c} =" in conflict or f" {c} =" in conflict]
    assert set_columns.index("price_meta") == [c for c in set_columns if c in columns].index("price_meta")
    assert "price_meta = coalesce(EXCLUDED.price_meta, sd.price_meta)" in conflict


def test_price_meta_merges_by_the_default_branch_with_no_special_case() -> None:
    assert rollups._session_dims_set("price_meta") == "price_meta = coalesce(EXCLUDED.price_meta, sd.price_meta)"
    assert rollups._session_dims_set("price_meta") == rollups._session_dims_set("git_commits").replace(
        "git_commits", "price_meta"
    )


def test_the_latest_price_meta_ranks_summary_and_usage_rows_together_and_needs_an_object() -> None:
    branch = re.search(r"\(e\.key = 'price_meta'.*?\)\)\n", rollups._LATEST_FIELD, re.S)
    assert branch, "no price_meta branch in _LATEST_FIELD"
    text = " ".join(branch.group(0).split())
    assert "jsonb_typeof(e.value) = 'object'" in text
    assert rollups._text_array(("agent.session.summary", "agent.usage.request")) in text
    assert "ORDER BY e.key, r.ts DESC, r.ingest_seq DESC NULLS LAST" in rollups._LATEST_VALUES
    assert "UNION ALL" in rollups._LATEST_VALUES and "u.attrs FROM usage_requests" in rollups._LATEST_VALUES


COST_COLUMN_NAMES = ("priced_cost_usd", "price_status")


def test_only_the_session_usage_rebuild_writes_the_day_cost_columns() -> None:
    insert = rollups._SESSION_USAGE[3]
    assert insert.lstrip().startswith("INSERT INTO session_usage ")
    for name in COST_COLUMN_NAMES:
        assert name in insert
    for statement in RECOMPUTE:
        if statement.lstrip().startswith(("INSERT INTO _cli_session_usage_old", "INSERT INTO session_usage ")):
            continue
        for name in COST_COLUMN_NAMES:
            assert name not in statement, (name, statement[:80])


def test_the_sort_keys_statement_writes_the_model_group_cost_columns_only_in_the_upsert() -> None:
    from codemie.repository.cli_analytics.postgres.session_sort_keys import SORT_KEYS_SQL

    mg_upsert = SORT_KEYS_SQL.split("mg_upsert AS (", 1)[1].split("mg_delete AS (", 1)[0]
    mg_delete = SORT_KEYS_SQL.split("mg_delete AS (", 1)[1]
    assert "INSERT INTO session_model_groups" in mg_upsert and "IS DISTINCT FROM" in mg_upsert
    for name in COST_COLUMN_NAMES:
        assert name in mg_upsert
        assert name not in mg_delete
    assert "price_meta" not in mg_delete  # only the priced upsert and the cost key read the session's meta


# ── The price meta re-price sweep's failure paths (EPMCDME-17196, B4: meta_reprice) ─────────────────────────────────


def _rates_for(names: list[str]) -> dict[str, object]:
    return {}


def _refresher_with_rates(conn: QueueConnection, version: str = "v1") -> RollupRefresher:
    refresher = RollupRefresher(Engine(conn), batch_size=100)  # type: ignore[arg-type]
    refresher.set_rates(lambda: version, _rates_for)  # type: ignore[arg-type]
    return refresher


@pytest.mark.asyncio
async def test_an_error_out_of_the_sweep_never_fails_the_refresh_and_is_logged() -> None:
    conn = QueueConnection(queued=0, batch_size=100)
    refresher = _refresher_with_rates(conn)

    async def batch(_conn) -> int:
        refresher._drained = True
        return 7

    with (
        patch.object(refresher, "refresh_batch", side_effect=batch),
        patch.object(meta_reprice, "auto_enable_price_meta", side_effect=RuntimeError("connection lost")),
        patch.object(meta_reprice.logger, "warning") as warning,
    ):
        assert await refresher.refresh(conn) == 7  # type: ignore[arg-type]

    (call,) = warning.call_args_list
    assert "price meta re-price sweep stopped: RuntimeError: connection lost" in call.args[0]


@pytest.mark.asyncio
async def test_under_an_empty_catalog_the_price_meta_switch_is_not_turned_on() -> None:
    conn = QueueConnection(queued=0, batch_size=100)
    refresher = _refresher_with_rates(conn, version=EMPTY_RATES_VERSION)
    auto_enable = AsyncMock(return_value=True)

    with patch.object(meta_reprice, "auto_enable_price_meta", auto_enable):
        assert await refresher.refresh(conn) == 0  # type: ignore[arg-type]

    auto_enable.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failed_day_mark_keeps_the_repriced_sessions_for_the_next_run() -> None:
    conn = QueueConnection(queued=0, batch_size=100)
    sweep = meta_reprice.MetaRepriceSweep()
    touch = AsyncMock(side_effect=[RuntimeError("lock not available"), None])

    with patch.object(meta_reprice, "touch_user_rollup_days", touch):
        await sweep._touch_repriced(conn, ["s2", "s1"])  # type: ignore[arg-type]
        assert sweep.untouched == {"s1", "s2"}
        with (
            patch.object(meta_reprice, "price_meta_enabled", AsyncMock(return_value=True)),
            patch.object(meta_reprice, "select_meta_batch", AsyncMock(return_value=[])),
        ):
            await sweep.run(conn, _rates_for, "v1", budget_s=30.0, batch_size=50)  # type: ignore[arg-type]

    assert touch.await_args_list[1].args[1] == ["s1", "s2"]  # the next run's mark carries them
    assert sweep.untouched == set()


@pytest.mark.asyncio
async def test_a_unit_that_raises_still_marks_the_days_of_the_units_committed_before_it() -> None:
    conn = QueueConnection(queued=0, batch_size=100)
    sweep = meta_reprice.MetaRepriceSweep()
    batches = [
        [price_meta_switch.MetaCandidate("a1", "k", None, True)],
        [price_meta_switch.MetaCandidate("b1", "k", None, True)],
    ]

    async def reprice(_self, _conn, _rates, batch, _enabled, _version, _deadline, done) -> None:
        if batch[0].session_id == "b1":
            raise TimeoutError("client timeout")  # not transient: escapes the unit
        done.stamped += 1
        done.touched += [c.session_id for c in batch]

    touch = AsyncMock()
    with (
        patch.object(meta_reprice, "price_meta_enabled", AsyncMock(return_value=True)),
        patch.object(meta_reprice, "select_meta_batch", AsyncMock(side_effect=batches)),
        patch.object(meta_reprice.MetaRepriceSweep, "_reprice_isolating", reprice),
        patch.object(meta_reprice, "touch_user_rollup_days", touch),
        pytest.raises(TimeoutError),
    ):
        await sweep.run(conn, _rates_for, "v1", budget_s=30.0, batch_size=1)  # type: ignore[arg-type]

    touch.assert_awaited_once()
    assert touch.await_args.args[1] == ["a1"]  # a1 left the queue when its unit committed


class _StartDays(QueueConnection):
    """A connection that answers the start-day reads from `days` (the session rows as the rewrite left them)."""

    def __init__(
        self, days: dict[str, date | None], *, refuse: bool = False, after: dict[str, date | None] | None = None
    ) -> None:
        super().__init__(queued=0, batch_size=100)
        self.days, self.refuse, self.after = days, refuse, after
        self.order: list[str] = []  # the start-day read and every statement executed, in order
        self.reads = 0

    async def fetch(self, sql, limit, timeout=None):
        if sql == rollups._START_DAYS:
            self.timeouts[sql] = timeout
            self.order.append("start_days")
            # `after`: the rows as the rewrite left them, for every read after the first (the read before it)
            rows = self.days if self.reads == 0 or self.after is None else self.after
            self.reads += 1
            return [{"session_id": s, "day": d} for s, d in rows.items() if s in limit]
        return await super().fetch(sql, limit, timeout)

    async def execute(self, sql, *args, timeout=None):
        self.order.append(sql)
        if sql == dirty.TOUCH_USER_ROLLUP_DAYS and self.refuse:
            raise RuntimeError("lock not available")
        return await super().execute(sql, *args, timeout=timeout)


def _keys(*sessions: str, day: date = date(2026, 9, 1)) -> list[dict[str, object]]:
    return [{"day": day, "session_id": s, "kinds": 15, "version": 1} for s in sessions]


def _extra_days_marked(conn: QueueConnection) -> list[list[date]]:
    return [args[1] for sql, args in zip(conn.executed, conn.executed_args) if sql == dirty.TOUCH_USER_ROLLUP_DAYS]


@pytest.mark.asyncio
async def test_the_marks_of_a_batch_that_rolls_back_stay_owed_until_a_batch_commits():
    conn = _StartDays({"s0": None}, after={})  # s0 had a row with no start, and the rewrite removed it
    refresher = RollupRefresher(Engine(conn), batch_size=100)  # type: ignore[arg-type]
    refresher._untouched, refresher._untouched_days = {"s9"}, {date(2026, 8, 20)}  # kept by an earlier failed mark
    execute = conn.execute

    async def failing_restamp(sql, *args, timeout=None):
        if sql == rollups._RESTAMP_KEYS:
            raise RuntimeError("the batch rolls back")
        return await execute(sql, *args, timeout=timeout)

    conn.execute = failing_restamp  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        await refresher._recompute(conn, _keys("s0"))  # type: ignore[arg-type]

    # the mark ran, inside the transaction that rolled back: the owed day and the key day of s0 (its row is gone)
    assert _extra_days_marked(conn) == [[date(2026, 8, 20), date(2026, 9, 1)]]
    assert refresher._untouched == {"s9"} and refresher._untouched_days == {date(2026, 8, 20)}  # and is still owed

    conn.execute = execute  # type: ignore[method-assign]
    await refresher._recompute(conn, _keys("s0"))  # type: ignore[arg-type]

    assert refresher._untouched == set() and refresher._untouched_days == set()  # the commit settles it


@pytest.mark.asyncio
async def test_a_failed_read_of_the_previous_start_days_does_not_fail_the_recompute():
    conn = _StartDays({})
    refresher = RollupRefresher(Engine(conn), batch_size=100)  # type: ignore[arg-type]

    async def failing(_conn, _ids, statement_timeout=None):
        raise TimeoutError("statement timeout")

    with patch.object(rollups, "_start_days", failing), patch.object(rollups.logger, "warning") as warning:
        await refresher._recompute(conn, _keys("s0"))  # type: ignore[arg-type]

    assert "not read" in warning.call_args_list[0].args[0]
    # the key day of the session is kept and marked, as the day it may have left is unknown
    assert _extra_days_marked(conn) == [[date(2026, 9, 1)]]
    assert conn.executed[-3:] == [rollups._LOCK_CLAIMED_KEYS, rollups._RELEASE_KEYS, rollups._RESTAMP_KEYS]


_PACKAGE_SRC = Path(rollups.__file__).parents[3]  # src/codemie: no module of the application writes it either


def test_only_the_recompute_writes_started_at_of_session_dims():
    # The recompute reads the previous start day without a row lock: that is only sound while nothing else moves a
    # session's `started_at` (it runs under the `rollup-refresher` advisory lock). Pin the rule on the SQL objects of the
    # ingest binding and on every module of the application: no other statement sets it.
    from codemie.repository.cli_analytics.postgres import session_binding

    assert "started_at" not in session_binding._BINDING_COLUMNS
    for statement in (session_binding._BIND_SQL, session_binding._TOUCH_BOUND_SQL):
        assert "started_at" not in statement
    setter = re.compile(r"UPDATE\s+session_dims\b[^;]{0,600}?\bSET\b[^;]{0,600}?\bstarted_at\s*=", re.S | re.I)
    insert = re.compile(r"INSERT\s+INTO\s+session_dims\b[^;]{0,300}?\bstarted_at\b", re.S | re.I)
    own = {rollups.__file__}
    writers = [
        str(path.relative_to(_PACKAGE_SRC))
        for path in sorted(_PACKAGE_SRC.rglob("*.py"))
        if str(path) not in own
        and "migrations" not in path.parts  # a revision rewrites history once, before the recompute runs on it
        and (setter.search(text := path.read_text(encoding="utf-8")) or insert.search(text))
    ]
    assert (
        not writers
    ), f"{writers} write session_dims.started_at: the recompute's no-lock read of it is no longer sound"
    # rollups.py itself, as it runs: of its SQL constants, only statements `_recompute` runs (`RECOMPUTE`) may set it.
    statements = [
        (name, sql)
        for name, value in vars(rollups).items()
        for sql in (value if isinstance(value, list | tuple) else [value])
        if isinstance(sql, str)
    ]
    own_writers = [name for name, sql in statements if setter.search(sql) or insert.search(sql)]
    assert own_writers, "rollups.py writes started_at nowhere: the pattern no longer matches the recompute's upsert"
    stray = [
        name for name, sql in statements if (setter.search(sql) or insert.search(sql)) and sql not in rollups.RECOMPUTE
    ]
    assert not stray, f"rollups.py {stray} write session_dims.started_at outside the recompute's statements"


@pytest.mark.asyncio
async def test_a_deleted_session_with_keys_on_several_days_marks_every_one_of_them():
    conn = _StartDays({})  # the rewrite left the session out of `session_dims`
    refresher = RollupRefresher(Engine(conn), batch_size=100)  # type: ignore[arg-type]
    keys = [*_keys("s0", day=date(2026, 9, 1)), *_keys("s0", day=date(2026, 9, 3))]

    await refresher._touch_user_rollup_days(conn, keys, 5.0, {"s0": None})  # type: ignore[arg-type]

    assert _extra_days_marked(conn) == [[date(2026, 9, 1), date(2026, 9, 3)]]
    # the mark runs under the refresh's raised statement_timeout: it takes the budget, not the pool's command timeout
    assert conn.timeouts[dirty.TOUCH_USER_ROLLUP_DAYS] == 5.0


@pytest.mark.asyncio
async def test_a_session_whose_row_is_gone_marks_its_previous_start_day_or_else_the_key_day():
    conn = _StartDays({})  # the rewrite left neither session in `session_dims`
    refresher = RollupRefresher(Engine(conn), batch_size=100)  # type: ignore[arg-type]

    await refresher._touch_user_rollup_days(  # type: ignore[arg-type]
        conn, _keys("s0", "s1"), 5.0, {"s0": date(2026, 8, 30), "s1": None}
    )

    assert _extra_days_marked(conn) == [[date(2026, 8, 30), date(2026, 9, 1)]]  # s0's own day, s1's key day


@pytest.mark.asyncio
async def test_a_session_that_keeps_its_start_day_or_had_none_marks_no_extra_day():
    conn = _StartDays({"s0": date(2026, 8, 30), "s1": date(2026, 9, 2)})
    refresher = RollupRefresher(Engine(conn), batch_size=100)  # type: ignore[arg-type]

    await refresher._touch_user_rollup_days(  # type: ignore[arg-type]
        conn, _keys("s0", "s1"), 5.0, {"s0": date(2026, 8, 30), "s1": None}
    )

    assert _extra_days_marked(conn) == [[]]


@pytest.mark.asyncio
async def test_a_recompute_that_moves_a_session_s_start_marks_the_day_it_left():
    # The success path: the row is still there, with another start day than before the rewrite.
    conn = _StartDays({"s0": date(2026, 8, 30)}, after={"s0": date(2026, 9, 2)})
    refresher = RollupRefresher(Engine(conn), batch_size=100)  # type: ignore[arg-type]

    await refresher._recompute(conn, _keys("s0"))  # type: ignore[arg-type]

    assert _extra_days_marked(conn) == [[date(2026, 8, 30)]]


@pytest.mark.asyncio
async def test_a_session_that_never_had_a_row_marks_no_key_day():
    # Session attributes only: no `session_dims` row before the rewrite or after it. It had no start day to leave.
    conn = _StartDays({})
    refresher = RollupRefresher(Engine(conn), batch_size=100)  # type: ignore[arg-type]

    await refresher._recompute(conn, _keys("s0"))  # type: ignore[arg-type]

    assert _extra_days_marked(conn) == [[]]


@pytest.mark.asyncio
async def test_the_start_day_reads_pass_the_refresh_timeout_to_the_statement():
    conn = _StartDays({"s0": date(2026, 9, 2)})
    refresher = RollupRefresher(Engine(conn), batch_size=100)  # type: ignore[arg-type]

    await refresher._recompute(conn, _keys("s0"))  # type: ignore[arg-type]

    assert conn.timeouts[rollups._START_DAYS] is not None  # not the pool's command timeout


@pytest.mark.asyncio
async def test_a_session_whose_row_has_no_start_marks_no_key_day():
    # Its row is there, with no start before or after the rewrite: it had no start day to leave, unlike a session whose
    # row is gone, so its key days are not marked on every recompute.
    conn = _StartDays({"s1": None})
    refresher = RollupRefresher(Engine(conn), batch_size=100)  # type: ignore[arg-type]

    await refresher._touch_user_rollup_days(conn, _keys("s1"), 5.0, {"s1": None})  # type: ignore[arg-type]

    assert _extra_days_marked(conn) == [[]]


def test_the_start_day_read_tells_a_row_with_no_start_from_a_row_that_is_gone():
    assert "started_at IS NOT NULL" not in rollups._START_DAYS  # a row with no start is read, with a NULL day


@pytest.mark.asyncio
async def test_the_previous_start_days_are_read_before_the_rewrite():
    # Read after the rewrite, the day a session left would be the day it has now, and would not be marked.
    conn = _StartDays({"s0": date(2026, 9, 2)})
    refresher = RollupRefresher(Engine(conn), batch_size=100)  # type: ignore[arg-type]

    await refresher._recompute(conn, _keys("s0"))  # type: ignore[arg-type]

    first_rewrite = min(conn.order.index(s) for s in rollups.RECOMPUTE if s in conn.order)
    assert conn.order.index("start_days") < first_rewrite


@pytest.mark.asyncio
async def test_a_failed_mark_keeps_the_previous_start_days_for_the_next_one():
    conn = _StartDays({"s0": date(2026, 9, 2), "s9": date(2026, 9, 3)}, refuse=True)  # s0 moved from 08-30
    refresher = RollupRefresher(Engine(conn), batch_size=100)  # type: ignore[arg-type]

    with patch.object(rollups.logger, "warning"):
        await refresher._touch_user_rollup_days(conn, _keys("s0"), 5.0, {"s0": date(2026, 8, 30)})  # type: ignore[arg-type]
    conn.refuse = False
    await refresher._touch_user_rollup_days(conn, _keys("s9"), 5.0, {"s9": date(2026, 9, 3)})  # type: ignore[arg-type]

    assert _extra_days_marked(conn) == [[date(2026, 8, 30)]]  # the day s0 left, marked with the next batch
    assert refresher._untouched_days == {date(2026, 8, 30)}  # still owed: it is settled when the batch commits
    refresher._commit_marks()
    assert refresher._untouched_days == set()


@pytest.mark.asyncio
async def test_a_failed_mark_keeps_the_key_day_of_a_session_with_no_previous_start_day():
    # The fallback the spec allows after a failure (Req 3, AC8): with no previous start day read, the day the session
    # may have left is unknown, so its key day is kept for the next mark.
    conn = _StartDays({}, refuse=True)
    refresher = RollupRefresher(Engine(conn), batch_size=100)  # type: ignore[arg-type]

    with patch.object(rollups.logger, "warning"):
        await refresher._touch_user_rollup_days(conn, _keys("s0"), 5.0, {"s0": None})  # type: ignore[arg-type]

    assert refresher._untouched_days == {date(2026, 9, 1)}
    assert refresher._untouched == {"s0"}


@pytest.mark.asyncio
async def test_a_failed_mark_over_the_cap_keeps_the_newest_previous_days():
    conn = _StartDays({}, refuse=True)
    refresher = RollupRefresher(Engine(conn), batch_size=100)  # type: ignore[arg-type]
    previous = {f"s{n}": date(2026, 8, 20 + n) for n in range(5)}

    with patch.object(rollups.logger, "warning"), patch.object(rollups, "_MAX_UNTOUCHED", 2):
        await refresher._touch_user_rollup_days(conn, _keys(*previous), 5.0, previous)  # type: ignore[arg-type]

    assert refresher._untouched_days == {date(2026, 8, 23), date(2026, 8, 24)}


@pytest.mark.asyncio
async def test_the_previous_start_days_are_read_without_a_row_lock():
    conn = _StartDays({})
    conn.queued = 2

    await RollupRefresher(Engine(conn), batch_size=100).refresh_batch(conn)  # type: ignore[arg-type]

    assert rollups._START_DAYS in conn.timeouts  # the read before the rewrite
    assert "FOR UPDATE" not in rollups._START_DAYS  # ingest's touch of a bound session must not wait for a recompute


@pytest.mark.asyncio
async def test_the_day_mark_counts_the_extra_days_as_start_days_in_order_without_a_database():
    # The live tests run the statement; here, that the extra days are its second parameter, taken as start days with
    # the sessions' current ones, de-duplicated and sorted (two transactions then lock the day rows the same way).
    sql = dirty.TOUCH_USER_ROLLUP_DAYS
    assert "session_id = ANY($1::text[])" in sql and "SELECT unnest($2::date[])" in sql and "UNION" in sql
    assert sql.index("ORDER BY x.day") < sql.index("ON CONFLICT (start_day) DO UPDATE SET touched")
    conn = MagicMock()
    conn.execute = AsyncMock()

    await dirty.touch_user_rollup_days(conn, ["s1", "s0", "s1"], [date(2026, 9, 3), date(2026, 9, 1), date(2026, 9, 3)])

    assert conn.execute.await_args.args == (sql, ["s0", "s1"], [date(2026, 9, 1), date(2026, 9, 3)])
