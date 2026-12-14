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

"""Unit tests for leaderboard collector helpers, ES aggregation logic and the spend-port reads."""

from __future__ import annotations

import asyncio
import copy
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from codemie.service.monitoring.metrics_constants import INVOKED_BY_SCRIPT, MetricsAttributes
from codemie.service.leaderboard.collector import (
    ATTR_ASSISTANT_ID_KEYWORD,
    ATTR_CLI_REQUEST,
    ATTR_MCP_NAME_KEYWORD,
    ATTR_USER_ID_KEYWORD,
    CLI_ASSISTANT_ID,
    METRIC_NAME_KEYWORD,
    LeaderboardCollector,
    RawUserMetrics,
    UserSpend,
    _creator_email_sql,
    _creator_name_sql,
    _creator_user_id_sql,
    _validate_column,
)
from codemie.service.spend.coverage import SpendResult, TimeRange
from codemie.service.spend.ledger import PersonTotalHolder
from codemie.service.spend.rendering import render_spend
from codemie.service.spend.traffic_class import TrafficClass

MODULE = "codemie.service.leaderboard.collector"

PERIOD = TimeRange(datetime(2026, 3, 1, tzinfo=timezone.utc), datetime(2026, 4, 1, tzinfo=timezone.utc))

PERIOD_START = datetime(2026, 3, 1)
PERIOD_END = datetime(2026, 3, 31, 23, 59, 59)

# One person's spend, split the two ways that matter. The **project-budget** CLI row is the whole
# point: `PersonalHolder(user, CLI)` is what the person's own customer was charged and cannot see it,
# so a CLI figure read through that holder silently under-reports every CLI call made against a
# project budget.
PRINCIPAL_CLI = 3.0
PROJECT_CLI = 4.0
PROJECT_PLATFORM = 5.0
WHOLE_CLI = PRINCIPAL_CLI + PROJECT_CLI
WHOLE_TOTAL = PRINCIPAL_CLI + PROJECT_CLI + PROJECT_PLATFORM

TOTALS = None
CLI = TrafficClass.CLI

ALICE_UUID = "11111111-1111-4111-8111-111111111111"
ALICE_EMAIL = "alice@epam.com"


def _figure(amount: float) -> SpendResult:
    return SpendResult(figure=Decimal(str(amount)))


class FakeSpendService:
    """A tiny ledger over the rows above, answering a batched person read by its documented meaning.

    It records what it was asked, and fails the two ways the facade can: by answering absent figures,
    or, for a caller that asked for it, by raising.
    """

    def __init__(self, sessions: RecordingSessionFactory) -> None:
        self.reads: list[SimpleNamespace] = []
        self.failing: set[TrafficClass | None] = set()
        self.escaping: set[TrafficClass | None] = set()
        self.without_coverage = False
        self.people_left_out: set[str] = set()
        self._sessions = sessions
        self._raises = False

    def raising_on_failure(self) -> FakeSpendService:
        strict = copy.copy(self)
        strict._raises = True
        return strict

    async def consumed_for_holders(self, holders, period, **passed):
        assert period == PERIOD
        assert all(isinstance(holder, PersonTotalHolder) for holder in holders)
        self._sessions.note_outside_read("spend")
        traffic_class = passed.get("traffic_class")
        self.reads.append(SimpleNamespace(holders=list(holders), traffic_class=traffic_class, passed=passed))
        if traffic_class in self.escaping or (traffic_class in self.failing and self._raises):
            raise RuntimeError("ledger down")
        if traffic_class in self.failing or self.without_coverage:
            return {holder: SpendResult.no_figure(period) for holder in holders}
        amount = WHOLE_CLI if traffic_class is CLI else WHOLE_TOTAL
        return {holder: _figure(amount) for holder in holders if holder.user_id not in self.people_left_out}


class FakeSession:
    """Answers the user discovery statement with the given people and every other one with no rows."""

    def __init__(self, sessions: RecordingSessionFactory) -> None:
        self._sessions = sessions
        self.statements = 0

    async def execute(self, statement, params=None):
        self.statements += 1
        sql = str(statement)
        await asyncio.sleep(0)
        if self._sessions.failing_statement and self._sessions.failing_statement in sql:
            raise RuntimeError("postgres down")
        rows = self._sessions.discovered if "WITH src AS" in sql else []
        result = MagicMock()
        result.mappings.return_value.all.return_value = rows
        return result


class RecordingSessionFactory:
    """Stands in for `get_async_session` and records how sessions overlap with other stores' reads."""

    def __init__(self) -> None:
        self.discovered: list[dict[str, Any]] = []
        self.failing_statement: str | None = None
        self.opened: list[FakeSession] = []
        self.open_now = 0
        self.open_during: dict[str, set[int]] = defaultdict(set)

    @asynccontextmanager
    async def __call__(self):
        session = FakeSession(self)
        self.opened.append(session)
        self.open_now += 1
        try:
            yield session
        finally:
            self.open_now -= 1

    def discover(self, *user_ids: str) -> None:
        self.discovered = [
            {"user_id": user_id, "user_name": user_id, "user_email": None, "projects": []} for user_id in user_ids
        ]

    def note_outside_read(self, store: str) -> None:
        self.open_during[store].add(self.open_now)


class FakeUserRepository:
    def __init__(self) -> None:
        self.records: dict[str, SimpleNamespace] = {}

    async def afind_users_by_identifiers(self, session, identifiers):
        await session.execute("identity lookup")
        return {identifier: self.records[identifier] for identifier in identifiers if identifier in self.records}


def _user_record(user_id: str, username: str, email: str) -> SimpleNamespace:
    return SimpleNamespace(id=user_id, username=username, email=email, name=username)


@pytest.fixture
def sessions():
    factory = RecordingSessionFactory()
    factory.discover("u1", "u2")
    return factory


@pytest.fixture
def fake_spend(sessions):
    return FakeSpendService(sessions)


@pytest.fixture
def user_records():
    repo = FakeUserRepository()
    repo.records = {
        user_id: _user_record(user_id, f"{user_id}-name", f"{user_id}@epam.com") for user_id in ("u1", "u2")
    }
    return repo


@pytest.fixture
def mock_es_repository(sessions):
    async def answer_nothing(*_args, **_kwargs):
        sessions.note_outside_read("elasticsearch")
        await asyncio.sleep(0)
        return {}

    repo = MagicMock()
    repo.execute_aggregation_query = AsyncMock(side_effect=answer_nothing)
    return repo


@pytest.fixture
def collector(sessions, mock_es_repository, fake_spend, user_records):
    with (
        patch(f"{MODULE}.config") as mock_config,
        patch(f"{MODULE}.spend_service", fake_spend),
        patch(f"{MODULE}.user_repository", user_records),
    ):
        mock_config.DEFAULT_DB_SCHEMA = "public"
        yield LeaderboardCollector(sessions, mock_es_repository)


async def _collect_spend_by_user(collector: LeaderboardCollector, **options) -> dict[str, tuple]:
    """Each collected person's `(total, cli)` figures, absent ones as None."""
    collected = await collector.collect(PERIOD_START, PERIOD_END, **options)
    return {person.user_id: (person.spend.total.figure, person.spend.cli.figure) for person in collected}


class TestHelperFunctions:
    def test_validate_column_accepts_whitelisted_value(self):
        assert _validate_column("a.created_by") == "a.created_by"

    def test_validate_column_rejects_non_whitelisted_value(self):
        with pytest.raises(ValueError, match="allowed columns whitelist"):
            _validate_column("users.created_by")

    def test_creator_sql_helpers_render_expected_sql(self):
        assert (
            _creator_user_id_sql("a.created_by")
            == "COALESCE(a.created_by->>'user_id', a.created_by->>'id', a.created_by->>'username')"
        )
        assert (
            _creator_name_sql("a.created_by")
            == "NULLIF(COALESCE(a.created_by->>'name', a.created_by->>'username', ''), '')"
        )
        assert (
            _creator_email_sql("a.created_by")
            == "CASE WHEN COALESCE(a.created_by->>'username', '') LIKE '%%@%%' THEN LOWER(a.created_by->>'username') ELSE NULL END"
        )

    @patch(f"{MODULE}.config")
    def test_init_rejects_invalid_schema_name(self, mock_config, sessions, mock_es_repository):
        mock_config.DEFAULT_DB_SCHEMA = "bad-schema!"

        with pytest.raises(ValueError, match="Invalid DB schema name"):
            LeaderboardCollector(sessions, mock_es_repository)


class TestCollectorStaticHelpers:
    def test_build_period_bounds_normalizes_dates(self, collector):
        start_dt, end_exclusive, start_iso, end_iso = collector._build_period_bounds(
            datetime(2026, 3, 15, 12, 30),
            datetime(2026, 3, 20, 18, 45),
        )

        assert start_dt == datetime(2026, 3, 15, 0, 0, 0)
        assert end_exclusive == datetime(2026, 3, 21, 0, 0, 0)
        assert start_iso == "2026-03-15"
        assert end_iso == "2026-03-20"

    def test_merge_es_users_adds_and_merges_identity_fields(self, collector):
        users = {
            "u1": {"user_id": "u1", "user_name": "", "user_email": None, "projects": ["alpha"]},
        }
        es_metrics = {
            "u1": {"identity": {"user_name": "Alice", "user_email": "alice@epam.com", "projects": ["beta", ""]}},
            "u2": {"identity": {"user_name": "Bob", "user_email": None, "projects": ["gamma"]}},
        }

        collector._merge_es_users(users, es_metrics)

        assert users["u1"]["user_name"] == "Alice"
        assert users["u1"]["user_email"] == "alice@epam.com"
        assert users["u1"]["projects"] == ["alpha", "beta"]
        assert users["u2"] == {
            "user_id": "u2",
            "user_name": "Bob",
            "user_email": None,
            "projects": ["gamma"],
        }

    def test_build_raw_metrics_merges_pg_es_and_spend_payloads(self, collector):
        users = {
            "u1": {"user_name": "John Smith", "user_email": None, "projects": ["alpha"]},
        }
        pg_metrics = {
            "u1": {
                "usage": {"web_conversations": 3},
                "creation": {"assistants_created": 1},
                "workflow_usage": {"workflow_executions": 2},
                "workflow_creation": {"workflows_created": 4},
                "cli": {"cli_sessions": 5},
                "impact": {"kata_completed": 6},
            }
        }
        es_metrics = {
            "u1": {
                "usage": {"active_days": 7},
                "creation": {"datasources_created": 8},
                "workflow_usage": {"workflow_successes": 9},
                "cli": {"cli_lines_added": 40},
            }
        }
        spend_metrics = {"u1": UserSpend(total=render_spend(_figure(11.5)), cli=render_spend(_figure(7.5)))}

        result = collector._build_raw_metrics(users, pg_metrics, es_metrics, spend_metrics)

        assert result == [
            RawUserMetrics(
                user_id="u1",
                user_name="John Smith",
                user_email=None,
                projects=["alpha"],
                usage={"web_conversations": 3, "active_days": 7},
                creation={"assistants_created": 1, "datasources_created": 8},
                workflow_usage={"workflow_executions": 2, "workflow_successes": 9},
                workflow_creation={"workflows_created": 4},
                cli={"cli_sessions": 5, "cli_lines_added": 40},
                impact={"kata_completed": 6},
                spend=UserSpend(total=render_spend(_figure(11.5)), cli=render_spend(_figure(7.5))),
            )
        ]

    def test_build_raw_metrics_leaves_an_unread_person_with_no_figure(self, collector):
        """A person the spend read never answered for carries absence, never a zero."""
        users = {"u1": {"user_name": "John Smith", "user_email": None, "projects": []}}

        result = collector._build_raw_metrics(users, {}, {}, {})

        assert result[0].spend.total.figure is None
        assert result[0].spend.cli.figure is None
        assert result[0].spend.total.unavailable is True
        assert result[0].spend.cli.unavailable is True


class TestQueryBuilders:
    def test_build_range_filter(self, collector):
        assert collector._build_range_filter("2026-03-01", "2026-03-31") == {
            "range": {
                "@timestamp": {
                    "gte": "2026-03-01",
                    "lte": "2026-03-31",
                    "format": "yyyy-MM-dd",
                }
            }
        }

    def test_by_user_terms_and_metric_term_use_constants(self, collector):
        assert collector._by_user_terms() == {
            "field": ATTR_USER_ID_KEYWORD,
            "size": 10000,
            "min_doc_count": 1,
        }
        assert collector._metric_term("x") == {"term": {METRIC_NAME_KEYWORD: "x"}}

    def test_build_activity_query_uses_expected_fields(self, collector):
        query = collector._build_activity_query({"range": "value"})

        assert query["query"] == {"range": "value"}
        by_user = query["aggs"]["by_user"]
        assert by_user["terms"]["field"] == ATTR_USER_ID_KEYWORD
        web_usage_bool = by_user["aggs"]["web_usage"]["filter"]["bool"]
        assert web_usage_bool["must"] == [{"term": {METRIC_NAME_KEYWORD: "conversation_assistant_usage"}}]
        assert web_usage_bool["must_not"] == [{"term": {ATTR_ASSISTANT_ID_KEYWORD: CLI_ASSISTANT_ID}}]

    def test_build_tool_usage_query_uses_cli_and_mcp_constants(self, collector):
        query = collector._build_tool_usage_query({"range": "value"})

        bool_query = query["query"]["bool"]
        assert {"term": {ATTR_CLI_REQUEST: True}} in bool_query["must_not"]
        assert {"exists": {"field": ATTR_MCP_NAME_KEYWORD}} in bool_query["must"][1]["bool"]["should"]

    def test_build_tool_usage_query_excludes_script_calls_from_unique_tools_only(self, collector):
        query = collector._build_tool_usage_query({"range": "value"})

        tool_usage = query["aggs"]["by_user"]["aggs"]["tool_usage"]
        assert tool_usage["filter"]["bool"]["must"] == [collector._metric_term("codemie_tools_usage_total")]
        assert tool_usage["filter"]["bool"]["must_not"] == [
            {"term": {f"attributes.{MetricsAttributes.INVOKED_BY}.keyword": INVOKED_BY_SCRIPT}}
        ]
        # totals terms (the top-level should clauses) are unchanged
        should = query["query"]["bool"]["must"][1]["bool"]["should"]
        assert collector._metric_term("codemie_tools_usage_total") in should

    def test_build_cli_query_aggregates_no_money(self, collector):
        """AD-29: money never comes from Elasticsearch, so the CLI query asks for none."""
        query = collector._build_cli_query({"range": "value"})

        sub_aggs = query["aggs"]["by_user"]["aggs"]
        assert set(sub_aggs) == {"sessions", "tool_usage"}
        assert "money_spent" not in repr(query)


class TestAggregationMergers:
    def test_merge_activity_data_populates_identity_and_usage(self, collector):
        result = defaultdict(dict)
        activity_data = {
            "aggregations": {
                "by_user": {
                    "sum_other_doc_count": 0,
                    "buckets": [
                        {
                            "key": "u1",
                            "user_name": {"buckets": [{"key": "Alice"}]},
                            "user_email": {"buckets": [{"key": "alice@epam.com"}]},
                            "projects": {"buckets": [{"key": "proj-b"}, {"key": "proj-a"}]},
                            "active_days": {"value": 4},
                            "web_usage": {"assistants": {"value": 2}},
                        }
                    ],
                }
            }
        }

        collector._merge_activity_data(result, activity_data)

        assert result["u1"]["identity"] == {
            "user_name": "Alice",
            "user_email": "alice@epam.com",
            "projects": ["proj-a", "proj-b"],
        }
        assert result["u1"]["usage"] == {
            "active_days": 4,
            "es_assistants_used": 2,
        }

    def test_merge_tool_usage_data_preserves_existing_usage(self, collector):
        result = defaultdict(dict, {"u1": {"usage": {"active_days": 4}}})
        tool_data = {
            "aggregations": {
                "by_user": {
                    "buckets": [
                        {
                            "key": "u1",
                            "tool_usage": {"unique_tools": {"value": 3}},
                            "skill_usage": {"count": {"value": 5}},
                            "mcp_usage": {"unique_mcps": {"value": 2}},
                        }
                    ]
                }
            }
        }

        collector._merge_tool_usage_data(result, tool_data)

        assert result["u1"]["usage"] == {
            "active_days": 4,
            "unique_tools": 3,
            "skill_usage_events": 5,
            "unique_mcps_used": 2,
        }

    def test_merge_cli_data_sums_files_and_tokens(self, collector):
        result = defaultdict(dict)
        cli_data = {
            "aggregations": {
                "by_user": {
                    "buckets": [
                        {
                            "key": "u1",
                            "sessions": {"count": {"value": 2}},
                            "tool_usage": {
                                "repos": {"value": 3},
                                "lines_added": {"value": 40},
                                "lines_removed": {"value": 10},
                                "files_created": {"value": 1},
                                "files_modified": {"value": 2},
                                "files_deleted": {"value": 3},
                                "input_tokens": {"value": 100},
                                "output_tokens": {"value": 50},
                                "cache_read_tokens": {"value": 25},
                            },
                        }
                    ]
                }
            }
        }

        collector._merge_cli_data(result, cli_data)

        assert result["u1"]["cli"] == {
            "cli_sessions": 2,
            "cli_repos": 3,
            "cli_lines_added": 40,
            "cli_lines_removed": 10,
            "cli_files_changed": 6,
            "cli_total_tokens": 175,
        }
        # No money key at all. The person's CLI spend is a spend-port read, and an ES copy of it
        # beside the port's figure is the second answer to one question this rewire removed.
        assert "cli_total_spend" not in result["u1"]["cli"]


@pytest.mark.asyncio
class TestSpendCollection:
    """The money figures, and the one batched read that serves each."""

    async def test_cli_figures_come_from_one_batched_read(self, collector, fake_spend):
        spend = await _collect_spend_by_user(collector)

        assert spend == {"u1": (WHOLE_TOTAL, WHOLE_CLI), "u2": (WHOLE_TOTAL, WHOLE_CLI)}
        everyone = [
            PersonTotalHolder(user_id="u1", aliases=frozenset({"u1-name", "u1@epam.com"})),
            PersonTotalHolder(user_id="u2", aliases=frozenset({"u2-name", "u2@epam.com"})),
        ]
        assert [read.traffic_class for read in fake_spend.reads] == [TOTALS, CLI]
        assert [sorted(read.holders, key=lambda holder: holder.user_id) for read in fake_spend.reads] == [
            everyone,
            everyone,
        ]

    async def test_cli_figure_includes_project_scoped_spend(self, collector):
        """THE TRAP. `PersonalHolder(user, CLI)` would return only `PRINCIPAL_CLI` here."""
        spend = await _collect_spend_by_user(collector)

        _, cli = spend["u1"]
        assert cli == PRINCIPAL_CLI + PROJECT_CLI

    async def test_the_snapshot_passes_no_access_boundary_and_must_not(self, collector, fake_spend):
        """**A snapshot read is not a report and is not narrowed.**

        This collector has no caller: it runs tenant-wide, and everyone reads back what it writes. A
        boundary here would silently shrink the leaderboard to whoever triggered the snapshot.
        """
        await _collect_spend_by_user(collector)

        assert len(fake_spend.reads) == 2
        assert all({"access", "report_filter"}.isdisjoint(read.passed) for read in fake_spend.reads)

    async def test_two_identifiers_of_one_person_share_one_question(
        self, collector, sessions, user_records, fake_spend
    ):
        sessions.discover(ALICE_UUID, ALICE_EMAIL)
        alice = _user_record(ALICE_UUID, "alice", ALICE_EMAIL)
        user_records.records = {ALICE_UUID: alice, ALICE_EMAIL: alice}

        spend = await _collect_spend_by_user(collector)

        assert spend == {ALICE_UUID: (WHOLE_TOTAL, WHOLE_CLI), ALICE_EMAIL: (WHOLE_TOTAL, WHOLE_CLI)}
        asked = [[holder.user_id for holder in read.holders] for read in fake_spend.reads]
        assert asked == [[ALICE_UUID], [ALICE_UUID]]

    async def test_unresolvable_person_carries_no_figure(self, collector, sessions, fake_spend):
        sessions.discover("u1", "deleted-user")

        spend = await _collect_spend_by_user(collector)

        assert spend == {"u1": (WHOLE_TOTAL, WHOLE_CLI), "deleted-user": (None, None)}
        assert [[holder.user_id for holder in read.holders] for read in fake_spend.reads] == [["u1"], ["u1"]]

    @pytest.mark.parametrize("spend_required", [False, True])
    async def test_no_ledger_is_asked_when_nobody_resolves(self, collector, user_records, fake_spend, spend_required):
        user_records.records = {}

        spend = await _collect_spend_by_user(collector, spend_required=spend_required)

        assert spend == {"u1": (None, None), "u2": (None, None)}
        assert fake_spend.reads == []

    async def test_unreadable_period_reads_no_money(self, collector, fake_spend):
        collected = await collector.collect(PERIOD_END, datetime(2026, 3, 1))

        assert [person.spend for person in collected] == [UserSpend(), UserSpend()]
        assert fake_spend.reads == []

    async def test_person_missing_from_the_batched_answer_has_no_figure(self, collector, fake_spend):
        fake_spend.people_left_out = {"u2"}

        spend = await _collect_spend_by_user(collector)

        assert spend == {"u1": (WHOLE_TOTAL, WHOLE_CLI), "u2": (None, None)}


@pytest.mark.asyncio
class TestSpendFailures:
    """What a failed money read costs a rolling snapshot, and what it costs a final one."""

    @pytest.mark.parametrize("failure", ["failing", "escaping"])
    @pytest.mark.parametrize(
        ("failed_read", "surviving"),
        [
            pytest.param(CLI, (WHOLE_TOTAL, None), id="totals survive a failed cli read"),
            pytest.param(TOTALS, (None, WHOLE_CLI), id="cli survives a failed totals read"),
        ],
    )
    async def test_one_failed_read_leaves_the_other_figures(
        self, collector, fake_spend, failure, failed_read, surviving
    ):
        setattr(fake_spend, failure, {failed_read})

        spend = await _collect_spend_by_user(collector)

        assert spend == {"u1": surviving, "u2": surviving}

    @pytest.mark.parametrize("failed_read", [TOTALS, CLI])
    async def test_a_failed_read_propagates_when_spend_is_required(self, collector, fake_spend, failed_read):
        fake_spend.failing = {failed_read}

        with pytest.raises(RuntimeError, match="ledger down"):
            await collector.collect(PERIOD_START, PERIOD_END, spend_required=True)

    async def test_absent_figures_without_an_error_do_not_fail_required_spend(self, collector, fake_spend):
        fake_spend.without_coverage = True

        spend = await _collect_spend_by_user(collector, spend_required=True)

        assert spend == {"u1": (None, None), "u2": (None, None)}


@pytest.mark.asyncio
class TestActivityFailures:
    @pytest.mark.parametrize("spend_required", [False, True])
    @pytest.mark.parametrize(
        "failing_statement",
        [
            pytest.param("WITH src AS", id="user discovery"),
            pytest.param("user_kata_progress", id="activity metrics"),
            pytest.param("identity lookup", id="identity lookup"),
        ],
    )
    async def test_a_postgres_failure_propagates(self, collector, sessions, failing_statement, spend_required):
        sessions.failing_statement = failing_statement

        with pytest.raises(RuntimeError, match="postgres down"):
            await collector.collect(PERIOD_START, PERIOD_END, spend_required=spend_required)

        assert sessions.open_now == 0

    @pytest.mark.parametrize("spend_required", [False, True])
    async def test_an_elasticsearch_failure_is_swallowed(self, collector, mock_es_repository, spend_required):
        mock_es_repository.execute_aggregation_query.side_effect = RuntimeError("elasticsearch down")

        spend = await _collect_spend_by_user(collector, spend_required=spend_required)

        assert spend == {"u1": (WHOLE_TOTAL, WHOLE_CLI), "u2": (WHOLE_TOTAL, WHOLE_CLI)}


@pytest.mark.asyncio
class TestSessions:
    async def test_each_postgres_statement_has_a_session_of_its_own(self, collector, sessions):
        await collector.collect(PERIOD_START, PERIOD_END)

        assert {session.statements for session in sessions.opened} == {1}
        assert sessions.open_now == 0

    async def test_no_session_is_open_while_other_stores_are_read(self, collector, sessions):
        await collector.collect(PERIOD_START, PERIOD_END)

        assert sessions.open_during == {"elasticsearch": {0}, "spend": {0}}
