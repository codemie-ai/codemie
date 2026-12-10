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

"""The automatic mark of a rolling deploy (EPMCDME-17196): when the price meta switch turns itself on,
`auto_enable_price_meta` first marks '!reprice' on the recently active sessions with a stored cost, because a pod of the
previous code updates a priced group's tokens and leaves its frozen cost behind. The first half uses a scripted
connection (no database); the second half runs against `TEST_LOCAL_PG_URL` inside a transaction that is rolled back
(temporary tables stand in for the tables) and is skipped without it."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import asyncpg
import pytest
import pytest_asyncio

from codemie.repository.cli_analytics.postgres import meta_reprice, price_meta_switch
from codemie.repository.cli_analytics.postgres.rates_version import EMPTY_RATES_VERSION

_NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


class ScriptedConnection:
    """`fetchval` answers the eligibility test from `eligible` (one answer per call, the last one repeats), `execute`
    answers the enable with `enable_status`, `fetch` the candidate pages of the mark in order."""

    def __init__(self, eligible: list[bool], pages: list[list[str]] | None = None, enable_status: str = "UPDATE 1"):
        self._eligible = list(eligible)
        self._pages = [[{"session_id": s} for s in page] for page in (pages or [])]
        self.enable_status = enable_status
        self.fetched: list[tuple] = []
        self.executed: list[tuple] = []
        self.fail_enable = False

    async def fetchval(self, sql: str, *args, **kwargs):
        return self._eligible.pop(0) if len(self._eligible) > 1 else self._eligible[0]

    async def fetch(self, sql: str, *args, **kwargs) -> list[dict]:
        self.fetched.append((sql, args))
        return self._pages.pop(0) if self._pages else []

    async def execute(self, sql: str, *args, **kwargs) -> str:
        self.executed.append((sql, args))
        if sql == price_meta_switch._PRICE_META_AUTO_ENABLE:
            if self.fail_enable:
                raise ConnectionResetError("connection lost")
            return self.enable_status
        return "UPDATE 2"

    def transaction(self):
        @asynccontextmanager
        async def _tx():
            yield

        return _tx()

    def marks(self) -> list[tuple]:
        return [call for call in self.executed if call[0] == price_meta_switch._MARK_REPRICE]


@pytest.fixture(autouse=True)
def _no_wal_and_no_older_code():
    with (
        patch.object(price_meta_switch, "_wal_start", AsyncMock(return_value=None)),
        patch.object(price_meta_switch, "_wal_since", AsyncMock(return_value=None)),
        patch.object(price_meta_switch, "older_code_connected", AsyncMock(return_value=False)),
    ):
        yield


@pytest.mark.asyncio
async def test_the_mark_runs_once_when_the_enable_turns_the_switch_on_and_not_on_later_cycles() -> None:
    conn = ScriptedConnection(eligible=[True, False], pages=[["a", "b"]])
    sweep = meta_reprice.MetaRepriceSweep()

    with patch.object(sweep, "run", AsyncMock()):
        await sweep.after_refresh(conn, lambda names: {}, "v1")  # type: ignore[arg-type]
        assert len(conn.marks()) == 1
        await sweep.after_refresh(conn, lambda names: {}, "v1")  # type: ignore[arg-type]

    assert len(conn.marks()) == 1  # the second cycle found the switch on (not eligible): no mark, no enable
    assert [sql for sql, _ in conn.executed].count(price_meta_switch._PRICE_META_AUTO_ENABLE) == 1


@pytest.mark.asyncio
async def test_no_mark_when_the_switch_is_already_on_or_the_operator_disabled_it() -> None:
    conn = ScriptedConnection(eligible=[False], pages=[["a"]])  # the eligibility test covers both

    assert not await price_meta_switch.auto_enable_price_meta(conn)  # type: ignore[arg-type]

    assert conn.fetched == [] and conn.executed == []
    assert "NOT price_meta_enabled AND NOT price_meta_operator_disabled" in price_meta_switch._PRICE_META_AUTO_ELIGIBLE


@pytest.mark.asyncio
async def test_no_mark_while_an_older_code_generation_is_connected() -> None:
    conn = ScriptedConnection(eligible=[True], pages=[["a"]])

    with patch.object(price_meta_switch, "older_code_connected", AsyncMock(return_value=True)):
        assert not await price_meta_switch.auto_enable_price_meta(conn)  # type: ignore[arg-type]

    assert conn.fetched == [] and conn.executed == []


@pytest.mark.asyncio
async def test_the_mark_batches_by_session_id_like_mark_partial_reprice() -> None:
    conn = ScriptedConnection(eligible=[True], pages=[["a", "b"], ["c", "d"], ["e"]])

    result = await price_meta_switch.mark_recent_reprice(conn, batch=2, now=_NOW)  # type: ignore[arg-type]

    assert (result.marked, result.batches) == (6, 3)
    assert [args[1:] for _, args in conn.fetched] == [("", 2), ("b", 2), ("d", 2), ("e", 2)]
    assert [args[0] for _, args in conn.marks()] == [["a", "b"], ["c", "d"], ["e"]]
    since = conn.fetched[0][1][0]
    assert since == _NOW - timedelta(hours=6)


@pytest.mark.asyncio
async def test_a_failing_mark_is_logged_by_the_sweep_and_neither_enables_nor_fails_the_refresh() -> None:
    conn = ScriptedConnection(eligible=[True])
    sweep = meta_reprice.MetaRepriceSweep()
    run = AsyncMock()

    with (
        patch.object(price_meta_switch, "mark_recent_reprice", AsyncMock(side_effect=OSError("statement timeout"))),
        patch.object(sweep, "run", run),
        patch.object(meta_reprice.logger, "warning") as warning,
    ):
        await sweep.after_refresh(conn, lambda names: {}, "v1")  # type: ignore[arg-type]

    (call,) = warning.call_args_list
    assert "price meta re-price sweep stopped: OSError: statement timeout" in call.args[0]
    assert price_meta_switch._PRICE_META_AUTO_ENABLE not in [sql for sql, _ in conn.executed]  # still off: retried
    run.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failure_of_the_enable_after_the_mark_repeats_the_idempotent_mark_next_cycle() -> None:
    conn = ScriptedConnection(eligible=[True], pages=[["a"], [], ["a"], []])
    conn.fail_enable = True
    with pytest.raises(ConnectionResetError):
        await price_meta_switch.auto_enable_price_meta(conn)  # type: ignore[arg-type]
    assert len(conn.marks()) == 1  # marked first: the crash lost nothing

    conn.fail_enable = False
    assert await price_meta_switch.auto_enable_price_meta(conn)  # type: ignore[arg-type]
    assert len(conn.marks()) == 2  # the retry marks again (the statement skips the sessions already marked)
    assert price_meta_switch._MARK_REPRICE.count("IS DISTINCT FROM") == 1


@pytest.mark.asyncio
async def test_the_enable_that_another_pod_won_still_returns_false_after_a_mark() -> None:
    conn = ScriptedConnection(eligible=[True], pages=[["a"]], enable_status="UPDATE 0")

    assert not await price_meta_switch.auto_enable_price_meta(conn)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_under_an_empty_catalog_nothing_is_marked() -> None:
    conn = ScriptedConnection(eligible=[True], pages=[["a"]])

    await meta_reprice.MetaRepriceSweep().after_refresh(conn, lambda names: {}, EMPTY_RATES_VERSION)  # type: ignore[arg-type]

    assert conn.fetched == [] and conn.executed == []


def test_the_mark_reuses_the_sort_keys_activity_definition_and_selects_only_stored_costs() -> None:
    sql = price_meta_switch._NEXT_RECENT_COSTED_SESSIONS
    assert price_meta_switch._ACTIVE_SINCE.replace("$3", "$1") in sql
    assert sql.count("price_status IN ('priced', 'partial')") == 2  # a day row or a group row
    assert timedelta(hours=6) == price_meta_switch._RECENT_ACTIVITY


# ---- against a database -------------------------------------------------------------------------------------------

_LOCAL_PG_URL = os.environ.get("TEST_LOCAL_PG_URL", "")
needs_db = pytest.mark.skipif(not _LOCAL_PG_URL, reason="TEST_LOCAL_PG_URL is not set: no database to run against")


@pytest_asyncio.fixture
async def conn():
    try:
        connection = await asyncpg.connect(_LOCAL_PG_URL)
    except (OSError, asyncpg.PostgresError) as exc:
        pytest.skip(f"local analytics Postgres is not reachable: {exc!r}")
    tx = connection.transaction()
    await tx.start()
    try:
        await connection.execute(
            "CREATE TEMP TABLE session_dims (session_id text PRIMARY KEY, last_event_at timestamptz, "
            "last_activity_day date, price_meta_key text, priced_meta_key text, price_meta_failed_key text)"
        )
        await connection.execute("CREATE TEMP TABLE session_usage (session_id text, price_status text)")
        await connection.execute("CREATE TEMP TABLE session_model_groups (session_id text, price_status text)")
        await connection.execute(
            "CREATE TEMP TABLE session_sort_keys_control (price_meta_enabled boolean NOT NULL DEFAULT false, "
            "price_meta_operator_disabled boolean NOT NULL DEFAULT false)"
        )
        await connection.execute("INSERT INTO session_sort_keys_control DEFAULT VALUES")
        yield connection
    finally:
        await tx.rollback()
        await connection.close()


async def _session(conn, sid, *, event=None, day=None, usage=None, group=None, meta=None, priced=None, failed=None):
    await conn.execute(
        "INSERT INTO session_dims VALUES ($1, $2, $3, $4, $5, $6)",
        sid,
        None if event is None else _NOW - event,
        None if day is None else (_NOW - day).date(),
        meta,
        priced,
        failed,
    )
    if usage:
        await conn.execute("INSERT INTO session_usage VALUES ($1, $2)", sid, usage)
    if group:
        await conn.execute("INSERT INTO session_model_groups VALUES ($1, $2)", sid, group)


async def _marked(conn) -> set[str]:
    rows = await conn.fetch("SELECT session_id FROM session_dims WHERE priced_meta_key = '!reprice'")
    return {r["session_id"] for r in rows}


@needs_db
@pytest.mark.asyncio
async def test_only_recently_active_sessions_with_a_stored_cost_are_marked(conn) -> None:
    hour = timedelta(hours=1)
    await _session(conn, "recent-group", event=hour, group="priced")
    await _session(conn, "recent-day", event=hour, usage="partial")
    await _session(conn, "day-only-recent", day=timedelta(0), usage="priced")  # last_activity_day = today's UTC date
    await _session(conn, "both-null", usage="priced")  # neither activity column: counted as active
    await _session(conn, "old", event=timedelta(days=3), day=timedelta(days=3), group="priced", priced="k", meta="k")
    await _session(conn, "recent-unpriced", event=hour, usage="unpriced", group="unpriced")
    await _session(conn, "recent-null-status", event=hour, usage=None, group=None)
    await _session(conn, "recent-failed", event=hour, group="priced", meta="m", priced="m", failed="m")

    result = await price_meta_switch.mark_recent_reprice(conn, batch=2, now=_NOW)

    assert await _marked(conn) == {"recent-group", "recent-day", "day-only-recent", "both-null", "recent-failed"}
    assert (result.marked, result.batches) == (5, 3)
    assert (
        await conn.fetchval("SELECT price_meta_failed_key FROM session_dims WHERE session_id = 'recent-failed'") is None
    )
    assert await conn.fetchval("SELECT priced_meta_key FROM session_dims WHERE session_id = 'old'") == "k"
    assert (await price_meta_switch.mark_recent_reprice(conn, now=_NOW)).marked == 0  # idempotent


@needs_db
@pytest.mark.asyncio
async def test_auto_enable_marks_once_then_the_switch_is_on(conn) -> None:
    await _session(conn, "s1", event=timedelta(hours=1), group="priced")

    assert await price_meta_switch.auto_enable_price_meta(conn)
    assert await _marked(conn) == {"s1"}
    assert await conn.fetchval("SELECT price_meta_enabled FROM session_sort_keys_control")

    await conn.execute("UPDATE session_dims SET priced_meta_key = NULL")  # re-priced and stamped by the sweep
    assert not await price_meta_switch.auto_enable_price_meta(conn)
    assert await _marked(conn) == set()  # a later cycle (switch on) marks nothing


@needs_db
@pytest.mark.asyncio
async def test_auto_enable_marks_nothing_when_the_switch_was_already_on_or_the_operator_disabled_it(conn) -> None:
    await _session(conn, "s1", event=timedelta(hours=1), group="priced")

    await conn.execute("UPDATE session_sort_keys_control SET price_meta_enabled = true")
    assert not await price_meta_switch.auto_enable_price_meta(conn)
    await conn.execute(
        "UPDATE session_sort_keys_control SET price_meta_enabled = false, price_meta_operator_disabled = true"
    )
    assert not await price_meta_switch.auto_enable_price_meta(conn)

    assert await _marked(conn) == set()


class _FailingEnable:
    """Delegates to a real connection, but the enable statement fails (a crash between the mark and the enable)."""

    def __init__(self, inner) -> None:
        self._inner = inner

    async def execute(self, sql, *args, **kwargs):
        if sql == price_meta_switch._PRICE_META_AUTO_ENABLE:
            raise ConnectionResetError("connection lost")
        return await self._inner.execute(sql, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._inner, name)


@needs_db
@pytest.mark.asyncio
async def test_a_crash_between_the_mark_and_the_enable_loses_nothing_and_the_retry_enables(conn) -> None:
    await _session(conn, "s1", event=timedelta(hours=1), group="priced")

    with pytest.raises(ConnectionResetError):
        await price_meta_switch.auto_enable_price_meta(_FailingEnable(conn))  # type: ignore[arg-type]
    assert await _marked(conn) == {"s1"}
    assert not await conn.fetchval("SELECT price_meta_enabled FROM session_sort_keys_control")

    assert await price_meta_switch.auto_enable_price_meta(conn)  # still eligible: the retry turns it on
    assert await _marked(conn) == {"s1"}


@needs_db
@pytest.mark.asyncio
async def test_a_marked_session_without_a_meta_is_in_the_queue_under_both_switches(conn) -> None:
    await _session(conn, "no-meta", event=timedelta(hours=1), group="priced")
    await _session(conn, "plain", event=timedelta(hours=1), group="priced")
    await price_meta_switch.mark_recent_reprice(conn, now=_NOW)
    await conn.execute("UPDATE session_dims SET priced_meta_key = NULL WHERE session_id = 'plain'")

    async def queue(predicate: str) -> set[str]:
        rows = await conn.fetch(f"SELECT session_id FROM session_dims WHERE {predicate}")  # noqa: S608 - a constant
        return {r["session_id"] for r in rows}

    assert await queue(price_meta_switch.PENDING_META_ON) == {"no-meta"}  # price_meta_key NULL, priced '!reprice'
    assert await queue(price_meta_switch.PENDING_META_OFF) == {"no-meta"}
    candidates = await price_meta_switch.select_meta_batch(conn, True, "", 10)
    assert [(c.session_id, c.price_meta_key, c.priced_meta_key) for c in candidates] == [("no-meta", None, "!reprice")]
