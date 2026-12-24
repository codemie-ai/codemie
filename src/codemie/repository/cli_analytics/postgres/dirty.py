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

"""Which rollup slices new rows invalidate: the contract between ingest and the refresher.

Ingest queues a `(day, session)` key with a bitmask of rollup families; the refresher
recomputes those families for that slice from raw rows (see rollups.py).
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import date, datetime, time, timedelta, timezone
from enum import IntFlag
from typing import Any

from codemie.repository.cli_analytics.postgres.agent_call_attribution import AGENT_CALL_TOOLS
from codemie.repository.cli_analytics.postgres.hook_row_sql import SUBAGENT_SESSION_PLATFORMS
from codemie.repository.cli_analytics.postgres.otlp import DecodedBatch, HookRow, LogRow, MetricRow, SpanRow, UsageRow
from codemie.repository.cli_analytics.vocabulary import ROLLUP_METRICS, SKILL_DISPATCH_EVENT, EventKind, SpanKind


# The user rollup's per-day dirty mark (`user_rollup_day_state.touched`), for the sessions whose stored facts changed:
# the refresher's recompute and the price meta sweep (rollups.py) both count a session through it.
# One more recompute on the start day of each of the sessions (`$1`) and on each of the days `$2` (the previous start
# days of sessions whose start moved, which `session_dims` no longer shows): the user rollup (`user_rollup`) rebuilds
# a day whose `touched` differs from the `built_touched` its build recorded. A day without a state row gets one the
# rollup job reads as never built (no rates version). In day order, so two transactions take the row locks the same way.
TOUCH_USER_ROLLUP_DAYS = """
INSERT INTO user_rollup_day_state (start_day, sessions, active, last_sum, cost_sum, ident_sum, class_sum,
                                   rates_version, touched)
SELECT x.day, 0, 0, 0, 0, 0, 0, '', 1
FROM (SELECT (started_at AT TIME ZONE 'UTC')::date AS day
      FROM session_dims WHERE session_id = ANY($1::text[]) AND started_at IS NOT NULL
      UNION
      SELECT unnest($2::date[])) x
ORDER BY x.day
ON CONFLICT (start_day) DO UPDATE SET touched = user_rollup_day_state.touched + 1"""


async def touch_user_rollup_days(
    conn: Any, session_ids: Sequence[str], extra_days: Sequence[date] = (), statement_timeout: float | None = None
) -> None:
    """Count a change on the start day of every session of `session_ids`, and on `extra_days`, so the user rollup
    rebuilds the day. Not bounded here: the caller wraps the call in `asyncio.timeout`, inside its savepoint. A caller
    under a raised `SET LOCAL statement_timeout` passes its limit as `statement_timeout`: without it asyncpg would
    apply the pool's command timeout."""
    if session_ids or extra_days:
        await conn.execute(
            TOUCH_USER_ROLLUP_DAYS, sorted(set(session_ids)), sorted(set(extra_days)), timeout=statement_timeout
        )


class RollupFamily(IntFlag):
    LOG_FACTS = 1  # cost_daily, slash commands in invocations_hourly, session_skills
    DIMENSIONS = 2  # session_dims
    SPAN_FACTS = 4  # turns_daily, tool_facts_daily, session_files_daily, invocations_hourly
    METRIC_FACTS = 8  # lines_daily, active_time_daily
    USAGE_FACTS = 16  # usage rollups (usage_requests rows, api_request logs, subagent usage hooks)
    SESSION = 32  # per-session rollups, marked for every record that carries a session id


_LOG_KINDS = frozenset({EventKind.API_REQUEST, EventKind.USER_PROMPT, EventKind.SKILL_ACTIVATED})
_TURN_LOG_KINDS = frozenset({EventKind.API_REQUEST, EventKind.USER_PROMPT, EventKind.API_ERROR})
_SPAN_KINDS = frozenset({SpanKind.TOOL, SpanKind.TOOL_EXECUTION, SpanKind.INTERACTION})
_ROLLUP_METRICS = frozenset(ROLLUP_METRICS)
# A tool span and its execution span can fall on both sides of midnight; the tool's hourly
# success is recomputed on its own day, so a span this close to midnight also marks the day before.
_CROSS_MIDNIGHT = timedelta(hours=1)

_TOOL_END = "agent.tool.end"

# Hook types that mark SPAN_FACTS, on their own day and the day of `ts - 1 h`, like spans.
_SPAN_HOOK_TYPES = frozenset(
    {
        "agent.tool.start",
        _TOOL_END,
        "agent.tool.error",
        "agent.tool.denied",
        "agent.subagent.start",
        "agent.skill.dispatch",
    }
)
_PROMPT_SUBMIT = "agent.prompt.submit"
_SUBAGENT_START = "agent.subagent.start"
_SUBAGENT_USAGE = "agent.subagent.usage"
# An api_request without a request_id this close to midnight also marks the neighbouring day (bounds
# inclusive): the window in which the recompute matches it with a transcript request by fingerprint.
_MIDNIGHT = timedelta(seconds=5)
# The lines of one transcript request can lie on both sides of midnight; the recompute reads a
# day's usage_requests rows this far past its edges (rollups.py), and a usage_requests row this
# close to midnight also marks the neighbouring day (bounds inclusive). The recompute also pairs a
# transcript request and an OTel record by request_id across midnight when both lie this close to
# it, so an api_request with a request_id marks the neighbouring day within the same reach.
# One constant for all three.
USAGE_REQUEST_REACH = timedelta(hours=1)

DirtyKeys = dict[tuple[date, str], int]


def _mark(keys: DirtyKeys, day: date, session_id: str, family: RollupFamily) -> None:
    keys[(day, session_id)] = keys.get((day, session_id), 0) | int(family)


def _neighbour(day: date, days: int) -> date | None:
    """The day `days` away from `day`; None past the calendar's first or last day. A client may date
    an event anywhere in years 1 to 9999, and there is no neighbouring day to mark beyond them."""
    try:
        return day + timedelta(days=days)
    except OverflowError:
        return None


def _mark_near_midnight(keys: DirtyKeys, day: date, ts: datetime, session_id: str, mask: int, reach: timedelta) -> None:
    """Mark `mask` on `day`, and on the neighbouring day when `ts` is within `reach` of that midnight."""
    mask = int(mask)
    keys[(day, session_id)] = keys.get((day, session_id), 0) | mask
    since_midnight = ts - datetime.combine(day, time.min, tzinfo=timezone.utc)
    if since_midnight <= reach:
        neighbour = _neighbour(day, -1)
    elif timedelta(days=1) - since_midnight <= reach:
        neighbour = _neighbour(day, 1)
    else:
        return
    if neighbour is not None:
        keys[(neighbour, session_id)] = keys.get((neighbour, session_id), 0) | mask


def _mark_next_day_near_midnight(keys: DirtyKeys, day: date, ts: datetime, session_id: str) -> None:
    """Mark SPAN_FACTS on the day after `day` when `ts` is within 1 h before its midnight: the denied-call gate's
    evidence of a call lies up to 1 h before the call, so it may sit on the day before the call's."""
    following = _neighbour(day, 1)
    if following is None:
        return
    to_midnight = datetime.combine(following, time.min, tzinfo=timezone.utc) - ts
    if to_midnight <= _CROSS_MIDNIGHT:
        _mark(keys, following, session_id, RollupFamily.SPAN_FACTS)


def _mark_log(keys: DirtyKeys, log: LogRow) -> None:
    mask = 0
    if log.event_kind in _LOG_KINDS:
        mask |= RollupFamily.LOG_FACTS
    if log.event_kind == EventKind.API_REQUEST:
        mask |= RollupFamily.USAGE_FACTS
    if log.session_id:
        mask |= RollupFamily.SESSION
    if not mask:
        return
    mask = int(mask)  # a plain int: an IntFlag is iterable and asyncpg would encode it as a nested array
    if log.event_kind == EventKind.API_REQUEST:
        reach = USAGE_REQUEST_REACH if log.request_id else _MIDNIGHT
        _mark_near_midnight(keys, log.day, log.ts, log.session_id, mask, reach)
    else:
        keys[(log.day, log.session_id)] = keys.get((log.day, log.session_id), 0) | mask
    if log.event_kind in _TURN_LOG_KINDS and log.session_id:
        # Whether an interaction span is a turn depends on its user_prompt and on a request that may arrive in
        # a later batch; either re-counts the span's day, which lies on either side of midnight within the reach.
        turn = RollupFamily.SPAN_FACTS | RollupFamily.SESSION
        _mark_near_midnight(keys, log.day, log.ts, log.session_id, int(turn), _CROSS_MIDNIGHT)


def _mark_usage(keys: DirtyKeys, row: UsageRow) -> None:
    mask = RollupFamily.LOG_FACTS | RollupFamily.USAGE_FACTS
    if row.session_id:
        mask |= RollupFamily.SESSION
    _mark_near_midnight(keys, row.day, row.ts, row.session_id, int(mask), USAGE_REQUEST_REACH)


def _is_skill_initiator(hook: HookRow) -> bool:
    """A hook event a skill's fork is deduped against; the fork may start on the next day."""
    return hook.event_type == SKILL_DISPATCH_EVENT or (
        hook.event_type in ("agent.tool.start", _TOOL_END) and hook.tool_name == "Skill"
    )


def _is_finished_dispatch(hook: HookRow) -> bool:
    """A finished agent-call (AGENT_CALL_TOOLS) or Skill call of any client: the denied-call gate's evidence lies up to
    1 day after the call, and a fork's Skill initiator up to 1 day after the fork, so the call's or fork's day may
    be the day before, at any time of day."""
    return hook.event_type in (_TOOL_END, "agent.tool.error") and hook.tool_name in (*AGENT_CALL_TOOLS, "Skill")


def _mark_span_hook(keys: DirtyKeys, hook: HookRow) -> None:
    _mark(keys, hook.day, hook.session_id, RollupFamily.SPAN_FACTS)
    if hook.ts - datetime.combine(hook.day, time.min, tzinfo=timezone.utc) < _CROSS_MIDNIGHT:
        previous = _neighbour(hook.day, -1)
        if previous is not None:
            _mark(keys, previous, hook.session_id, RollupFamily.SPAN_FACTS)
    if _is_skill_initiator(hook):
        _mark_near_midnight(keys, hook.day, hook.ts, hook.session_id, int(RollupFamily.SPAN_FACTS), _CROSS_MIDNIGHT)
    if _is_finished_dispatch(hook):
        previous = _neighbour(hook.day, -1)
        if previous is not None:
            _mark(keys, previous, hook.session_id, RollupFamily.SPAN_FACTS)
        _mark_next_day_near_midnight(keys, hook.day, hook.ts, hook.session_id)


def carries_lines(hook: HookRow) -> bool:
    """An agent.tool.end with a numeric lines_added: its session takes its lines from these hook events."""
    if hook.event_type != _TOOL_END or not hook.session_id or not hook.attrs:
        return False
    attrs = json.loads(hook.attrs)
    if not isinstance(attrs, dict):
        return False
    lines = attrs.get("lines_added")
    return isinstance(lines, (int, float)) and not isinstance(lines, bool)


def _mark_hook(keys: DirtyKeys, hook: HookRow) -> None:
    if not hook.session_id:
        return
    _mark(keys, hook.day, hook.session_id, RollupFamily.DIMENSIONS | RollupFamily.SESSION)
    if hook.event_type == _PROMPT_SUBMIT:
        # A late prompt hook decides whether an interaction span of its session is a turn (an auto prompt, or the
        # hook a prompt with no model request needs): it re-counts the span's day, on either side of midnight
        # within the reach.
        _mark_near_midnight(keys, hook.day, hook.ts, hook.session_id, int(RollupFamily.SPAN_FACTS), _CROSS_MIDNIGHT)
    elif hook.event_type in _SPAN_HOOK_TYPES:
        _mark_span_hook(keys, hook)
        if carries_lines(hook):
            _mark(keys, hook.day, hook.session_id, RollupFamily.METRIC_FACTS)
        if _names_subagent_session(hook):
            # session_dims.is_subagent of the named session is set by this event, which lies in another session.
            _mark(keys, hook.day, hook.agent_id, RollupFamily.SESSION)
    elif hook.event_type == _SUBAGENT_USAGE:
        _mark(keys, hook.day, hook.session_id, RollupFamily.USAGE_FACTS)


def _names_subagent_session(hook: HookRow) -> bool:
    """The Python twin of `hook_row_sql.names_subagent_session`."""
    if (
        hook.event_type != _SUBAGENT_START
        or not hook.session_id
        or not hook.agent_id
        or hook.agent_id == hook.session_id
    ):
        return False
    attrs = json.loads(hook.attrs) if hook.attrs else None
    return isinstance(attrs, dict) and attrs.get("platform") in SUBAGENT_SESSION_PLATFORMS


def _mark_span(keys: DirtyKeys, span: SpanRow) -> None:
    if span.span_kind in _SPAN_KINDS:
        _mark(keys, span.day, span.session_id, RollupFamily.SPAN_FACTS)
        _mark(keys, (span.ts - _CROSS_MIDNIGHT).date(), span.session_id, RollupFamily.SPAN_FACTS)
        if span.span_kind == SpanKind.TOOL_EXECUTION:
            # the denied-call gate's evidence of a call up to 1 day before, at any time of day
            previous = _neighbour(span.day, -1)
            if previous is not None:
                _mark(keys, previous, span.session_id, RollupFamily.SPAN_FACTS)
            _mark_next_day_near_midnight(keys, span.day, span.ts, span.session_id)
        if span.span_kind == SpanKind.TOOL and span.skill_name:
            _mark_near_midnight(keys, span.day, span.ts, span.session_id, int(RollupFamily.SPAN_FACTS), _CROSS_MIDNIGHT)
    if span.session_id:
        _mark(keys, span.day, span.session_id, RollupFamily.SESSION)


def _mark_metric(keys: DirtyKeys, point: MetricRow) -> None:
    if point.metric_name in _ROLLUP_METRICS:
        _mark(keys, point.day, point.session_id, RollupFamily.METRIC_FACTS)
    if point.session_id:
        _mark(keys, point.day, point.session_id, RollupFamily.SESSION)


def dirty_keys(batch: DecodedBatch) -> DirtyKeys:
    """The (day, session) slices whose rollups must be recomputed after storing `batch`."""
    keys: DirtyKeys = {}
    for log in batch.logs:
        _mark_log(keys, log)
    for row in batch.usage:
        _mark_usage(keys, row)
    for hook in batch.hooks:
        _mark_hook(keys, hook)
    for span in batch.spans:
        _mark_span(keys, span)
    for point in batch.metrics:
        _mark_metric(keys, point)
    return keys
