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

"""The rollup-vs-live parity check of the last 30 days (EPMCDME-17300): `compare_last_30_days` on live Postgres (a match,
a mismatch, a window the rollup refuses, a window that is not eligible, and that it writes nothing) and `ParityTracker`
on results alone. The live tests are skipped when `TEST_LOCAL_PG_URL` is not set or unreachable, or when the database
has not run the revisions that add the tables."""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import asyncpg
import pytest
import pytest_asyncio

from codemie.configs import config
from codemie.repository.cli_analytics.ports import ModelRates
from codemie.repository.cli_analytics.postgres import user_rollup as ur
from codemie.repository.cli_analytics.postgres.runtime import PostgresAnalyticsRuntime
from codemie.repository.cli_analytics.postgres import user_rollup_parity as parity
from codemie.repository.cli_analytics.postgres.reader import PostgresCliAnalyticsReader, _active_on_or_after_start
from codemie.repository.cli_analytics.postgres.session_activity import derive_session_activity
from codemie.repository.cli_analytics.postgres.user_rollup_parity import (
    LABEL_KNOWN_GAP,
    LABEL_MISMATCH,
    LABEL_SHAPE_MIXED,
    ParityResult,
    ParityTracker,
    compare_last_30_days,
)
from codemie.service.analytics.handlers.coding_agent_pricing import model_rates_for
from tests.codemie.repository.cli_analytics.postgres.live_helpers import _COST_SQL, _MODULE, _engine
from tests.codemie.repository.cli_analytics.postgres.test_live_rollup_priced_evidence import VERSION, _build
from tests.codemie.repository.cli_analytics.postgres.test_live_user_rollup_parity import _Fixture
from tests.codemie.repository.cli_analytics.support.live_rollup_lock import live_rollup_lock
from tests.codemie.service.analytics.handlers.test_coding_agent_pricing import _HAIKU

MAX_AGE_S = 600.0


@pytest_asyncio.fixture
async def world():
    """Sessions on three start days of the window, every day of the last 30 built under VERSION."""
    engine = await _engine()
    async with engine.acquire() as conn:
        if not await conn.fetchval("SELECT to_regclass('user_rollup_day_state') IS NOT NULL"):
            await engine.close()
            pytest.skip("the user rollup tables are not in this database")
    fx = _Fixture()
    today = datetime.now(timezone.utc).date()
    days = [today - timedelta(days=n) for n in range(parity.WINDOW_DAYS - 1, -1, -1)]
    try:
        async with live_rollup_lock(engine):  # the tests share one database and its day rows
            try:
                reader = PostgresCliAnalyticsReader(engine)
                reader.set_rates(lambda: VERSION)
                for n, day in enumerate(
                    (today - timedelta(days=10), today - timedelta(days=5), today - timedelta(days=1))
                ):
                    await fx.add(engine, f"s{n}", day, [day])
                with (
                    patch(f"{_MODULE}.llm_service.get_all_llm_model_info", return_value=[_HAIKU]),
                    patch.object(config, "CLI_ANALYTICS_DASHBOARD_CACHE_TTL_S", 0),
                ):
                    await _build(engine, reader, days)
                    yield engine, reader, days
            finally:
                await fx.cleanup(engine)
                async with engine.acquire() as conn:
                    await conn.execute("DELETE FROM user_rollup_day_state WHERE start_day = ANY($1::date[])", days)
                    for table in ur._DAY_TABLES:
                        await conn.execute(f"DELETE FROM {table} WHERE start_day = ANY($1::date[])", days)  # noqa: S608
    finally:
        await engine.close()


async def _compare(engine, reader, now=None) -> ParityResult:
    async with engine.acquire() as conn:
        return await compare_last_30_days(
            reader, conn, model_rates_for, VERSION, now or datetime.now(timezone.utc), MAX_AGE_S
        )


async def _state_and_rows(engine, days) -> tuple:
    async with engine.acquire() as conn:
        state = await conn.fetch(
            "SELECT * FROM user_rollup_day_state WHERE start_day = ANY($1::date[]) ORDER BY 1", days
        )
        rows = await conn.fetch(
            "SELECT * FROM user_day_rollup WHERE start_day = ANY($1::date[]) ORDER BY 1, 2, 3, 4", days
        )
    return [tuple(r.values()) for r in state], [tuple(r.values()) for r in rows]


@pytest.mark.asyncio
async def test_a_rollup_built_by_the_live_rules_matches_the_live_statements(world):
    engine, reader, days = world
    before = await _state_and_rows(engine, days)

    result = await _compare(engine, reader)

    assert result.status == "match", result
    assert not result.diffs and not result.shape_mixed
    assert await _state_and_rows(engine, days) == before  # the check writes nothing


@pytest.mark.asyncio
async def test_a_rollup_that_differs_is_a_mismatch_reported_on_the_second_run_only(world):
    engine, reader, days = world
    async with engine.acquire() as conn:  # the stored day loses a session's turns and counts one session too many
        await conn.execute("UPDATE user_day_overview_rollup SET turns = turns + 5 WHERE start_day = $1", days[-2])
        await conn.execute(
            "UPDATE user_day_rollup SET session_count = session_count + 1 WHERE start_day = $1", days[-2]
        )
    before = await _state_and_rows(engine, days)
    tracker = ParityTracker()

    first, second = await _compare(engine, reader), await _compare(engine, reader)

    for result in (first, second):
        assert result.status == "mismatch"
        assert set(result.diffs) == {"sessions", "turns"}
        assert result.diffs["turns"][0] - result.diffs["turns"][1] == 5
    assert tracker.observe(first) is None
    reported = tracker.observe(second)
    assert reported is not None and reported.label == LABEL_MISMATCH and set(reported.diffs) == {"sessions", "turns"}
    assert await _state_and_rows(engine, days) == before  # no dirtying, no rebuild


@pytest.mark.asyncio
async def test_a_session_with_activity_only_before_its_start_day_is_labelled_the_known_gap(world):
    # Live counts it for every window that covers its activity; a start-day row cannot hold it (EPMCDME-17307/18308).
    engine, reader, days = world
    fx = _Fixture()
    try:
        await fx.add(engine, "before-only", days[-5], [days[-6]])
        await _build(engine, reader, days)
        tracker = ParityTracker()

        first, second = await _compare(engine, reader), await _compare(engine, reader)

        assert first.status == "mismatch" and first.known_gap_sessions == 1
        assert {k: live - rollup for k, (rollup, live) in first.diffs.items()}["sessions"] == 1
        assert tracker.observe(first) is None
        reported = tracker.observe(second)
        assert reported is not None and reported.label == LABEL_KNOWN_GAP and reported.known_gap_sessions == 1
    finally:
        await fx.cleanup(engine)


@pytest.mark.asyncio
async def test_a_gap_session_whose_activity_facts_are_not_derived_yet_is_still_the_known_gap(world):
    # Live admits a session whose facts are NULL by asking the activity tables; the known gap asks them the same way.
    engine, reader, days = world
    fx = _Fixture()
    try:
        sid = await fx.add(engine, "before-only-underived", days[-5], [days[-6]])
        async with engine.acquire() as conn:
            await conn.execute(
                "UPDATE session_dims SET has_activity = NULL, last_activity_day = NULL, resumed = NULL "
                "WHERE session_id = $1",
                sid,
            )
        await _build(engine, reader, days)  # the day is built from the session as it is now

        result = await _compare(engine, reader)

        assert result.status == "mismatch" and result.known_gap_sessions == 1, result
    finally:
        await fx.cleanup(engine)


@pytest.mark.asyncio
async def test_a_session_live_does_not_list_is_not_part_of_the_known_gap(world):
    # The count of the known gap reads the live selection, so a session live leaves out (a sub-agent with no cost of its
    # own) cannot make it larger than the difference live shows.
    engine, reader, days = world
    fx = _Fixture()
    try:
        await fx.add(engine, "before-only", days[-5], [days[-6]])
        await fx.add(engine, "unlisted-before-only", days[-5], [days[-6]], cost=False, is_subagent=True)
        await _build(engine, reader, days)
        first, second = await _compare(engine, reader), await _compare(engine, reader)

        assert first.status == "mismatch" and first.known_gap_sessions == 1
        assert second.known_gap_sessions == 1
    finally:
        await fx.cleanup(engine)


@pytest.mark.asyncio
async def test_a_mismatch_beside_the_known_gap_is_not_the_known_gap(world):
    engine, reader, days = world
    fx = _Fixture()
    try:
        await fx.add(engine, "before-only", days[-5], [days[-6]])
        await _build(engine, reader, days)
        async with engine.acquire() as conn:  # the stored day also holds 5 turns live does not
            await conn.execute("UPDATE user_day_overview_rollup SET turns = turns + 5 WHERE start_day = $1", days[-2])

        result = await _compare(engine, reader)

        assert result.status == "mismatch" and result.known_gap_sessions == 0
    finally:
        await fx.cleanup(engine)


@pytest.mark.asyncio
async def test_a_known_gap_session_beside_a_rollup_that_lost_turns_is_a_mismatch(world):
    # Live has more of every figure, but more than the gap session holds: the turns and tokens the stored day lost are
    # another loss, not the known gap.
    engine, reader, days = world
    fx = _Fixture()
    try:
        await fx.add(engine, "before-only", days[-5], [days[-6]])
        await _build(engine, reader, days)
        async with engine.acquire() as conn:
            await conn.execute(
                "UPDATE user_day_overview_rollup SET turns = turns - 1, input_tokens = input_tokens - 1000 "
                "WHERE start_day = $1",
                days[-2],
            )

        result = await _compare(engine, reader)

        assert result.status == "mismatch" and result.known_gap_sessions == 0
        assert {"sessions", "turns", "input_tokens"} <= set(result.diffs)
    finally:
        await fx.cleanup(engine)


async def _add_turns(engine, sid: str) -> None:
    """2 more turns for `sid`, committed on a connection of its own (a write that lands while the check reads)."""
    async with engine.acquire() as other:
        await other.execute("UPDATE turns_daily SET turns = turns + 2 WHERE session_id = $1", sid)


@pytest.mark.asyncio
async def test_a_session_that_gains_turns_while_the_check_reads_is_not_a_mismatch(world):
    # The pending-day check and the live reads share one snapshot: a write landing between them is seen by none.
    engine, reader, days = world
    fx = _Fixture()
    try:
        of_today = await fx.add(engine, "today", days[-1], [days[-1]])
        of_yesterday = await fx.add(engine, "yesterday", days[-2], [days[-2]])
        await _build(engine, reader, days)
        assert (await _compare(engine, reader)).status == "match"
        pending, figures = parity.pending_days, parity._figures
        calls: list[int] = []

        async def then_yesterday_gains(*args):  # right after the pending-day check passed
            result = await pending(*args)
            await _add_turns(engine, of_yesterday)
            return result

        async def today_gains_before_its_own_read(*args):  # between the window's live read and today's
            calls.append(1)
            if len(calls) == 2:
                await _add_turns(engine, of_today)
            return await figures(*args)

        with patch.object(parity, "pending_days", then_yesterday_gains):
            assert (await _compare(engine, reader)).status == "match"
        await _build(engine, reader, days)  # the day the write marked is rebuilt
        with patch.object(parity, "_figures", today_gains_before_its_own_read):
            assert (await _compare(engine, reader)).status == "match"
    finally:
        await fx.cleanup(engine)


@pytest.mark.asyncio
async def test_a_session_of_today_without_a_raw_record_of_real_work_is_subtracted_on_both_sides(world):
    # A window shorter than a day (today's part) asks a session for a raw record of real work; the 30 days and the
    # start-day row do not. Today's live part takes the session from the 30-day selection, as the rollup's today row
    # holds it.
    engine, reader, days = world
    fx = _Fixture()
    try:
        sid = await fx.add(engine, "today-no-raw", days[-1], [days[-1]])
        async with engine.acquire() as conn:
            await conn.execute("DELETE FROM log_events WHERE session_id = $1", sid)
        await _build(engine, reader, days)

        result = await _compare(engine, reader)

        assert result.status == "match", result
    finally:
        await fx.cleanup(engine)


_FETCHED_MODEL = "test-parity-fetched-only-model"


def _rates_with_a_fetched_one(names):
    """The catalog's rates, plus a fetched rate for a model the catalog lacks (`ModelRates.fetched`)."""
    return {
        n: ModelRates(n, input=0.001, output=0.002, cache_read=0.0001, fetched=True)
        if n == _FETCHED_MODEL
        else model_rates_for(n)
        for n in names
    }


@pytest.mark.asyncio
async def test_the_parity_job_prices_with_the_catalog_alone_as_the_rollup_build_does(world):
    # The stored day prices a model with only a fetched rate at 0 (its days are stamped with the catalog's version):
    # the job compares with the same rates, through the real comparison, so that usage is no mismatch.
    engine, reader, days = world
    fx = _Fixture()
    try:
        sid = await fx.add(engine, "fetched-rate", days[-3], [days[-3]], cost=False)
        async with engine.acquire() as conn:
            await conn.execute(_COST_SQL, days[-3], sid, fx.email, _FETCHED_MODEL, 2000, 200, 500, 100, None, None)
        await _build(engine, reader, days)
        runtime = PostgresAnalyticsRuntime(
            engine,
            dataclasses.replace(engine.settings, user_rollup_parity_timeout_s=120.0),
            migrate=MagicMock(),
        )
        runtime._schema_ready = runtime._partitions_ready = True
        runtime.set_rates(lambda: VERSION, rates=_rates_with_a_fetched_one)
        reporter = MagicMock()
        runtime.set_parity_reporter(reporter)
        results: list[ParityResult] = []
        compare = parity.compare_last_30_days

        async def recorded(*args):
            results.append(await compare(*args))
            return results[-1]

        with patch.object(parity, "compare_last_30_days", recorded):
            await runtime.check_user_rollup_parity()
            await runtime.check_user_rollup_parity()

        assert [r.status for r in results] == ["match", "match"], results
        reporter.assert_not_called()
    finally:
        await fx.cleanup(engine)


@pytest.mark.asyncio
async def test_drift_in_dead_sessions_tokens_and_cache_read_cost_is_a_mismatch(world):
    engine, reader, days = world
    async with engine.acquire() as conn:
        await conn.execute(
            "UPDATE user_day_overview_rollup SET dead_sessions = coalesce(dead_sessions, 0) + 5,"
            " input_tokens = coalesce(input_tokens, 0) + 1000000, output_tokens = coalesce(output_tokens, 0) + 1000000,"
            " cache_read_tokens = coalesce(cache_read_tokens, 0) + 1000000,"
            " cache_creation_tokens = coalesce(cache_creation_tokens, 0) + 1000000,"
            " cache_read_cost = coalesce(cache_read_cost, 0) + 3 WHERE start_day = $1",
            days[-2],
        )

    result = await _compare(engine, reader)

    assert result.status == "mismatch"
    assert set(result.diffs) == {
        "dead_sessions",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_creation_tokens",
        "cache_read_cost",
    }


@pytest.mark.asyncio
async def test_a_past_day_waiting_for_its_rebuild_is_skipped_not_a_mismatch(world):
    # A session of an earlier day gains activity today: its start-day row is rebuilt later (at most every
    # `10 x MIN_REBUILD_S`), but today's part reads it live. That is the rebuild in progress, not a defect.
    engine, reader, days = world
    fx = _Fixture()
    try:
        sid = await fx.add(engine, "spans-days", days[-3], [days[-3]])
        await _build(engine, reader, days)
        assert (await _compare(engine, reader)).status == "match"
        async with engine.acquire() as conn:
            await fx._rows(conn, sid, days[-1])  # activity today
            await derive_session_activity(conn, [sid], 30)
            await conn.execute("UPDATE user_rollup_day_state SET touched = touched + 1 WHERE start_day = $1", days[-3])
        tracker = ParityTracker()

        results = [await _compare(engine, reader), await _compare(engine, reader)]

        for result in results:
            assert result.status == "skipped" and result.reason == parity.REASON_PENDING_DAY
            assert tracker.observe(result) is None
        await _build(engine, reader, days)  # the day is rebuilt: the comparison runs again
        assert (await _compare(engine, reader)).status == "match"
    finally:
        await fx.cleanup(engine)


@pytest.mark.asyncio
async def test_a_past_day_whose_signature_changed_without_a_touch_is_pending_and_skipped(world):
    # The other arm of `pending_days`: no counted touch, but the sessions of the day are not the ones it was built from.
    engine, reader, days = world
    fx = _Fixture()
    try:
        sid = await fx.add(engine, "signature", days[-3], [days[-3]])
        await _build(engine, reader, days)
        assert (await _compare(engine, reader)).status == "match"
        async with engine.acquire() as conn:
            before = await conn.fetchrow("SELECT touched FROM user_rollup_day_state WHERE start_day = $1", days[-3])
            await conn.execute(
                "UPDATE session_dims SET last_event_at = last_event_at + interval '1 minute' WHERE session_id = $1", sid
            )
            after = await conn.fetchrow("SELECT touched FROM user_rollup_day_state WHERE start_day = $1", days[-3])
            assert before["touched"] == after["touched"], "no touch is counted: only the signature moved"
            assert days[-3] in await ur.pending_days(conn, days[-3], days[-3])

        result = await _compare(engine, reader)

        assert result.status == "skipped" and result.reason == parity.REASON_PENDING_DAY
    finally:
        await fx.cleanup(engine)


@pytest.mark.asyncio
async def test_a_stored_day_below_the_current_shape_is_refused_and_skipped(world):
    engine, reader, days = world
    async with engine.acquire() as conn:
        await conn.execute("UPDATE user_day_overview_rollup SET turns = turns + 5 WHERE start_day = $1", days[-2])
        await conn.execute(
            "UPDATE user_rollup_day_state SET shape = $2 WHERE start_day = $1", days[3], ur.ROLLUP_SHAPE - 1
        )

    results = [await _compare(engine, reader), await _compare(engine, reader)]

    assert all(r.status == "skipped" and r.reason == "rollup_refused" for r in results)  # readers need the shape
    assert ParityTracker().observe(results[1]) is None


@pytest.mark.asyncio
async def test_a_mismatch_over_a_day_below_the_shape_the_job_builds_is_labelled_shape_mixed(world):
    engine, reader, days = world
    async with engine.acquire() as conn:
        await conn.execute("UPDATE user_day_overview_rollup SET turns = turns + 5 WHERE start_day = $1", days[-2])
    tracker = ParityTracker()

    # The rollup still answers (its readers keep the shape they were built for); the job builds a newer one.
    with patch.object(parity, "ROLLUP_SHAPE", ur.ROLLUP_SHAPE + 1):
        first, second = await _compare(engine, reader), await _compare(engine, reader)

    assert first.status == "mismatch" and first.shape_mixed and second.shape_mixed
    assert tracker.observe(first) is None
    reported = tracker.observe(second)
    assert reported is not None and reported.label == LABEL_SHAPE_MIXED


@pytest.mark.asyncio
async def test_a_window_the_rollup_refuses_is_skipped_not_matched(world):
    engine, reader, days = world
    async with engine.acquire() as conn:
        await conn.execute("DELETE FROM user_rollup_day_state WHERE start_day = $1", days[7])  # a day missing

    result = await _compare(engine, reader)

    assert result.status == "skipped" and result.reason == "rollup_refused"
    assert ParityTracker().observe(result) is None


@pytest.mark.asyncio
async def test_a_window_that_is_not_eligible_is_skipped_before_anything_is_read(world):
    engine, reader, _ = world
    with patch.object(parity, "eligible", return_value=False), patch.object(parity, "serve_overview") as read:
        result = await _compare(engine, reader)
    assert result.status == "skipped" and result.reason == "eligibility"
    read.assert_not_called()


@pytest.mark.asyncio
async def test_no_rates_version_is_a_skip(world):
    engine, reader, _ = world
    async with engine.acquire() as conn:
        result = await compare_last_30_days(reader, conn, model_rates_for, None, datetime.now(timezone.utc), MAX_AGE_S)
    assert result.status == "skipped" and result.reason == "rates"


def _mismatch(*keys: str, shape_mixed: bool = False) -> ParityResult:
    return ParityResult("mismatch", dict.fromkeys(keys, (2.0, 1.0)), shape_mixed=shape_mixed)


def _figures(**some: float) -> dict[str, float]:
    return {**dict.fromkeys(parity.COMPARED, 0.0), **some}


def test_the_known_gap_is_exactly_what_the_gap_sessions_hold_live_on_every_figure():
    rollup = _figures(sessions=3.0, turns=6.0, cost=0.5)
    live = _figures(sessions=4.0, turns=8.0, cost=0.6)
    gap = _figures(sessions=1.0, turns=2.0, cost=0.1)
    assert parity._is_known_gap(rollup, live, gap)
    assert not parity._is_known_gap(rollup, live, _figures())  # no gap session at all
    assert not parity._is_known_gap(rollup, _figures(sessions=5.0, turns=8.0, cost=0.6), gap)  # another session
    assert not parity._is_known_gap(_figures(sessions=3.0, turns=1.0, cost=0.5), live, gap)  # the rollup lost turns too
    assert not parity._is_known_gap(_figures(sessions=3.0, turns=9.0, cost=0.5), live, gap)  # it holds more turns
    assert not parity._is_known_gap(_figures(sessions=3.0, turns=6.0, cost=0.4), live, gap)  # and less money


def test_a_repeated_known_gap_carries_its_own_label_and_number():
    tracker = ParityTracker()
    gap = ParityResult("mismatch", {"sessions": (3.0, 4.0)}, known_gap_sessions=1)
    tracker.observe(gap)
    reported = tracker.observe(gap)
    assert reported is not None and reported.label == LABEL_KNOWN_GAP and reported.known_gap_sessions == 1
    mixed = ParityResult("mismatch", {"sessions": (3.0, 4.0)}, shape_mixed=True, known_gap_sessions=1)
    tracker.observe(mixed)
    assert tracker.observe(mixed).label == parity.LABEL_SHAPE_MIXED  # a rebuild in progress explains more


def test_a_match_clears_the_previous_mismatch():
    tracker = ParityTracker()
    assert tracker.observe(_mismatch("sessions")) is None
    assert tracker.observe(ParityResult("match")) is None
    assert tracker.observe(_mismatch("sessions")) is None  # a first mismatch again


def test_only_the_figures_that_differ_on_both_runs_are_reported():
    tracker = ParityTracker()
    assert tracker.observe(_mismatch("sessions", "cost")) is None
    reported = tracker.observe(_mismatch("cost", "turns"))
    assert reported is not None and set(reported.diffs) == {"cost"} and reported.keys == {"cost"}
    assert tracker.observe(_mismatch("tool_calls")) is None  # nothing repeats


def test_a_figure_that_flips_direction_between_runs_is_not_a_repeat():
    # Too high on one run and too low on the next are two unrelated transient differences; the same direction repeats
    # even when the amount moved (a mismatch that persists while the data grows).
    tracker = ParityTracker()
    assert tracker.observe(ParityResult("mismatch", {"sessions": (2.0, 1.0)})) is None
    assert tracker.observe(ParityResult("mismatch", {"sessions": (1.0, 2.0)})) is None  # flipped
    again = tracker.observe(ParityResult("mismatch", {"sessions": (1.0, 5.0)}))  # same direction as the last, 4 more
    assert again is not None and set(again.diffs) == {"sessions"}


def test_a_skip_neither_reports_nor_forgets_the_previous_run():
    tracker = ParityTracker()
    tracker.observe(_mismatch("sessions"))
    assert tracker.observe(ParityResult("skipped", reason="rollup_refused")) is None
    assert tracker.observe(_mismatch("sessions")) is not None


def test_a_repeated_mismatch_over_an_older_shape_carries_the_shape_label():
    tracker = ParityTracker()
    tracker.observe(_mismatch("sessions", shape_mixed=True))
    reported = tracker.observe(_mismatch("sessions", shape_mixed=True))
    assert reported is not None and reported.label == parity.LABEL_SHAPE_MIXED
    tracker.observe(ParityResult("match"))
    tracker.observe(_mismatch("sessions"))
    other = tracker.observe(_mismatch("sessions"))
    assert other is not None and other.label == parity.LABEL_MISMATCH


def test_the_cost_tolerance_grows_with_the_spend_but_a_count_never_differs_at_all():
    assert not parity._differs("cost", 1_000_000.0 + 5e-4, 1_000_000.0)  # float noise of a large sum: 1e-9 relative
    assert parity._differs("cost", 1_000_000.0 + 5e-2, 1_000_000.0)
    assert parity._differs("cost", 0.00001, 0.0)  # a small spend is still held to the absolute tolerance
    assert parity._differs("sessions", 13.0, 12.0)


@pytest.mark.asyncio
async def test_what_today_gained_since_the_rollup_row_was_read_is_not_a_mismatch():
    # The rollup answers for today from a row up to `max_age_s` old, the live statements from now: the two windows are
    # compared without today's part, which is what both sides hold alike.
    now = datetime.now(timezone.utc)
    rollup = [
        _figures(sessions=10.0, cost=1.0, turns=100.0, tool_calls=50.0),  # the 30 days
        _figures(sessions=2.0, cost=0.2, turns=20.0, tool_calls=10.0),  # today alone
    ]
    live = parity._Live(
        window=_figures(sessions=11.0, cost=1.1, turns=108.0, tool_calls=52.0),  # one session and 8 turns later
        today=_figures(sessions=3.0, cost=0.3, turns=28.0, tool_calls=12.0),
        gap=_figures(),
    )
    served = [object(), object()]
    reader = _parity_reader()
    conn = MagicMock()  # `transaction()` is an async context manager on a MagicMock
    conn.fetchval = AsyncMock(return_value=False)
    conn.fetch = AsyncMock(return_value=[])
    with (
        patch.object(parity, "_from_rollup", side_effect=rollup),
        patch.object(parity, "serve_overview", AsyncMock(side_effect=served)) as read,
        patch.object(parity, "_from_live", AsyncMock(return_value=live)),
        patch.object(parity, "pending_days", AsyncMock(return_value=[])),
    ):
        result = await compare_last_30_days(reader, conn, model_rates_for, VERSION, now, MAX_AGE_S)  # type: ignore[arg-type]
    assert result.status == "match"
    assert read.await_count == 2
    # both rollup reads end the window at the run's own now, not at a later time of their own (`eligible` would refuse it)
    assert [c.kwargs["now"] for c in read.await_args_list] == [now, now]
    conn.transaction.assert_called_once_with(isolation="repeatable_read")  # one snapshot for every live read


async def _compare_with(rollup, live, *, shape_mixed: bool = False):
    """`compare_last_30_days` without a database: `rollup` is the 30 days and today read through the rollup, `live` the
    live side; `shape_mixed` is what the shape check of the window answers."""
    conn = MagicMock()  # `transaction()` is an async context manager on a MagicMock
    conn.fetchval = AsyncMock(return_value=shape_mixed)
    conn.fetch = AsyncMock(return_value=[])
    with (
        patch.object(parity, "_from_rollup", side_effect=rollup),
        patch.object(parity, "serve_overview", AsyncMock(side_effect=[object(), object()])),
        patch.object(parity, "_from_live", AsyncMock(return_value=live)),
        patch.object(parity, "pending_days", AsyncMock(return_value=[])),
    ):
        now = datetime.now(timezone.utc)
        return await compare_last_30_days(_parity_reader(), conn, model_rates_for, VERSION, now, MAX_AGE_S)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_figures_that_differ_without_todays_part_are_a_mismatch_listed_rollup_first_in_the_compared_order():
    # Without a database (the live tests skip when TEST_LOCAL_PG_URL is unset): a real difference, after today's part
    # is subtracted on both sides, comes back as a mismatch with (rollup, live) per figure, in the order of `COMPARED`.
    rollup = [_figures(sessions=10.0, turns=100.0, cost=1.0), _figures(sessions=2.0, turns=20.0, cost=0.2)]
    live = parity._Live(
        window=_figures(sessions=12.0, turns=90.0, cost=1.0),  # 2 more sessions, 10 fewer turns, the same cost
        today=_figures(sessions=2.0, turns=20.0, cost=0.2),
        gap=_figures(),
    )

    result = await _compare_with(rollup, live)

    assert result.status == "mismatch"
    assert list(result.diffs) == ["sessions", "turns"]  # the compared order; the cost matches
    assert result.diffs["sessions"] == (8.0, 10.0) and result.diffs["turns"] == (80.0, 70.0)  # (rollup, live)
    assert result.known_gap_sessions == 0 and result.shape_mixed is False


@pytest.mark.asyncio
async def test_a_difference_that_is_exactly_the_gap_sessions_carries_their_number_and_the_shape_flag():
    # The whole difference is what the one known-gap session holds live, and a stored day of the window is below the
    # shape although the rollup answered: both are carried to the result, for the tracker's label.
    rollup = [_figures(sessions=10.0, turns=100.0), _figures(sessions=2.0, turns=20.0)]
    live = parity._Live(
        window=_figures(sessions=11.0, turns=105.0),
        today=_figures(sessions=2.0, turns=20.0),
        gap=_figures(sessions=1.0, turns=5.0),
    )

    result = await _compare_with(rollup, live, shape_mixed=True)

    assert result.status == "mismatch"
    assert result.diffs == {"sessions": (8.0, 9.0), "turns": (80.0, 85.0)}
    assert result.known_gap_sessions == 1 and result.shape_mixed is True


class _Snapshot:
    """`conn.transaction()` of a fake connection: records when the snapshot opens and closes."""

    def __init__(self, events: list[str]) -> None:
        self._events = events

    async def __aenter__(self) -> None:
        self._events.append("begin")

    async def __aexit__(self, *exc) -> None:
        self._events.append("end")


def _snapshot_conn(events: list[str], built: list[list[dict]]) -> MagicMock:
    conn = MagicMock()
    conn.transaction = MagicMock(side_effect=lambda **_: _Snapshot(events))
    conn.fetchval = AsyncMock(return_value=False)
    conn.fetch = AsyncMock(side_effect=built)

    async def execute(sql, *args):
        events.append("drop" if sql.startswith("DROP") else sql)

    conn.execute = AsyncMock(side_effect=execute)
    return conn


def _parity_reader() -> PostgresCliAnalyticsReader:
    reader = PostgresCliAnalyticsReader(MagicMock())
    reader.set_rates(lambda: VERSION)
    return reader


@pytest.mark.asyncio
async def test_a_live_read_cut_off_drops_its_temp_tables_after_the_snapshot_and_keeps_its_own_error():
    # A drop inside the aborted snapshot would fail, close the connection and let the transaction's exit replace the
    # timeout with an InterfaceError: the drop runs once the snapshot is left.
    events: list[str] = []
    reader = _parity_reader()
    conn = _snapshot_conn(events, [[], [], []])  # the days before the reads, today after them, the past in the snapshot

    async def cut_off(*args):
        for scoped in args:
            if isinstance(scoped, PostgresCliAnalyticsReader) and scoped is not reader:
                scoped._sel_temp = (f"request_sel_{id(scoped)}", None, None)
        raise TimeoutError

    with (
        patch.object(parity, "_from_rollup", return_value=_figures()),
        patch.object(parity, "serve_overview", AsyncMock(return_value=object())),
        patch.object(parity, "_from_live", cut_off),
        patch.object(parity, "pending_days", AsyncMock(return_value=[])),
        pytest.raises(TimeoutError),
    ):
        await compare_last_30_days(reader, conn, model_rates_for, VERSION, datetime.now(timezone.utc), MAX_AGE_S)

    assert events[:2] == ["begin", "end"] and "drop" in events[2:]  # dropped after the snapshot ended, not inside


@pytest.mark.asyncio
async def test_a_day_rebuilt_between_the_rollup_read_and_the_snapshot_is_skipped():
    # The rollup side is read before the snapshot opens: a day rebuilt in between leaves no pending day inside it, so
    # the stored row read would be compared with live figures it was not built from.
    now = datetime.now(timezone.utc)
    events: list[str] = []
    day = now.date() - timedelta(days=3)
    before = [{"start_day": day, "built_at": now - timedelta(minutes=5)}]
    after = [{"start_day": day, "built_at": now}]
    conn = _snapshot_conn(events, [before, [], after])
    live = AsyncMock()

    with (
        patch.object(parity, "_from_rollup", return_value=_figures()),
        patch.object(parity, "serve_overview", AsyncMock(return_value=object())),
        patch.object(parity, "_from_live", live),
        patch.object(parity, "pending_days", AsyncMock(return_value=[])),
    ):
        result = await compare_last_30_days(_parity_reader(), conn, model_rates_for, VERSION, now, MAX_AGE_S)

    assert result.status == "skipped" and result.reason == parity.REASON_REBUILT
    live.assert_not_awaited()
    assert ParityTracker().observe(result) is None


@pytest.mark.asyncio
async def test_todays_row_rebuilt_between_the_two_rollup_reads_is_skipped():
    # The window and today are two rollup reads: a today rebuilt between them would be subtracted from an older window.
    now = datetime.now(timezone.utc)
    events: list[str] = []
    today_before = [{"start_day": now.date(), "built_at": now - timedelta(minutes=2)}]
    today_after = [{"start_day": now.date(), "built_at": now}]
    conn = _snapshot_conn(events, [today_before, today_after])
    live = AsyncMock()

    with (
        patch.object(parity, "_from_rollup", return_value=_figures()),
        patch.object(parity, "serve_overview", AsyncMock(return_value=object())),
        patch.object(parity, "_from_live", live),
        patch.object(parity, "pending_days", AsyncMock(return_value=[])),
    ):
        result = await compare_last_30_days(_parity_reader(), conn, model_rates_for, VERSION, now, MAX_AGE_S)

    assert result.status == "skipped" and result.reason == parity.REASON_REBUILT
    live.assert_not_awaited()
    assert "begin" not in events  # decided before the snapshot opens


def test_a_known_gap_then_a_new_loss_is_not_a_repeat():
    # The same figure in the same direction, but for another reason: a known gap followed by a new loss is a new
    # difference, reported only when the loss itself shows on the next comparison too.
    tracker = ParityTracker()
    assert tracker.observe(ParityResult("mismatch", {"sessions": (3.0, 4.0)}, known_gap_sessions=1)) is None
    assert tracker.observe(ParityResult("mismatch", {"sessions": (3.0, 5.0)})) is None
    again = tracker.observe(ParityResult("mismatch", {"sessions": (3.0, 5.0)}))
    assert again is not None and again.label == LABEL_MISMATCH


def _flat(sql: str) -> str:
    return " ".join(sql.split())


def test_the_classification_statements_select_what_their_labels_mean():
    # Without a database (the live tests skip when TEST_LOCAL_PG_URL is unset): the conditions that decide the known
    # gap, today's part and the shape label, pinned so that a change to any of them fails here.
    start_day = "(s.started_at AT TIME ZONE 'UTC')::date"
    gap = _flat(parity._KNOWN_GAP_WHERE)
    assert gap.startswith("s.started_at < $1 AND (")  # only sessions that started before today
    assert f"(d.has_activity AND d.last_activity_day < {start_day})" in gap  # activity only before the start day
    underived = _flat(f"(d.has_activity IS NULL AND NOT {_active_on_or_after_start('d')})")
    assert gap.endswith(f"OR {underived})")  # facts not derived yet: asked of the activity tables

    only_gap = _flat(parity._ONLY_KNOWN_GAP.format(sel="sel_t"))
    assert only_gap == _flat(
        "DELETE FROM sel_t s WHERE NOT EXISTS (SELECT 1 FROM session_dims d WHERE d.session_id = s.session_id AND "
        + parity._KNOWN_GAP_WHERE
        + ")"
    )
    assert _flat(parity._KNOWN_GAP_IN_SEL.format(sel="sel_t")) == _flat(
        "SELECT count(*) FROM sel_t s JOIN session_dims d USING (session_id) WHERE " + parity._KNOWN_GAP_WHERE
    )

    todays = _flat(parity._TODAYS_FROM_WINDOW.format(part="part_t", window="window_t"))
    assert todays == (
        "INSERT INTO part_t SELECT w.* FROM window_t w WHERE w.started_at >= $1 "
        "AND NOT EXISTS (SELECT 1 FROM part_t p WHERE p.session_id = w.session_id)"
    )

    assert _flat(parity._SHAPES_SQL) == (
        "SELECT coalesce(bool_or(shape < $3), false) FROM user_rollup_day_state WHERE start_day BETWEEN $1 AND $2"
    )


def test_the_rollup_figures_are_read_from_the_served_rows_by_their_names():
    # The served rows are read with defaults of 0: a renamed field would silently read as 0. The rows come from the
    # rollup's own serve-path assembly, and every compared figure from its own value, so a field renamed on either
    # side, or a mapping that reads another field or none, fails.
    o = ur.OverviewAgg(
        sessions=1,
        spend_cost=Decimal(2),
        turns=3,
        tool_calls=4,
        dead_sessions=5,
        input_tokens=6,
        output_tokens=7,
        cache_read_tokens=8,
        cache_creation_tokens=9,
        cache_read_cost=Decimal(10),
    )
    served = ur.assemble_overview(ur.Cohort(overview=o))

    figures = parity._from_rollup(served)

    assert figures == dict(zip(parity.COMPARED, map(float, (1, 2, 3, 4, 5, 6, 7, 8, 9, 10)), strict=True))


@pytest.mark.asyncio
async def test_the_live_figures_are_read_from_the_gathered_cohort_and_overview():
    cohort = SimpleNamespace(users={"a": SimpleNamespace(session_count=1)})
    overview = SimpleNamespace(
        spend_cost=2,
        turns=3,
        tool_calls=4,
        dead_sessions=5,
        input_tokens=6,
        output_tokens=7,
        cache_read_tokens=8,
        cache_creation_tokens=9,
        cache_read_cost=10,
    )
    with (
        patch.object(parity, "gather_cohort", AsyncMock(return_value=cohort)),
        patch.object(parity, "gather_overview", AsyncMock(return_value=overview)),
    ):
        figures = await parity._figures(MagicMock(), MagicMock(), model_rates_for)

    assert figures == dict(zip(parity.COMPARED, map(float, (1, 2, 3, 4, 5, 6, 7, 8, 9, 10)), strict=True))


def _compare_patches(*, pending=(), live=None):
    """The collaborators of `compare_last_30_days` a test without a database stands in for."""
    return (
        patch.object(parity, "_from_rollup", return_value=_figures()),
        patch.object(parity, "serve_overview", AsyncMock(return_value=object())),
        patch.object(parity, "pending_days", AsyncMock(return_value=list(pending))),
        patch.object(
            parity, "_from_live", live or AsyncMock(return_value=parity._Live(_figures(), _figures(), _figures()))
        ),
    )


@pytest.mark.asyncio
async def test_a_pending_past_day_skips_the_run_before_the_live_reads():
    now = datetime.now(timezone.utc)
    live = AsyncMock()
    a, b, c, d = _compare_patches(pending=[now.date() - timedelta(days=3)], live=live)

    with a, b, c, d:
        result = await compare_last_30_days(
            _parity_reader(), _snapshot_conn([], [[], [], []]), model_rates_for, VERSION, now, MAX_AGE_S
        )

    assert result.status == "skipped" and result.reason == parity.REASON_PENDING_DAY
    live.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_rates_version_that_changes_while_the_check_reads_skips_the_run():
    # The rollup read takes the reader's version, the live read prices with the catalog as it is then.
    reader = PostgresCliAnalyticsReader(MagicMock())
    reader.set_rates(lambda: "a-newer-version")
    a, b, c, d = _compare_patches()

    with a, b, c, d:
        result = await compare_last_30_days(
            reader, _snapshot_conn([], [[], [], []]), model_rates_for, VERSION, datetime.now(timezone.utc), MAX_AGE_S
        )

    assert result.status == "skipped" and result.reason == "rates"


@pytest.mark.asyncio
async def test_a_failed_rollup_read_is_an_error_of_the_run_not_a_refused_window():
    # The reader's own read answers None for a failed read (the dashboards then run the live statements); the check
    # calls the serve path itself, so a broken read reaches the runtime, which counts it as `rollup_parity_failed`.
    broken = AsyncMock(side_effect=asyncpg.UndefinedTableError("relation does not exist"))
    with patch.object(parity, "serve_overview", broken), pytest.raises(asyncpg.UndefinedTableError):
        await compare_last_30_days(
            _parity_reader(), _snapshot_conn([], [[]]), model_rates_for, VERSION, datetime.now(timezone.utc), MAX_AGE_S
        )


@pytest.mark.asyncio
async def test_a_run_cut_off_by_its_timeout_leaves_its_temp_tables_to_the_closed_connection():
    # A timeout cancels once: a drop after it would run past the time limit, and the runtime closes the connection,
    # which takes the temp tables with it.
    events: list[str] = []

    async def cancelled(conn, window, part, *_args):
        for scoped in (window, part):
            scoped._sel_temp = (f"request_sel_{id(scoped)}", None, None)
        raise asyncio.CancelledError

    a, b, c, d = _compare_patches(live=cancelled)
    with a, b, c, d, pytest.raises(asyncio.CancelledError):
        await compare_last_30_days(
            _parity_reader(),
            _snapshot_conn(events, [[], [], []]),
            model_rates_for,
            VERSION,
            datetime.now(timezone.utc),
            MAX_AGE_S,
        )

    assert "drop" not in events


@pytest.mark.asyncio
@pytest.mark.parametrize("gap_sessions", [0, 1])
async def test_the_live_side_takes_todays_sessions_from_the_window_then_reads_the_gap_only_when_there_is_one(
    gap_sessions,
):
    calls: list[str] = []
    conn = MagicMock()
    conn.execute = AsyncMock(side_effect=lambda sql, *a: calls.append(sql.split()[0] + " " + sql.split()[2]))
    conn.fetchval = AsyncMock(side_effect=lambda sql, *a: calls.append("count gap") or gap_sessions)
    window, part = parity._scoped(_parity_reader(), conn), parity._scoped(_parity_reader(), conn)

    async def materialize(self, f, cohort=None):
        self._sel_temp = ("window_t" if self is window else "part_t", None, None)
        calls.append(f"materialize {self._sel_temp[0]}")

    async def figures(scoped, f, rate_of):
        calls.append(f"figures {scoped._sel_temp[0]}")
        return _figures(sessions=1.0)

    now = datetime.now(timezone.utc)
    f = parity._window_filter(now)
    with (
        patch.object(PostgresCliAnalyticsReader, "materialize_sel", materialize),
        patch.object(parity, "_figures", figures),
    ):
        live = await parity._from_live(conn, window, part, f, parity._today_filter(f), model_rates_for)

    expected = [
        "materialize window_t",
        "figures window_t",
        "materialize part_t",
        "INSERT part_t",  # today's sessions of the window, before today's figures
        "figures part_t",
        "count gap",
    ]
    if gap_sessions:
        expected += ["DELETE window_t", "figures window_t"]  # cut down to the gap sessions, read again
    assert calls == expected
    assert live.gap["sessions"] == (1.0 if gap_sessions else 0.0)
