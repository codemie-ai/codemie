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

"""Live-Postgres parity of the start-day user rollup with the live statements (EPMCDME-17300).

A window the rollup serves (whole start days up to now, every shared session) must show the same sessions, cost, turns
and tool calls as the live statements, whatever the sessions' history: usage rows that predate the first hook, and
every change to a column the live admission rule reads (`_admitted_arms`, `_is_listed`), after the recompute marked
the days and `refresh` rebuilt them. Skipped when `TEST_LOCAL_PG_URL` is not set or unreachable, or when the database
has not run the revisions that add the tables.
"""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest
import pytest_asyncio

from codemie.configs import config
from codemie.repository.cli_analytics.filters import LocalAnalyticsFilter
from codemie.repository.cli_analytics.postgres import reader as reader_module
from codemie.repository.cli_analytics.postgres import user_rollup as ur
from codemie.repository.cli_analytics.postgres.cache_read_backfill import CacheReadBackfillRun, backfill_cache_read
from codemie.repository.cli_analytics.postgres.reader import PostgresCliAnalyticsReader
from codemie.repository.cli_analytics.postgres.session_activity import derive_session_activity
from codemie.service.analytics.handlers.cli_analytics_handler import LocalAnalyticsHandler
from codemie.service.analytics.handlers.coding_agent_pricing import model_rates_for
from tests.codemie.repository.cli_analytics.postgres.live_helpers import (
    _COST_SQL,
    _DIMS_SQL,
    _MODULE,
    _REAL_WORK_SQL,
    _engine,
)
from tests.codemie.repository.cli_analytics.postgres.test_live_rollup_priced_evidence import (
    _Served,
    _build,
    _filter,
)
from tests.codemie.repository.cli_analytics.postgres.test_live_session_sort_keys import _recompute
from tests.codemie.repository.cli_analytics.support.live_rollup_lock import live_rollup_lock
from tests.codemie.service.analytics.handlers.test_coding_agent_pricing import _HAIKU

VERSION = "test-parity-rates-version"
_MODEL = "claude-haiku-4-5"
_TABLES = (
    "session_dims",
    "cost_daily",
    "session_usage",
    "turns_daily",
    "tool_facts_daily",
    "invocations_hourly",
    "log_events",
    "lines_daily",
)
_SUB, _ORIGIN = "codemie", "profile"
_TOTALS_SQL = """
    INSERT INTO session_usage
        (session_id, day, model, speed, inference_geo, scope_kind, scope_name, agent_id,
         input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens, attrs,
         price_status, priced_cost_usd)
    VALUES ($1, $2, $3, '', '', '', '', 'ag1', 1000, 100, 5000, 0, '{}'::jsonb, 'priced', 0.01)"""


class _Fixture:
    """Sessions of one developer on the start day `base`, in the class pair `(_SUB, _ORIGIN)`."""

    def __init__(self) -> None:
        self.suffix = uuid.uuid4().hex[:10]
        self.email = f"parity-{self.suffix}@x.com"
        self.sids: list[str] = []
        today = datetime.now(timezone.utc).date()
        self.base = today - timedelta(days=3)
        self.days = [self.base + timedelta(days=n) for n in range(-2, 3)]

    def started(self, day: date) -> datetime:
        return datetime(day.year, day.month, day.day, 10, tzinfo=timezone.utc)

    async def add(self, engine, name: str, start: date, rows_on=(), cost: bool = True, is_subagent=False) -> str:
        """A session started on `start`, with turns, tool calls and (when `cost`) a cost row on every day of `rows_on`;
        the activity facts are derived from those rows, as the recompute does."""
        sid = f"test-parity-{self.suffix}-{name}"
        self.sids.append(sid)
        started = self.started(start)
        async with engine.acquire() as conn:
            await conn.execute(_DIMS_SQL, sid, started, started + timedelta(minutes=1), self.email)
            await conn.execute(_REAL_WORK_SQL, started + timedelta(seconds=10), sid)
            await conn.execute(
                "UPDATE session_dims SET subscription_type = $2, project_origin = $3, is_subagent = $4 "
                "WHERE session_id = $1",
                sid,
                _SUB,
                _ORIGIN,
                is_subagent,
            )
            for day in rows_on:
                await self._rows(conn, sid, day, cost)
            await derive_session_activity(conn, [sid], 30)
        return sid

    async def _rows(self, conn, sid: str, day: date, cost: bool = True) -> None:
        await conn.execute("INSERT INTO turns_daily (day, session_id, turns) VALUES ($1, $2, 2)", day, sid)
        await conn.execute(
            "INSERT INTO tool_facts_daily (day, session_id, tool_calls, agent_count, skill_count) "
            "VALUES ($1, $2, 3, 0, 0)",
            day,
            sid,
        )
        # The Overview's and the Users' tool calls are read from `invocations_hourly` (kind 1), not from the daily facts.
        await conn.execute(
            "INSERT INTO invocations_hourly (hour, session_id, kind, name, calls, success) "
            "VALUES ($1, $2, 1, 'Bash', 3, 3)",
            datetime(day.year, day.month, day.day, 10, tzinfo=timezone.utc),
            sid,
        )
        if cost:
            await conn.execute(_COST_SQL, day, sid, self.email, _MODEL, 2000, 200, 500, 100, None, None)

    def rows_sql(self, sid: str, day: date) -> list[str]:
        """The statements that give `sid` a turns and a tool row on `day` (what a recompute would write)."""
        return [
            f"INSERT INTO turns_daily (day, session_id, turns) VALUES ('{day}', '{sid}', 2)",  # noqa: S608
            (
                "INSERT INTO tool_facts_daily (day, session_id, tool_calls, agent_count, skill_count) "  # noqa: S608
                f"VALUES ('{day}', '{sid}', 3, 0, 0)"
            ),
        ]

    async def cleanup(self, engine) -> None:
        async with engine.acquire() as conn:
            for table in _TABLES:
                await conn.execute(f"DELETE FROM {table} WHERE session_id = ANY($1::text[])", self.sids)  # noqa: S608


@pytest_asyncio.fixture
async def world():
    engine = await _engine()
    async with engine.acquire() as conn:
        if not await conn.fetchval("SELECT to_regclass('user_rollup_day_state') IS NOT NULL"):
            await engine.close()
            pytest.skip("the user rollup tables are not in this database")
    fx = _Fixture()
    try:
        async with live_rollup_lock(engine):  # the tests share one database and its day rows
            try:
                reader = PostgresCliAnalyticsReader(engine)
                reader.set_rates(lambda: VERSION)
                with (
                    patch(f"{_MODULE}.llm_service.get_all_llm_model_info", return_value=[_HAIKU]),
                    patch.object(config, "CLI_ANALYTICS_DASHBOARD_CACHE_TTL_S", 0),
                ):
                    yield engine, reader, fx
            finally:
                await fx.cleanup(engine)
                async with engine.acquire() as conn:
                    await conn.execute("DELETE FROM user_rollup_day_state WHERE start_day = ANY($1::date[])", fx.days)
                    for table in ur._DAY_TABLES:
                        await conn.execute(
                            f"DELETE FROM {table} WHERE start_day = ANY($1::date[])",  # noqa: S608
                            fx.days,
                        )
    finally:
        await engine.close()


async def _refresh(engine, reader) -> list[date]:
    async with engine.acquire() as conn:
        return await ur.refresh(
            reader, conn, days=8, run_seconds=300, rate_of=model_rates_for, version=VERSION, full_scan=True
        )


# Every figure of the Overview cards and of the Users row that the rollup serves: what the parity job compares and the
# ticket's other figures (dead sessions, the four token totals, the cache-read cost).
_WINDOW_FIGURES = (
    "total_sessions",
    "total_cost_usd",
    "total_turns",
    "total_tool_calls",
    "dead_sessions",
    "total_input_tokens",
    "total_output_tokens",
    "total_cache_read_tokens",
    "total_cache_creation_tokens",
    "cache_read_cost_usd",
)
_DEVELOPER_FIGURES = ("session_count", "turns", "tool_calls", "cost_usd", "input_tokens", "output_tokens")


async def _surfaces(handler, f: LocalAnalyticsFilter, email: str) -> dict:
    """What the Users and Overview tabs show for `f`: sessions, cost, turns and tool calls (the window's, and the
    developer `email`'s)."""
    users, _ = await handler.get_users(
        f, 0, 500, include_chart=False, include_daily_activity=False, include_avg_duration=False
    )
    overview, _, _ = await handler.get_overview(f, include_class_lists=False, include_buckets=False)
    kpis = overview["kpis"]
    row = next((r for r in users["rows"] if r["developer_name"] == email.lower()), {})
    return {
        "window": {k: kpis.get(k) for k in _WINDOW_FIGURES},
        "developer": {k: row.get(k) for k in _DEVELOPER_FIGURES},
    }


async def _parity(reader, start: date, email: str) -> dict:
    """The window from the start day `start` to now, once from the rollup (which must answer) and once live; asserts
    they agree and returns the rollup's."""
    f = _filter([start], (_SUB, _ORIGIN))
    served = _Served(reader)
    with patch.object(config, "CLI_ANALYTICS_USER_ROLLUP_ENABLED", True):
        from_rollup = await _surfaces(LocalAnalyticsHandler(reader), f, email)
    assert served.answers == [True, True], "the rollup must have answered Users and Overview"
    with patch.object(config, "CLI_ANALYTICS_USER_ROLLUP_ENABLED", False):
        live = await _surfaces(LocalAnalyticsHandler(reader), f, email)
    assert from_rollup == live, f"window from {start}"
    return from_rollup


async def _assert_parity_from(reader, days, email: str) -> None:
    for day in days:
        await _parity(reader, day, email)


async def _seed_controls(engine, fx, count: int = 8) -> None:
    for n in range(count):
        await fx.add(engine, f"control-{n}", fx.base, [fx.base])


@pytest.mark.asyncio
async def test_sessions_with_usage_before_their_first_hook_are_counted_alike(world):
    engine, reader, fx = world
    await _seed_controls(engine, fx)
    for n in range(4):  # started (first hook) on the base day; usage rows 1-2 days earlier
        await fx.add(engine, f"drift-{n}", fx.base, [fx.base - timedelta(days=1 + n % 2), fx.base])
    await fx.add(engine, "subagent", fx.base, [fx.base], is_subagent=True)  # listed: it has cost rows of its own
    await _build(engine, reader, fx.days)  # day by day, as the job builds them
    await _refresh(engine, reader)

    served = await _parity(reader, fx.days[0], fx.email)
    assert served["developer"]["session_count"] == 13
    await _assert_parity_from(reader, fx.days[1:3], fx.email)


@pytest.mark.asyncio
async def test_the_compared_figures_are_not_all_zero(world):
    # A figure that is 0 on both sides proves nothing: tool calls (read from `invocations_hourly`), the tokens, the
    # cache-read cost and the dead sessions must carry data, or a difference in them would pass.
    engine, reader, fx = world
    await _seed_controls(engine, fx, 3)
    await _build(engine, reader, fx.days)
    await _refresh(engine, reader)

    window = (await _parity(reader, fx.days[0], fx.email))["window"]

    for figure in _WINDOW_FIGURES:
        assert window[figure], f"{figure} is 0: the fixture seeds nothing for it"


async def _backfill_mutation(engine, fx, sid: str) -> None:
    """A legacy stored row (no cache-read stored yet) is filled by the backfill, which marks the start day."""
    async with engine.acquire() as conn:
        await conn.execute(_TOTALS_SQL, sid, fx.base, _MODEL)
        await backfill_cache_read(conn, lambda names: {n: model_rates_for(n) for n in names}, CacheReadBackfillRun(10))


def _lines_sql(fx, sid: str, day: date) -> str:
    """A non-zero line count of `sid` on `day`: activity by `lines_daily`, which the rule reads value-aware."""
    return (
        "INSERT INTO lines_daily (day, session_id, user_email, model_name, lines_added, lines_removed) "  # noqa: S608
        f"VALUES ('{day}', '{sid}', '{fx.email}', '{_MODEL}', 5, 2)"
    )


def _usage_sql(sid: str, day: date) -> str:
    """A usage total of `sid` on `day`: activity by `session_usage` alone (no cost, turns or tool row)."""
    return _TOTALS_SQL.strip().replace("$1", f"'{sid}'").replace("$2", f"'{day}'").replace("$3", f"'{_MODEL}'")


# The rows each subject starts with (`rows`, on activity days; a moved start keeps activity on both its start days, so
# the case tests the marking of the days, not the session-with-no-activity-on-its-start-day shape that
# `test_a_session_started_on_a_day_with_activity_only_on_the_next_day_is_counted_alike` covers), whether it has a cost
# row, `columns` (the `session_dims` columns the case changes: the enumerating test below reads them), and `statements`: what the recompute would write (None: the backfill runs by hand).
_MUTATIONS = {
    "is_subagent flag": {"columns": {"is_subagent"}, "cost": False, "statements": lambda fx, sid: ["UPDATE session_dims SET is_subagent = true"]},
    "resumed: activity before the start day": {"columns": {"resumed", "has_activity"}, "statements": lambda fx, sid: fx.rows_sql(sid, fx.base - timedelta(days=1))},
    "last_activity_day: activity after the start day": {"columns": {"last_activity_day", "has_activity"}, "statements": lambda fx, sid: fx.rows_sql(sid, fx.base + timedelta(days=1))},
    "started_at moves 1 day": {"columns": {"started_at"}, "rows": lambda fx: (fx.base, fx.base + timedelta(days=1)), "statements": lambda fx, sid: ["UPDATE session_dims SET started_at = started_at + interval '1 day'"]},
    "started_at moves 2 days": {"columns": {"started_at"}, "rows": lambda fx: (fx.base, fx.base + timedelta(days=2)), "statements": lambda fx, sid: ["UPDATE session_dims SET started_at = started_at + interval '2 days'"]},
    "started_at moves back 2 days": {"columns": {"started_at"}, "rows": lambda fx: (fx.base - timedelta(days=2), fx.base), "statements": lambda fx, sid: ["UPDATE session_dims SET started_at = started_at - interval '2 days'"]},
    "activity rows added": {"columns": {"has_activity"}, "rows": lambda fx: (), "statements": lambda fx, sid: fx.rows_sql(sid, fx.base)},
    "activity rows removed": {"columns": {"has_activity", "last_activity_day"}, "statements": lambda fx, sid: ["DELETE FROM turns_daily", "DELETE FROM tool_facts_daily", "DELETE FROM cost_daily"]},
    "cache-read backfill": {"columns": set(), "statements": None},
    "lines_daily rows added": {"columns": {"has_activity", "last_activity_day"}, "rows": lambda fx: (), "statements": lambda fx, sid: [_lines_sql(fx, sid, fx.base)]},
    "session_usage rows added": {"columns": {"has_activity", "last_activity_day"}, "rows": lambda fx: (), "statements": lambda fx, sid: [_usage_sql(sid, fx.base)]},
}  # fmt: skip


@pytest.mark.asyncio
@pytest.mark.parametrize("case", list(_MUTATIONS))
async def test_a_mutation_leaves_the_rollup_equal_to_live(world, case):
    engine, reader, fx = world
    spec = _MUTATIONS[case]
    await _seed_controls(engine, fx, 3)
    rows = spec.get("rows", lambda fx: (fx.base,))(fx)
    sid = await fx.add(engine, "subject", fx.base, rows, cost=spec.get("cost", True))
    await _build(engine, reader, fx.days)
    await _refresh(engine, reader)
    await _assert_parity_from(reader, fx.days[1:3], fx.email)  # the starting point agrees

    if spec["statements"] is None:
        await _backfill_mutation(engine, fx, sid)
    else:
        scoped = [
            f"{s} WHERE session_id = '{sid}'" if s.startswith(("UPDATE", "DELETE")) else s
            for s in spec["statements"](fx, sid)
        ]  # noqa: S608
        await _recompute(engine, [sid], {}, statements=scoped)
    rebuilt = await _refresh(engine, reader)

    assert fx.base in rebuilt, "the start day the session had was marked and rebuilt"
    await _assert_parity_from(reader, fx.days[:4], fx.email)  # every window the days of the change fall in


@pytest.mark.asyncio
async def test_a_session_started_on_a_day_with_activity_only_on_the_next_day_is_counted_alike(world):
    engine, reader, fx = world
    await _seed_controls(engine, fx, 2)
    await fx.add(engine, "next-day-only", fx.base, [fx.base + timedelta(days=1)])
    await _build(engine, reader, fx.days)
    await _refresh(engine, reader)
    await _assert_parity_from(reader, fx.days[:4], fx.email)


@pytest.mark.xfail(
    raises=AssertionError,
    strict=True,
    reason="EPMCDME-17307/18308: a session whose only activity is before its start day is live-only; a start-day row "
    "cannot hold it for every window. The parity job labels it `rollup_known_gap`.",
)
@pytest.mark.asyncio
async def test_a_session_with_activity_only_before_its_start_day_is_counted_alike(world):
    engine, reader, fx = world
    await _seed_controls(engine, fx, 2)
    await fx.add(engine, "before-only", fx.base, [fx.base - timedelta(days=1)])
    await _build(engine, reader, fx.days)
    await _refresh(engine, reader)
    for day in fx.days[:3]:  # outside the expected failure: a rollup that refuses the window is not the known gap
        await _rollup_answers(reader, day, fx.email)
    await _assert_parity_from(reader, fx.days[:3], fx.email)


async def _rollup_answers(reader, start: date, email: str) -> None:
    """Raises RuntimeError, not AssertionError, when the rollup does not answer the window from `start`, so the
    known-gap `xfail(raises=AssertionError)` cannot count a refused window as the expected difference."""
    served = _Served(reader)
    with patch.object(config, "CLI_ANALYTICS_USER_ROLLUP_ENABLED", True):
        await _surfaces(LocalAnalyticsHandler(reader), _filter([start], (_SUB, _ORIGIN)), email)
    if served.answers != [True, True]:
        raise RuntimeError(f"the rollup did not answer the window from {start}: {served.answers}")


@pytest.mark.asyncio
async def test_a_session_with_activity_on_both_sides_of_its_start_day_is_counted_alike(world):
    # Activity before and after the start day, none on it: in the start-day row (activity on or after the start day) and
    # not part of the known gap (activity only before it).
    engine, reader, fx = world
    await _seed_controls(engine, fx, 2)
    await fx.add(engine, "both-sides", fx.base, [fx.base - timedelta(days=1), fx.base + timedelta(days=1)])
    await _build(engine, reader, fx.days)
    await _refresh(engine, reader)
    await _assert_parity_from(reader, fx.days[:3], fx.email)


_ACTIVITY_TABLES = reader_module._ACTIVITY_TABLES  # every table the live admission rule reads activity from


def _statements_of(spec) -> list[str]:
    return spec["statements"](_Fixture(), "sid") if spec["statements"] is not None else []


def test_every_column_the_live_admission_rule_reads_is_changed_by_a_mutation_case():
    sql = " ".join((*reader_module._admitted_arms("d", "d.session_id"), reader_module._is_listed("d")))
    read = set(re.findall(r"\bd\.([a-z_]+)", sql)) - {"session_id"}  # the identity of every case
    assert read, "the rule reads no column of `session_dims`: the pattern no longer matches it"
    covered = set().union(*(spec["columns"] for spec in _MUTATIONS.values()))
    missing = read - covered
    assert not missing, f"the live admission rule reads {sorted(missing)}, which no mutation case changes: add one"


def test_every_activity_table_and_value_the_live_admission_rule_reads_is_changed_by_a_mutation_case():
    # The rule also reads activity from five tables, and the values of `lines_daily` (a zero line count is no
    # activity): each must be written by some case, or a change to it could leave a stale day untested.
    sql = " ".join((*reader_module._admitted_arms("d", "d.session_id"), reader_module._is_listed("d")))
    values = set(re.findall(r"\bax\.([a-z_]+)", sql)) - {"session_id", "day"}
    assert values, "the rule reads no activity value: the pattern no longer matches it"
    statements = [s for spec in _MUTATIONS.values() for s in _statements_of(spec)]
    untouched = [t for t in reader_module._ACTIVITY_TABLES if not any(t in s for s in statements)]
    assert not untouched, f"no mutation case writes {untouched}: add one"
    unwritten = sorted(v for v in values if not any(v in s for s in statements))
    assert not unwritten, f"no mutation case writes the activity values {unwritten}: add one"


@pytest.mark.parametrize("case", list(_MUTATIONS))
def test_what_a_mutation_case_declares_is_what_its_statements_change(case):
    """`columns` is checked against the statements, so a case cannot claim a column it does not change."""
    spec = _MUTATIONS[case]
    statements = _statements_of(spec)
    set_columns = {c for s in statements for c in re.findall(r"SET (\w+) =", s)}
    assert set_columns <= spec["columns"], f"{case}: the statements set {sorted(set_columns - spec['columns'])}"
    touches_activity = any(table in s for s in statements for table in _ACTIVITY_TABLES)
    declared_activity = bool(spec["columns"] & {"has_activity", "last_activity_day", "resumed"})
    assert touches_activity or not declared_activity, f"{case}: declares activity columns, no statement writes activity"
    for column in spec["columns"] - {"has_activity", "last_activity_day", "resumed"}:
        assert column in set_columns, f"{case}: declares {column}, which no statement sets"


def test_the_start_day_cohort_takes_the_last_millisecond_of_the_day_and_a_live_window_does_not_change():
    day = " ".join(reader_module._admitted_arms("d", "d.session_id", start_day=True))
    live = " ".join(reader_module._admitted_arms("d", "d.session_id"))
    assert "d.started_at < $end_dt::timestamptz + interval '1 millisecond'" in day
    assert "d.started_at < $end_dt::timestamptz + interval '1 millisecond'" not in live
    assert "BETWEEN $start_dt::timestamptz AND $end_dt::timestamptz" in live


@pytest.mark.asyncio
async def test_a_session_started_in_the_last_millisecond_of_a_day_is_in_that_days_row(world):
    engine, reader, fx = world
    await _seed_controls(engine, fx, 2)
    sid = await fx.add(engine, "last-ms", fx.base, [fx.base])
    last_ms = datetime(fx.base.year, fx.base.month, fx.base.day, 23, 59, 59, 999500, tzinfo=timezone.utc)
    async with engine.acquire() as conn:
        await conn.execute("UPDATE session_dims SET started_at = $2 WHERE session_id = $1", sid, last_ms)
    await _build(engine, reader, fx.days)
    await _refresh(engine, reader)
    await _assert_parity_from(reader, fx.days[:4], fx.email)


def test_the_start_day_form_admits_a_resumed_session_by_activity_on_or_after_its_own_start_day():
    # Runs without a database: the start-day arms the rollup build uses, against the live arms they must not change.
    own_day = "ax.day >= (d.started_at AT TIME ZONE 'UTC')::date"  # the bound itself, not the helper's output
    arms = reader_module._admitted_arms("d", "d.session_id", start_day=True)
    day = " ".join(arms)
    live = " ".join(reader_module._admitted_arms("d", "d.session_id"))
    assert own_day in day and own_day not in live
    # each started arm that reads a resumed session carries the bound: the underived one and the derived resumed one
    assert own_day in arms[1] and own_day in arms[-1]
    assert not [arm for i, arm in enumerate(arms) if i not in (1, len(arms) - 1) and own_day in arm]
    assert "d.started_at < $end_dt::timestamptz + interval '1 millisecond'" in day  # bounded at both ends
