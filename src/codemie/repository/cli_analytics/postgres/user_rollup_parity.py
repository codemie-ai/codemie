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

"""Rollup-vs-live parity check of the start-day user rollup (EPMCDME-17300).

`compare_last_30_days` reads the last 30 days (UTC midnight 29 days back, up to now) once through the rollup's serve
path (`user_rollup.serve_overview`, what the handler reaches through the reader) and once through the live statements
(`materialize_sel` plus `gather_cohort` / `gather_overview`, as `build_day` runs them), and compares the sessions,
cost, turns, tool calls, dead sessions, the four token totals and the cache-read cost (the 30-day total, not day by
day).
It only reads: no day is dirtied, rebuilt or written, and a window the rollup would not answer, or while a past day of
the window waits for its rebuild (`pending_day`), is skipped, never counted as a match.

The pending-day check and the live reads share one repeatable-read snapshot, and today's live part is taken with the
sessions of the window's selection that started today, so both sides subtract the same sessions. The rollup side is
read before that snapshot: a past day rebuilt in between (its `built_at` moved) skips the run (`rollup_rebuilt`).

A mismatch that is exactly the sessions whose only activity is before their start day (`_KNOWN_GAP_IN_SEL`; live counts
them, a start-day row cannot) is labelled `rollup_known_gap` with their number: every figure must differ by exactly
what those sessions hold live, so another loss beside them stays a `rollup_mismatch`. It is the known gap of the period
rule (EPMCDME-17307, EPMCDME-18308), not a defect of the rollup build, and it is removed with that rule.

`ParityTracker` turns the results of consecutive runs into a report: a mismatch is reported only when the same figures
differ on two consecutive runs (a session that lands between the two reads shows up once and is gone on the next).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal

from codemie.repository.cli_analytics.filters import LocalAnalyticsFilter
from codemie.repository.cli_analytics.ports import ModelRates, RollupOverview
from codemie.repository.cli_analytics.postgres import request_stats
from codemie.repository.cli_analytics.postgres.reader import (
    PostgresCliAnalyticsReader,
    _active_on_or_after_start,
    _ConnectionPair,
)
from codemie.repository.cli_analytics.postgres.user_rollup import (
    ROLLUP_SCOPE,
    ROLLUP_SHAPE,
    _window_days,
    eligible,
    gather_cohort,
    gather_overview,
    pending_days,
    serve_overview,
)


WINDOW_DAYS = 30
# What is compared, in the order a diff lists it.
COMPARED = (
    "sessions",
    "cost",
    "turns",
    "tool_calls",
    "dead_sessions",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
    "cache_read_cost",
)
# Money figures: Decimals the reader returns as floats, compared with a tolerance. Every other figure is a count.
_MONEY = frozenset({"cost", "cache_read_cost"})
# The money of a day is a sum of Decimals the reader returns as floats: amounts closer than this are the same amount.
COST_TOLERANCE = 1e-6
COST_RELATIVE_TOLERANCE = 1e-9
LABEL_MISMATCH = "rollup_mismatch"
# A stored day of a shape below what the job builds now was built by older session rules: its mismatch is the rebuild
# in progress (days are rebuilt newest first), not a defect of the current rules.
LABEL_SHAPE_MIXED = "rollup_shape_mixed"  # a mismatch while a stored day of the window is of an older shape
# A session whose only activity is before its start day: live counts it for every window that covers that activity,
# the start-day row cannot (EPMCDME-17307, EPMCDME-18308 own the rule for which period a session belongs to).
LABEL_KNOWN_GAP = "rollup_known_gap"
# Events of the job itself, counted by the same metric so a check that never compares is visible.
LABEL_TIMEOUT = "rollup_parity_timeout"
LABEL_SKIPPED = "rollup_parity_skipped"
LABEL_FAILED = "rollup_parity_failed"  # the run raised: the key is the exception's type
# The key of a timeout: the one job slot stayed taken, or the comparison itself ran too long.
TIMEOUT_SLOT = "slot"
TIMEOUT_QUERY = "query"

REASON_PENDING_DAY = "pending_day"  # a past day of the window waits for its rebuild: nothing is compared
REASON_REBUILT = "rollup_rebuilt"  # a day was rebuilt while the check read (see `compare_last_30_days`): not compared

Status = Literal["match", "mismatch", "skipped"]
# metric -> (rollup value, live value)
Diffs = dict[str, tuple[float, float]]

_SHAPES_SQL = "SELECT coalesce(bool_or(shape < $3), false) FROM user_rollup_day_state WHERE start_day BETWEEN $1 AND $2"
# When each day of the window was last built: read before the rollup reads, today again after them, the past days
# again inside the snapshot.
_BUILT_SQL = (
    "SELECT start_day, built_at FROM user_rollup_day_state WHERE start_day BETWEEN $1 AND $2 ORDER BY start_day"
)
# Of the sessions live selected for a window, those that started before `$1` with activity only before their start day:
# live counts them, a start-day row cannot hold them. Counted over the live selection itself, so its listing, scope and
# admission rules apply and the count cannot exceed what live shows.
# A session whose facts are not derived yet (`has_activity` NULL) is asked of the activity tables, as the live arms do.
_KNOWN_GAP_WHERE = (
    "s.started_at < $1 AND ((d.has_activity AND d.last_activity_day < (s.started_at AT TIME ZONE 'UTC')::date) "
    f"OR (d.has_activity IS NULL AND NOT {_active_on_or_after_start('d')}))"
)
_KNOWN_GAP_IN_SEL = "SELECT count(*) FROM {sel} s JOIN session_dims d USING (session_id) WHERE " + _KNOWN_GAP_WHERE
# Cuts the window's selection down to its known-gap sessions, to read their own figures.
_ONLY_KNOWN_GAP = (
    "DELETE FROM {sel} s WHERE NOT EXISTS "
    "(SELECT 1 FROM session_dims d WHERE d.session_id = s.session_id AND " + _KNOWN_GAP_WHERE + ")"
)
# Adds to today's selection the sessions of the window's that started today (`$1`, today's start) and it lacks.
_TODAYS_FROM_WINDOW = (
    "INSERT INTO {part} SELECT w.* FROM {window} w WHERE w.started_at >= $1 "
    "AND NOT EXISTS (SELECT 1 FROM {part} p WHERE p.session_id = w.session_id)"
)


@dataclass(frozen=True)
class ParityResult:
    """One comparison: `match`, `mismatch` (with `diffs`) or `skipped` (with `reason`: the rollup could not answer)."""

    status: Status
    diffs: Diffs = field(default_factory=dict)
    reason: str | None = None
    shape_mixed: bool = False  # a stored day of the window is of a shape below `ROLLUP_SHAPE`
    known_gap_sessions: int = 0  # the whole difference is that many sessions with activity only before their start day


@dataclass(frozen=True)
class ReportableMismatch:
    """A mismatch repeated on two consecutive runs: the figures that differ both times and how they differed now."""

    label: str
    diffs: Diffs
    known_gap_sessions: int = 0

    @property
    def keys(self) -> frozenset[str]:
        return frozenset(self.diffs)


def _label(result: ParityResult) -> str:
    if result.shape_mixed:
        return LABEL_SHAPE_MIXED
    if result.known_gap_sessions:
        return LABEL_KNOWN_GAP
    return LABEL_MISMATCH


class ParityTracker:
    """Keeps the previous comparison's label and diff keys; `observe` returns the mismatch worth reporting, or None.
    "Consecutive" counts comparisons: a skipped, timed-out or failed run compares nothing and sits between them."""

    def __init__(self) -> None:
        self._label: str | None = None  # the label the previous comparison's mismatch had
        self._previous: dict[str, int] = {}  # figure -> direction of its difference (the sign of rollup - live)

    def observe(self, result: ParityResult) -> ReportableMismatch | None:
        """A match forgets the previous comparison; a skip says nothing about the data, so it leaves it as it was. A
        mismatch is reported for the figures that differ now and also differed on the previous comparison, under the
        same label."""
        if result.status == "skipped":
            return None
        if result.status == "match":
            self._label, self._previous = None, {}
            return None
        label = _label(result)
        current = {k: (diff[0] > diff[1]) - (diff[0] < diff[1]) for k, diff in result.diffs.items()}
        # The same figure, off in the same direction, for the same reason: a figure that flips from too high to too low
        # is two unrelated transient differences, and a known gap followed by a new loss is a new difference.
        same = self._label == label
        repeated = {k for k, direction in current.items() if same and self._previous.get(k) == direction}
        self._label, self._previous = label, current
        if not repeated:
            return None
        shown = {k: result.diffs[k] for k in COMPARED if k in repeated}
        return ReportableMismatch(label, shown, result.known_gap_sessions if label == LABEL_KNOWN_GAP else 0)


def _window_filter(now: datetime) -> LocalAnalyticsFilter:
    start = (now.astimezone(UTC) - timedelta(days=WINDOW_DAYS - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return LocalAnalyticsFilter(scope=ROLLUP_SCOPE, start_dt=start, end_dt=now)


def _today_filter(f: LocalAnalyticsFilter) -> LocalAnalyticsFilter:
    """Today alone: the window's last start day, up to the window's end."""
    start = f.end_dt.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return LocalAnalyticsFilter(scope=ROLLUP_SCOPE, start_dt=start, end_dt=f.end_dt)


def _last_day_start(f: LocalAnalyticsFilter) -> datetime:
    return f.end_dt.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


def _less(window: dict[str, float], part: dict[str, float]) -> dict[str, float]:
    return {k: window[k] - part[k] for k in window}


def _is_known_gap(rollup: dict[str, float], live: dict[str, float], gap: dict[str, float]) -> bool:
    """The difference is the known gap when there are gap sessions and, for every compared figure, live exceeds the
    rollup by exactly what those sessions hold live (`gap`). Anything else (another loss beside them, a figure the
    rollup holds more of) is a mismatch of its own."""
    if gap["sessions"] <= 0:
        return False
    return not any(_differs(k, rollup[k] + gap[k], live[k]) for k in COMPARED)


def _from_rollup(served: RollupOverview) -> dict[str, float]:
    facts = served.fact_rows[0] if served.fact_rows else {}
    kpis = served.kpi_rows[0] if served.kpi_rows else {}
    spend = next((r for r in served.money_rows if r.get("part") == "money" and r.get("key") == "spend"), None)
    dead = next((r for r in served.money_rows if r.get("part") == "dead"), None)
    return {
        "sessions": float(kpis.get("total_sessions") or 0),
        "cost": float(spend["cost_usd"]) if spend else 0.0,
        "turns": float(facts.get("turns") or 0),
        "tool_calls": float(facts.get("tool_calls") or 0),
        "dead_sessions": float(dead["n"] or 0) if dead else 0.0,
        "input_tokens": float(kpis.get("total_input_tokens") or 0),
        "output_tokens": float(kpis.get("total_output_tokens") or 0),
        "cache_read_tokens": float(kpis.get("total_cache_read_tokens") or 0),
        "cache_creation_tokens": float(kpis.get("total_cache_creation_tokens") or 0),
        "cache_read_cost": float(spend["cache_read_cost_usd"] or 0) if spend else 0.0,
    }


@dataclass(frozen=True)
class _Live:
    """What the live statements give: the window, today's part of it, and the known-gap sessions' share of it."""

    window: dict[str, float]
    today: dict[str, float]
    gap: dict[str, float]


def _scoped(reader: PostgresCliAnalyticsReader, conn: Any) -> PostgresCliAnalyticsReader:
    """A reader bound to `conn`, as `build_day`'s is, so its temp table is visible to every statement on it."""
    scoped = PostgresCliAnalyticsReader(_ConnectionPair(None, [conn]), s_cap=reader._s_cap)
    scoped.set_rates(reader._rates_version)
    return scoped


# The connection, its two scoped readers and the two windows they read.
async def _from_live(  # noqa: PLR0913
    conn: Any,
    window: PostgresCliAnalyticsReader,
    part: PostgresCliAnalyticsReader,
    f: LocalAnalyticsFilter,
    today: LocalAnalyticsFilter,
    rate_of: Callable[[str], ModelRates],
) -> _Live:
    """The live statements over `conn` for the window `f` (on `window`) and for `today`, its last day (on `part`); the
    caller drops their temp tables. Today's selection also takes the sessions of the window's that started today: a
    window shorter than a day asks a session for a raw record of real work, the window and the start-day row do not, so
    live would otherwise leave out of today's part a session that both 30-day figures hold. The known-gap sessions' own
    figures are read over the window's selection cut down to them, only when there are any."""
    await window.materialize_sel(f)
    totals = await _figures(window, f, rate_of)
    await part.materialize_sel(today)
    if window._sel_temp and part._sel_temp:
        todays = _TODAYS_FROM_WINDOW.format(part=part._sel_temp[0], window=window._sel_temp[0])
        await conn.execute(todays, today.start_dt)
    today_totals = await _figures(part, today, rate_of)
    gap = dict.fromkeys(COMPARED, 0.0)
    sel = window._sel_temp[0] if window._sel_temp else None
    if sel and await conn.fetchval(_KNOWN_GAP_IN_SEL.format(sel=sel), _last_day_start(f)):
        await conn.execute(_ONLY_KNOWN_GAP.format(sel=sel), _last_day_start(f))
        gap = await _figures(window, f, rate_of)  # the window's figures of its known-gap sessions alone
    return _Live(totals, today_totals, gap)


async def _built(conn: Any, first: date, last: date) -> list[tuple[Any, Any]]:
    """When each stored day of `first..last` was last built."""
    return [(r["start_day"], r["built_at"]) for r in await conn.fetch(_BUILT_SQL, first, last)]


async def _figures(
    scoped: PostgresCliAnalyticsReader, f: LocalAnalyticsFilter, rate_of: Callable[[str], ModelRates]
) -> dict[str, float]:
    """The compared figures of the live statements over `scoped`'s selection, as `build_day` gathers them."""
    cohort = await gather_cohort(scoped, f, rate_of)
    overview = await gather_overview(scoped, f, rate_of)
    return {
        "sessions": float(sum(u.session_count for u in cohort.users.values())),
        "cost": float(overview.spend_cost),
        "turns": float(overview.turns),
        "tool_calls": float(overview.tool_calls),
        "dead_sessions": float(overview.dead_sessions),
        "input_tokens": float(overview.input_tokens),
        "output_tokens": float(overview.output_tokens),
        "cache_read_tokens": float(overview.cache_read_tokens),
        "cache_creation_tokens": float(overview.cache_creation_tokens),
        "cache_read_cost": float(overview.cache_read_cost),
    }


async def _served(  # noqa: PLR0913
    reader: PostgresCliAnalyticsReader,
    f: LocalAnalyticsFilter,
    today: LocalAnalyticsFilter,
    rate_of: Callable[[str], ModelRates],
    version: str,
    max_age_s: float,
    now: datetime,
) -> tuple[RollupOverview | None, RollupOverview | None]:
    """The window and today through the rollup's serve path. Called directly, not through the reader's
    `rollup_overview`, which answers None for a failed read (so a dashboard runs the live statements): here a failed
    read is a failed run, counted as such, not a window the rollup refused. At the run's `now`: a read that took its own
    later time would refuse a window whose end is no longer recent (`eligible`) once the run has taken that long."""
    token = request_stats.live_merge_allowed.set(True)  # the check is the heavy lane's own: it may merge live sessions
    try:
        served = await serve_overview(reader, f, rate_of, version, max_age_s=max_age_s, now=now)
        if served is None:
            return None, None
        return served, await serve_overview(reader, today, rate_of, version, max_age_s=max_age_s, now=now)
    finally:
        request_stats.live_merge_allowed.reset(token)


async def _compare_in_snapshot(  # noqa: PLR0913
    conn: Any,
    reader: PostgresCliAnalyticsReader,
    f: LocalAnalyticsFilter,
    today: LocalAnalyticsFilter,
    built: list[tuple[Any, Any]],
    rate_of: Callable[[str], ModelRates],
) -> ParityResult | tuple[bool, _Live]:
    """The pending-day check and every live read in one repeatable-read snapshot: a session that changes between them
    would otherwise show as a difference, the same one on every run while the data keeps moving. A skip, or whether
    a stored day is of an older shape and what live gave."""
    first, last = _window_days(f)
    window, part = _scoped(reader, conn), _scoped(reader, conn)
    cut_off = False
    try:
        async with conn.transaction(isolation="repeatable_read"):
            if await _built(conn, first, last - timedelta(days=1)) != built:
                return ParityResult("skipped", reason=REASON_REBUILT)
            # A session of an earlier day that gained activity today is in that day's stored row only once the day is
            # rebuilt (at most every `10 x MIN_REBUILD_S`), while today's part reads it live: the difference is the
            # rebuild in progress, so while a past day waits for it the run compares nothing.
            if await pending_days(conn, first, last - timedelta(days=1)):
                return ParityResult("skipped", reason=REASON_PENDING_DAY)
            shape_mixed = bool(await conn.fetchval(_SHAPES_SQL, first, last, ROLLUP_SHAPE))
            return shape_mixed, await _from_live(conn, window, part, f, today, rate_of)
    except asyncio.CancelledError:
        # Cut off by the run's timeout: the caller closes the connection, and its temp tables go with it. A drop now
        # would run past the time limit (a timeout cancels once).
        cut_off = True
        raise
    finally:
        # After the snapshot ends: inside an aborted one the drop would fail and close the connection, and the
        # transaction's exit would then replace the run's own error with an InterfaceError. A rolled-back snapshot has
        # already discarded the tables it created.
        if not cut_off:
            await part._drop_sel(conn)
            await window._drop_sel(conn)


def _rates_moved(reader: PostgresCliAnalyticsReader, version: str) -> bool:
    """Whether the catalog's rates version is no longer `version`, the one the check started with."""
    current = getattr(reader, "_rates_version", None)
    return current is not None and current() != version


def _differs(name: str, rollup: float, live: float) -> bool:
    # Relative as well: the figures are window sums less today's, so float cancellation grows with the spend.
    if name not in _MONEY:
        return rollup != live
    return abs(rollup - live) > max(COST_TOLERANCE, COST_RELATIVE_TOLERANCE * abs(live))


# Explicit collaborators, injected so the check stays read-only.
async def compare_last_30_days(  # noqa: PLR0913
    reader: PostgresCliAnalyticsReader,
    conn: Any,
    rate_of: Callable[[str], ModelRates],
    version: str | None,
    now: datetime,
    max_age_s: float,
) -> ParityResult:
    """Compares the rollup with the live statements over the last 30 days up to `now`. Skipped (never a match) when
    there is no rates `version`, the window is not one the rollup answers (`eligible`), or the rollup read answers None
    (a day missing, built under other rates or stale: the live statements would serve it, so there is nothing to
    compare). Writes nothing."""
    if not version:
        return ParityResult("skipped", reason="rates")
    f = _window_filter(now)
    if not eligible(f, now):
        return ParityResult("skipped", reason="eligibility")
    # Today's row of the rollup is up to `max_age_s` old and the live statements read now, so what today gained
    # meanwhile would show as a steady mismatch: both sides are compared without today's part
    # (the window less today alone).
    today = _today_filter(f)
    first, last = _window_days(f)
    # The rollup side is read on pool connections before the snapshot opens: a past day rebuilt in between would leave
    # no pending day inside it, and its old stored row would be compared with live figures it was not built from.
    built = await _built(conn, first, last)
    served, served_today = await _served(reader, f, today, rate_of, version, max_age_s, now)
    if served is None or served_today is None:
        return ParityResult("skipped", reason="rollup_refused")
    # Today's row read by the two rollup reads must be the same one, or a newer today is taken from an older window.
    # Checked here, not in the snapshot: today is rebuilt often, and only the two reads must agree on it.
    built_today, built = [b for b in built if b[0] == last], [b for b in built if b[0] != last]
    if await _built(conn, last, last) != built_today:
        return ParityResult("skipped", reason=REASON_REBUILT)
    in_snapshot = await _compare_in_snapshot(conn, reader, f, today, built, rate_of)
    if isinstance(in_snapshot, ParityResult):
        return in_snapshot
    shape_mixed, live_read = in_snapshot
    if _rates_moved(reader, version):
        # The rollup read takes the reader's version, the live read prices with the catalog as it is now: a catalog
        # change while the check read would show as a difference in the money.
        return ParityResult("skipped", reason="rates")
    rollup = _less(_from_rollup(served), _from_rollup(served_today))
    live = _less(live_read.window, live_read.today)
    diffs = {k: (rollup[k], live[k]) for k in COMPARED if _differs(k, rollup[k], live[k])}
    if not diffs:
        return ParityResult("match", shape_mixed=shape_mixed)
    gap = int(live_read.gap["sessions"]) if _is_known_gap(rollup, live, live_read.gap) else 0
    return ParityResult("mismatch", diffs=diffs, shape_mixed=shape_mixed, known_gap_sessions=gap)
