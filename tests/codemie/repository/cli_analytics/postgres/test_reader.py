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

"""PostgreSQL reader: parameter building, row normalisation, time windows and the SQL of each query."""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from codemie.repository.cli_analytics.filters import LocalAnalyticsFilter
from codemie.repository.cli_analytics.ports import SESSION_PAGE_SORTS, CliAnalyticsReader, ModelRates
from codemie.repository.cli_analytics.postgres import session_derived
from codemie.repository.cli_analytics.postgres.agent_call_attribution import (
    agent_call_ids_cte,
    agent_call_scope,
    agent_call_span_end,
    takes_parent,
)
from codemie.repository.cli_analytics.postgres.fork_attribution import dispatch_fork_candidate, executed_tool_span
from codemie.repository.cli_analytics.postgres.hook_row_sql import tool_response_agent_id
from codemie.repository.cli_analytics.postgres.inline_skill_attribution import pair_split
from codemie.repository.cli_analytics.postgres.otlp import MAX_KEY_BYTES
from codemie.repository.cli_analytics.postgres.reader import (
    _C,
    _DESKTOP_ENTRYPOINTS_SQL,
    _RAW_RETENTION_DAYS,
    _activity_exists,
    _is_listed,
    _ms,
    PostgresCliAnalyticsReader,
    _text_array,
    model_token_groups,
    normalise,
    positional,
    rates_params,
    session_cost_key_sql,
    truncate_to_ms,
    window_params,
)
from codemie.repository.cli_analytics.postgres.cost_key_sql import EFFECTIVE_RATES_JOIN
from codemie.repository.cli_analytics.postgres.real_work_sql import real_work_filter
from codemie.repository.cli_analytics.postgres.rollups import (
    _MATCH,
    _MATCH_PARTIAL,
    _TIER_2_MATCH,
    _TIER_3_MATCH,
    _TIER_3_RANKING,
    _attr_ms,
    _candidates,
    _one_to_one,
)
from codemie.repository.cli_analytics.postgres.session_page_sql import SORT_KEYS_ENABLED_SQL
from codemie.repository.cli_analytics.postgres.stored_mode import GROUPS_ENABLED_SQL
from codemie.repository.cli_analytics.postgres.session_derived import (
    CLASSIFIER_NAMES_SQL,
    classifier_names_by_session_sql,
)
from codemie.repository.cli_analytics.scope import (
    ViewerScope,
    normalise_project_origin,
    normalise_subscription_type,
    sql_list_condition,
    sql_norm,
    sql_personal_billed,
    sql_private,
    sql_project_origin,
    sql_subscription_type,
)
from codemie.repository.cli_analytics.vocabulary import ACTIVITY_HOOK_TYPES, DIMENSION_HOOK_TYPES
from tests.codemie.repository.cli_analytics.support.contracts import assert_implements_port, port_methods
from tests.codemie.repository.cli_analytics.support.scopes import DETAIL_SCOPE, EXCLUDE_SCOPE

UTC = timezone.utc


def _flt(**kwargs) -> LocalAnalyticsFilter:
    kwargs.setdefault("scope", EXCLUDE_SCOPE)
    return LocalAnalyticsFilter(start_dt=datetime(2026, 9, 1, 8, 30), end_dt=datetime(2026, 9, 8, 17, 45), **kwargs)


def test_reader_implements_the_reader_port():
    assert_implements_port(PostgresCliAnalyticsReader, CliAnalyticsReader)


def test_named_parameters_become_positional_in_first_use_order():
    sql, args = positional("SELECT $b, $a::text, $b", {"a": 1, "b": 2, "unused": 3})

    assert sql == "SELECT $1, $2::text, $1"
    assert args == [2, 1]


def test_a_missing_parameter_fails_loudly():
    with pytest.raises(KeyError):
        positional("SELECT $nope", {})


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (datetime(2026, 9, 1, 12, tzinfo=timezone(timedelta(hours=2))), datetime(2026, 9, 1, 10)),
        (datetime(2026, 9, 1, 12), datetime(2026, 9, 1, 12)),
        (Decimal("42"), 42),
        (Decimal("0.125"), 0.125),
        (date(2026, 9, 1), date(2026, 9, 1)),
        (["a", "b"], ["a", "b"]),
        (None, None),
        (1.5, 1.5),
    ],
)
def test_values_are_normalised_to_the_port_row_contract(value: object, expected: object) -> None:
    result = normalise(value)

    assert result == expected
    assert type(result) is type(expected)


def test_window_bounds_are_truncated_to_milliseconds_and_naive_means_utc():
    assert truncate_to_ms(datetime(2026, 9, 1, 8, 30, 0, 123999)) == datetime(2026, 9, 1, 8, 30, 0, 123000, tzinfo=UTC)
    assert truncate_to_ms(datetime(2026, 9, 1, 10, tzinfo=timezone(timedelta(hours=2)))) == datetime(
        2026, 9, 1, 8, tzinfo=UTC
    )


def test_window_params_carry_the_bounds_and_filters():
    p = window_params(_flt(users=["Dev@X.com"], projects=["p"], repositories=["r"], branch="main"))

    assert "d0" not in p and "d1" not in p
    assert p["start_dt"] == datetime(2026, 9, 1, 8, 30, tzinfo=UTC)
    assert (p["users"], p["projects"], p["repositories"], p["branch"]) == (["dev@x.com"], ["p"], ["r"], "main")


def test_window_params_for_deny_all_carry_no_filter_values():
    p = window_params(_flt(deny_all=True, projects=["p"]))

    assert set(p) - {"scope_viewer"} == {"start_dt", "end_dt"}


@pytest.mark.asyncio
async def test_skill_names_for_no_session_run_no_query():
    class NoEngine:
        @asynccontextmanager
        async def acquire(self, timeout=None):
            raise AssertionError("no query expected")
            yield

    assert await PostgresCliAnalyticsReader(NoEngine()).get_skill_names_by_session([], scope=DETAIL_SCOPE) == []  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_skill_names_read_session_dims_with_the_sql_of_the_classifier():
    # The list and details views must see the skills the delivery framework column is derived from: a
    # session known only from hooks has its skills in session_dims.skills, not in session_skills.
    recorder = _SqlRecorder()

    await PostgresCliAnalyticsReader(recorder).get_skill_names_by_session(["s1", "s2", "s1"], scope=DETAIL_SCOPE)  # type: ignore[arg-type]

    (sql,) = recorder.statements
    text = " ".join(sql.split())
    assert "FROM session_dims sd WHERE sd.session_id = ANY($1::text[])" in text
    assert " ".join(CLASSIFIER_NAMES_SQL.split()) in text
    assert " ".join(session_derived._READ.split()).count(" ".join(CLASSIFIER_NAMES_SQL.split())) == 1
    names_sql = " ".join(CLASSIFIER_NAMES_SQL.split())
    # One unconditional union: the summary timestamp no longer switches sources off.
    assert "CASE WHEN sd.summary_ts" not in names_sql
    assert "summary_ts" not in names_sql
    for fragment in (
        "session_skills",
        "invocations_hourly",
        "i.kind IN (2, 4)",
        "jsonb_array_elements( CASE WHEN jsonb_typeof(sd.commands) = 'array' THEN sd.commands END)",
        "jsonb_typeof(c) = 'string'",
    ):
        assert fragment in names_sql
    # The dispatch and slash-command names have a lower bound only (one hour before the session start, none when the
    # start is unknown); a later row stays, because the dimension hooks that fill `started_at` can end long before.
    assert names_sql.count("i.hour") == 1
    assert (
        "i.hour >= coalesce(date_trunc('hour', sd.started_at) - interval '1 hour', '-infinity'::timestamptz)"
        in names_sql
    )


@pytest.mark.asyncio
async def test_skill_names_bind_the_distinct_session_ids_and_answer_an_empty_list_for_none():
    recorder = _ArgRecorder()

    await PostgresCliAnalyticsReader(recorder).get_skill_names_by_session(["s2", "s1", "s2"], scope=DETAIL_SCOPE)  # type: ignore[arg-type]

    assert recorder.args == [(["s2", "s1"], "admin@x.com")]
    text = " ".join(recorder.statements[0].split())
    # The five sources of the union and the guard that keeps a non-array `commands` from raising.
    assert text.count("UNION") == 4
    for source in (
        "FROM session_skills ss",
        "FROM invocations_hourly i",
        "FROM jsonb_object_keys(CASE WHEN jsonb_typeof(sd.skills) = 'object' THEN sd.skills END) s (name)",
        "FROM jsonb_object_keys(CASE WHEN jsonb_typeof(sd.agents) = 'object' THEN sd.agents END) a (name)",
        "CASE WHEN jsonb_typeof(sd.commands) = 'array' THEN sd.commands END) c WHERE jsonb_typeof(c) = 'string'",
    ):
        assert source in text
    assert "ARRAY[]::text[]) AS skill_names" in text


def test_deny_all_selects_no_session():
    assert " AND false" in PostgresCliAnalyticsReader._sessions_cte(_flt(deny_all=True))
    assert " AND false" not in PostgresCliAnalyticsReader._sessions_cte(_flt())
    assert PostgresCliAnalyticsReader._scope(_flt(deny_all=True)) != ""


def test_filters_become_array_parameters():
    cte = PostgresCliAnalyticsReader._sessions_cte(_flt(users=["u"], projects=["p"], repositories=["r"], branch="b"))

    assert "lower(user_email) = ANY($users::text[])" in cte
    assert "project_name = ANY($projects::text[])" in cte
    assert "repository = ANY($repositories::text[])" in cte
    assert "branch = $branch::text" in cte


def test_project_unattributed_selects_sessions_without_a_project():
    cte = PostgresCliAnalyticsReader._sessions_cte(_flt(project_unattributed=True))

    assert "project_name = ''" in cte
    assert "ANY($projects" not in cte


def test_project_unattributed_wins_over_the_projects_filter():
    cte = PostgresCliAnalyticsReader._sessions_cte(_flt(projects=["p"], project_unattributed=True))

    assert "project_name = ''" in cte
    assert "ANY($projects" not in cte


# ── session scope of every windowed query ──

_FACT_TABLES = (
    "cost_daily",
    "session_usage",
    "lines_daily",
    "active_time_daily",
    "turns_daily",
    "tool_facts_daily",
    "session_files_daily",
    "invocations_hourly",
    "session_skills",
    "log_events",
    "spans",
    "hook_events",
    "metric_points",
)
_FACT_REFERENCE = re.compile(rf"\b(?:FROM|JOIN)\s+(?:{'|'.join(_FACT_TABLES)})\b")
_DECLARED = re.compile(
    r"\b(?:FROM|JOIN)\s+(\w+)(?:\s+(?:AS\s+)?(?!WHERE\b|ON\b|JOIN\b|GROUP\b|LEFT\b)(\w+))?|\)\s+(?:AS\s+)?(\w+)"
)
_QUALIFIED = re.compile(r"\b([a-z_]\w*)\.[a-z_]\w*")
# `live` is selected from `sel` (the sessions of a stored read computed by today's statement): the same scope
# `selp` is `sel` narrowed to the repositories of a Repositories page
# `live` and `unread` (the stored cost models statement) are built from `sel` alone, so they carry its scope.
_SCOPE_SUBQUERIES = (
    "SELECT session_id FROM sel",
    "SELECT session_id FROM live",
    "SELECT session_id FROM selp",
    "SELECT session_id FROM unread",
)


class _Block:
    """A parenthesised part of a statement: its own text, with nested blocks as `(#n)`."""

    def __init__(self) -> None:
        self.text = ""
        self.children: list[_Block] = []


def _blocks(sql: str) -> list[_Block]:
    root, stack, blocks = _Block(), [], []
    current = root
    for char in re.sub(r"'[^']*'", "''", sql):  # no literal can hide a parenthesis or a dot
        if char == "(":
            child = _Block()
            current.text += f"(#{len(current.children)})"
            current.children.append(child)
            stack.append(current)
            current = child
        elif char == ")":
            blocks.append(current)
            current = stack.pop()
        else:
            current.text += char
    return [root, *blocks]


def _unscoped_fact_branches(sql: str) -> list[str]:
    """UNION branches reading a fact table without the `sel` session scope.

    A branch is scoped by `... IN (SELECT session_id FROM sel)` or by joining `sel`; a
    correlated subquery (naming an alias of the query around it) is scoped by that query.
    """
    unscoped = []
    for block in _blocks(sql):
        for branch in re.split(r"\bUNION(?:\s+ALL)?\b", block.text):
            if not _FACT_REFERENCE.search(branch):
                continue
            nested = [" ".join(child.text.split()) for child in block.children]
            scoped = any(
                f"(#{i})" in branch and text in _SCOPE_SUBQUERIES for i, text in enumerate(nested)
            ) or re.search(r"\b(?:FROM|JOIN)\s+selp?\b", branch)
            # FROM in PostgreSQL's NULL-safe comparison does not introduce a table alias.
            declarations = re.sub(r"\bIS\s+(?:NOT\s+)?DISTINCT\s+FROM\b", "NULL_SAFE_COMPARISON", branch)
            declared = {name for match in _DECLARED.finditer(declarations) for name in match.groups() if name}
            correlated = any(alias not in declared for alias in _QUALIFIED.findall(branch))
            if not (scoped or correlated):
                unscoped.append(" ".join(branch.split()))
    return unscoped


@pytest.mark.parametrize("comparison", ["IS DISTINCT FROM", "IS NOT DISTINCT FROM"])
def test_fact_scope_recognizes_null_safe_correlations(comparison):
    correlated = (
        "SELECT 1 FROM log_events cm WHERE cm.session_id = r.session_id " f"AND cm.span_id {comparison} r.span_id"
    )
    unscoped = (
        "SELECT 1 FROM log_events cm WHERE cm.session_id = cm.session_id " f"AND cm.span_id {comparison} cm.span_id"
    )
    assert _unscoped_fact_branches(correlated) == []
    assert _unscoped_fact_branches(unscoped) == [unscoped]


class _SqlRecorder:
    def __init__(self) -> None:
        self.statements: list[str] = []

    @asynccontextmanager
    async def acquire(self, timeout=None):
        yield self

    @asynccontextmanager
    async def transaction(self, **_options):
        yield self

    async def fetch(self, sql, *args):
        self.statements.append(sql)
        return []


# plus the get_session_detail_* queries
_NOT_WINDOWED = (
    "materialize_sel",
    "materialize_files",
    "rollup_users",  # reads the rollup tables of the start days, not `sel`
    "rollup_cost",
    "rollup_overview",
    "rollup_efficiency",
    "rollup_tools",
    "rollup_repository_ranking",
    "rollup_project_page",
    "get_skill_names_by_session",
    "authorize_session",
    "get_session_page",
    "get_cost_page",
    "get_project_page",
    "get_framework_page",
    "get_framework_sessions",
)


class _PageRecorder(_SqlRecorder):
    """`get_session_page` reads the one row its aggregate always returns."""

    async def fetch(self, sql, *args):
        await super().fetch(sql, *args)
        return [] if "count(*) OVER ()" in sql else [{"total": 0, "session_ids": [], "flags": "[]"}]


class _ArgsRecorder(_SqlRecorder):
    """Also keeps the bound arguments of each statement."""

    def __init__(self) -> None:
        super().__init__()
        self.args: list[tuple] = []

    async def fetch(self, sql, *args):
        self.args.append(args)
        return await super().fetch(sql, *args)


class _ProjectPageRecorder(_SqlRecorder):
    """`get_project_page` reads the one row its aggregate always returns."""

    def __init__(self, row: dict | None = None) -> None:
        super().__init__()
        self.args: list[tuple] = []
        self.row = row or {
            "total": 0,
            "project_names": [],
            "session_ids": [],
            "unattributed_session_ids": [],
            "matched_session_ids": None,
            "flags": "[]",
        }

    async def fetch(self, sql, *args):
        await super().fetch(sql, *args)
        self.args.append(args)
        return [self.row]


_PAGE = {"page": 1, "per_page": 20}
# Every windowed query as the session list calls it: the plain ports, the cost-less facts and the SQL pages.
_WINDOWED_CALLS = [
    *[
        pytest.param(name, {}, id=name)
        for name in port_methods(CliAnalyticsReader)
        if name not in _NOT_WINDOWED
        and name not in ("get_cost_money", "get_users_money_page")
        and not name.startswith("get_session_detail_")
    ],
    pytest.param("get_cost_money", {"rates": [ModelRates(model="m", input=1e-6)]}, id="get_cost_money"),
    pytest.param(
        "get_users_money_page",
        {"rates": [ModelRates(model="m", input=1e-6)], "limit": 10, "offset": 0},
        id="get_users_money_page",
    ),
    pytest.param("get_session_cost_facts", {"include_costless": True}, id="get_session_cost_facts-include_costless"),
    pytest.param("get_repository_ranking", {"include_branches": True}, id="get_repository_ranking-branches"),
    pytest.param(
        "get_repository_ranking", {"include_branches": True, "search": "repo"}, id="get_repository_ranking-search"
    ),
    pytest.param(
        "get_repository_facts", {"repositories": ["repo-a"], "unattributed": True}, id="get_repository_facts-page"
    ),
    pytest.param("get_repository_facts", {"include_branches": True}, id="get_repository_facts-branches"),
    pytest.param("get_session_page", {"sort_by": "start_time", **_PAGE}, id="get_session_page-start_time"),
    pytest.param(
        "get_session_page",
        {"sort_by": "ctx_per_call", "search": "a%b", "is_unattributed": True, **_PAGE},
        id="get_session_page-ctx_per_call",
    ),
    pytest.param(
        "get_session_page",
        {"sort_by": "cost_usd", "rates": [ModelRates(model="m", input=1e-6)], **_PAGE},
        id="get_session_page-cost_usd",
    ),
    pytest.param(
        "get_cost_page",
        {"rates": [ModelRates(model="m", input=1e-6)], "search": "a%b", **_PAGE},
        id="get_cost_page",
    ),
    pytest.param(
        "get_project_page",
        {"rates": [ModelRates(model="m", input=1e-6)], "search": "a%b", **_PAGE},
        id="get_project_page",
    ),
    pytest.param(
        "get_framework_page",
        {
            "sort_by": "cost_usd",
            "matching": lambda sets: sets,
            "rates": [ModelRates(model="m", input=1e-6)],
            **_PAGE,
        },
        id="get_framework_page-cost_usd",
    ),
    pytest.param(
        "get_framework_page",
        {"sort_by": "start_time", "matching": lambda sets: sets, "rates": [], **_PAGE},
        id="get_framework_page-start_time",
    ),
]


async def _call(method: str, kwargs: dict, filters: dict) -> list[str]:
    recorder = (
        _PageRecorder()
        if method in ("get_session_page", "get_cost_page")
        else _ProjectPageRecorder()
        if method == "get_project_page"
        else _FrameworkRecorder()
        if method == "get_framework_page"
        else _SqlRecorder()
    )
    await getattr(PostgresCliAnalyticsReader(recorder), method)(_flt(**filters), **kwargs)  # type: ignore[arg-type]
    return recorder.statements


@pytest.mark.parametrize("filters", [{"deny_all": True}, {"projects": ["p"]}], ids=["deny_all", "projects"])
@pytest.mark.parametrize(("method", "kwargs"), _WINDOWED_CALLS)
@pytest.mark.asyncio
async def test_every_fact_a_windowed_query_reads_is_scoped_to_the_selected_sessions(method, kwargs, filters):
    # Missing in one branch, a project admin would see other projects' facts there.
    statements = await _call(method, kwargs, filters)

    assert statements
    for sql in statements:
        assert _unscoped_fact_branches(sql) == []


def test_the_scope_audit_finds_a_branch_without_the_scope():
    sql = (
        "WITH sel AS (SELECT session_id FROM session_dims) "
        "SELECT name FROM invocations_hourly WHERE kind = 1 AND session_id IN (SELECT session_id FROM sel) "
        "UNION ALL SELECT skill_name FROM spans WHERE span_kind = 3"
    )

    assert _unscoped_fact_branches(sql) == ["SELECT skill_name FROM spans WHERE span_kind = 3"]


# ── session-start window (the predicate lives in `sel`) ──


async def _sql_of(method: str, filters: dict | None = None, **kwargs) -> tuple[str, list]:
    recorder = _SqlRecorder()
    await getattr(PostgresCliAnalyticsReader(recorder), method)(_flt(**(filters or {})), **kwargs)  # type: ignore[arg-type]
    statements = [sql for sql in recorder.statements if sql != SORT_KEYS_ENABLED_SQL]  # the kill switch read
    assert len(statements) == 1
    return " ".join(statements[0].split()), statements


@pytest.mark.asyncio
async def test_the_overview_user_count_is_the_distinct_developers_of_sel_like_the_users_total():
    sql, _ = await _sql_of("get_overview_user_count")

    assert "SELECT count(DISTINCT developer) AS n FROM sel" in sql
    assert " developer" in sql.split("sel AS", 1)[1]  # `sel` carries the developer column


_START_DAY_UTC = "($start_dt::timestamptz AT TIME ZONE 'UTC')::date"
_END_DAY_UTC = "($end_dt::timestamptz AT TIME ZONE 'UTC')::date"
_FIRST_WHOLE_DAY_UTC = "(($start_dt::timestamptz AT TIME ZONE 'UTC') - interval '1 millisecond')::date + 1"
_LAST_WHOLE_DAY_UTC = "(($end_dt::timestamptz AT TIME ZONE 'UTC') + interval '1 millisecond')::date - 1"
_RAW_TABLES = ("hook_events", "usage_requests", "log_events", "spans", "metric_points")


def _any_activity(alias: str, days: tuple[str, str | None] | None = None) -> str:
    bound = ""
    if days:
        bound = f" AND ax.day >= {days[0]}" + (f" AND ax.day <= {days[1]}" if days[1] else "")
    tables = ("turns_daily", "tool_facts_daily", "cost_daily", "session_usage", "lines_daily")
    clauses = " OR ".join(
        f"EXISTS (SELECT 1 FROM {t} ax WHERE ax.session_id = {alias}.session_id{bound}"
        + (" AND (ax.lines_added <> 0 OR ax.lines_removed <> 0)" if t == "lines_daily" else "")
        + ")"
        for t in tables
    )
    return f"({clauses})"


# a session that started in the window is admitted for activity from the window's first day on, not for any activity ever
_START_DAY_BEGIN = f"({_START_DAY_UTC}::timestamp AT TIME ZONE 'UTC')"
_AFTER_FIRST_DAY = _any_activity("d", (_START_DAY_UTC, None))
_AFTER_END_DAY = f"(({_END_DAY_UTC} + 1)::timestamp AT TIME ZONE 'UTC')"
# a day row says only the day: a window of a day or less that does not cover its days whole (it starts after midnight
# or ends before the day's end), and not before the raw retention (the raw rows may be purged), also needs a real-work
# record stamped inside the window to confirm it
_FROM_START_OR_MIDNIGHT = (
    f"(($start_dt::timestamptz = {_START_DAY_BEGIN} "
    f"AND $end_dt::timestamptz >= {_AFTER_END_DAY} - interval '1 second') "
    "OR $end_dt::timestamptz - $start_dt::timestamptz > interval '1 day 1 second' "
    f"OR $start_dt::timestamptz < now() - interval '{_RAW_RETENTION_DAYS} days') "
    "OR (EXISTS (SELECT 1 FROM hook_events r WHERE"
)
_WHOLE_DAYS = _any_activity("d", (_FIRST_WHOLE_DAY_UTC, _LAST_WHOLE_DAY_UTC))
_WINDOW_DAYS = _any_activity("d", (_START_DAY_UTC, _END_DAY_UTC))
_IN_WINDOW = "d.started_at BETWEEN $start_dt::timestamptz AND $end_dt::timestamptz"
# the live form of `resumed` (see `_live_resumed`): a row of any day table on a day other than the session's own start day
_LIVE_RESUMED = (
    "("
    + " OR ".join(
        f"EXISTS (SELECT 1 FROM {t} ax WHERE ax.session_id = d.session_id "
        f"AND ax.day <> (d.started_at AT TIME ZONE 'UTC')::date OFFSET 0)"
        for t in ("turns_daily", "tool_facts_daily", "cost_daily", "session_usage", "lines_daily")
    )
    + ")"
)
# the six arms of the admission rule (see `_admitted_arms`): started and not resumed (stored facts), started and
# underived (asks the tables, the resumed half through the live form), outside and underived (the rule as is), outside
# and resumed, outside and all rows on one day, started and resumed (the last three decide with `_active_in_window` on
# their candidates only)
_ARM_STARTED = (
    f"AND {_IN_WINDOW} AND d.has_activity AND NOT d.resumed AND d.last_activity_day >= {_START_DAY_UTC}"
    f" AND ({_FROM_START_OR_MIDNIGHT}"
)
_ARM_UNDERIVED = f"AND {_IN_WINDOW} AND d.has_activity IS NULL AND (({_LIVE_RESUMED} AND "
_ARM_UNDERIVED_NOT_RESUMED = f"OR (NOT {_LIVE_RESUMED} AND ({_AFTER_FIRST_DAY} AND (("
_ARM_STARTED_RESUMED = f"AND {_IN_WINDOW} AND d.has_activity AND d.resumed AND ("
# the resumed-cohort bypass (`_active_in_window`'s `resumed_bypass`): once the window predates the raw
# retention, the day row decides alone instead of requiring a raw record. Checked separately below, scoped
# to arm 2's live-resumed branch and arm 6 only -- the two call sites that pass `resumed_bypass=True` -- so
# dropping it at either one breaks this test too, not just the direct `_active_in_window` unit test.
_RAW_RETENTION_EXPIRED = f"$start_dt::timestamptz < now() - interval '{_RAW_RETENTION_DAYS} days'"
_ARM_OUTSIDE_UNDERIVED = (
    f"AND NOT ({_IN_WINDOW}) AND d.has_activity IS NULL AND ({_WHOLE_DAYS} OR ({_WINDOW_DAYS} AND ("
)
_ARM_RESUMED = (
    f"AND NOT ({_IN_WINDOW}) AND d.has_activity AND d.resumed AND d.last_activity_day >= {_START_DAY_UTC} AND"
)
_ARM_ONE_DAY = f"AND NOT ({_IN_WINDOW}) AND d.has_activity AND NOT d.resumed AND ((d.started_at >="


@pytest.mark.parametrize(
    "filters", [{}, {"deny_all": True}, {"projects": ["p"]}], ids=["unfiltered", "deny", "projects"]
)
def test_sessions_cte_decides_the_window_by_session_start(filters):
    cte = " ".join(PostgresCliAnalyticsReader._sessions_cte(_flt(**filters)).split())

    assert _ARM_STARTED in cte
    assert _ARM_UNDERIVED in cte
    assert _ARM_UNDERIVED_NOT_RESUMED in cte
    assert _ARM_STARTED_RESUMED in cte
    assert _ARM_OUTSIDE_UNDERIVED in cte
    assert _ARM_RESUMED in cte
    assert _ARM_ONE_DAY in cte
    assert cte.count("OFFSET 0") > 0  # the derived arms probe the day tables row by row
    # the retention bypass is scoped to arm 2's live-resumed branch and arm 6 (MR review): present in both
    # of their spans, each bounded by the next arm's own marker so a match elsewhere in the CTE (arm 1's
    # `_no_raw_check_needed` gate also spells this same string) cannot satisfy it by accident
    underived_span = cte[cte.index(_ARM_UNDERIVED) : cte.index(_ARM_OUTSIDE_UNDERIVED)]
    resumed_arm_span = cte[cte.index(_ARM_STARTED_RESUMED) :]
    assert _RAW_RETENTION_EXPIRED in underived_span
    assert _RAW_RETENTION_EXPIRED in resumed_arm_span


@pytest.mark.parametrize("table", _RAW_TABLES)
def test_sessions_cte_times_a_partial_window_day_by_its_raw_records(table):
    cte = " ".join(PostgresCliAnalyticsReader._sessions_cte(_flt()).split())

    assert (
        f"EXISTS (SELECT 1 FROM {table} r WHERE r.session_id = d.session_id "
        "AND r.ts >= $start_dt::timestamptz AND r.ts <= $end_dt::timestamptz"
    ) in cte


def test_sessions_cte_requires_a_nonzero_value_for_a_raw_metric_point():
    cte = " ".join(PostgresCliAnalyticsReader._sessions_cte(_flt()).split())

    # the nonzero-value check comes from real_work_filter (real_work_sql.py), the same one the rollup's end-of-session
    # range uses, so a trailing zero-value point neither admits a session nor extends its end
    assert "r.value <> 0" in real_work_filter("metric_points", "r")
    assert real_work_filter("metric_points", "r") in cte


def test_activity_exists_requires_a_nonzero_lines_daily_row():
    sql = _activity_exists("d")

    lines_daily_clause = "EXISTS (SELECT 1 FROM lines_daily ax WHERE ax.session_id = d.session_id"
    assert f"{lines_daily_clause} AND (ax.lines_added <> 0 OR ax.lines_removed <> 0))" in sql

    for table in ("turns_daily", "tool_facts_daily", "cost_daily", "session_usage"):
        clause = f"EXISTS (SELECT 1 FROM {table} ax WHERE ax.session_id = d.session_id)"
        assert clause in sql
        assert "ax.lines_added <> 0 OR ax.lines_removed <> 0" not in clause


def test_scope_always_restricts_to_the_selected_sessions():
    assert "SELECT session_id FROM sel" in PostgresCliAnalyticsReader._scope(_flt())


@pytest.mark.asyncio
async def test_session_durations_have_no_overlap_check():
    sql, _ = await _sql_of("get_session_durations")

    assert "last_event_at >=" not in sql
    assert "FROM sel" in sql


@pytest.mark.asyncio
async def test_repository_sessions_read_the_windowed_sel():
    sql, _ = await _sql_of("get_repository_sessions")

    assert "FROM sel" in sql
    assert re.search(r"started_at BETWEEN \$\d+::timestamptz AND \$\d+::timestamptz", sql)
    assert re.search(r"EXISTS \(SELECT 1 FROM turns_daily ax WHERE ax\.session_id = d\.session_id", sql)


@pytest.mark.asyncio
async def test_framework_sessions_group_raw_keys_and_bind_the_window_and_label():
    recorder = _ArgRecorder()
    start, end = datetime(2026, 9, 1, 8, 30), datetime(2026, 9, 8, 17, 45)

    rows = await PostgresCliAnalyticsReader(recorder).get_framework_sessions(start, end, ["STLC Factory", "SDLC"])  # type: ignore[arg-type]

    sql = " ".join(recorder.statements[0].split())
    assert rows == []
    assert "started_at BETWEEN $1::timestamptz AND $2::timestamptz" in sql
    assert "delivery_framework = ANY($3::text[])" in sql
    assert "delivery_framework <>" not in sql  # the current labels are matched, not "anything but the fallback"
    assert "GROUP BY 1, 2, 3" in sql
    # Global per person and repository like the Elasticsearch side: no project predicate.
    assert "project_name" not in sql.lower()
    assert "NOT " + sql_private("d") in sql
    assert recorder.args[0] == (
        datetime(2026, 9, 1, 8, 30, tzinfo=UTC),
        datetime(2026, 9, 8, 17, 44, 59, 999000, tzinfo=UTC),
        ["STLC Factory", "SDLC"],
    )


@pytest.mark.asyncio
async def test_session_start_times_rely_on_sel_alone():
    sql, _ = await _sql_of("get_session_start_times")

    assert sql.count("BETWEEN") == 6  # only inside sel: one per admission arm (the activity probes use >=/<=)


@pytest.mark.parametrize("method", ["get_session_durations", "get_session_cost_facts", "get_session_start_times"])
@pytest.mark.asyncio
async def test_session_queries_report_the_activity_range(method):
    # Hook times lag the session's OTel events: the reported range also reads log_events and spans.
    sql, _ = await _sql_of(method)

    assert "act AS (" in sql
    assert "least(" in sql and "greatest(" in sql
    assert "FROM log_events" in sql and "FROM spans" in sql
    assert sql.count("BETWEEN") == 6  # the window is still decided only in sel (one per admission arm)


@pytest.mark.asyncio
async def test_the_latest_activity_probes_read_real_work_only_and_the_earliest_read_every_record():
    # A reopen that does nothing leaves startup records and a built-in `/exit` after the end; they must not extend it.
    # A startup record may still precede the first hook, so the start side keeps reading every record.
    sql, _ = await _sql_of("get_session_durations")

    latest_log = sql.split("(SELECT max(le.ts)")[1].split("(SELECT max(sp.ts)")[0]
    latest_span = sql.split("(SELECT max(sp.ts)")[1][:600]
    earliest_log = sql.split("(SELECT min(le.ts)")[1].split("(SELECT min(sp.ts)")[0]
    earliest_span = sql.split("(SELECT min(sp.ts)")[1][:600]

    assert "le.event_kind <> 0" in latest_log
    assert "coalesce(le.command_name, '') <> ALL(ARRAY['model', 'exit', 'quit']::text[])" in latest_log
    assert "sp.span_kind <> 0" in latest_span
    assert "event_kind" not in earliest_log and "command_name" not in earliest_log
    assert "span_kind" not in earliest_span.split("(SELECT")[0]


@pytest.mark.asyncio
async def test_activity_probes_are_bounded_by_a_day_around_the_hook_times():
    sql, _ = await _sql_of("get_session_durations")

    assert sql.count("- interval '1 day'") == 2  # the earliest log_events / spans probes
    assert sql.count("+ interval '1 day'") == 2  # the latest ones
    assert re.search(r"\.ts < coalesce\(least\(", sql)  # an event at the candidate start is not earlier
    # A session with no stored end yet is read through every later row (as before the reopen work), not bounded.
    assert re.search(r"\.ts > coalesce\(greatest\(", sql)
    assert re.search(r"\.ts <= coalesce\(greatest\([^;]*?, 'infinity'\)", sql)


@pytest.mark.asyncio
async def test_users_last_active_has_no_overlap_where():
    sql, _ = await _sql_of("get_users_last_active")

    assert "d.last_event_at >=" not in sql
    assert "d.started_at <=" not in sql


@pytest.mark.asyncio
async def test_users_last_active_reads_the_raw_hooks_of_real_work_only():
    """The branch for a session active again after the window reads the same hooks as the stored `last_event_at`."""
    sql, _ = await _sql_of("get_users_last_active")

    assert f"h.event_type = ANY({_text_array(ACTIVITY_HOOK_TYPES)})" in sql
    assert f"h.event_type = ANY({_text_array(DIMENSION_HOOK_TYPES)})" not in sql


@pytest.mark.parametrize("table", _RAW_TABLES)
def test_the_raw_admission_check_reads_the_same_real_work_as_the_end_of_a_session(table):
    """`/exit`, startup records and lifecycle hooks admit nothing: one definition for the admission check and the end."""
    cte = " ".join(PostgresCliAnalyticsReader._sessions_cte(_flt()).split())

    assert f"FROM {table} r WHERE r.session_id = d.session_id AND r.ts >= $start_dt::timestamptz" in cte
    assert real_work_filter(table, "r") in cte


def test_the_raw_check_of_a_started_session_is_bounded_by_the_window_end():
    """Work stamped after the window's end admits nobody: a session started at 10:00 whose only prompt is at 11:00 is
    not in a 10:00-10:30 window. The check of a started session and the one of a resumed session read the same range."""
    cte = " ".join(PostgresCliAnalyticsReader._sessions_cte(_flt()).split())

    assert (
        f"{_FROM_START_OR_MIDNIGHT} r.session_id = d.session_id AND r.ts >= $start_dt::timestamptz "
        "AND r.ts <= $end_dt::timestamptz AND r.event_type"
    ) in cte
    assert "AND r.ts >= $start_dt::timestamptz AND r.ts <= $end_dt::timestamptz" in cte
    assert "AND r.ts >= $start_dt::timestamptz AND r.event_type" not in cte


@pytest.mark.asyncio
async def test_a_window_without_session_starts_returns_no_rows():
    recorder = _SqlRecorder()

    assert await PostgresCliAnalyticsReader(recorder).get_session_durations(_flt()) == []  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_session_detail_meta_resolves_the_earliest_service_name():
    recorder = _SqlRecorder()
    reader = PostgresCliAnalyticsReader(recorder)

    await reader.get_session_detail_meta("s1", scope=DETAIL_SCOPE)

    sql = " ".join(recorder.statements[0].split())
    assert "otel_resources" in sql
    assert "harness_service_name" in sql
    assert "ORDER BY" in sql.upper()
    assert (
        "coalesce(nullif(btrim(o.service_name, E' \\t\\r\\n\\u00a0'), ''), "
        "nullif(btrim(d.platform, E' \\t\\r\\n\\u00a0'), ''))"
    ) in sql
    assert "WHERE nullif(btrim(ho.service_name, E' \\t\\r\\n\\u00a0'), '') IS NOT NULL ORDER BY" in sql


@pytest.mark.asyncio
async def test_the_selected_sessions_carry_the_session_title():
    recorder = _SqlRecorder()

    await PostgresCliAnalyticsReader(recorder).get_session_cost_facts(_flt())  # type: ignore[arg-type]

    sql = " ".join(recorder.statements[0].split())
    assert "coalesce(d.session_title, '') AS session_title" in sql
    assert "max(s.session_title) AS session_title" in sql
    assert "max(s.first_prompt) AS prompt" in sql


@pytest.mark.asyncio
async def test_session_detail_meta_reads_the_session_title_next_to_the_first_prompt():
    recorder = _SqlRecorder()

    await PostgresCliAnalyticsReader(recorder).get_session_detail_meta("s1", scope=DETAIL_SCOPE)  # type: ignore[arg-type]

    sql = " ".join(recorder.statements[0].split())
    assert "nullif(d.session_title, '') AS session_title" in sql
    assert "nullif(d.first_prompt, '') AS prompt" in sql


# ── EPMCDME-17317: Desktop-entrypoint sessions must not show their auto-title ─


@pytest.mark.asyncio
async def test_the_selected_sessions_carry_the_entrypoint():
    recorder = _SqlRecorder()

    await PostgresCliAnalyticsReader(recorder).get_session_cost_facts(_flt())  # type: ignore[arg-type]

    sql = " ".join(recorder.statements[0].split())
    assert "coalesce(d.entrypoint, '') AS entrypoint" in sql
    assert "max(s.entrypoint) AS entrypoint" in sql


@pytest.mark.asyncio
async def test_session_detail_meta_reads_the_entrypoint_next_to_the_first_prompt():
    recorder = _SqlRecorder()

    await PostgresCliAnalyticsReader(recorder).get_session_detail_meta("s1", scope=DETAIL_SCOPE)  # type: ignore[arg-type]

    sql = " ".join(recorder.statements[0].split())
    assert "nullif(d.entrypoint, '') AS entrypoint" in sql


@pytest.mark.asyncio
async def test_the_efficiency_worst_session_carries_the_entrypoint():
    sql, _ = await _sql_of("get_efficiency_facts")

    assert "coalesce(d.entrypoint, '') AS entrypoint" in sql
    assert "entrypoint::text AS entrypoint" in sql


@pytest.mark.asyncio
async def test_the_session_title_search_excludes_desktop_entrypoint_sessions():
    sql, _ = await _page_query(sort_by="start_time", page=0, per_page=5, search="x")

    n = re.search(r"s\.first_prompt ILIKE \$(\d+)", sql).group(1)
    expected = (
        f"(s.first_prompt ILIKE ${n}::text ESCAPE '\\' OR "
        f"(s.session_title ILIKE ${n}::text ESCAPE '\\' AND "
        "lower(btrim(s.entrypoint, E' \\t\\r\\n\\u00a0')) NOT IN "
        "('claude-desktop', 'claude-desktop-3p', 'local-agent', 'remote_cowork')) OR "
        f"s.repository ILIKE ${n}::text ESCAPE '\\' OR s.branch ILIKE ${n}::text ESCAPE '\\')"
    )
    assert expected in sql


def test_the_sql_desktop_entrypoint_list_matches_the_handler_constant():
    """CR-001: the SQL literal and `cli_analytics_handler._DESKTOP_ENTRYPOINTS` must name the same values,
    or the served-prompt exclusion and the search exclusion could silently disagree on a new entrypoint."""
    from codemie.service.analytics.handlers.cli_analytics_handler import _DESKTOP_ENTRYPOINTS

    literals = set(re.findall(r"'([^']*)'", _DESKTOP_ENTRYPOINTS_SQL))
    assert literals == _DESKTOP_ENTRYPOINTS


@pytest.mark.asyncio
async def test_session_detail_meta_falls_back_to_the_hook_platform():
    recorder = _SqlRecorder()

    await PostgresCliAnalyticsReader(recorder).get_session_detail_meta("s1", scope=DETAIL_SCOPE)  # type: ignore[arg-type]

    sql = " ".join(recorder.statements[0].split())
    assert (
        "coalesce(nullif(btrim(o.service_name, E' \\t\\r\\n\\u00a0'), ''), "
        "nullif(btrim(d.platform, E' \\t\\r\\n\\u00a0'), ''))" in sql
    )


@pytest.mark.asyncio
async def test_session_detail_hook_branches_are_guarded_by_missing_spans_and_log_events():
    recorder = _SqlRecorder()
    reader = PostgresCliAnalyticsReader(recorder)

    await reader.get_session_detail_tools("s1", scope=DETAIL_SCOPE)
    await reader.get_session_detail_events("s1", scope=DETAIL_SCOPE)

    tools = " ".join(recorder.statements[0].split())
    events = " ".join(recorder.statements[1].split())
    assert "FROM invocations_hourly" in tools and "FROM spans" not in tools  # the rollup decides spans vs hooks
    assert "FROM hook_events" in events and "NOT EXISTS (SELECT 1 FROM spans" in events
    # a transcript request is listed unless the rollup's pairing gives it an OTel partner
    assert "FROM usage_requests" in events and "NOT EXISTS (SELECT 1 FROM p WHERE p.tid = t.tid)" in events


@pytest.mark.asyncio
async def test_session_detail_hook_branches_follow_the_rollup_rule_per_utc_day():
    recorder = _SqlRecorder()
    reader = PostgresCliAnalyticsReader(recorder)

    await reader.get_session_detail_events("s1", scope=DETAIL_SCOPE)

    events = " ".join(recorder.statements[0].split())
    assert "date_trunc('day', h.ts, 'UTC')" in events
    # the usage branch has no OTel-in-the-day switch: a day with some OTel records must not hide the transcript
    # requests that have no partner, so it lists what the pairing leaves unpaired
    assert "date_trunc('day', g.ts, 'UTC')" not in events
    assert "date_trunc('day', usage_requests.ts" not in events
    assert "p.part = 'unpaired'" in events
    assert "s.span_kind IN (1, 2, 3)" in events
    assert f"octet_length(h.tool_name) <= {MAX_KEY_BYTES}" in events
    # the tool arm is the rollup's own day rule, not widened around midnight: the listed calls are the counted ones
    assert "s.ts < date_trunc('day', h.ts, 'UTC') + interval '1 day')" in events


@pytest.mark.asyncio
async def test_session_detail_events_pair_requests_as_the_cost_rollup_does():
    """Pins the pieces of the events query that decide which requests are listed and how a paired one is split, so
    an inverted unpaired filter or a swapped 5m / 1h index fails without TEST_LOCAL_PG_URL (the live tests in
    test_live_events_match_session_cost.py cover the behaviour on a real database)."""
    recorder = _SqlRecorder()

    await PostgresCliAnalyticsReader(recorder).get_session_detail_events("s1", scope=DETAIL_SCOPE)

    def flat(sql: str) -> str:
        return " ".join(sql.split())

    events = flat(recorder.statements[0])
    # the tier 2 and tier 3 resolution of the cost rollup, not a pairing of its own
    assert flat(_candidates("c", _MATCH, _TIER_2_MATCH, "t1", hashed_cut=True)) in events
    assert flat(_one_to_one("c", "")) in events
    assert flat(_candidates("c3", _MATCH_PARTIAL, _TIER_3_MATCH, "p2", _TIER_3_RANKING, hashed_cut=True)) in events
    assert flat(_one_to_one("c3", "3", "d.totals_equal DESC, d.name_match DESC, d.gap, d.oid")) in events
    # `unpaired` is a transcript request with no partner; `split` is a paired one whose transcript carries a split
    assert re.search(
        r"SELECT 'unpaired', NULL, t\.ts, (?:(?!UNION ALL).)*? FROM t WHERE NOT EXISTS \(SELECT 1 FROM p WHERE p\.tid = t\.tid\)",
        events,
    )
    assert re.search(
        r"SELECT 'split' AS part, (?:(?!UNION ALL).)*? FROM p JOIN t ON t\.tid = p\.tid JOIN o ON o\.oid = p\.oid "
        r"WHERE t\.cache_5m IS NOT NULL OR t\.cache_1h IS NOT NULL",
        events,
    )
    assert "FROM request_pairs p WHERE p.part = 'unpaired'" in events
    # the split is [total, 5m, 1h] from the transcript, and the OTel arm reads each index into its own column
    assert "coalesce(t.cache_5m, 0) AS cache_5m, coalesce(t.cache_1h, 0) AS cache_1h" in events
    assert "jsonb_build_array(cache_creation_tokens, cache_5m, cache_1h)" in events
    okey = "log_events.tableoid::text || log_events.ctid::text"
    assert flat(f"coalesce({pair_split(okey, 0)}, cache_creation_tokens, 0) AS cache_creation_tokens") in events
    for index, column in ((1, "cache_creation_5m_tokens"), (2, "cache_creation_1h_tokens")):
        assert flat(f"coalesce({pair_split(okey, index)}, {_attr_ms('log_events', column)}) AS {column}") in events


@pytest.mark.asyncio
async def test_session_detail_timeline_names_a_transcript_request_like_cost_daily_and_has_one_column_shape():
    recorder = _SqlRecorder()

    await PostgresCliAnalyticsReader(recorder).get_session_detail_events("s1", scope=DETAIL_SCOPE)

    events = " ".join(recorder.statements[0].split())
    # one transcript arm (main's second one is gone): the route of its own model, else model_raw, as _BUILD_REQUESTS
    assert "THEN t.model ELSE t.model_raw END" in events
    assert "t.thinking_tokens" in events
    # every arm of the UNION ALL has the same 11 columns: the OTel arm carries NULL reasoning tokens
    assert "NULL::bigint AS reasoning_tokens, '' AS tool_name" in events


@pytest.mark.asyncio
async def test_session_detail_meta_reads_the_same_activity_range_as_the_list():
    # One definition: the same day-bounded probes, open-ended when the session has no session_dims row.
    recorder = _SqlRecorder()

    await PostgresCliAnalyticsReader(recorder).get_session_detail_meta("s1", scope=DETAIL_SCOPE)  # type: ignore[arg-type]

    sql = " ".join(recorder.statements[0].split())
    assert "FROM log_events le" in sql and "FROM spans sp" in sql
    assert sql.count("- interval '1 day'") == 2 and sql.count("+ interval '1 day'") == 2
    assert "'-infinity'" in sql and "'infinity'" in sql
    assert "le.session_id = t.session_id" in sql  # keyed on the cost row's session, not the dims row


@pytest.mark.asyncio
async def test_session_detail_meta_service_name_tiebreak_is_deterministic():
    # Two rows (within or across log_events/spans) for the same session can
    # share the exact same ts. Without a secondary sort key Postgres makes no
    # guarantee which one LIMIT 1 returns, so harness_name could flip between
    # requests. resource_id ASC after ts ASC pins the winner to whichever
    # resource_id sorts first, every time.
    recorder = _SqlRecorder()
    reader = PostgresCliAnalyticsReader(recorder)

    await reader.get_session_detail_meta("s1", scope=DETAIL_SCOPE)

    sql = " ".join(recorder.statements[0].split())
    assert "ORDER BY e.ts ASC, e.resource_id ASC" in sql


def test_window_bounds_are_inclusive_and_millisecond_truncated():
    p = window_params(
        LocalAnalyticsFilter(
            start_dt=datetime(2026, 9, 1, 0, 0, 0, 123999), end_dt=datetime(2026, 9, 2), scope=EXCLUDE_SCOPE
        )
    )

    assert p["start_dt"] == datetime(2026, 9, 1, 0, 0, 0, 123000, tzinfo=UTC)
    assert p["end_dt"] == datetime(2026, 9, 2, tzinfo=UTC)


# ── cost_daily methods ──


@pytest.mark.parametrize(
    "method", ["get_cost_kpis", "get_model_breakdown", "get_cost_by_user", "get_users", "get_users_daily_activity"]
)
@pytest.mark.asyncio
async def test_cost_methods_have_no_day_window_and_are_bound_to_sel(method):
    sql, _ = await _sql_of(method)

    assert "day BETWEEN" not in sql
    assert "LEFT JOIN sel" not in sql
    assert "JOIN sel" in sql or "IN (SELECT session_id FROM sel)" in sql or "FROM sel s" in sql


@pytest.mark.asyncio
async def test_cost_money_without_the_buckets_builds_only_the_three_spend_groupings():
    full, _ = await _sql_of("get_cost_money", rates=[ModelRates(model="m", input=1e-6)])
    lean, _ = await _sql_of("get_cost_money", rates=[ModelRates(model="m", input=1e-6)], buckets=False)

    def arms(sql: str) -> set[str]:
        return {
            name
            for name in (
                "total",
                "user",
                "model",
                "route",
                "personal",
                "user_route",
                "user_personal",
                "model_route",
                "model_personal",
            )
            if f"'{name}'::text AS \"grouping\"" in sql
        }

    assert arms(full) == {
        "total",
        "user",
        "model",
        "route",
        "personal",
        "user_route",
        "user_personal",
        "model_route",
        "model_personal",
    }
    assert arms(lean) == {"total", "user", "model"}


@pytest.mark.asyncio
async def test_cost_by_user_without_the_classes_selects_the_names_only():
    with_classes, _ = await _sql_of("get_cost_by_user")
    names, _ = await _sql_of("get_cost_by_user", with_classes=False)

    assert "AS subscription_types" in with_classes and "AS project_origins" in with_classes
    assert "subscription_types" not in names and "project_origins" not in names
    assert "AS developer_name" in names and "GROUP BY s.developer" in names


@pytest.mark.asyncio
async def test_the_overview_models_return_the_spend_the_rollup_stores_for_the_order_tie_break():
    sql, _ = await _sql_of("get_overview_models")

    # every session's cost, Personal-paid included (EPMCDME-17260): what the model order ties on, as
    # `get_model_breakdown` (and what the rollup keeps)
    assert "d.billed" not in sql
    assert "sum(d.cost_usd)::numeric AS cost_usd" in sql
    assert "ORDER BY count(DISTINCT d.session_id) DESC, sum(d.cost_usd) DESC" in sql


@pytest.mark.asyncio
async def test_an_exact_read_keeps_a_decimal_that_the_default_read_turns_into_a_float():
    """The rollup adds the models' spend over days: a float rounded per day could flip a tie of the model order."""
    from contextlib import asynccontextmanager
    from decimal import Decimal
    from unittest.mock import AsyncMock, MagicMock

    engine = MagicMock()

    @asynccontextmanager
    async def acquire():
        yield MagicMock()

    engine.acquire = acquire
    reader = PostgresCliAnalyticsReader(engine)
    reader._records = AsyncMock(return_value=[{"spend": Decimal("0.1000000000000000055"), "n": 2}])

    assert (await reader._q("SELECT 1", {}))[0]["spend"] == float(Decimal("0.1000000000000000055"))
    assert (await reader._q("SELECT 1", {}, exact=True))[0] == {"spend": Decimal("0.1000000000000000055"), "n": 2}


def test_the_exact_rows_of_the_money_keep_the_decimal_of_a_cost():
    from decimal import Decimal

    from codemie.repository.cli_analytics.postgres.reader import _rows

    record = {"cost_usd": Decimal("1.2500000000000000001"), "n": Decimal(3)}

    assert _rows([record], False) == [{"cost_usd": 1.25, "n": 3}]
    assert _rows([record], True) == [{"cost_usd": Decimal("1.2500000000000000001"), "n": Decimal(3)}]


@pytest.mark.asyncio
async def test_the_overview_lines_return_the_added_and_removed_of_each_day_for_the_rollup():
    sql, _ = await _sql_of("get_overview_lines")

    # the `day` rows carry the two sums beside the net; the `total` row keeps its own sums
    day = sql[sql.index("'day'") :]
    assert "added::bigint AS lines_added" in day and "removed::bigint AS lines_removed" in day
    assert "(added - removed)::bigint AS net_lines" in day or "added - removed::bigint AS net_lines" in day


_STRIPPED_MODEL_NAME_SQL = (
    "regexp_replace(regexp_replace(regexp_replace(regexp_replace(regexp_replace(regexp_replace(d.model_name, "
    "'(anthropic\\.claude-[a-z0-9.-]*?)-v1$', '\\1', 'i'), "
    "'^(bedrock/([a-z0-9-]+\\.)?anthropic\\.|vertex_ai/|anthropic/(anthropic\\.)?)', '', 'i'), "
    "'^(bedrock/)?(converse|invoke)/', '', 'i'), "
    "'^([a-z0-9-]+\\.)?anthropic\\.', '', 'i'), '(\\d{8})-v\\d+:\\d+$', '\\1'), "
    "'@(\\d{8})$', '-\\1')"
)
_NORMALIZED_MODEL_NAME_SQL = (
    f"CASE WHEN {_STRIPPED_MODEL_NAME_SQL} ~* '^claude-' "
    f"THEN regexp_replace({_STRIPPED_MODEL_NAME_SQL}, '(?<=\\d)\\.(?=\\d)', '-', 'g') ELSE {_STRIPPED_MODEL_NAME_SQL} END"
)


def test_normalized_model_name_sql_expression_is_pinned():
    assert PostgresCliAnalyticsReader._normalized_model_name("d.model_name") == _NORMALIZED_MODEL_NAME_SQL


@pytest.mark.asyncio
async def test_model_breakdown_normalizes_each_distinct_name_once_and_groups_by_it():
    sql, _ = await _sql_of("get_model_breakdown")

    # The five regexes run on the distinct raw names (`names`, MATERIALIZED), not on every cost_daily row.
    assert (
        f"{PostgresCliAnalyticsReader._normalized_model_name('r')} AS name FROM (SELECT DISTINCT d.model_name AS r"
        in sql
    )
    assert "names AS MATERIALIZED" in sql
    assert _NORMALIZED_MODEL_NAME_SQL not in sql
    assert "JOIN names n ON n.raw_name = d.model_name" in sql
    assert "n.name AS model_name" in sql
    assert "GROUP BY n.name" in sql
    assert "HAVING n.name <> ''" in sql
    assert "GROUP BY d.model_name" not in sql


@pytest.mark.asyncio
async def test_model_breakdown_order_by_repeats_the_grouped_name_not_the_bare_alias():
    # Regression: ORDER BY ..., model_name COLLATE "C" looks like a reference to the
    # SELECT list's output alias, but attaching COLLATE makes it a general expression,
    # so Postgres resolves the bare identifier against the FROM-clause column
    # (cost_daily.model_name) instead of the alias. That raw column is not in GROUP BY
    # (the normalized name `n.name` is), so Postgres raises a GroupingError at
    # runtime. ORDER BY must repeat the grouped expression, not the bare alias.
    sql, _ = await _sql_of("get_model_breakdown")

    assert f"ORDER BY session_count DESC, cost_usd DESC, n.name {_C}" in sql


@pytest.mark.asyncio
async def test_class_lists_by_model_normalizes_each_distinct_name_once():
    sql, _ = await _sql_of("get_class_lists", by="model")

    assert "names AS MATERIALIZED" in sql
    assert _NORMALIZED_MODEL_NAME_SQL not in sql
    assert "JOIN names n ON n.raw_name = d.model_name GROUP BY n.name HAVING n.name <> ''" in sql


def _apply(raw: str) -> str:
    s = re.sub(r"(anthropic\.claude-[a-z0-9.-]*?)-v1$", r"\1", raw, flags=re.IGNORECASE)
    s = re.sub(r"^(bedrock/([a-z0-9-]+\.)?anthropic\.|vertex_ai/|anthropic/(anthropic\.)?)", "", s, flags=re.IGNORECASE)
    s = re.sub(r"^(bedrock/)?(converse|invoke)/", "", s, flags=re.IGNORECASE)
    s = re.sub(r"^([a-z0-9-]+\.)?anthropic\.", "", s, flags=re.IGNORECASE)
    s = re.sub(r"(\d{8})-v\d+:\d+$", r"\1", s)
    s = re.sub(r"@(\d{8})$", r"-\1", s)
    return re.sub(r"(?<=\d)\.(?=\d)", "-", s) if s[:7].lower() == "claude-" else s


def test_normalization_collapses_known_bug_variants_but_not_distinct_models():
    variants = [
        "converse/us.anthropic.claude-haiku-4-5-20251001-v1:0",
        "converse/global.anthropic.claude-haiku-4-5-20251001-v1:0",
        "converse/eu.anthropic.claude-haiku-4-5-20251001-v1:0",
        "invoke/us.anthropic.claude-haiku-4-5-20251001-v1:0",
        "us-gov-west-1.anthropic.claude-haiku-4-5-20251001-v1:0",
        "anthropic.claude-haiku-4-5-20251001-v1:0",
        "claude-haiku-4-5-20251001",
    ]
    assert {_apply(v) for v in variants} == {"claude-haiku-4-5-20251001"}
    assert _apply("claude-sonnet-5") == "claude-sonnet-5"
    assert _apply("claude-sonnet-5-5") == "claude-sonnet-5-5"
    assert _apply("claude-sonnet-5") != _apply("claude-sonnet-5-5")
    assert _apply("anthropic/claude-sonnet-4-6") == "claude-sonnet-4-6"
    assert _apply("vertex_ai/claude-haiku-4-5@20251001") == "claude-haiku-4-5-20251001"
    assert _apply("vertex_ai/claude-sonnet-4-5@20250929") == "claude-sonnet-4-5-20250929"


def test_normalization_dashes_dotted_claude_versions_like_the_python_pricer():
    # The by-model aggregates must merge a dotted and a dashed spelling of one model, as normalize_model does for
    # the per-session and timeline prices; only claude-* names are touched.
    from codemie.service.analytics.handlers.coding_agent_pricing import normalize_model

    for raw in (
        "claude-sonnet-4.6",
        "Claude-Sonnet-4.6",
        "claude-3.5-sonnet",
        "converse/us.anthropic.claude-sonnet-4.6-20251001-v1:0",
        "gpt-4.1",
        "claude-sonnet-4-6",
        "claude-router.v1",  # only a version dot (digit, dot, digit) is dashed
        "claude-opus-4.6.1",
    ):
        assert _apply(raw) == normalize_model(raw)
    assert _apply("claude-sonnet-4.6") == _apply("claude-sonnet-4-6") == "claude-sonnet-4-6"
    assert _apply("gpt-4.1") == "gpt-4.1"


def test_normalization_handles_invoke_routing_prefix_and_hyphenated_digit_region_tokens():
    # CR-001: the InvokeModel API path routes through 'invoke/', not just 'converse/'.
    assert _apply("invoke/anthropic.claude-haiku-4-5-20251001-v1:0") == "claude-haiku-4-5-20251001"
    # CR-002: a GovCloud-style region token has hyphens and digits, not just letters.
    assert _apply("us-gov-west-1.anthropic.claude-haiku-4-5-20251001-v1:0") == "claude-haiku-4-5-20251001"


def test_normalization_does_not_collapse_a_models_own_trailing_version_shape():
    # CR-003: the trailing-suffix strip must only match a recognized Bedrock
    # inference-profile tag, i.e. one immediately preceded by an 8-digit date
    # stamp. A model id that merely happens to end in '-v<digits>:<digits>'
    # without that date stamp in front keeps its own identifier untouched.
    assert _apply("my-custom-model-v1:0") == "my-custom-model-v1:0"
    assert _apply("my-custom-model-v1:0") != _apply("my-custom-model")


def test_normalization_is_case_insensitive():
    # CR-001 (standalone re-review): confirmed on a live PostgreSQL instance that the
    # prior case-sensitive regexp_replace calls left an uppercase-routed variant
    # ("CONVERSE/US.ANTHROPIC....") completely unstripped, so it did not merge with its
    # canonical lowercase sibling. The 'i' flag added to the first two regexp_replace
    # calls fixes this; the Python mirror must match.
    assert _apply("CONVERSE/US.ANTHROPIC.claude-haiku-4-5-20251001-v1:0") == "claude-haiku-4-5-20251001"


def test_normalization_strips_a_nested_bedrock_provider_wrapper():
    # CR-002 (standalone re-review): LiteLLM's own Bedrock provider convention nests the
    # API-path marker behind a 'bedrock/' provider prefix (e.g. 'bedrock/converse/...'),
    # documented in LiteLLM's model-routing strings even though not yet observed in this
    # telemetry source. Confirmed on a live PostgreSQL instance that the prior pattern left
    # 'bedrock/converse/us.anthropic....' completely unstripped; the optional '(bedrock/)?'
    # wrapper fixes this without affecting the already-supported bare 'converse/'/'invoke/'.
    assert _apply("bedrock/converse/us.anthropic.claude-haiku-4-5-20251001-v1:0") == "claude-haiku-4-5-20251001"
    assert _apply("bedrock/invoke/anthropic.claude-haiku-4-5-20251001-v1:0") == "claude-haiku-4-5-20251001"
    # the bare (non-nested) forms must still work unchanged
    assert _apply("converse/us.anthropic.claude-haiku-4-5-20251001-v1:0") == "claude-haiku-4-5-20251001"
    assert _apply("Converse/Us.Anthropic.claude-haiku-4-5-20251001-v1:0") == "claude-haiku-4-5-20251001"


def test_aggregation_merges_session_count_and_cost_across_raw_name_variants():
    # CR-005: no prior test asserted the actual aggregation outcome (session_count/cost_usd/
    # total_tokens) after grouping by the normalized expression, only the SQL shape and the
    # regex mirror in isolation. This simulates get_model_breakdown's grouping semantics
    # (count(DISTINCT session_id), sum(cost_usd)) in Python over cost_daily-shaped rows whose
    # raw model_name varies per row but denotes the same canonical model, mirroring what was
    # verified end-to-end against a live PostgreSQL instance (see docs/superpowers/reviews/
    # 2026-10-20-mr-4489/verify_model_breakdown.py).
    rows = [
        {"session_id": "s1", "model_name": "converse/us.anthropic.claude-haiku-4-5-20251001-v1:0", "cost_usd": 1.0},
        {
            "session_id": "s2",
            "model_name": "converse/global.anthropic.claude-haiku-4-5-20251001-v1:0",
            "cost_usd": 2.0,
        },
        {"session_id": "s3", "model_name": "claude-haiku-4-5-20251001", "cost_usd": 3.0},
        {"session_id": "s4", "model_name": "claude-sonnet-5", "cost_usd": 5.0},
        {"session_id": "s5", "model_name": "claude-sonnet-5-5", "cost_usd": 7.0},
    ]
    by_canonical: dict[str, list[dict]] = {}
    for row in rows:
        by_canonical.setdefault(_apply(row["model_name"]), []).append(row)

    assert set(by_canonical) == {"claude-haiku-4-5-20251001", "claude-sonnet-5", "claude-sonnet-5-5"}

    haiku_rows = by_canonical["claude-haiku-4-5-20251001"]
    assert len({r["session_id"] for r in haiku_rows}) == 3  # COUNT(DISTINCT session_id)
    assert sum(r["cost_usd"] for r in haiku_rows) == 6.0  # sum(cost_usd)

    assert {r["session_id"] for r in by_canonical["claude-sonnet-5"]} == {"s4"}
    assert sum(r["cost_usd"] for r in by_canonical["claude-sonnet-5"]) == 5.0
    assert {r["session_id"] for r in by_canonical["claude-sonnet-5-5"]} == {"s5"}
    assert sum(r["cost_usd"] for r in by_canonical["claude-sonnet-5-5"]) == 7.0


@pytest.mark.asyncio
async def test_session_model_costs_groups_by_session_and_model():
    sql, _ = await _sql_of("get_session_model_costs")
    assert "GROUP BY c.session_id, c.model_name" in sql
    assert "c.model_name <> ''" not in sql
    for column in (
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_creation_tokens",
        "cache_creation_5m_tokens",
        "cache_creation_1h_tokens",
    ):
        assert f"sum(c.{column})::bigint AS {column}" in sql
    assert f"{PostgresCliAnalyticsReader._normalized_model_name('c.model_name')} AS normalized_model_name" in sql


@pytest.mark.asyncio
async def test_session_cost_facts_inner_join_sel_without_epoch_defaults():
    sql, _ = await _sql_of("get_session_cost_facts")

    assert "day BETWEEN" not in sql
    assert "1970-01-01" not in sql
    assert "LEFT JOIN sel" not in sql
    assert "JOIN sel" in sql


@pytest.mark.asyncio
async def test_cost_kpis_counts_sessions_from_sel_not_cost_rows():
    sql, _ = await _sql_of("get_cost_kpis")

    assert "count(DISTINCT s.session_id)" in sql and "AS total_sessions" in sql
    assert "FROM sel s LEFT JOIN" in " ".join(sql.split())


@pytest.mark.asyncio
async def test_session_model_costs_scope_the_subagent_totals_branch_to_sel():
    sql, _ = await _sql_of("get_session_model_costs")

    assert "FROM cost_daily c WHERE c.session_id IN (SELECT session_id FROM sel)" in sql
    assert (
        "FROM session_usage u WHERE u.attrs->>'token_source' = 'subagent_usage' "
        "AND u.session_id IN (SELECT session_id FROM sel)"
    ) in sql


_TOTALS_SUBQUERY = re.compile(
    r"LEFT JOIN \(SELECT session_id, (?:sum\(coalesce\((\w+), 0\)\) AS \w+(?:, )?){4} FROM session_usage "
    r"WHERE attrs->>'token_source' = 'subagent_usage' AND session_id IN \(SELECT session_id FROM sel\) "
    r"GROUP BY session_id\) t ON t\.session_id = s\.session_id"
)


@pytest.mark.asyncio
async def test_costless_session_facts_join_one_scoped_totals_row_per_session_and_never_sum_it():
    sql, _ = await _sql_of("get_session_cost_facts", include_costless=True)

    # The subagent totals are one row per selected session (GROUP BY session_id, scoped to sel) ...
    assert _TOTALS_SUBQUERY.search(sql)
    # ... so the outer GROUP BY takes them with max, never a sum that would multiply them by the cost rows.
    for column in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens"):
        assert f"max(t.{column})" in sql
    assert "sum(t." not in sql
    # Both the cost rows and the totals are optional, so a session without either is still listed.
    assert re.search(r"sel s JOIN act a ON a\.session_id = s\.session_id LEFT JOIN \(SELECT c\.\*", sql)
    assert ") c ON c.session_id = s.session_id LEFT JOIN (SELECT session_id, sum(coalesce(" in sql
    assert re.findall(r"(?<!LEFT )JOIN \(", sql) == []


class _PageArgRecorder(_PageRecorder):
    def __init__(self) -> None:
        super().__init__()
        self.args: list[tuple] = []

    async def fetch(self, sql, *args):
        self.args.append(args)
        return await super().fetch(sql, *args)


def _without_control(recorder: _PageArgRecorder) -> list[tuple[str, tuple]]:
    """The statements of a page and their arguments, without the read of the sort-keys kill switch."""
    return [(sql, args) for sql, args in zip(recorder.statements, recorder.args) if sql != SORT_KEYS_ENABLED_SQL]


async def _page_query(**kwargs) -> tuple[str, tuple]:
    recorder = _PageArgRecorder()
    await PostgresCliAnalyticsReader(recorder).get_session_page(_flt(), **kwargs)  # type: ignore[arg-type]
    sql, args = _without_control(recorder)[0]
    return " ".join(sql.split()), args


_RATES = [ModelRates(model="m", input=1e-6)]


@pytest.mark.parametrize("sort_by", SESSION_PAGE_SORTS)
@pytest.mark.asyncio
async def test_the_session_page_is_limited_and_offset_in_sql_over_sessions_ordered_by_key_then_id(sort_by):
    sql, args = await _page_query(sort_by=sort_by, page=2, per_page=10, rates=_RATES)

    assert re.search(r"LIMIT \$(\d+)::bigint OFFSET \$(\d+)::bigint", sql)
    assert 10 in args and 20 in args  # per_page and page * per_page, bound, never interpolated
    if sort_by == "start_time":  # cut from the started arm's first rows and the other arms' (the 'candidates' CTE)
        assert f'ORDER BY started_at DESC, session_id {_C} LIMIT' in sql
    else:
        assert f'ORDER BY sort_key DESC, session_id {_C} LIMIT' in sql
    if sort_by != "start_time":  # the start_time count is its own statement (below)
        assert "(SELECT count(*) FROM filtered)" in sql  # the total counts sessions, not the page
    assert "sel s" in sql and "FROM sel" in sql  # the user / project scope stays in force


@pytest.mark.asyncio
async def test_a_huge_session_page_binds_a_clamped_offset_that_fits_bigint():
    sql, args = await _page_query(sort_by="start_time", page=10**18, per_page=50)

    assert re.search(r"LIMIT \$(\d+)::bigint OFFSET \$(\d+)::bigint", sql)
    assert 4611686018427387904 in args  # 2**62, not 5 * 10**19 that overflows int64 in the driver
    assert max(a for a in args if isinstance(a, int)) <= 2**63 - 1


@pytest.mark.asyncio
async def test_the_python_paged_session_facts_carry_no_limit_or_offset():
    sql, _ = await _sql_of("get_session_cost_facts", include_costless=True)

    assert "LIMIT" not in sql
    assert not re.search(r"OFFSET (?!0\b)", sql)  # `OFFSET 0` only fences the per-row activity probes


@pytest.mark.asyncio
async def test_the_repository_search_is_escaped_like_the_project_and_session_searches():
    recorder = _ArgsRecorder()
    await PostgresCliAnalyticsReader(recorder).get_session_cost_facts(  # type: ignore[arg-type]
        _flt(), search="  50%_A\\B ", include_costless=True
    )
    sql = " ".join(recorder.statements[0].split())

    assert sql.count("ILIKE $") == 1 and sql.count("::text ESCAPE '\\'") == 1
    assert "%50\\%\\_a\\\\b%" in recorder.args[0]  # trimmed, lower-cased, % _ and \ made literal


@pytest.mark.asyncio
async def test_the_session_page_search_is_escaped_and_bound_never_interpolated():
    sql, args = await _page_query(sort_by="start_time", page=0, per_page=5, search="  50%_A\\B ")

    assert sql.count("ILIKE $") == 4 and sql.count("::text ESCAPE '\\'") == 4
    assert "s.session_title ILIKE" in sql and "s.repository ILIKE" in sql and "s.branch ILIKE" in sql
    assert "50" not in sql
    assert "%50\\%\\_a\\\\b%" in args  # trimmed, lower-cased, % _ and \ made literal


@pytest.mark.asyncio
async def test_a_search_with_a_nul_character_matches_nothing_without_a_query():
    recorder = _PageRecorder()

    page = await PostgresCliAnalyticsReader(recorder).get_session_page(  # type: ignore[arg-type]
        _flt(), "start_time", 0, 5, search="a\x00b"
    )

    assert page == (0, []) and recorder.statements == []


@pytest.mark.asyncio
async def test_the_session_page_without_search_binds_none():
    sql, _ = await _page_query(sort_by="start_time", page=0, per_page=5)

    assert "ILIKE" not in sql and "$search" not in sql


@pytest.mark.asyncio
async def test_the_session_page_unattributed_filter_is_applied_before_the_count_and_the_page():
    sql, _ = await _page_query(sort_by="start_time", page=0, per_page=5, is_unattributed=True)

    assert "WHERE true AND s.repository = ''" in sql
    assert sql.index("s.repository = ''") < sql.index("LIMIT $")


@pytest.mark.asyncio
async def test_an_unattributed_start_time_page_is_one_pass_over_the_window_not_an_index_walk():
    """The repository = '' filter is applied after the heap fetch, so an ordered `started_at` walk could read most
    of the window before it finds a page when unattributed sessions are rare: it takes the single-pass statement."""
    narrowed = _PageArgRecorder()
    await PostgresCliAnalyticsReader(narrowed).get_session_page(  # type: ignore[arg-type]
        _flt(), "start_time", 0, 20, is_unattributed=True
    )
    plain = _PageArgRecorder()
    await PostgresCliAnalyticsReader(plain).get_session_page(_flt(), "start_time", 0, 20)  # type: ignore[arg-type]

    assert len(narrowed.statements) == 1 and len(plain.statements) == 2
    assert "s.repository = ''" in narrowed.statements[0]


@pytest.mark.asyncio
async def test_the_start_time_page_and_count_are_separate_lean_statements_without_the_prompt_columns():
    recorder = _PageArgRecorder()
    await PostgresCliAnalyticsReader(recorder).get_session_page(_flt(), "start_time", 1, 20)  # type: ignore[arg-type]
    page_sql, count_sql = (" ".join(s.split()) for s in recorder.statements)

    assert "LIMIT" in page_sql and "LIMIT" not in count_sql and "count(*)" in count_sql
    # lean: no wide columns selected (the listing check reads first_prompt in a predicate only)
    assert "AS first_prompt" not in page_sql and "AS first_prompt" not in count_sql


@pytest.mark.asyncio
async def test_the_ctx_per_call_page_rounds_to_nine_decimals_and_is_zero_without_calls():
    sql, _ = await _page_query(sort_by="ctx_per_call", page=0, per_page=5)

    assert "WHEN coalesce(c.calls, 0) = 0 THEN 0::numeric" in sql
    assert ", 9) END AS sort_key" in sql
    assert "coalesce(t.cache_read_tokens, 0)" in sql  # the subagent totals count, as in the list row


def _inner_projection(sql: str) -> str:
    """The columns `sel` reads from session_dims (the last SELECT before its FROM session_dims)."""
    head = sql.split("sel AS (", 1)[1].split(" FROM session_dims ", 1)[0]
    return head.rsplit("SELECT ", 1)[1]


@pytest.mark.asyncio
async def test_the_unfiltered_shared_ctx_per_call_page_selects_only_the_ids_so_the_covering_index_can_serve_it():
    sql, _ = await _page_query(sort_by="ctx_per_call", page=0, per_page=5)

    projection = _inner_projection(sql)
    assert projection == "x.session_id"
    for wide in ("repo_remote", "branch", "jwt_email", "project_name", "owner_email", "route_note", "repository"):
        assert wide not in projection
    assert "started_at BETWEEN" in sql  # the window is still decided once, in sel


@pytest.mark.asyncio
async def test_the_ctx_per_call_minimal_projection_keeps_the_order_the_total_and_the_scope_condition():
    sql, _ = await _page_query(sort_by="ctx_per_call", page=1, per_page=5)

    assert f"ORDER BY sort_key DESC, session_id {_C}" in sql and "(SELECT count(*) FROM filtered)" in sql
    sel = sql.split("sel AS (", 1)[1].split("filtered AS", 1)[0]
    assert "x.subscription_type" in sel and "x.project_origin" in sel  # the viewer scope is still applied to sel
    assert "session_id IN (SELECT session_id FROM sel)" in sql


@pytest.mark.parametrize("sort_by", ["start_time", "cost_usd"])
@pytest.mark.asyncio
async def test_the_other_sorts_keep_the_full_lean_projection(sort_by):
    sql, _ = await _page_query(sort_by=sort_by, page=0, per_page=5, rates=_RATES)

    assert "d.repo_remote" in _inner_projection(sql)


@pytest.mark.asyncio
async def test_a_session_page_cannot_sort_by_an_unknown_key():
    with pytest.raises(ValueError, match="models"):
        await PostgresCliAnalyticsReader(_PageRecorder()).get_session_page(  # type: ignore[arg-type]
            _flt(), "models", 0, 5
        )


@pytest.mark.asyncio
async def test_the_cost_sort_needs_the_rates_of_the_window_models():
    with pytest.raises(ValueError, match="rates"):
        await PostgresCliAnalyticsReader(_PageRecorder()).get_session_page(  # type: ignore[arg-type]
            _flt(), "cost_usd", 0, 5
        )


@pytest.mark.asyncio
async def test_the_start_time_page_orders_by_the_stored_start_without_the_activity_range():
    sql, _ = await _page_query(sort_by="start_time", page=0, per_page=5)

    assert "s.started_at AS sort_key" in sql
    assert "act AS" not in sql and "session_events" not in sql
    assert f"ORDER BY started_at DESC, session_id {_C} LIMIT" in sql


@pytest.mark.asyncio
async def test_the_cost_page_orders_by_the_rounded_sql_cost_key_then_session_id():
    sql, args = await _page_query(sort_by="cost_usd", page=0, per_page=5, rates=_RATES)

    assert "k.cost_key" in sql and "round(sum(" in sql  # session_cost_key_sql, the one cost spelling
    assert "coalesce(k.cost_key, 0::numeric) AS sort_key" in sql
    assert f"ORDER BY sort_key DESC, session_id {_C} LIMIT" in sql
    assert ["m"] in args  # the rate models are bound, never interpolated


@pytest.mark.parametrize("sort_by", SESSION_PAGE_SORTS)
@pytest.mark.asyncio
async def test_every_sort_searches_prompt_title_repository_and_branch(sort_by):
    sql, _ = await _page_query(sort_by=sort_by, page=0, per_page=5, search="x", rates=_RATES)

    for column in ("first_prompt", "session_title", "repository", "branch"):
        assert f"s.{column} ILIKE $" in sql


class _StoredRecorder(_PageArgRecorder):
    """The kill switch on and S = `stale`."""

    def __init__(self, stale: list[str]) -> None:
        super().__init__()
        self.stale = stale

    async def fetch(self, sql, *args):
        if sql == SORT_KEYS_ENABLED_SQL:
            await _SqlRecorder.fetch(self, sql, *args)
            self.args.append(args)
            return [{"enabled": True}]
        candidates = sql.startswith("SELECT session_id FROM session_dims WHERE rates_version IS NULL")
        if candidates:
            await _SqlRecorder.fetch(self, sql, *args)
            self.args.append(args)
            return [{"session_id": sid} for sid in self.stale]
        return await super().fetch(sql, *args)


@pytest.mark.asyncio
async def test_the_stored_ctx_page_reads_the_stored_key_and_todays_key_for_s_only():
    recorder = _StoredRecorder(["s1", "s2"])
    await PostgresCliAnalyticsReader(recorder).get_session_page(_flt(), "ctx_per_call", 1, 5)  # type: ignore[arg-type]
    control, candidates, page = recorder.statements
    sql = " ".join(page.split())

    # S is the unstamped sessions, read from their own index; the page statement keeps those in its own `sel`
    assert control == SORT_KEYS_ENABLED_SQL and "WHERE rates_version IS NULL LIMIT" in candidates
    # the unfiltered list: `sel` carries the key's inputs from the index-only scan, `session_dims` is not joined again
    assert "SELECT x.session_id, x.cache_read_total, x.api_call_total FROM session_dims x" in sql
    assert "round(s.cache_read_total::numeric / s.api_call_total, 9)" in sql and "JOIN session_dims sd" not in sql
    # stored for the fresh, today's key for `live`, which is computed over the sessions of `live` alone
    assert "CASE WHEN lk.session_id IS NULL THEN" in sql and "LEFT JOIN live_keys lk" in sql
    assert "live_keys AS ( SELECT l.session_id," in sql and "FROM live l" in sql
    assert "live AS ( SELECT s.session_id FROM sel s WHERE s.session_id = ANY($" in sql  # the ids of S, no stamp test
    assert "JOIN session_dims sd ON sd.session_id = s.session_id WHERE sd.rates_version" not in sql
    # cost_daily and the subagent totals are read for `live` alone: never also hashed against the whole of `sel`
    assert sql.count("session_id IN (SELECT session_id FROM live)") == 2
    assert f"ORDER BY sort_key DESC, session_id {_C}" in sql
    assert ["s1", "s2"] in list(recorder.args[2])  # the page binds S
    for statement in recorder.statements:
        assert _unscoped_fact_branches(statement) == []


@pytest.mark.asyncio
async def test_a_searched_stored_ctx_page_joins_the_stored_inputs_of_session_dims():
    recorder = _StoredRecorder([])
    await PostgresCliAnalyticsReader(recorder).get_session_page(  # type: ignore[arg-type]
        _flt(), "ctx_per_call", 0, 5, search="needle"
    )  # type: ignore[arg-type]
    sql = " ".join(recorder.statements[-1].split())

    assert "JOIN session_dims sd ON sd.session_id = s.session_id" in sql
    assert "round(sd.cache_read_total::numeric / sd.api_call_total, 9)" in sql


@pytest.mark.asyncio
async def test_the_live_sessions_of_a_stored_page_are_only_those_the_search_keeps():
    # S is counted over the searched window, so the live computation must not cover the unsearched one: the cap on S
    # would not bound its work (a search keeps a few sessions, the window has thousands of unstamped ones).
    recorder = _StoredRecorder(["s1"])
    await PostgresCliAnalyticsReader(recorder).get_session_page(  # type: ignore[arg-type]
        _flt(), "ctx_per_call", 0, 5, search="needle", is_unattributed=True
    )
    page = " ".join(recorder.statements[2].split())
    live = page.split("live AS (", 1)[1].split("),", 1)[0]

    assert "s.first_prompt ILIKE $" in live and "s.repository = ''" in live
    assert "s.session_id = ANY($" in live and "session_dims" not in live  # S's ids only: no second look at the table

    unsearched = _StoredRecorder(["s1"])
    await PostgresCliAnalyticsReader(unsearched).get_session_page(_flt(), "ctx_per_call", 0, 5)  # type: ignore[arg-type]
    plain = " ".join(unsearched.statements[2].split()).split("live AS (", 1)[1].split("),", 1)[0]
    assert "ILIKE" not in plain and "s.repository = ''" not in plain


@pytest.mark.asyncio
async def test_the_cost_page_computes_live_the_whole_window_because_its_flags_cover_it():
    # The cost page derives the kind flags of the whole window from `live`, whatever the search: S is counted over
    # the whole window and `live` is not narrowed, or an unstamped session the search drops would lose its flags.
    recorder = _StoredRecorder(["s1"])
    reader = PostgresCliAnalyticsReader(recorder)  # type: ignore[arg-type]
    reader.set_rates(lambda: "v-current")
    await reader.get_cost_page(_flt(), 0, 5, _RATES, search="needle", is_unattributed=True)
    control, candidates, page = recorder.statements
    live = " ".join(page.split()).split("live AS (", 1)[1].split("),", 1)[0]

    assert "ILIKE" not in candidates and "session_dims" in candidates  # S: the table's unstamped, whatever the search
    assert "ILIKE" not in live and "s.repository = ''" not in live  # and `live` is not narrowed by it
    assert "AND (true)" in live


@pytest.mark.asyncio
async def test_the_stored_cost_page_reads_keys_of_the_current_rates_version_and_prices_s_live():
    recorder = _StoredRecorder(["s1"])
    reader = PostgresCliAnalyticsReader(recorder)  # type: ignore[arg-type]
    reader.set_rates(lambda: "v-current")
    await reader.get_cost_page(_flt(), 0, 5, _RATES)
    control, candidates, page = recorder.statements
    sql = " ".join(page.split())

    assert control == SORT_KEYS_ENABLED_SQL
    assert "rates_version IS NULL OR rates_version < $" in candidates and "rates_version > $" in candidates
    assert "v-current" in recorder.args[1]  # the candidates are the sessions of another version, read by the index
    assert ["s1"] in list(recorder.args[2])  # and the page binds S
    # the unfiltered list: `sel` carries the stored key, the kind masks and the models out of the index-only scan
    assert "SELECT x.session_id, x.cost_key, x.models_used, x.kind_masks FROM session_dims x" in sql
    assert "CASE WHEN lk.session_id IS NULL THEN s.cost_key ELSE lk.live_key END" in sql
    assert "JOIN session_dims" not in _without_effective_join(sql)  # only the price meta of the groups of `live`
    assert sql.count("g AS MATERIALIZED (") == 1  # the groups of `live` only
    assert sql.count("session_id IN (SELECT session_id FROM live)") == 2  # cost_daily and the subagent totals
    assert "unnest(grp.models_used, grp.kind_masks)" in sql  # the flags of the fresh sessions
    assert f"ORDER BY sort_key DESC, session_id {_C}" in sql
    for statement in recorder.statements:
        assert _unscoped_fact_branches(statement) == []


@pytest.mark.asyncio
async def test_a_searched_stored_cost_page_joins_session_dims_for_the_key_and_the_masks():
    recorder = _StoredRecorder(["s1"])
    reader = PostgresCliAnalyticsReader(recorder)  # type: ignore[arg-type]
    reader.set_rates(lambda: "v-current")
    await reader.get_cost_page(_flt(), 0, 5, _RATES, search="needle")
    sql = " ".join(recorder.statements[-1].split())

    assert "CASE WHEN lk.session_id IS NULL THEN sd.cost_key ELSE lk.live_key END" in sql
    assert "JOIN session_dims sd ON sd.session_id = s.session_id" in sql
    assert "x.cost_key" not in sql


@pytest.mark.asyncio
async def test_a_cost_page_without_a_rates_version_never_reads_the_control_row():
    recorder = _StoredRecorder(["s1"])
    await PostgresCliAnalyticsReader(recorder).get_cost_page(_flt(), 0, 5, _RATES)  # type: ignore[arg-type]

    assert len(recorder.statements) == 1 and "live AS" not in recorder.statements[0]


@pytest.mark.asyncio
async def test_the_stored_window_flags_merge_the_stored_masks_with_the_live_groups_of_s():
    class _FlagsRecorder(_StoredRecorder):
        async def fetch(self, sql, *args):
            rows = await super().fetch(sql, *args)
            return [] if "ORDER BY model_name" in sql else rows

    recorder = _FlagsRecorder(["s1"])
    flags = await PostgresCliAnalyticsReader(recorder).get_window_model_flags(_flt())  # type: ignore[arg-type]
    control, candidates, statement = recorder.statements
    sql = " ".join(statement.split())

    assert flags == [] and control == SORT_KEYS_ENABLED_SQL and "rates_version IS NULL" in candidates
    assert "unnest(grp.models_used, grp.kind_masks)" in sql and "UNION ALL SELECT * FROM" in sql
    assert sql.count("session_id IN (SELECT session_id FROM live)") == 2
    assert _unscoped_fact_branches(statement) == []


@pytest.mark.asyncio
async def test_the_stored_ctx_read_falls_back_when_s_exceeds_the_cap():
    recorder = _StoredRecorder(["s1", "s2", "s3"])
    reader = PostgresCliAnalyticsReader(recorder, s_cap=2)  # type: ignore[arg-type]
    await reader.get_session_page(_flt(), "ctx_per_call", 0, 5)

    assert 3 in recorder.args[1]  # S is read up to cap + 1
    assert "live AS" not in recorder.statements[-1] and "sd.cache_read_total" not in recorder.statements[-1]


@pytest.mark.asyncio
async def test_the_switch_off_reads_the_control_row_once_and_runs_todays_statement():
    recorder = _PageArgRecorder()
    await PostgresCliAnalyticsReader(recorder).get_session_page(_flt(), "ctx_per_call", 0, 5)  # type: ignore[arg-type]

    assert recorder.statements[0] == SORT_KEYS_ENABLED_SQL and len(recorder.statements) == 2
    assert "session_dims sd" not in recorder.statements[1]


@pytest.mark.asyncio
async def test_a_scope_the_stored_path_cannot_express_never_reads_the_control_row():
    recorder = _StoredRecorder([])
    await PostgresCliAnalyticsReader(recorder).get_session_page(  # type: ignore[arg-type]
        _flt(scope=ViewerScope("a@x.com", True, frozenset(), "a-future-mode")),
        "ctx_per_call",
        0,
        5,  # type: ignore[arg-type]
    )

    assert SORT_KEYS_ENABLED_SQL not in recorder.statements and len(recorder.statements) == 1


@pytest.mark.parametrize("sort_by", ["start_time", "cost_usd"])
@pytest.mark.asyncio
async def test_the_other_sorts_do_not_read_the_control_row(sort_by):
    recorder = _StoredRecorder([])
    await PostgresCliAnalyticsReader(recorder).get_session_page(  # type: ignore[arg-type]
        _flt(), sort_by, 0, 5, rates=_RATES
    )

    assert SORT_KEYS_ENABLED_SQL not in recorder.statements


@pytest.mark.asyncio
async def test_the_bounded_reader_keeps_the_cap():
    async with PostgresCliAnalyticsReader(_SqlRecorder(), s_cap=7).bounded() as scoped:  # type: ignore[arg-type]
        assert scoped._s_cap == 7


class _FrameworkRecorder(_SqlRecorder):
    """Answers the distinct-name-sets read with two sets and the page statement with one row."""

    async def fetch(self, sql, *args):
        if sql == SORT_KEYS_ENABLED_SQL:  # the switch reads as off: today's statements, the control read not counted
            return []
        await super().fetch(sql, *args)
        if sql.lstrip().startswith("SELECT names FROM cli_framework_names"):
            return [{"names": ["a"]}, {"names": []}]
        if "FROM filtered fw JOIN cli_framework_names" in sql:
            return [{"session_id": "s1", "total": 7, "flags": None}]
        if "count(*)::bigint AS total FROM cli_framework_names" in sql:
            return [{"total": 9}]
        return []


@pytest.mark.asyncio
async def test_the_framework_page_builds_the_names_once_then_pages_the_sessions_of_the_accepted_sets():
    recorder = _FrameworkRecorder()
    seen: list[list[list[str]]] = []

    def matching(sets):
        seen.append(sets)
        return [["a"]]

    total, ids, flags = await PostgresCliAnalyticsReader(recorder).get_framework_page(  # type: ignore[arg-type]
        _flt(), "cost_usd", 1, 5, matching, _RATES, "x", True
    )
    create, analyze, sets_sql, page_sql, *rest = (" ".join(st.split()) for st in recorder.statements)

    assert (total, ids) == (7, ["s1"]) and seen == [[["a"], []]] and flags == []
    assert create.startswith("CREATE TEMP TABLE cli_framework_names ON COMMIT DROP AS WITH")
    assert " ".join(classifier_names_by_session_sql("sel").split()) in create  # set-wise names, once
    assert "s.repository = ''" in create and "ILIKE" in create  # search and unattributed narrow the window
    assert analyze == "ANALYZE cli_framework_names"
    assert sets_sql == "SELECT names FROM cli_framework_names GROUP BY names"
    assert "to_jsonb(n.names) IN (SELECT jsonb_array_elements(" in page_sql
    assert f"ORDER BY fw.sort_key DESC, fw.session_id {_C} LIMIT" in page_sql and "count(*) OVER ()" in page_sql
    assert "g AS MATERIALIZED (" in page_sql and "bool_or(" in page_sql  # the cost sort's flags come from its groups
    assert rest and any("bool_or(" in st for st in rest)  # an empty flags answer falls back to the window flags


@pytest.mark.asyncio
async def test_a_framework_page_past_the_last_match_counts_the_accepted_sessions():
    class Empty(_FrameworkRecorder):
        async def fetch(self, sql, *args):
            if "FROM filtered fw JOIN cli_framework_names" in sql:
                self.statements.append(sql)
                return []
            return await super().fetch(sql, *args)

    recorder = Empty()
    await PostgresCliAnalyticsReader(recorder).get_framework_page(  # type: ignore[arg-type]
        _flt(), "start_time", 4, 5, lambda sets: sets
    )
    assert any(
        "count(*)::bigint AS total FROM cli_framework_names n WHERE" in " ".join(st.split())
        for st in recorder.statements
    )


@pytest.mark.asyncio
async def test_a_framework_search_with_a_nul_character_matches_nothing_without_the_names_statement():
    recorder = _SqlRecorder()
    page = await PostgresCliAnalyticsReader(recorder).get_framework_page(  # type: ignore[arg-type]
        _flt(), "start_time", 0, 5, lambda sets: sets, search="a\x00b"
    )
    assert page[:2] == (0, [])
    assert not any("cli_framework_names" in st for st in recorder.statements)


def test_restricting_a_filter_to_session_ids_keeps_every_other_scope():
    f = _flt(users=["Dev@X.com"], projects=["p"])
    narrowed = f.restricted_to(["s1", "s2"])
    cte = PostgresCliAnalyticsReader._sessions_cte(narrowed)

    assert "lower(user_email) = ANY($users::text[])" in cte and "project_name = ANY($projects::text[])" in cte
    assert "session_id = ANY($session_ids::text[])" in cte
    assert window_params(narrowed)["session_ids"] == ["s1", "s2"]
    assert (window_params(narrowed)["users"], window_params(narrowed)["projects"]) == (["dev@x.com"], ["p"])
    assert f.session_ids is None and "session_ids" not in window_params(f)  # the original is untouched


def test_session_ids_never_replace_a_filter_that_denies_every_session():
    cte = PostgresCliAnalyticsReader._sessions_cte(_flt(deny_all=True).restricted_to(["s1"]))

    assert "AND false" in cte  # the scope comes first, the denying filter still applies
    assert "session_id = ANY($session_ids" not in cte  # a denied filter never reaches the id narrowing


@pytest.mark.asyncio
async def test_cost_kpis_selects_total_api_calls():
    sql, _ = await _sql_of("get_cost_kpis")
    assert "coalesce(sum(c.api_call_count), 0)::bigint" in sql
    assert "AS total_api_calls" in sql


@pytest.mark.asyncio
async def test_session_cost_facts_selects_api_call_count():
    sql, _ = await _sql_of("get_session_cost_facts")
    assert "sum(c.api_call_count)::bigint" in sql
    assert "AS api_call_count" in sql


@pytest.mark.parametrize("method", ["get_users", "get_session_cost_facts", "get_session_detail_cost"])
@pytest.mark.asyncio
async def test_the_top_model_is_the_largest_row_of_the_original_cost_grain(method: str) -> None:
    # cost_daily holds several rows per (day, session, user, model, query_source) once plugin data adds
    # speed, geo, scope and agent type. Their calls are summed back to that grain, then the largest row
    # wins: ordering by a single row's api_call_count would let a model split over many rows lose.
    recorder = _SqlRecorder()
    reader = PostgresCliAnalyticsReader(recorder)  # type: ignore[arg-type]
    if method == "get_session_detail_cost":
        await reader.get_session_detail_cost("s1", scope=DETAIL_SCOPE)
    else:
        await getattr(reader, method)(_flt())
    (statement,) = recorder.statements
    sql = " ".join(statement.split())

    # the model of the grain is the normalised name: a model run on several routes ranks and is returned as one
    model = _NORMALIZED_MODEL_NAME_SQL.replace("d.model_name", "c.model_name")
    assert "sum(c.api_call_count) OVER w AS grain_calls" in sql
    assert f"WINDOW w AS (PARTITION BY c.day, c.session_id, c.user_email, {model}, c.query_source)) c" in sql
    assert f"(array_agg({model} ORDER BY c.grain_calls DESC NULLS LAST, c.day, c.session_id" in sql
    assert "ORDER BY c.api_call_count" not in sql
    # cost_daily is read for the grain_calls subquery, again inside sel's own activity-window checks (thirteen times:
    # the live-resumed probe twice and the from-the-first-day probe of the underived started arm, and
    # the whole-day and window-day probes of each of the five arms that ask `_active_in_window`), and once more per `_DEVELOPER`
    # occurrence for its own cost-email fallback subquery (get_users reads the developer column of `sel`, which
    # computes it once, and get_session_cost_facts uses it once); a plain `FROM cost_daily c` has no grain_calls column. The listing gate (`_is_listed`) reads it too, once per
    # arm, and is taken out first, so the count does not move with that gate's own rule.
    listing_gate = re.escape(" ".join(_is_listed("ALIAS").split())).replace("ALIAS", r"\w+")
    without_gate = re.sub(listing_gate, "", sql)
    developer_reads = {"get_users": 1, "get_session_cost_facts": 1}.get(method, 0)
    expected_cost_daily_reads = 1 if method == "get_session_detail_cost" else 14 + developer_reads
    assert without_gate.count("cost_daily") == expected_cost_daily_reads
    assert "(SELECT c.*, sum(c.api_call_count) OVER w AS grain_calls, " in sql


@pytest.mark.asyncio
async def test_session_detail_model_costs_groups_by_model_for_one_session():
    recorder = _SqlRecorder()
    reader = PostgresCliAnalyticsReader(recorder)  # type: ignore[arg-type]
    await reader.get_session_detail_model_costs("s1", scope=DETAIL_SCOPE)
    (statement,) = recorder.statements
    sql = " ".join(statement.split())
    assert "GROUP BY c.model_name" in sql
    assert "FROM cost_daily c WHERE c.session_id = $1" in sql
    assert "FROM session_usage u WHERE u.attrs->>'token_source' = 'subagent_usage' AND u.session_id = $1" in sql


@pytest.mark.asyncio
async def test_users_daily_activity_still_groups_by_the_fact_day():
    sql, _ = await _sql_of("get_users_daily_activity")

    assert "act.day AS day" in sql
    assert "GROUP BY 1, 2" in sql


# ── lines, turns, files, active time ──


@pytest.mark.parametrize(
    "method",
    [
        "get_lines_totals",
        "get_lines_daily",
        "get_lines_by_user",
        "get_lines_by_session",
        "get_turns_by_session",
        "get_file_facts_by_session",
        "get_active_ms_by_session",
    ],
)
@pytest.mark.asyncio
async def test_fact_methods_have_no_day_window_and_stay_scoped(method):
    sql, _ = await _sql_of(method)

    assert "day BETWEEN" not in sql
    assert "WHERE AND" not in sql
    assert "JOIN sel" in sql or "IN (SELECT session_id FROM sel)" in sql


@pytest.mark.asyncio
async def test_lines_by_user_inner_joins_sel():
    sql, _ = await _sql_of("get_lines_by_user")

    assert "LEFT JOIN sel" not in sql
    assert "JOIN sel" in sql


@pytest.mark.asyncio
async def test_file_facts_scope_both_branches_without_a_window():
    sql, _ = await _sql_of("get_file_facts_by_session")

    assert _unscoped_fact_branches(sql) == []
    assert sql.count("JOIN sel s ON s.session_id =") == 2  # tool facts and file touches, each joined to sel


@pytest.mark.asyncio
async def test_file_facts_changed_only_counts_written_or_edited_files():
    """files_changed must not count a file whose only touches were reads, or a rejected/failed
    Write/Edit — only a file with at least one successful Write or Edit counts (EPMCDME-15583)."""
    sql, _ = await _sql_of("get_file_facts_by_session")

    assert "count(*) FILTER (WHERE written OR edited) AS files_changed" in sql


# ── invocations and tools ──


def _without_sel(sql: str) -> str:
    """`sql` with the body of its `sel` CTE removed (parentheses matched, so nested subqueries stay inside)."""
    start = sql.index("sel AS (") + len("sel AS (")
    depth = 1
    for i in range(start, len(sql)):
        depth += {"(": 1, ")": -1}.get(sql[i], 0)
        if depth == 0:
            return sql[:start] + sql[i:]
    raise AssertionError("unbalanced sel CTE")


@pytest.mark.parametrize("method", ["get_tool_success_by_session", "get_tool_usage", "get_invocations"])
@pytest.mark.asyncio
async def test_invocation_methods_read_the_scoped_hourly_rollup_without_a_window(method: str) -> None:
    sql, _ = await _sql_of(method)
    # sel decides the window, from raw records too; the invocation query itself must not.
    body = _without_sel(sql)

    assert "FROM invocations_hourly" in body
    assert "IN (SELECT session_id FROM sel)" in body or "JOIN sel s ON s.session_id = i.session_id" in body
    forbidden = ["hour >=", "ts BETWEEN", "ts >=", "FROM spans", "FROM log_events"]
    if method != "get_invocations":  # its slash commands also read session_dims.commands
        forbidden.append("UNION")
    for fragment in forbidden:
        assert fragment not in body


@pytest.mark.parametrize("method", ["get_tool_success_by_session", "get_tool_usage", "get_invocations"])
@pytest.mark.asyncio
async def test_invocation_methods_bind_only_window_and_filter_parameters(method):
    recorder = _SqlRecorder()
    await getattr(PostgresCliAnalyticsReader(recorder), method)(_flt())  # type: ignore[arg-type]

    if method == "get_invocations":
        # get_invocations binds builtin_commands as $3 parameter
        assert "$3::text[]" in recorder.statements[0]
    else:
        # Tool methods bind only window and filter, no $3 parameter
        assert "$3" not in recorder.statements[0]


# -- audit: the window is decided only in sel --

_ALL_FILTERS = [{}, {"deny_all": True}, {"projects": ["p"]}]
_REMOVED_WINDOWS = ("day BETWEEN", "$d0", "$d1", "$h0", "$h1", "_EDGES", "_INNER_HOURS")


@pytest.mark.parametrize("filters", _ALL_FILTERS, ids=["unfiltered", "deny_all", "projects"])
@pytest.mark.parametrize(("method", "kwargs"), _WINDOWED_CALLS)
@pytest.mark.asyncio
async def test_no_fact_query_carries_its_own_window_and_all_are_scoped_to_sel(method, kwargs, filters):
    statements = await _call(method, kwargs, filters)

    assert statements
    for sql in statements:
        assert _unscoped_fact_branches(sql) == []
        for removed in _REMOVED_WINDOWS:
            assert removed not in sql


# -- window boundaries: inclusive BETWEEN evaluated against the parameters actually bound --


class _ArgRecorder(_SqlRecorder):
    def __init__(self) -> None:
        super().__init__()
        self.args: list[tuple] = []

    async def fetch(self, sql, *args):
        self.args.append(args)
        return await super().fetch(sql, *args)


async def _bound_window(f: LocalAnalyticsFilter) -> tuple[datetime, datetime]:
    """The (lower, upper) the database receives for the `started_at BETWEEN` predicate in sel (the exact-
    admission arm for a session that started inside the window)."""
    recorder = _ArgRecorder()
    await PostgresCliAnalyticsReader(recorder).get_session_start_times(f)  # type: ignore[arg-type]
    match = re.search(r"started_at BETWEEN \$(\d+)::timestamptz AND \$(\d+)::timestamptz", recorder.statements[0])
    assert match
    return recorder.args[0][int(match.group(1)) - 1], recorder.args[0][int(match.group(2)) - 1]


def _in_window(started_at: datetime, bounds: tuple[datetime, datetime]) -> bool:
    return bounds[0] <= started_at <= bounds[1]  # SQL BETWEEN is inclusive on both ends


@pytest.mark.parametrize(
    ("offset_from", "delta", "included"),
    [
        ("start", timedelta(0), True),
        ("end", timedelta(0), True),
        ("start", timedelta(milliseconds=-1), False),
        ("end", timedelta(milliseconds=1), False),
        ("start", timedelta(milliseconds=1), True),
        ("end", timedelta(milliseconds=-1), True),
    ],
    ids=["at-start", "at-end", "just-before-start", "just-after-end", "just-after-start", "just-before-end"],
)
@pytest.mark.asyncio
async def test_session_start_boundaries_are_inclusive_at_both_ends(offset_from, delta, included):
    f = _flt()
    bounds = await _bound_window(f)
    anchor = bounds[0] if offset_from == "start" else bounds[1]

    assert _in_window(anchor + delta, bounds) is included


@pytest.mark.asyncio
async def test_bound_window_values_are_the_ms_truncated_filter_bounds():
    f = LocalAnalyticsFilter(
        scope=EXCLUDE_SCOPE,
        start_dt=datetime(2026, 9, 1, 8, 30, 0, 999999),
        end_dt=datetime(2026, 9, 8, 17, 45, 0, 500),
    )

    assert await _bound_window(f) == (
        datetime(2026, 9, 1, 8, 30, 0, 999000, tzinfo=UTC),
        datetime(2026, 9, 8, 17, 45, 0, 0, tzinfo=UTC),
    )


# ── slash commands: one source per session ──

_SCOPED = "AND session_id IN (SELECT session_id FROM sel)"


async def _invocation_statement(**filters: object) -> str:
    """The statement of `get_invocations`, named parameters kept, whitespace collapsed."""
    captured: list[str] = []

    async def capture(sql: str, params: dict[str, object]) -> list[dict[str, object]]:
        captured.append(sql)
        return []

    reader = PostgresCliAnalyticsReader(_SqlRecorder())  # type: ignore[arg-type]
    reader._q = capture  # type: ignore[method-assign]
    await reader.get_invocations(_flt(**filters))
    (sql,) = captured
    return " ".join(sql.split())


async def _invocation_branches(**filters: object) -> list[str]:
    """The UNION ALL branches of `get_invocations`, named parameters kept, whitespace collapsed."""
    sql = await _invocation_statement(**filters)
    start = sql.index("FROM (", sql.index("AS count")) + len("FROM (")
    body = sql[start : sql.rindex(") u")]
    return [" ".join(branch.split()) for branch in body.split("UNION ALL")]


def _no_summary(column: str) -> str:
    return f"NOT EXISTS (SELECT 1 FROM session_dims sd WHERE sd.session_id = {column} AND sd.summary_ts IS NOT NULL)"


def _not_a_skill(session_column: str, name_column: str) -> str:
    """A command name that is a skill (kind 2) of the same session is that skill's, not a slash command."""
    return (
        "NOT EXISTS (SELECT 1 FROM skill_rows sk "
        f"WHERE sk.kind = 2 AND sk.session_id = {session_column} AND sk.name = {name_column})"
    )


# The skill and agent rows of the selected sessions, read once and shared by the Skills branch and both exclusions.
_SKILL_ROWS_CTE = (
    "skill_rows AS MATERIALIZED (SELECT kind, name, session_id, calls AS c FROM invocations_hourly "
    "WHERE kind IN (2, 3) AND session_id IN (SELECT session_id FROM sel))"
)


_ROLLUP_NOT_A_SKILL = _not_a_skill("invocations_hourly.session_id", "invocations_hourly.name")
_SUMMARY_NOT_A_SKILL = _not_a_skill("session_dims.session_id", "(e.cmd #>> '{}')")


@pytest.mark.parametrize("filters", _ALL_FILTERS, ids=["unfiltered", "deny_all", "projects"])
@pytest.mark.asyncio
async def test_invocations_have_three_branches_each_scoped_to_sel(filters: dict[str, object]) -> None:
    branches = await _invocation_branches(**filters)

    assert len(branches) == 3
    # The Skills branch reads the scoped `skill_rows`; the two command branches carry the scope themselves.
    assert branches[0] == "SELECT kind, name, c FROM skill_rows"
    assert all(branch.endswith(_SCOPED) for branch in branches[1:])


@pytest.mark.asyncio
async def test_skill_and_agent_invocations_come_from_the_hourly_rollup_alone() -> None:
    branches = await _invocation_branches()

    assert "SELECT kind, name, c FROM skill_rows" in branches
    assert _SKILL_ROWS_CTE in await _invocation_statement()


@pytest.mark.asyncio
async def test_the_skill_rows_are_read_from_the_hourly_rollup_once_for_every_branch_that_needs_them() -> None:
    # One scan of the skill and agent rows serves the Skills branch and both exclusions: a probe of the partitioned
    # table per command row visited every partition each time and cost up to four times the query before it.
    sql = await _invocation_statement()

    assert sql.count("FROM invocations_hourly WHERE kind IN (2, 3)") == 1
    assert sql.count("FROM skill_rows") == 3
    assert "FROM invocations_hourly sk" not in sql


@pytest.mark.asyncio
async def test_otel_slash_commands_count_only_for_sessions_without_a_summary() -> None:
    # Missing, a session with a summary would count its commands twice: OTel and session_dims.commands.
    # Built-in command names are excluded via parameter binding.
    from codemie.repository.cli_analytics.vocabulary import BUILTIN_COMMAND_NAMES

    branches = await _invocation_branches()

    assert (
        "SELECT kind, name, calls AS c FROM invocations_hourly WHERE kind = 4 "
        f"AND {_no_summary('invocations_hourly.session_id')} AND name <> ALL($builtin_commands::text[]) "
        f"AND {_ROLLUP_NOT_A_SKILL} {_SCOPED}"
    ) in branches

    # Verify that compact is not excluded by the branch predicate
    assert "compact" not in BUILTIN_COMMAND_NAMES


@pytest.mark.asyncio
async def test_summary_sessions_count_every_string_command_once_by_the_shared_window() -> None:
    from codemie.repository.cli_analytics.vocabulary import BUILTIN_COMMAND_NAMES

    branches = await _invocation_branches()

    summary = [b for b in branches if "jsonb_array_elements" in b]
    assert summary == [
        "SELECT 4, e.cmd #>> '{}', 1 FROM session_dims, jsonb_array_elements(session_dims.commands) AS e(cmd) "
        "WHERE session_dims.summary_ts IS NOT NULL AND jsonb_typeof(e.cmd) = 'string' AND e.cmd #>> '{}' <> '' AND (e.cmd #>> '{}') <> ALL($builtin_commands::text[]) "
        f"AND {_SUMMARY_NOT_A_SKILL} {_SCOPED}"
    ]
    # The window is the one of `sel`: the branch has no time predicate of its own.
    assert "started_at" not in summary[0] and "BETWEEN" not in summary[0]

    # Verify that compact is not excluded by the branch predicate
    assert "compact" not in BUILTIN_COMMAND_NAMES


@pytest.mark.asyncio
async def test_an_empty_summary_command_counts_nothing_and_names_are_taken_as_stored() -> None:
    # The rollup skips a blank name; without the filter an empty element of session_dims.commands
    # would count as a blank-named command. Names are not rewritten: commands are stored without
    # a leading slash and the server does not guess.
    (summary,) = [b for b in await _invocation_branches() if "jsonb_array_elements" in b]

    assert "AND jsonb_typeof(e.cmd) = 'string' AND e.cmd #>> '{}' <> '' " in summary
    assert summary.startswith("SELECT 4, e.cmd #>> '{}', 1 FROM session_dims, ")
    assert "ltrim" not in summary


@pytest.mark.asyncio
async def test_a_command_that_is_a_skill_of_its_own_session_is_not_counted_as_a_command() -> None:
    """The skill keeps its kind 2 count under Skills; only the two command branches drop the name."""
    branches = await _invocation_branches()

    skill_agent, *commands = branches
    assert skill_agent == "SELECT kind, name, c FROM skill_rows" and "sk.kind = 2" not in skill_agent
    assert [_ROLLUP_NOT_A_SKILL in commands[0], _SUMMARY_NOT_A_SKILL in commands[1]] == [True, True]


@pytest.mark.asyncio
async def test_class_lists_by_invocation_drop_the_same_session_skill_names_from_both_command_branches() -> None:
    # The per-row class lists must agree with the counts: no `command` list row for a name get_invocations dropped.
    captured: list[str] = []

    async def capture(sql: str, params: dict[str, object]) -> list[dict[str, object]]:
        captured.append(" ".join(sql.split()))
        return []

    reader = PostgresCliAnalyticsReader(_SqlRecorder())  # type: ignore[arg-type]
    reader._q = capture  # type: ignore[method-assign]
    await reader.get_class_lists(_flt(), "invocation")

    (sql,) = captured
    assert sql.count(_ROLLUP_NOT_A_SKILL) == 1
    assert sql.count(_SUMMARY_NOT_A_SKILL) == 1
    assert (
        "skill_rows AS MATERIALIZED (SELECT kind, name, session_id FROM invocations_hourly "
        "WHERE kind IN (2, 3) AND session_id IN (SELECT session_id FROM sel))"
    ) in sql
    assert "FROM skill_rows UNION ALL" in sql


def test_window_params_omit_projects_when_project_unattributed():
    params = window_params(_flt(projects=["p"], project_unattributed=True))

    assert "projects" not in params


def test_window_params_keep_projects_by_default():
    assert window_params(_flt(projects=["p"]))["projects"] == ["p"]


@pytest.mark.asyncio
async def test_scalars_agent_count_has_dedup_correction_like_skill_count():
    """get_session_detail_scalars corrects skill_count for hook-only dispatches not yet in
    tool_facts_daily; agent_count must have the same correction, or a skill-tagged subagent
    dispatch that hasn't rolled up yet undercounts/overcounts agent_count."""
    recorder = _SqlRecorder()

    await PostgresCliAnalyticsReader(recorder).get_session_detail_scalars("s1", scope=DETAIL_SCOPE)

    sql = " ".join(recorder.statements[0].split())
    agent_count_expr = sql.split("AS agent_count")[0].rsplit("AS tool_call_count", 1)[-1]
    assert "FROM hook_events" in agent_count_expr
    assert "agent.subagent.start" in agent_count_expr
    assert "NOT IN (SELECT subagent_type FROM spans" in agent_count_expr
    # a Claude Code skill-tagged start is a skill, not an agent; another client's stays an agent
    assert (
        "AND NOT (coalesce(he.skill_name, '') <> '' AND coalesce(he.attrs->>'platform', 'claude-code') = "
        "'claude-code')" in agent_count_expr
    )
    # a fork of a counted Skill call is a skill, never an agent, with or without skill_name; the Skill end names
    # it by its fork_agent_id, else by the complete agentId in its tool_response
    in_response = tool_response_agent_id("he_e.attrs->>'tool_response'")
    agent_id = f"coalesce(nullif(he_e.attrs->>'fork_agent_id', ''), {in_response})"
    assert (
        "AND NOT (coalesce(he.attrs->>'platform', 'claude-code') = 'claude-code' "
        "AND EXISTS (SELECT 1 FROM hook_events he_e WHERE he_e.session_id = he.session_id "
        "AND he_e.event_type = 'agent.tool.end' AND he_e.tool_name = 'Skill' "
        "AND coalesce(he_e.attrs->>'platform', 'claude-code') = 'claude-code' "
        f"AND {agent_id} = he.agent_id AND he_e.tool_use_id <> '' "
        "AND (EXISTS (SELECT 1 FROM spans he_s WHERE he_s.session_id = he_e.session_id AND he_s.span_kind = 1 "
        "AND he_s.tool_use_id = he_e.tool_use_id AND he_s.skill_name <> '' "
        f"AND {executed_tool_span('he_s', 'Skill')})" in agent_count_expr
    )
    # nor is the fork a slash command pairs with, with or without skill_name
    assert (
        "AND NOT ((he.event_type = 'agent.subagent.start' AND coalesce(he.attrs->>'platform', 'claude-code') = "
        "'claude-code' AND NOT EXISTS (SELECT 1 FROM hook_events he_p WHERE he_p.session_id = he.session_id "
        "AND he_p.event_type = 'agent.subagent.start' AND he.agent_id <> '' AND he_p.agent_id = he.agent_id "
        "AND (he_p.ts, he_p.ingest_seq) < (he.ts, he.ingest_seq)) "
        "AND NOT EXISTS (SELECT 1 FROM hook_events he_s WHERE he_s.session_id = he.session_id" in agent_count_expr
    )
    assert "AND he_d.event_type = 'agent.skill.dispatch'" in agent_count_expr
    # the day with no span is the UTC day, as in the rollups
    assert (
        "AND sp.ts >= date_trunc('day', he.ts, 'UTC') AND sp.ts < date_trunc('day', he.ts, 'UTC') + interval '1 day'"
        in agent_count_expr
    )


@pytest.mark.asyncio
async def test_dispatch_union_branch_treats_subagent_hook_skill_name_as_skill_dispatch():
    """A forked skill's SubagentStart (skill_name, no TOOL span) is a skill row, not an agent, read by its own
    agentId, unless its initiator has a row: a Skill span whose result names its agentId, or the slash-command
    dispatch it pairs with. A dispatch row takes its fork's cost by the fork's agentId."""
    recorder = _SqlRecorder()

    await PostgresCliAnalyticsReader(recorder).get_session_detail_dispatches("s1", scope=DETAIL_SCOPE)

    sql = " ".join(recorder.statements[0].split())
    assert (
        "FROM hook_events h LEFT JOIN stopped st ON st.agent_id = h.agent_id AND h.agent_id <> '' "
        "LEFT JOIN agent_usage au ON au.agent_id = h.agent_id AND h.agent_id <> '' "
        "WHERE h.session_id = $1::text AND h.event_type = 'agent.subagent.start' AND h.skill_name <> '' "
        f"AND octet_length(h.skill_name) <= {MAX_KEY_BYTES} "
        "-- one row per fork: a re-sent or resumed start of the same agent_id is not another invocation "
        "AND NOT EXISTS (SELECT 1 FROM hook_events h_p WHERE h_p.session_id = h.session_id "
        "AND h_p.event_type = 'agent.subagent.start' AND h.agent_id <> '' AND h_p.agent_id = h.agent_id "
        "AND (h_p.ts, h_p.ingest_seq) < (h.ts, h.ingest_seq)) "
        "AND NOT EXISTS (SELECT 1 FROM dispatch_fork df WHERE df.agent_id = h.agent_id) "
        "AND NOT EXISTS (SELECT 1 FROM t JOIN skill_fork sf ON sf.tool_use_id = t.tool_use_id "
        "WHERE t.skill_name <> '' AND sf.agent_id = h.agent_id)" in sql
    )
    assert "WHERE d.session_id = $1::text AND d.event_type = 'agent.skill.dispatch' AND d.skill_name <> ''" in sql
    # (b): same prompt_id, the earliest fork candidate at or after the dispatch with its skill name, else the
    # earliest without one
    assert (
        "WHERE f.session_id = d.session_id AND f.agent_id <> '' AND (f.event_type = 'agent.subagent.start' "
        "AND coalesce(f.attrs->>'platform', 'claude-code') = 'claude-code' "
        "AND NOT EXISTS (SELECT 1 FROM hook_events f_p WHERE f_p.session_id = f.session_id "
        "AND f_p.event_type = 'agent.subagent.start' AND f.agent_id <> '' AND f_p.agent_id = f.agent_id "
        "AND (f_p.ts, f_p.ingest_seq) < (f.ts, f.ingest_seq)) "
        "AND NOT EXISTS (SELECT 1 FROM hook_events f_s WHERE f_s.session_id = f.session_id" in sql
    )
    # a dispatch whose prompt_id holds another dispatch pairs with none
    assert (
        "AND f.prompt_id = d.prompt_id AND (f.skill_name = d.skill_name OR coalesce(f.skill_name, '') = '') "
        "AND f.ts >= d.ts "
        "AND coalesce(d.attrs->>'platform', 'claude-code') = 'claude-code' AND d.prompt_id <> '' "
        "AND NOT EXISTS (SELECT 1 FROM hook_events d_o WHERE d_o.session_id = d.session_id "
        "AND d_o.event_type = 'agent.skill.dispatch' "
        "AND coalesce(d_o.attrs->>'platform', 'claude-code') = 'claude-code' "
        "AND d_o.prompt_id = d.prompt_id AND (d_o.ts, d_o.ingest_seq) <> (d.ts, d.ingest_seq)) "
        "ORDER BY coalesce(f.skill_name, '') = '', f.ts, f.ingest_seq LIMIT 1" in sql
    )
    assert "FROM dispatch_fork df LEFT JOIN inline_usage iu ON iu.ts = df.ts" in sql
    assert "LEFT JOIN stopped st ON st.agent_id = df.agent_id" in sql
    # a dispatch without a fork takes the requests attributed to its skill in its own prompt, 0 without any
    assert "CASE WHEN df.agent_id IS NULL THEN coalesce(iu.cost_usd, 0) ELSE au.cost_usd END::float8" in sql
    assert "x.skill_name = w.skill_name" in sql
    # identical re-sent dispatch rows (hook_events has no unique key) share one window, so they cannot double the sums
    assert "SELECT DISTINCT d.ts, d.skill_name, d.prompt_id, df.agent_id, df.ts AS fork_ts" in sql
    assert "FROM paired_requests WHERE scope_kind = 'skill' AND agent_id = ''" in sql
    # a subagent no LLM request names takes its own paired requests, never on top of its span-grouped ones
    assert "WHERE g.agent_id <> '' AND NOT EXISTS (SELECT 1 FROM agent_groups ag WHERE ag.agent_id = g.agent_id)" in sql


@pytest.mark.asyncio
async def test_an_agent_call_is_a_dispatch_only_with_run_evidence_from_an_hour_before_to_a_day_after_it():
    """An Agent or Skill call is a dispatch only through the gate the rollups count it by."""
    recorder = _SqlRecorder()

    await PostgresCliAnalyticsReader(recorder).get_session_detail_dispatches("s1", scope=DETAIL_SCOPE)

    sql = " ".join(recorder.statements[0].split())
    # coalesce: ingest stores an absent subagent_type as NULL, and NULL = '' would drop skill rows
    assert (
        f"AND (CASE WHEN coalesce(s.subagent_type, '') <> '' THEN {executed_tool_span('s', 'Agent')} "
        f"ELSE {executed_tool_span('s', 'Skill')} END)"
    ) in sql


# ── get_session_detail_dispatches: exact agent attribution via the agentId chain ──


async def _dispatches_sql() -> str:
    recorder = _SqlRecorder()
    await PostgresCliAnalyticsReader(recorder).get_session_detail_dispatches("s1", scope=DETAIL_SCOPE)  # type: ignore[arg-type]
    assert len(recorder.statements) == 1
    return " ".join(recorder.statements[0].split())


@pytest.mark.asyncio
async def test_agent_id_is_read_from_the_agent_tool_call_hook_event():
    # The agentId an Agent call started comes from the agent-call rule (the end's field, the call's stop, the complete
    # result text), keyed on the call's tool_use_id: the end row keeps only its time, since a foreground result is
    # cut before its agentId. A Skill call's fork is named by the Skill call's end. Matched by identity (the
    # tool_use_id), never by position or timing.
    sql = await _dispatches_sql()
    call_ids = " ".join(agent_call_ids_cte("$1::text").split())

    # an error closes a call like an end does: a call that errored and a stop names still gets its agent id
    assert (
        "SELECT DISTINCT ON (tool_use_id) tool_use_id, ts FROM hook_events WHERE session_id = $1::text "
        "AND event_type IN ('agent.tool.end', 'agent.tool.error') AND tool_name IN ('Agent') "
        "AND tool_use_id <> ''" in sql
    )
    assert "AND event_type = 'agent.tool.start' AND tool_name IN ('Agent') AND tool_use_id <> ''" in sql
    # every call is resolved once for the session (call_ids), not once per call: a correlated lookup scanned the
    # whole session per call and took 37 s on a session of 200 calls
    assert f", {call_ids}, launched AS (" in sql
    assert (
        "FROM (SELECT x.tool_use_id, ci.agent_id, ci.claimed_id "
        "FROM (SELECT tool_use_id FROM agent_end UNION SELECT tool_use_id FROM agent_start) x "
        "LEFT JOIN call_ids ci ON ci.tool_use_id = x.tool_use_id) c" in sql
    )
    assert "WHERE e.tool_use_id IS NOT NULL OR c.agent_id IS NOT NULL" in sql
    assert "acf_" not in sql and "acl_" not in sql and "LATERAL (SELECT DISTINCT acf" not in sql
    # the slash-command pairing reads the agents the calls named from the same set
    assert dispatch_fork_candidate("f", "call_ids") in sql
    assert "tool_name = 'Agent' AND tool_use_id <> ''" not in sql
    in_response = tool_response_agent_id("hook_events.attrs->>'tool_response'")
    skill_agent_id = f"coalesce(nullif(hook_events.attrs->>'fork_agent_id', ''), {in_response})"
    assert (
        f"tool_use_id, {skill_agent_id} AS agent_id FROM hook_events WHERE session_id = $1::text "
        "AND event_type = 'agent.tool.end' AND tool_name = 'Skill' AND tool_use_id <> '' "
        "AND coalesce(attrs->>'platform', 'claude-code') = 'claude-code'" in sql
    )
    assert "agentId[^a-zA-Z0-9_-]+" not in sql
    assert "LEFT JOIN launched la ON la.tool_use_id = t.tool_use_id" in sql
    assert (
        "LEFT JOIN skill_fork sf ON sf.tool_use_id = t.tool_use_id AND t.tool_use_id <> '' AND t.skill_name <> ''"
        in sql
    )


@pytest.mark.asyncio
async def test_agent_cost_is_summed_from_the_api_requests_of_its_llm_request_group():
    # The subagent's llm_request spans carry its agentId and name, as their parent, the span that
    # groups its api_request events. Its cost is the plain sum over those events, joined by agentId.
    sql = await _dispatches_sql()

    assert "span_kind = 4" in sql and "attrs ? 'agent_id'" in sql
    assert (
        "FROM (SELECT DISTINCT agent_id FROM agent_groups) g JOIN log_events l ON l.span_id IN "
        "(SELECT ag.parent_span_id FROM agent_groups ag WHERE ag.agent_id = g.agent_id) AND l.session_id" in sql
    )
    assert "LEFT JOIN agent_usage au ON au.agent_id = coalesce(la.agent_id, sf.agent_id)" in sql


@pytest.mark.asyncio
async def test_agent_run_time_runs_from_its_subagent_start_to_its_subagent_stop_event():
    # The run time of any agent, background or foreground, is its own SubagentStart hook event (found by the
    # agentId of its call's result) to its own SubagentStop; without the start, the Agent tool call's start
    # (agent.tool.start); the launch ack only when both are missing: it arrives seconds after the call. The
    # tool-execution span closes at launch, so it is not used. A forked skill's run is its fork's.
    sql = await _dispatches_sql()

    assert (
        "SELECT agent_id, min(ts) AS ts FROM hook_events WHERE session_id = $1::text "
        "AND event_type = 'agent.subagent.start' AND agent_id <> '' GROUP BY agent_id" in sql
    )
    assert "coalesce(f.ts, s.ts, e.ts) AS launch_ts" in sql
    assert "LEFT JOIN forked f ON f.agent_id = c.agent_id" in sql
    assert "async_launched" not in sql
    assert "event_type = 'agent.subagent.stop'" in sql
    assert "LEFT JOIN stopped st ON st.agent_id = coalesce(la.agent_id, sf.agent_id)" in sql
    assert (
        "CASE WHEN sf.agent_id IS NOT NULL THEN CASE WHEN st.ended_at >= fs.ts "
        "THEN (extract(epoch FROM st.ended_at - fs.ts) * 1000)::bigint END" in sql
    )
    assert "subagent_duration_ms" in sql
    # the latest stop's own duration_ms (not a sum over every stop: the CLI's own value already covers every
    # earlier run and the idle between them) less the idle time is the agent row's duration; the stop's
    # timestamp minus the start is the fallback; a forked skill (no agent id of its own call) never reads it
    duration = _attr_ms("x", "duration_ms")
    idle_ms = _ms("i.idle")
    assert f"SELECT DISTINCT ON (x.agent_id) x.agent_id, x.ts, {duration} AS duration_ms" in sql
    assert (
        f"CASE WHEN last.duration_ms IS NOT NULL THEN last.duration_ms - coalesce({idle_ms}, 0) "
        "END AS stop_duration_ms" in sql
    )
    assert sql.count("AS stop_duration_ms") == 1
    assert (
        "CASE WHEN la.agent_id IS NOT NULL AND st.stop_duration_ms IS NOT NULL THEN st.stop_duration_ms "
        "WHEN st.ended_at >= la.launch_ts "
        "THEN (extract(epoch FROM st.ended_at - la.launch_ts) * 1000)::bigint END AS subagent_duration_ms" in sql
    )
    # 2 in subagent_duration_ms's own CASE, 2 more in dispatch_start's matching CASE (see the bar-anchoring
    # test), plus 6 more in the hooks-only plain-agent branch's own 3 identically-shaped CASEs (2 each): its
    # dispatch_start-equivalent, duration_ms and subagent_duration_ms (EPMCDME-16573 code review)
    assert sql.count("st.stop_duration_ms") == 10


@pytest.mark.asyncio
async def test_plain_agent_hooks_only_branch_never_doubles_a_row_another_source_already_owns():
    # EPMCDME-16573 code review: the hooks-only plain-agent branch (GitHub Copilot CLI, or Claude Code
    # ingested without OTel) must never add a second Timeline row for a fork another source already
    # covers. Three guards: an OTel Agent call that resolved this agent_id, OR one of the SAME
    # subagent_type whose call exists but never resolved any agent_id at all (that call's own span row,
    # keyed by tool_use_id, already stands for it — a plain agent_id match can never find it, since it
    # has none; an AI-review finding caught this scoped only by "any unresolved call in the session",
    # which hid unrelated hooks-only agents of a different type entirely); a slash command's foreground
    # fork (dispatch_fork); and a Claude Code Skill call's fork (skill_fork, by agent_id alone, span or no
    # span — it must never join through `t`, which only a Skill call with a span has a row in).
    sql = await _dispatches_sql()

    assert (
        "WHERE h.session_id = $1::text AND h.event_type = 'agent.subagent.start' "
        "AND coalesce(h.agent_type, '') <> '' AND coalesce(h.skill_name, '') = '' " in sql
    )
    assert (
        "AND NOT EXISTS (SELECT 1 FROM t JOIN launched la ON la.tool_use_id = t.tool_use_id "
        "WHERE t.subagent_type <> '' AND (la.agent_id = h.agent_id "
        "OR (la.agent_id IS NULL AND t.subagent_type = h.agent_type))) "
        "AND NOT EXISTS (SELECT 1 FROM dispatch_fork df WHERE df.agent_id = h.agent_id) "
        "AND NOT EXISTS (SELECT 1 FROM skill_fork sf WHERE sf.agent_id = h.agent_id)" in sql
    )
    # the skill_fork guard above reads skill_fork directly: never joined through `t` (a span-only CTE,
    # which would miss a Skill call recorded only by hooks). That NOT EXISTS/JOIN guard idiom still
    # exists exactly once, in the unrelated skill-fallback branch's own guard (the skill-fallback test
    # above) — not twice; the other two `JOIN skill_fork sf` matches below are value-computing LEFT JOINs.
    assert sql.count("NOT EXISTS (SELECT 1 FROM t JOIN skill_fork sf ON sf.tool_use_id = t.tool_use_id") == 1


@pytest.mark.asyncio
async def test_an_agent_dispatch_falls_back_to_its_parent_span_only_when_it_has_no_agent_id():
    # The agent_usage join is preferred. Only a dispatch with no agentId at all falls back to its own
    # windowed slice of the parent span's api_requests (see the sibling_window test below: an
    # un-windowed slice would duplicate cost whenever two such dispatches share a parent). A known
    # agentId with no api_request group, an agent's or a forked skill's, never takes the parent span
    # (the main thread, whose cost is not the subagent's): only its own paired requests, else NULL.
    sql = await _dispatches_sql()

    assert "coalesce(au.cost_usd, su.cost_usd, pu.cost_usd)::float8 AS cost_usd" in sql
    # parent_usage lists only the rows that take the parent's requests (takes_parent), so the join needs no more
    assert "LEFT JOIN parent_usage pu ON pu.fallback_id = t.span_id" in sql
    assert "WHERE w.takes_parent GROUP BY w.fallback_id" in sql
    assert "DISTINCT ON (tool_use_id)" in sql
    # the full even-split/time-window mechanism (row_number dispatch_id,
    # per-event active_n division, an unconditional sibling_count divisor) must still never come back —
    # only the narrower, next-sibling-start-bounded split below, scoped to the no-agentId fallback alone
    # (the request_routes and paired_requests CTEs run the rollups' request pairing, which is no cost split;
    # call_ids ranks the Agent calls that name one agent, which is no cost split either)
    dispatch_sql = sql.split("request_routes AS MATERIALIZED")[0] + sql.split("inline_window AS")[1]
    dispatch_sql = dispatch_sql.replace(" ".join(agent_call_ids_cte("$1::text").split()), "")
    for removed in ("windows AS", "matches AS", "active_n", "sibling_count", "row_number() OVER"):
        assert removed not in dispatch_sql


@pytest.mark.asyncio
async def test_the_no_agent_id_fallback_splits_cost_at_the_next_sibling_s_start():
    """Two dispatches with no resolvable agentId sharing one parent must not each take the parent's
    whole API-request sum: each reads only its own slice, from its own start to the next strictly later
    sibling start under the same parent, unbounded for the last one, each request in it split by
    `request_share` among every sibling window it falls in (otherwise two such dispatches each show the
    same $1.00 against a $1.00 session)."""
    sql = await _dispatches_sql()

    assert "fallback_id, parent_span_id, start_ts" in sql
    assert (
        "min(start_ts) OVER (PARTITION BY parent_span_id ORDER BY start_ts "
        "RANGE BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING EXCLUDE GROUP) AS next_start" in sql
    )
    # only the dispatches that take the parent's requests share a slice; a dispatch with an agentId takes its own
    taker = " ".join(takes_parent("t.in_scope", "t.bound_ts", "la.agent_id", "la.claimed_id", "sf.agent_id").split())
    assert f"t.bound_ts, {taker} AS takes_parent" in sql
    # a request is split by its precomputed share (request_shares): 1 over how many takes_parent siblings' own
    # windows hold its timestamp too, not a flat per-group ties count, so siblings tied on start but not on end
    # never together claim more of an overlapping request than the request itself; computed once per distinct
    # (parent, ts) in request_shares, not once per dispatch or per summed column, so a fallback-heavy session
    # with many overlapping siblings prices in one pass over its own requests
    assert (
        "(SELECT count(*) FROM sibling_window w2 WHERE w2.parent_span_id = l.span_id AND w2.takes_parent "
        "AND l.ts >= w2.start_ts AND (w2.window_end IS NULL OR l.ts < w2.window_end)) AS siblings" in sql
    )
    assert "GROUP BY l.span_id, l.ts" in sql
    assert "sum(coalesce(l.cost_usd, 0)::numeric / rs.siblings) AS cost_usd" in sql
    assert "sum(coalesce(l.input_tokens, 0)::numeric / rs.siblings) AS input_tokens" in sql
    assert "(1.0 / rs2.siblings)" in sql
    assert "JOIN request_shares rs2 ON rs2.parent_span_id = r.span_id AND rs2.ts = r.ts" in sql
    assert "FROM sibling_window w" in sql
    assert "l.ts >= w.start_ts AND (w.window_end IS NULL OR l.ts < w.window_end)" in sql
    assert "JOIN request_shares rs ON rs.parent_span_id = l.span_id AND rs.ts = l.ts" in sql
    assert "WHERE w.takes_parent GROUP BY w.fallback_id" in sql
    assert "w.ties" not in sql


@pytest.mark.asyncio
async def test_the_fallback_window_ends_at_the_call_s_end_and_a_call_that_takes_no_parent_requests_is_no_share():
    """The window of a Claude Code Agent call ends at the end of its call (agent.tool.end or .error, read by
    call_end_ts), or at the next sibling's start if that comes first (least() skips a NULL bound, so a row outside
    the scope keeps the next sibling's start). A call in scope that never ended, or lost its agent id, is
    takes_parent = false: it has no window of its own and is never one of the siblings request_shares counts."""
    sql = await _dispatches_sql()

    assert " ".join(agent_call_scope("s").split()) in sql
    assert " ".join(agent_call_span_end("s").split()) in sql
    assert "THEN CASE s.tool_name WHEN 'Agent' THEN (SELECT max(s_r.ts) FROM hook_events s_r" in sql
    assert "s_r.event_type IN ('agent.tool.end', 'agent.tool.error')" in sql
    assert "least(next_start, bound_ts) AS window_end" in sql


@pytest.mark.asyncio
async def test_the_fallback_window_of_a_claude_code_call_never_starts_at_its_own_end():
    """A call with no start hook and no SubagentStart has only its end for a launch time (launch_ts), which is also
    the bound of its window: starting there leaves the window empty. begin_ts, the launch without the end, starts
    the window inside the scope (the span when it is NULL); outside it the window starts where the bar does."""
    sql = await _dispatches_sql()

    assert "coalesce(f.ts, s.ts, e.ts) AS launch_ts, coalesce(f.ts, s.ts) AS begin_ts" in sql
    assert (
        "coalesce(CASE WHEN t.subagent_type <> '' THEN CASE WHEN t.in_scope THEN la.begin_ts ELSE la.launch_ts END END, "
        "t.span_start) AS start_ts" in sql
    )


@pytest.mark.asyncio
async def test_an_agent_row_starts_at_its_run_start_a_skill_row_at_its_tool_span_in_start_order():
    # An agent's bar starts when its run began (launched: its SubagentStart, else its call start), the same
    # instant its run time is measured from, UNLESS subagent_duration_ms reads the stop's own duration_ms: then
    # the bar starts that many ms before the stop, so the bar's drawn end always lands on the stop it is
    # anchored to instead of drifting from the launch-to-stop timestamp gap. Only agents take that anchor: a
    # skill's bar stays at its tool span.
    sql = await _dispatches_sql()

    assert (
        "coalesce(CASE WHEN t.subagent_type <> '' THEN CASE WHEN la.agent_id IS NOT NULL "
        "AND st.stop_duration_ms IS NOT NULL THEN st.ended_at - (st.stop_duration_ms * interval '1 millisecond') "
        "ELSE la.launch_ts END END, t.span_start) AS dispatch_start" in sql
    )
    assert "ORDER BY dispatch_start" in sql


@pytest.mark.asyncio
async def test_invocations_bind_builtin_command_names() -> None:
    """Verify that the $builtin_commands parameter is bound with the expected values."""
    from codemie.repository.cli_analytics.vocabulary import BUILTIN_COMMAND_NAMES

    captured_params: dict[str, object] | None = None

    async def capture_params(sql: str, params: dict[str, object]) -> list[dict[str, object]]:
        nonlocal captured_params
        captured_params = params
        return []

    reader = PostgresCliAnalyticsReader(_SqlRecorder())  # type: ignore[arg-type]
    reader._q = capture_params  # type: ignore[method-assign]
    await reader.get_invocations(_flt())

    assert captured_params is not None
    assert "builtin_commands" in captured_params
    assert captured_params["builtin_commands"] == list(BUILTIN_COMMAND_NAMES)
    assert captured_params["builtin_commands"] == ["model", "exit", "quit"]


# ── viewer scope in the base conditions of _sessions_cte ─────────────────────


def _cte(**kwargs) -> str:
    return PostgresCliAnalyticsReader._sessions_cte(_flt(**kwargs))


def test_exclude_scope_is_in_the_base_conditions():
    cte = _cte(scope=ViewerScope("a@x.com", False, frozenset({"p"}), "exclude"))

    assert f"NOT {sql_private('x')}" in cte
    assert "coalesce(x.project_name, '') = ANY($scope_projects::text[])" in cte
    assert "$scope_viewer" not in cte


def test_own_only_scope_is_in_the_base_conditions():
    cte = _cte(scope=ViewerScope("A@x.com", False, frozenset(), "own_only"))

    assert f"{sql_norm('x.owner_email')} = $scope_viewer::text" in cte


def test_scope_is_the_first_base_condition_so_appended_conditions_cannot_displace_it():
    cte = _cte(
        users=["u"],
        projects=["p"],
        repositories=["r"],
        branch="b",
        scope=ViewerScope("a@x.com", False, frozenset(), "own_only"),
    )
    where = cte.split(") x", 1)[1]

    assert where.index("$scope_viewer") < where.index("$users") < where.index("branch = $branch")
    scope_sql = sql_list_condition(ViewerScope("a@x.com", False, frozenset(), "own_only"))[0]
    assert where.count("WHERE") == 1 and where.lstrip().startswith(f"WHERE {scope_sql} AND ")


@pytest.mark.parametrize("scope", [None, "admin", object(), ViewerScope("a@x.com", True, frozenset(), "bogus")])  # type: ignore[arg-type]
def test_absent_or_malformed_scope_denies_everything(scope):
    cte = _cte(scope=scope)

    assert "WHERE false" in cte
    assert "true" not in cte.split("FROM session_dims d")[1]


def test_scope_params_reach_the_query():
    p = window_params(_flt(scope=ViewerScope("A@x.com", False, frozenset({"p"}), "exclude")))
    q = window_params(_flt(deny_all=True, scope=ViewerScope("A@x.com", False, frozenset({"p"}), "own_only")))

    assert p["scope_projects"] == ["p"]
    assert q["scope_viewer"] == "a@x.com"


def test_sessions_project_the_columns_the_scope_reads():
    cte = _cte(scope=EXCLUDE_SCOPE)

    for column in ("d.owner_email", "d.subscription_type", "d.project_origin"):
        assert column in cte


def test_window_params_carry_subscription_types_and_project_origins():
    p = window_params(_flt(subscription_types=["unknown"], project_origins=["none"]))

    assert (p["subscription_types"], p["project_origins"]) == (["unknown"], ["none"])
    assert "subscription_types" not in window_params(_flt(deny_all=True, subscription_types=["unknown"]))


def test_subscription_and_origin_filters_use_the_normalised_projection_and_stay_anded_with_the_scope():
    cte = PostgresCliAnalyticsReader._sessions_cte(_flt(subscription_types=["unknown"], project_origins=["none"]))
    where = cte.split(") x", 1)[1]

    assert "THEN 'unknown'" in where and "THEN 'none'" in where  # NULL/empty map to unknown / none
    assert f"{sql_norm('x.subscription_type')} = ''" in where
    assert "= ANY($subscription_types::text[])" in where and "= ANY($project_origins::text[])" in where
    # The scope predicate is first and every filter is ANDed after it: a filter value never widens it.
    scope_sql = sql_list_condition(EXCLUDE_SCOPE)[0]
    assert where.split("WHERE ", 1)[1].startswith(scope_sql + " AND ")
    assert " OR lower(btrim" not in where.split(scope_sql, 1)[1]


def test_personal_filter_under_exclude_still_carries_the_scope_that_excludes_personal():
    cte = PostgresCliAnalyticsReader._sessions_cte(_flt(subscription_types=["personal"], project_origins=["personal"]))

    assert f"NOT {sql_private('x')}" in cte  # exclude = not private to an owner only


@pytest.mark.parametrize(
    ("value", "sub", "origin"),
    [
        (None, "unknown", "none"),
        ("  ", "unknown", "none"),
        ("Corporate", "corporate", "other"),
        ("CODEMIE", "codemie", "other"),
        ("Personal", "personal", "personal"),
        ("Linked_Folder", "other", "linked_folder"),
        ("default_project", "other", "default_project"),
        ("weird", "other", "other"),
    ],
)
def test_vocabulary_normalisers(value, sub, origin):
    assert normalise_subscription_type(value) == sub
    assert normalise_project_origin(value) == origin


def test_sql_vocabulary_expression_mirrors_the_python_mapping():
    sql = sql_subscription_type("c")

    assert (
        sql.count("'unknown'") == 2 and "'other'" in sql and "IN ('codemie', 'corporate', 'personal', 'unknown')" in sql
    )
    assert "'none'" in sql_project_origin("c") and "'registered_repository'" in sql_project_origin("c")


@pytest.mark.asyncio
async def test_window_model_flags_read_the_shared_token_grouping_behind_the_viewer_scope():
    sql, _ = await _sql_of("get_window_model_flags")
    assert sql.startswith("WITH sel AS")
    assert "session_id IN (SELECT session_id FROM sel)" in sql  # the viewer scope
    # The flags clamp the cache split on the (session, model) group's sums, exactly like the cost key (CR-004).
    assert " ".join(model_token_groups(normalized=False).split()) in " ".join(sql.split())
    assert "FROM session_usage u WHERE u.attrs->>'token_source' = 'subagent_usage'" in sql
    assert "GROUP BY g.model_name" in sql
    assert sql.count("bool_or(") == 5
    # A subagent totals row without a model reaches the flags as '' (like the Python path), never as NULL (CR-003).
    assert "coalesce(u.model, '')" in sql


@pytest.mark.asyncio
async def test_session_model_costs_and_cost_key_share_one_token_grouping():
    costs, _ = await _sql_of("get_session_model_costs")
    grouping = " ".join(model_token_groups().split())

    assert grouping in costs
    assert grouping in " ".join(session_cost_key_sql().split())


# The effective rates join of the cost key (`cost_key_sql.EFFECTIVE_RATES_JOIN`), flattened: it joins the groups'
# `session_dims` row (their price meta) and matches route names with `strpos`, so the text checks below leave it out.
# A recorded statement has its parameters numbered, so it is cut by its first and last words.
_EFFECTIVE_JOIN = " ".join(EFFECTIVE_RATES_JOIN.split())
_EFFECTIVE_JOIN_HEAD = "LEFT JOIN session_dims pmd ON pmd.session_id = g.session_id LEFT JOIN unnest("


def _without_effective_join(sql: str) -> str:
    return re.sub(r"LEFT JOIN session_dims pmd ON .*?AS meta_bounded\) r", "", sql)


def test_cost_key_sql_is_the_twin_of_the_python_pricer():
    sql = " ".join(session_cost_key_sql().split())

    assert "round(sum(" in sql and ")::numeric, 9) AS cost_key" in sql
    # a kind with tokens <= 0 is skipped, and a rate row with no input rate prices nothing (the Formula)
    assert _without_effective_join(sql).count("> 0 AND r.input IS NOT NULL THEN") == 5
    assert _EFFECTIVE_JOIN in sql
    assert sql.count("coalesce(r.") == 5  # a missing rate counts as 0
    assert "unnest($rate_models::text[], $rate_input::float8[], $rate_output::float8[]" in sql
    assert "least(coalesce(g.cache_creation_1h_tokens, 0), g.cache_creation_tokens)" in sql  # the cache-split clamp


def test_rates_params_binds_one_float_array_per_rate_column():
    from codemie.repository.cli_analytics.ports import ModelRates

    params = rates_params([ModelRates("a", 1, None, 3), ModelRates("b"), ModelRates("a", 1, None, 3)])

    assert params["rate_models"] == ["a", "b"]
    assert params["rate_input"] == [1.0, None]
    assert params["rate_output"] == [None, None]
    assert params["rate_cache_read"] == [3.0, None]


@pytest.mark.asyncio
async def test_a_searched_start_time_page_is_one_pass_with_a_window_count():
    sql, _ = await _page_query(sort_by="start_time", page=0, per_page=5, search="fix")

    assert "count(*) OVER ()" in sql and "LIMIT" in sql
    assert "last_event_at" not in sql  # the activity columns are not read
    assert "first_prompt" in sql and "session_title" in sql


@pytest.mark.asyncio
async def test_a_searched_page_past_the_last_match_counts_in_a_second_statement():
    recorder = _PageRecorder()
    await PostgresCliAnalyticsReader(recorder).get_session_page(  # type: ignore[arg-type]
        _flt(), "start_time", 3, 5, search="fix"
    )
    assert len(recorder.statements) == 2 and "count(*)::bigint AS total" in recorder.statements[1]


@pytest.mark.asyncio
async def test_the_cost_page_builds_the_token_groups_once_for_the_key_and_the_flags():
    recorder = _PageRecorder()
    await PostgresCliAnalyticsReader(recorder).get_cost_page(_flt(), 0, 20, _RATES)  # type: ignore[arg-type]
    sql = " ".join(recorder.statements[0].split())

    assert len(recorder.statements) == 1
    assert sql.count("g AS MATERIALIZED (") == 1 and "normalized_model_name" not in sql
    assert f"FROM g {_EFFECTIVE_JOIN_HEAD}" in sql and "GROUP BY g.model_name" in sql
    assert sql.count("bool_or(") == 5
    assert "(SELECT count(*) FROM filtered)" in sql and f"ORDER BY sort_key DESC, session_id {_C}" in sql


@pytest.mark.asyncio
async def test_the_project_page_groups_orders_and_cuts_projects_in_one_statement():
    recorder = _ProjectPageRecorder()
    await PostgresCliAnalyticsReader(recorder).get_project_page(_flt(), 2, 10, _RATES)  # type: ignore[arg-type]
    sql = " ".join(recorder.statements[0].split())

    assert len(recorder.statements) == 1
    # One build of the token groups for the cost key and the flags.
    assert sql.count("g AS MATERIALIZED (") == 1 and "normalized_model_name" not in sql
    assert f"FROM g {_EFFECTIVE_JOIN_HEAD}" in sql and sql.count("bool_or(") == 5
    assert "NOT IN (SELECT session_id FROM sel WHERE" not in sql  # Personal-paid sessions count too (EPMCDME-17260)
    assert "nullif(s.project_name, '') AS project_name" in sql
    assert "GROUP BY project_name" in sql
    assert f"ORDER BY p.project_name IS NULL, p.cost_key DESC, p.project_name {_C}" in sql
    assert "LIMIT $" in sql and "OFFSET $" in sql
    assert "p.project_name IS NOT DISTINCT FROM m.project_name" in sql  # the unattributed project joins too
    # LEFT: a session without spend has no cost key and still counts, so a project without spend stays listed.
    assert "FROM sel s LEFT JOIN (" in sql and "coalesce(k.cost_key, 0::numeric) AS cost_key" in sql
    assert "strpos(" not in _without_effective_join(sql) and "NULL::text[] AS matched_session_ids" in sql
    assert "WHERE project_name IS NOT NULL" not in sql  # legacy: the unattributed project is ranked and counted
    assert "ARRAY[]::text[] AS unattributed_session_ids" in sql
    args = recorder.args[0]
    assert ["m"] in args  # the rate models are bound, never interpolated
    assert 10 in args and 20 in args  # limit, offset = page * per_page


@pytest.mark.asyncio
async def test_the_drilldown_project_page_ranks_named_projects_only():
    recorder = _ProjectPageRecorder()
    await PostgresCliAnalyticsReader(recorder).get_project_page(  # type: ignore[arg-type]
        _flt(), 2, 10, _RATES, drilldown=True
    )
    sql = " ".join(recorder.statements[0].split())

    assert f"ORDER BY p.cost_key DESC, p.project_name {_C}" in sql  # the NULL project is not ranked
    assert "WHERE project_name IS NOT NULL" in sql  # ...nor paged nor counted
    assert "AS unattributed_session_ids" in sql and "m.project_name IS NULL" in sql
    assert "p.project_name = m.project_name" in sql
    assert "strpos(" not in _without_effective_join(sql) and "NULL::text[] AS matched_session_ids" in sql


@pytest.mark.asyncio
async def test_the_project_page_searches_project_and_repository_names_literally():
    recorder = _ProjectPageRecorder()
    await PostgresCliAnalyticsReader(recorder).get_project_page(  # type: ignore[arg-type]
        _flt(), 0, 10, _RATES, search="  A%b_ "
    )
    sql = " ".join(recorder.statements[0].split())

    assert "strpos(lower(s.project_name), $" in sql and "strpos(lower(s.repository), $" in sql
    assert "ILIKE" not in sql.split("matched AS")[1]  # strpos: `%` and `_` are plain characters
    assert "array_agg(m.session_id" in sql and "AS matched_session_ids" in sql
    assert "a%b_" in recorder.args[0]  # trimmed and lower-cased


@pytest.mark.asyncio
async def test_the_drilldown_project_page_searches_project_names_literally():
    recorder = _ProjectPageRecorder()
    await PostgresCliAnalyticsReader(recorder).get_project_page(  # type: ignore[arg-type]
        _flt(), 0, 10, _RATES, search="  A%b_ ", drilldown=True
    )
    sql = " ".join(recorder.statements[0].split())

    assert "strpos(lower(s.project_name), $" in sql and "s.repository" not in sql.split("matched AS")[1]
    assert "m.project_name IS NULL" not in sql  # a search never carries the null group
    assert "ILIKE" not in sql.split("matched AS")[1]
    assert "a%b_" in recorder.args[0]


@pytest.mark.asyncio
async def test_the_project_page_maps_its_row_and_reads_null_as_the_unattributed_project():
    recorder = _ProjectPageRecorder(
        {
            "total": 3,
            "project_names": ["alpha", None],
            "session_ids": ["s1", "s2"],
            "unattributed_session_ids": [],
            "matched_session_ids": ["s1", "s2", "s3"],
            "flags": '[["m", true, false, false, false, false]]',
        }
    )
    result = await PostgresCliAnalyticsReader(recorder).get_project_page(  # type: ignore[arg-type]
        _flt(), 0, 2, _RATES, search="a"
    )

    assert result.total == 3
    assert result.project_names == ["alpha", None]
    assert result.session_ids == ["s1", "s2"]
    assert result.unattributed_session_ids == []
    assert result.matched_session_ids == ["s1", "s2", "s3"]
    assert result.model_flags == [("m", (True, False, False, False, False))]


@pytest.mark.asyncio
async def test_the_drilldown_project_page_maps_its_row_with_the_null_group_apart():
    recorder = _ProjectPageRecorder(
        {
            "total": 3,
            "project_names": ["alpha"],
            "session_ids": ["s1", "s2"],
            "unattributed_session_ids": ["s9"],
            "matched_session_ids": ["s1", "s2", "s3"],
            "flags": '[["m", true, false, false, false, false]]',
        }
    )
    result = await PostgresCliAnalyticsReader(recorder).get_project_page(  # type: ignore[arg-type]
        _flt(), 0, 2, _RATES, search="a", drilldown=True
    )

    assert result.project_names == ["alpha"]
    assert result.unattributed_session_ids == ["s9"]


@pytest.mark.asyncio
async def test_a_project_search_with_a_nul_matches_nothing_without_a_page_statement():
    recorder = _SqlRecorder()
    result = await PostgresCliAnalyticsReader(recorder).get_project_page(  # type: ignore[arg-type]
        _flt(), 0, 10, _RATES, search="a\x00b"
    )

    assert (result.total, result.project_names, result.session_ids, result.matched_session_ids) == (0, [], [], [])
    statements = [sql for sql in recorder.statements if sql != SORT_KEYS_ENABLED_SQL]  # the kill switch read
    assert len(statements) == 1 and "project_names" not in statements[0]  # the flags read only


@pytest.mark.asyncio
async def test_the_cost_models_are_read_from_the_filtered_window_and_viewer_scope():
    recorder = _SqlRecorder()
    assert await PostgresCliAnalyticsReader(recorder).get_cost_models(_flt()) == []  # type: ignore[arg-type]
    text = " ".join(recorder.statements[-1].split())  # the switch is off: today's statement, after the control read
    # Joined to `sel` (a hash join), never `IN (SELECT ... FROM sel)`, which the planner runs as one probe per session.
    assert "FROM cost_daily c JOIN sel ON sel.session_id = c.session_id" in text
    assert "FROM session_usage u JOIN sel ON sel.session_id = u.session_id" in text
    assert "IN (SELECT session_id FROM sel)" not in text


@pytest.mark.asyncio
async def test_the_stored_cost_models_come_from_the_stored_arrays_and_the_token_rows_of_s_only():
    class _Models(_StoredRecorder):
        async def fetch(self, sql, *args):
            rows = await super().fetch(sql, *args)
            return [] if "unnest(g.models_used)" in sql else rows

    recorder = _Models(["s1"])
    await PostgresCliAnalyticsReader(recorder).get_cost_models(_flt())  # type: ignore[arg-type]
    control, candidates, statement = recorder.statements
    sql = " ".join(statement.split())

    assert control == SORT_KEYS_ENABLED_SQL and "WHERE rates_version IS NULL LIMIT" in candidates
    assert "SELECT x.session_id, x.models_used FROM session_dims x" in sql  # the arrays ride in the index-only scan
    assert "JOIN session_dims" not in _without_effective_join(sql)  # only the price meta of the groups of `live`
    assert "unnest(g.models_used)" in sql and "GROUP BY s.models_used" in sql
    # the token rows are read for S, and for a session `sel` has no stored models of (the request's temp table can
    # be older than S: a session stamped in between is in neither): a probe per such session, not a scan of the window
    assert "unread AS MATERIALIZED ( SELECT session_id FROM live UNION SELECT s.session_id FROM sel s " in sql
    assert "WHERE s.models_used IS NULL)" in sql
    assert sql.count("session_id IN (SELECT session_id FROM unread)") == 2
    assert ["s1"] in list(recorder.args[2])
    assert _unscoped_fact_branches(statement) == []


_OWN_SCOPE = ViewerScope(viewer_email="dev@x.com", unrestricted=False, admin_projects=frozenset(), mode="own_only")
_PROJECT_ADMIN_SCOPE = ViewerScope(
    viewer_email="pa@x.com", unrestricted=False, admin_projects=frozenset({"p"}), mode="exclude"
)


@pytest.mark.parametrize(
    "filters",
    [
        {"users": ["a@x.com"]},
        {"projects": ["plum"]},
        {"project_unattributed": True},
        {"repositories": ["r"]},
        {"branch": "main"},
        {"subscription_types": ["codemie"]},
        {"project_origins": ["profile"]},
        {"scope": _OWN_SCOPE},
        {"scope": _PROJECT_ADMIN_SCOPE},
        {"deny_all": True},
    ],
    ids=lambda f: next(iter(f)),
)
@pytest.mark.asyncio
async def test_a_filtered_start_time_page_is_cut_in_one_pass_not_by_walking_the_start_time_index(filters):
    recorder = _PageRecorder()
    await PostgresCliAnalyticsReader(recorder).get_session_page(_flt(**filters), "start_time", 0, 20)  # type: ignore[arg-type]

    assert len(recorder.statements) == 1
    sql = " ".join(recorder.statements[0].split())
    # the filter is applied to the whole window first: a window count forbids the index-ordered LIMIT walk
    assert "count(*) OVER ()" in sql and f"ORDER BY sort_key DESC, session_id {_C} LIMIT" in sql


@pytest.mark.asyncio
async def test_the_unfiltered_shared_start_time_page_keeps_the_index_ordered_walk_and_the_index_only_count():
    recorder = _PageRecorder()
    await PostgresCliAnalyticsReader(recorder).get_session_page(_flt(), "start_time", 0, 20)  # type: ignore[arg-type]

    page_sql, count_sql = (" ".join(st.split()) for st in recorder.statements)
    assert "count(*) OVER ()" not in page_sql and "LIMIT" in page_sql
    assert "LIMIT" not in count_sql
    # one count per arm group: the started arm is an index-only count, the other arms are few rows
    assert "(SELECT count(*) FROM sel_main) + (SELECT count(*) FROM sel_rest)" in count_sql


@pytest.mark.parametrize(
    "kwargs, filters",
    [
        ({"search": "x"}, {}),
        ({"is_unattributed": True}, {}),
        ({}, {"users": ["a@x.com"]}),
        ({}, {"projects": ["p"]}),
        ({}, {"repositories": ["r"]}),
        ({}, {"branch": "b"}),
        ({}, {"subscription_types": ["codemie"]}),
        ({}, {"project_origins": ["profile"]}),
        ({}, {"scope": _OWN_SCOPE}),
        ({}, {"scope": _PROJECT_ADMIN_SCOPE}),
        ({}, {"deny_all": True}),
    ],
    ids=lambda v: next(iter(v), "unfiltered") if isinstance(v, dict) else None,
)
@pytest.mark.asyncio
async def test_a_filtered_searched_or_other_scope_ctx_per_call_page_keeps_the_full_projection(kwargs, filters):
    recorder = _PageArgRecorder()
    await PostgresCliAnalyticsReader(recorder).get_session_page(  # type: ignore[arg-type]
        _flt(**filters), "ctx_per_call", 0, 5, **kwargs
    )
    sql = " ".join(_without_control(recorder)[0][0].split())

    projection = _inner_projection(sql)
    assert "d.repo_remote" in projection and "d.owner_email" in projection


_NARROWING = [
    ({"search": "x"}, {}),
    ({"is_unattributed": True}, {}),
    ({}, {"users": ["a@x.com"]}),
    ({}, {"projects": ["p"]}),
    ({}, {"repositories": ["r"]}),
    ({}, {"branch": "b"}),
    ({}, {"subscription_types": ["codemie"]}),
    ({}, {"project_origins": ["profile"]}),
    ({}, {"scope": _OWN_SCOPE}),
    ({}, {"scope": _PROJECT_ADMIN_SCOPE}),
    ({}, {"deny_all": True}),
]


@pytest.mark.parametrize("sort_by", SESSION_PAGE_SORTS)
@pytest.mark.asyncio
async def test_the_unfiltered_framework_request_reads_its_window_index_only_in_every_statement(sort_by):
    recorder = _FrameworkRecorder()
    await PostgresCliAnalyticsReader(recorder).get_framework_page(  # type: ignore[arg-type]
        _flt(), sort_by, 0, 20, lambda sets: sets, _RATES
    )
    statements = [" ".join(st.split()) for st in recorder.statements]
    windows = [st for st in statements if "sel AS (" in st]

    assert len(windows) >= 3  # the names, the page and (start_time, ctx_per_call) the window flags
    for sql in windows:
        # only the ids and the start: both are in `session_dims_active_shared_cov`, so `sel` is an Index Only Scan
        assert _inner_projection(sql) in ("x.session_id, x.started_at", "x.session_id")
    assert _inner_projection(statements[0]) == "x.session_id, x.started_at"  # the names need the start (invocations)
    assert "started_at BETWEEN" in statements[0] and "x.subscription_type" in statements[0]  # the window, the scope


@pytest.mark.parametrize(
    "kwargs, filters", _NARROWING, ids=lambda v: next(iter(v), "unfiltered") if isinstance(v, dict) else None
)
@pytest.mark.asyncio
async def test_a_narrowed_or_searched_framework_request_keeps_the_full_projection_in_the_names_statement(
    kwargs, filters
):
    recorder = _FrameworkRecorder()
    await PostgresCliAnalyticsReader(recorder).get_framework_page(  # type: ignore[arg-type]
        _flt(**filters), "start_time", 0, 20, lambda sets: sets, **kwargs
    )
    create = " ".join(recorder.statements[0].split())

    assert "d.repo_remote" in _inner_projection(create) and "d.owner_email" in _inner_projection(create)


@pytest.mark.asyncio
async def test_the_window_model_flags_of_an_unfiltered_window_read_the_ids_only():
    sql, _ = await _sql_of("get_window_model_flags")

    assert _inner_projection(sql) == "x.session_id"
    assert "x.subscription_type" in sql and "started_at BETWEEN" in sql and sql.count("bool_or(") == 5


@pytest.mark.parametrize("filters", [f for _, f in _NARROWING if f])
@pytest.mark.asyncio
async def test_the_window_model_flags_of_a_narrowed_window_keep_the_full_projection(filters):
    sql, _ = await _sql_of("get_window_model_flags", filters)

    assert "d.repo_remote" in _inner_projection(sql)


# ── funding / personal-billed bucket rows (EPMCDME-16849 item 7) ──


class _ArgsRecorder(_SqlRecorder):
    def __init__(self) -> None:
        super().__init__()
        self.args: list[tuple] = []

    async def fetch(self, sql, *args):
        self.args.append(args)
        return await super().fetch(sql, *args)


async def _sql_and_args(method: str, f: LocalAnalyticsFilter, **kwargs) -> tuple[str, tuple]:
    recorder = _ArgsRecorder()
    await getattr(PostgresCliAnalyticsReader(recorder), method)(f, **kwargs)  # type: ignore[arg-type]
    assert len(recorder.statements) == 1
    return " ".join(recorder.statements[0].split()), recorder.args[0]


@pytest.mark.parametrize(
    "filters", [{}, {"projects": ["p"]}, {"deny_all": True}], ids=["unfiltered", "projects", "deny"]
)
@pytest.mark.asyncio
async def test_funding_rows_read_the_spend_rows_scope(filters):
    f = _flt(**filters)
    sql, args = await _sql_and_args("get_session_funding_costs", f)
    spend_sql, spend_args = await _sql_and_args("get_session_model_costs", f)
    # the spend rows read the shared token grouping (`SELECT g.*, <stored cost> FROM (...)`), the bucket rows
    # `c.session_id` directly
    head, spend_head = sql.split(" SELECT c.session_id,")[0], spend_sql.split(" SELECT g.*, ")[0]

    # the same `sel` (viewer scope, window, filters) and parameters as the spend rows: no read is widened
    assert head.startswith("WITH sel AS (") and "SELECT * FROM (SELECT d.session_id" in head
    assert head == spend_head
    assert args == spend_args
    # both read every selected session, the Personal-paid ones too (EPMCDME-17260)
    assert "NOT IN (SELECT session_id FROM sel WHERE" not in spend_sql
    assert "NOT IN (SELECT session_id FROM sel WHERE" not in sql
    assert "coalesce(d.funding_route, 'unknown') AS funding_route" in sql
    assert " ".join(f"{sql_personal_billed('s')} AS personal_billed".split()) in sql
    assert "LEFT JOIN session_dims d ON d.session_id = c.session_id" in sql
    assert "JOIN sel s ON s.session_id = c.session_id" in sql


def test_stale_groups_keep_the_never_valid_sessions():
    """A MODEL_GROUPS_NEVER session has no stored rows: outside `$stale` the stored read would drop its money."""
    from codemie.repository.cli_analytics.postgres.session_sort_keys import MODEL_GROUPS_NEVER
    from codemie.repository.cli_analytics.postgres.stored_mode import GROUPS_STALE_SQL

    assert f"IS DISTINCT FROM {MODEL_GROUPS_NEVER}" not in GROUPS_STALE_SQL


def test_the_raw_check_is_skipped_for_a_window_that_starts_before_the_raw_retention(monkeypatch):
    from codemie.repository.cli_analytics.postgres import reader

    monkeypatch.setattr(reader, "_RAW_RETENTION_DAYS", 7)
    skip = reader._no_raw_check_needed()
    assert "$start_dt::timestamptz < now() - interval '7 days'" in skip
    # a window of a day or less is asked for a raw record unless one of the three conditions holds
    assert skip.count(" OR ") == 2
    assert "now() - interval '7 days'" in reader._real_work_from_window_start("d")


@pytest.mark.asyncio
async def test_branch_unattributed_filter_adds_a_no_branch_condition_anded_with_the_scope():
    recorder = _PageArgRecorder()
    flt = _flt(projects=["p"], repositories=["r"])
    flt.branch_unattributed = True
    await PostgresCliAnalyticsReader(recorder).get_session_page(flt, "start_time", 0, 5)  # type: ignore[arg-type]
    sql, args = _without_control(recorder)[0][0], _without_control(recorder)[0][1]
    sql = " ".join(sql.split())

    assert "coalesce(branch, '') = ''" in sql
    # the no-branch condition joins the project and repository conditions: their values are still bound
    assert ["r"] in args and ["p"] in args


@pytest.mark.asyncio
async def test_without_the_flag_there_is_no_no_branch_condition():
    recorder = _PageArgRecorder()
    await PostgresCliAnalyticsReader(recorder).get_session_page(_flt(), "start_time", 0, 5)  # type: ignore[arg-type]

    assert "coalesce(branch, '') = ''" not in " ".join(_without_control(recorder)[0][0].split())


@pytest.mark.asyncio
async def test_the_project_page_returns_the_unattributed_ids_only_on_the_last_page_of_an_unsearched_page():
    recorder = _ProjectPageRecorder()
    await PostgresCliAnalyticsReader(recorder).get_project_page(  # type: ignore[arg-type]
        _flt(), 0, 10, _RATES, drilldown=True
    )
    sql = " ".join(recorder.statements[0].split())

    assert "m.project_name IS NULL AND $" in sql
    assert "::bigint + $" in sql and "::bigint >= (SELECT count(*) FROM projects)" in sql


@pytest.mark.asyncio
async def test_a_searched_project_page_never_carries_the_unattributed_ids():
    recorder = _ProjectPageRecorder()
    await PostgresCliAnalyticsReader(recorder).get_project_page(  # type: ignore[arg-type]
        _flt(), 0, 10, _RATES, search="a", drilldown=True
    )
    sql = " ".join(recorder.statements[0].split())

    assert "ARRAY[]::text[] AS unattributed_session_ids" in sql
    assert ">= (SELECT count(*) FROM projects)" not in sql


@pytest.mark.asyncio
async def test_the_branch_ranking_ranks_named_branches_first_and_pages_only_them():
    recorder = _ArgsRecorder()
    await PostgresCliAnalyticsReader(recorder).get_branch_ranking(  # type: ignore[arg-type]
        _flt(repositories=["r"]), _RATES, page=2, per_page=5
    )
    sql = " ".join(recorder.statements[0].split())

    assert len(recorder.statements) == 1
    # the NULL branch ranks last and rides along with every page
    assert "ORDER BY (g.branch IS NULL), g.session_count DESC, coalesce(m.cost_usd, 0) DESC" in sql
    assert "WHERE branch IS NULL OR (rn > $" in sql and "rn <= $" in sql
    # the facts are read from the page's sessions only, and the NULL group keeps its sessions
    assert "selp AS (SELECT * FROM sel WHERE nullif(branch, '') IN (SELECT branch FROM page)" in sql
    assert "nullif(branch, '') IS NULL AND EXISTS (SELECT 1 FROM page WHERE branch IS NULL)" in sql
    assert "FROM selp s" in sql and "FROM page p LEFT JOIN facts a ON a.branch IS NOT DISTINCT FROM p.branch" in sql
    # the count is of the named branches only
    assert "count(*) FILTER (WHERE branch IS NOT NULL)" in sql
    args = recorder.args[0]
    assert 10 in args and 5 in args  # offset = page * per_page, limit
    assert ["m"] in args


@pytest.mark.asyncio
async def test_a_huge_branch_page_binds_a_clamped_offset_that_fits_bigint():
    recorder = _ArgsRecorder()
    await PostgresCliAnalyticsReader(recorder).get_branch_ranking(  # type: ignore[arg-type]
        _flt(repositories=["r"]), _RATES, page=10**18, per_page=50
    )

    assert 4611686018427387904 in recorder.args[0]  # 2**62, not 5 * 10**19 that overflows int64 in the driver
    assert max(a for a in recorder.args[0] if isinstance(a, int)) <= 2**63 - 1


async def _project_totals_sql(**kwargs) -> tuple[str, tuple]:
    recorder = _ArgsRecorder()
    await PostgresCliAnalyticsReader(recorder).get_project_totals(  # type: ignore[arg-type]
        _flt().restricted_to(["s1", "s2"]), _RATES, **kwargs
    )
    assert len(recorder.statements) == 1  # one statement, no per-session read
    return " ".join(recorder.statements[0].split()), recorder.args[0]


@pytest.mark.asyncio
async def test_the_project_totals_group_the_page_sessions_by_project_in_one_statement():
    sql, args = await _project_totals_sql()

    # the page is the filter's session ids, bound, never interpolated; the rates are bound too
    assert ["s1", "s2"] in args and ["m"] in args
    assert "session_id = ANY($" in sql
    # the unattributed project is the NULL one: '' reads NULL and it is joined to the money with the empty key
    assert "nullif(s.project_name, '') AS project" in sql
    assert "m.project = coalesce(a.project, '')" in sql and "m.\"grouping\" = 'g_spend'" in sql
    assert "GROUP BY project" in sql
    # named projects first, the NULL project last, by name
    assert f"ORDER BY (a.project IS NULL), a.project {_C}" in sql
    # the money is priced in SQL from the catalog rates (the grouped cost statement)
    assert "priced_groups AS MATERIALIZED" in sql


@pytest.mark.asyncio
async def test_the_project_totals_count_repositories_with_the_repository_less_sessions_as_one():
    sql, _ = await _project_totals_sql()

    assert "coalesce(nullif(s.repository, ''), '') AS repository" in sql
    assert "count(DISTINCT repository)::bigint AS repository_count" in sql


@pytest.mark.asyncio
async def test_the_project_totals_sum_lines_so_that_no_reported_line_is_null_and_return_the_session_ids():
    sql, _ = await _project_totals_sql()

    # sum() of no value is NULL: the handler reads it as unknown, not 0
    assert "sum(lines_added)::bigint AS lines_added" in sql and "sum(lines_removed)::bigint AS lines_removed" in sql
    assert "sum(tool_calls_success)::bigint AS tool_calls_success" in sql
    assert f"array_agg(session_id ORDER BY session_id {_C}) AS session_ids" in sql
    # the facts are read from the page's sessions only: every fact CTE joins the restricted `sel`
    assert "JOIN sel s ON s.session_id = t.session_id" in sql


@pytest.mark.asyncio
async def test_the_project_totals_carry_no_page_cut_because_the_filter_is_the_page():
    sql, args = await _project_totals_sql()

    assert "ranked AS" not in sql and "page AS" not in sql and "$offset" not in sql
    assert not any(isinstance(a, int) and a >= 2**62 for a in args)


def test_the_branch_unattributed_flag_changes_the_sel_key():
    key = PostgresCliAnalyticsReader._sel_key
    flagged = _flt()
    flagged.branch_unattributed = True

    assert key(flagged) != key(_flt())


def test_the_drilldown_project_page_statement_differs_from_the_legacy_one():
    from codemie.repository.cli_analytics.postgres.project_page_sql import project_page_sql

    legacy = " ".join(project_page_sql("sel AS (SELECT 1)", searched=False).split())
    drilldown = " ".join(project_page_sql("sel AS (SELECT 1)", searched=False, drilldown=True).split())

    assert legacy != drilldown


def _ranking_sql(recorder: _PageArgRecorder) -> str:
    """The repository ranking statement among the recorded ones, whitespace-normalised."""
    (sql,) = [s for s, _ in _without_control(recorder) if "ranked AS" in s]
    return " ".join(sql.split())


@pytest.mark.asyncio
async def test_the_repository_ranking_ranks_and_counts_the_null_repository_group_by_default():
    recorder = _PageArgRecorder()
    await PostgresCliAnalyticsReader(recorder).get_repository_ranking(_flt(), False, None, (), 0, 5)  # type: ignore[arg-type]
    sql = _ranking_sql(recorder)

    assert re.search(r"FROM ranked WHERE rn > \$\d+::bigint AND rn <= \$\d+::bigint \+ \$\d+::bigint\)", sql)
    assert "FROM ranked WHERE repository IS NULL" not in sql and "(g.repository IS NULL)," not in sql
    assert "count(*) FILTER" not in sql


@pytest.mark.asyncio
async def test_the_repository_ranking_with_unattributed_last_keeps_the_null_group_apart_from_page_and_count():
    recorder = _PageArgRecorder()
    await PostgresCliAnalyticsReader(recorder).get_repository_ranking(  # type: ignore[arg-type]
        _flt(), False, None, (), 0, 5, unattributed_last=True
    )
    sql = _ranking_sql(recorder)

    assert re.search(r"FROM ranked WHERE repository IS NULL OR \(rn > \$\d+::bigint", sql)
    assert "ORDER BY (g.repository IS NULL), g.session_count DESC" in sql
    assert "count(*) FILTER (WHERE repository IS NOT NULL)" in sql


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [{"include_branches": True, "per_page": 5}, {"per_page": None}])
async def test_unattributed_last_changes_nothing_without_a_page_or_with_branches(kwargs):
    plain, flagged = _PageArgRecorder(), _PageArgRecorder()
    for recorder, flag in ((plain, False), (flagged, True)):
        await PostgresCliAnalyticsReader(recorder).get_repository_ranking(  # type: ignore[arg-type]
            _flt(), **{"include_branches": False, **kwargs}, unattributed_last=flag
        )

    assert _ranking_sql(plain) == _ranking_sql(flagged)


def test_active_in_window_resumed_bypass_falls_back_to_the_day_row_once_raw_retention_has_passed(monkeypatch):
    """`_active_in_window`'s `resumed_bypass` gates only the started-in-the-window-but-resumed cohort (arm 6 and
    arm 2's live-resumed branch). Before this fix, its partial-day branch (`window_days AND raw`) required a raw
    record unconditionally, so a session whose only record of a partial boundary day is a day-rollup row -- the
    normal state once that day's raw rows have aged out of `CLI_ANALYTICS_RAW_RETENTION_DAYS` -- would wrongly fall
    out of arm 6, which the pre-fix code never needed to ask for an old window (its old, simpler
    `last_activity_day > start day` check had no raw dependency at all). `_raw_retention_expired` closes that gap
    the same way `_no_raw_check_needed` already does for the `_STARTED_IN_WINDOW` gate.

    A session whose `started_at` is outside the window (arms 3, 4 and 5) is not part of that cohort and keeps the
    plain raw requirement regardless of the window's age: `resumed_bypass` defaults to off, and a purged raw record
    on a partial boundary day still excludes it, as on main (EPMCDME-16496 MR review)."""
    from codemie.repository.cli_analytics.postgres import reader

    monkeypatch.setattr(reader, "_RAW_RETENTION_DAYS", 7)
    expired = "$start_dt::timestamptz < now() - interval '7 days'"

    assert expired in reader._raw_retention_expired()
    assert expired in reader._no_raw_check_needed()

    bypassed = reader._active_in_window("d", resumed_bypass=True)
    assert f"({expired} OR {reader._raw_activity_in_window('d')})" in bypassed

    # the outside-the-window arms (3, 4, 5) never get the bypass, with either argument ordering
    outside_default = reader._active_in_window("d")
    outside_raw_first = reader._active_in_window("d", raw_first=True)
    for outside in (outside_default, outside_raw_first):
        assert expired not in outside
        assert reader._raw_activity_in_window("d") in outside


@pytest.mark.asyncio
async def test_the_tool_usage_statement_is_limited_to_twenty_by_default():
    sql, _ = await _sql_and_args("get_tool_usage", _flt())

    assert "ORDER BY call_count DESC, name" in sql
    assert sql.endswith("LIMIT 20")


@pytest.mark.asyncio
async def test_an_exact_tool_usage_statement_has_no_limit_and_the_same_order():
    sql, _ = await _sql_and_args("get_tool_usage", _flt(), exact=True)

    assert "LIMIT" not in sql
    assert "ORDER BY call_count DESC, name" in sql


@pytest.mark.asyncio
async def test_a_failing_tools_rollup_read_answers_none_so_the_live_statements_run(monkeypatch):
    import asyncpg

    from codemie.repository.cli_analytics.postgres import user_rollup

    async def broken(*args, **kwargs):
        raise asyncpg.UndefinedTableError("user_day_tools_rollup")

    monkeypatch.setattr(user_rollup, "serve_tools", broken)

    assert await PostgresCliAnalyticsReader(_SqlRecorder()).rollup_tools(_flt(), lambda m: m, 60.0) is None  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_the_tools_rollup_read_passes_the_rates_version_and_the_age(monkeypatch):
    from codemie.repository.cli_analytics.postgres import user_rollup

    seen = {}

    async def serve(reader, f, rate_of, version, *, max_age_s):
        seen.update(version=version, max_age_s=max_age_s)
        return "served"

    monkeypatch.setattr(user_rollup, "serve_tools", serve)
    reader = PostgresCliAnalyticsReader(_SqlRecorder())  # type: ignore[arg-type]
    reader.set_rates(lambda: "v9")

    assert await reader.rollup_tools(_flt(), lambda m: m, 60.0) == "served"
    assert seen == {"version": "v9", "max_age_s": 60.0}


class _StoredModeRecorder(_ArgsRecorder):
    """A database whose kill switch is on and whose S is empty, so a read opens the stored form. `cache_read_column`
    False: migration a1c1a0000024 has not added the stored cache-read column yet (EPMCDME-18941)."""

    def __init__(self, enabled: bool = True, cache_read_column: bool = True) -> None:
        super().__init__()
        self.enabled = enabled
        self.cache_read_column = cache_read_column

    async def fetchval(self, *_args):
        return self.enabled

    async def fetchrow(self, sql, *_args):
        assert sql == GROUPS_ENABLED_SQL
        return {"enabled": self.enabled, "cache_read_column": self.cache_read_column}


async def _stored_cost_sql(call, enabled: bool = True, cache_read_column: bool = True) -> str:
    recorder = _StoredModeRecorder(enabled, cache_read_column)
    await call(PostgresCliAnalyticsReader(recorder))  # type: ignore[arg-type]
    return " ".join(recorder.statements[-1].split())


_STORED_COST_READS = {
    "model_costs": lambda r: r.get_session_model_costs(_flt()),
    "funding_costs": lambda r: r.get_session_funding_costs(_flt()),
    "detail_costs": lambda r: r.get_session_detail_model_costs("s1", scope=DETAIL_SCOPE),
}


@pytest.mark.parametrize("read", list(_STORED_COST_READS))
@pytest.mark.asyncio
async def test_the_python_priced_reads_select_the_stored_cost_and_status(read):
    sql = await _stored_cost_sql(_STORED_COST_READS[read])

    assert "m.priced_cost_usd AS stored_cost_usd, m.price_status" in sql
    assert "session_model_groups" in sql and "NULL::numeric AS stored_cost_usd" not in sql
    assert "session_model_groups) " not in sql and "IN (SELECT session_id FROM session_model_groups" not in sql


@pytest.mark.parametrize("read", ["model_costs", "funding_costs"])
@pytest.mark.asyncio
async def test_the_windowed_reads_join_the_stored_groups_to_sel_and_skip_the_stale_sessions(read):
    sql = await _stored_cost_sql(_STORED_COST_READS[read])

    assert "JOIN sel x ON x.session_id = sm.session_id" in sql  # a join, never `IN (subselect)` (18 s)
    assert "LEFT JOIN live l ON l.session_id = sm.session_id WHERE l.session_id IS NULL" in sql


@pytest.mark.asyncio
async def test_the_detail_read_skips_the_stored_row_of_a_stale_session():
    sql = await _stored_cost_sql(_STORED_COST_READS["detail_costs"])

    assert re.search(
        r"m\.session_id = \$1::text AND m\.model_name = t\.model_name AND NOT \(\$1::text = ANY\(\$\d+::text\[\]\)\)",
        sql,
    )


@pytest.mark.parametrize("read", list(_STORED_COST_READS))
@pytest.mark.parametrize("mode", ["switch-off", "read-error"])
@pytest.mark.asyncio
async def test_the_python_priced_reads_yield_null_stored_columns_in_fallback_mode(read, mode):
    if mode == "switch-off":
        sql = await _stored_cost_sql(_STORED_COST_READS[read], enabled=False)
    else:  # the plain recorder has no `fetchval`: reading the switch fails
        recorder = _ArgsRecorder()
        await _STORED_COST_READS[read](PostgresCliAnalyticsReader(recorder))  # type: ignore[arg-type]
        sql = " ".join(recorder.statements[-1].split())

    assert "NULL::numeric AS stored_cost_usd, NULL::text AS price_status" in sql
    assert "session_model_groups" not in sql and "priced_cost_usd" not in sql.replace("AS stored_cost_usd", "")
    assert "NULL::numeric AS stored_cache_read_cost_usd" in sql  # EPMCDME-18941: the rows price live


@pytest.mark.parametrize("read", list(_STORED_COST_READS))
@pytest.mark.asyncio
async def test_the_python_priced_reads_select_the_stored_cache_read_cost(read):
    """EPMCDME-18941: every Python-priced read carries the stored cache-read next to the stored cost."""
    sql = await _stored_cost_sql(_STORED_COST_READS[read])

    assert "m.priced_cache_read_cost_usd AS stored_cache_read_cost_usd" in sql
    if read == "funding_costs":  # the read groups its token rows: the stored columns are grouping keys
        assert "m.priced_cost_usd, m.price_status, m.priced_cache_read_cost_usd" in sql.split("GROUP BY")[-1]


_RATES = [ModelRates(model="m", input=1e-6)]
_STORED_MONEY_READS = {
    "cost": lambda r: r.get_cost_money(_flt(), _RATES),
    "users": lambda r: r.get_users_money_page(_flt(), _RATES, 10, 0),
    "overview": lambda r: r.get_overview_money(_flt(), _RATES),
    "efficiency": lambda r: r.get_efficiency_money(_flt(), _RATES),
    "repositories": lambda r: r.get_repository_ranking(_flt(), False, None, _RATES, 0, 5),
    "repository_branches": lambda r: r.get_repository_ranking(_flt(), True, None, _RATES),
    "branches": lambda r: r.get_branch_ranking(_flt(), _RATES),
    "repository_buckets": lambda r: r.get_repository_buckets(_flt(), None, _RATES, ["a"]),
    "project_buckets": lambda r: r.get_project_buckets(_flt(), _RATES),
}


@pytest.mark.parametrize("read", [*_STORED_COST_READS, *_STORED_MONEY_READS])
@pytest.mark.asyncio
async def test_before_the_cache_read_migration_every_stored_read_runs_without_the_column(read):
    """EPMCDME-18941: a request that comes before migration a1c1a0000024 runs the stored form with NULL in place of the
    stored cache-read column (it would fail on the missing column), and keeps the stored totals."""
    call = {**_STORED_COST_READS, **_STORED_MONEY_READS}[read]
    sql = await _stored_cost_sql(call, cache_read_column=False)
    migrated = await _stored_cost_sql(call)

    assert re.search(r"\b(?:m|sm)\.priced_cache_read_cost_usd\b", migrated)
    assert not re.search(r"\b(?:m|sm)\.priced_cache_read_cost_usd\b", sql)
    assert "session_model_groups" in sql and "m.priced_cost_usd" in sql  # still the stored form


@pytest.mark.parametrize("read", list(_STORED_MONEY_READS))
@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.asyncio
async def test_every_money_statement_embeds_the_whole_stored_form_or_the_whole_live_one(read, enabled):
    """CR-001: each SQL money page runs the exact `priced_groups_cte(stored=...)` text (no per-statement fork of the
    per-row CASE, no leftover of the other form), and binds `$stale` only for the stored form."""
    from codemie.repository.cli_analytics.postgres.grouped_cost_sql import priced_groups_cte

    recorder = _StoredModeRecorder(enabled)
    await _STORED_MONEY_READS[read](PostgresCliAnalyticsReader(recorder))  # type: ignore[arg-type]
    bound = lambda text: re.sub(r"\$\w+", "$", " ".join(text.split()))  # noqa: E731 - `positional` numbers the names
    sql = bound(recorder.statements[-1])
    stored, live = (bound(priced_groups_cte(stored=s)) for s in (True, False))

    assert (stored in sql) is enabled
    assert (live in sql) is (not enabled)
    assert ("price_status IN ('priced','partial')" in sql) is enabled
    if enabled:
        assert "unnest($::text[]) AS u(session_id)" in sql  # the stale ids are a bound parameter, never inlined
