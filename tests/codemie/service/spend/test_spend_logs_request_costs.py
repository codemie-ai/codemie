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

"""A page of requests costed from the spend-logs ledger, as figures over real rows."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from codemie.enterprise.litellm.spend_ledger import SpendLogsLedger
from codemie.repository.spend_logs_model import LiteLLMSpendLog as Row
from codemie.service.spend.coverage import LedgerCoverage
from codemie.repository.spend_logs_repository import SpendLogsRepository
from codemie.service.spend.ledger import CopyMark, CostState, LedgerUsage, RequestCost, SpendLedger, UsageSoFar

ACTIVATED = LedgerCoverage(coverage_floor=datetime(2026, 1, 1, tzinfo=timezone.utc), ready=True)
CALLED_AT = datetime(2026, 8, 10, tzinfo=timezone.utc)


class _SyncSessionAsAsync:
    """The repository's `AsyncSession` surface over a synchronous SQLite session, counting statements."""

    def __init__(self, session: Session) -> None:
        self._session = session
        self.statements = 0

    async def execute(self, statement):
        self.statements += 1
        return self._session.execute(statement)


def _call(row_id: str, codemie_request_id: str | None, spend: str) -> Row:
    """One LLM call's spend-log row; a CodeMie request with several calls has several of these."""
    return Row(
        request_id=row_id,
        start_time=CALLED_AT,
        end_time=CALLED_AT,
        spend=Decimal(spend),
        status="success",
        prompt_tokens=0,
        completion_tokens=0,
        total_tokens=0,
        attr_source="explicit",
        attr_form="principal",
        attr_user_id="u-1",
        codemie_request_id=codemie_request_id,
    )


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Row.metadata.create_all(engine, tables=[Row.__table__])
    with Session(engine) as sync_session:
        sync_session.add_all(
            [
                _call("call-1", "q-1", "0.25"),
                _call("call-2", "q-1", "0.50"),
                _call("call-3", "q-failed", "0"),
                _call("call-4", "q-other", "9.00"),
                _call("call-5", None, "7.00"),
            ]
        )
        sync_session.commit()
        yield _SyncSessionAsAsync(sync_session)


def _costs(session, request_ids, coverage=ACTIVATED) -> dict[str, RequestCost]:
    @asynccontextmanager
    async def session_factory():
        yield session

    ledger = SpendLogsLedger(coverage, session_factory=session_factory)
    return asyncio.run(ledger.costs_for_requests(request_ids))


class TestTheSpendLogsLedgerCostsAPageOfRequests:
    def test_a_request_costs_the_sum_of_its_calls(self, session):
        assert _costs(session, ["q-1"]) == {"q-1": RequestCost.settled(Decimal("0.75"))}

    def test_a_failed_request_is_a_settled_zero(self, session):
        assert _costs(session, ["q-failed"]) == {"q-failed": RequestCost.settled(Decimal("0"))}

    def test_a_request_with_no_row_yet_is_pending(self, session):
        assert _costs(session, ["q-streaming"]) == {"q-streaming": RequestCost.pending()}

    def test_every_request_on_the_page_is_answered_from_one_statement(self, session):
        costs = _costs(session, ["q-1", "q-failed", "q-streaming"])

        assert costs == {
            "q-1": RequestCost.settled(Decimal("0.75")),
            "q-failed": RequestCost.settled(Decimal("0")),
            "q-streaming": RequestCost.pending(),
        }
        assert session.statements == 1

    def test_an_unactivated_ledger_is_unavailable_without_reading(self, session):
        costs = _costs(session, ["q-1"], coverage=LedgerCoverage())

        assert costs == {"q-1": RequestCost.unavailable()}
        assert session.statements == 0

    def test_no_ids_reads_nothing(self, session):
        assert _costs(session, []) == {}
        assert session.statements == 0


def _metered_call(row_id: str, request_id: str, spend: str, prompt: int, completion: int, read=None, created=None):
    row = _call(row_id, request_id, spend)
    row.prompt_tokens = prompt
    row.completion_tokens = completion
    row.cache_read_input_tokens = read
    row.cache_creation_input_tokens = created
    return row


@pytest.fixture
def metered_session():
    engine = create_engine("sqlite://")
    Row.metadata.create_all(engine, tables=[Row.__table__])
    with Session(engine) as sync_session:
        sync_session.add_all(
            [
                _metered_call("m-1", "q-turn", "0.25", 100, 10, read=40, created=5),
                _metered_call("m-2", "q-turn", "0.50", 200, 20, read=60, created=None),
                _metered_call("m-3", "q-turn", "0.10", 300, 30, read=None, created=7),
                _metered_call("m-4", "q-uncached", "1.00", 50, 5),
                _metered_call("m-5", "q-uncached", "1.00", 70, 7),
            ]
        )
        sync_session.commit()
        yield _SyncSessionAsAsync(sync_session)


def _correlated(session, request_id):
    return asyncio.run(SpendLogsRepository().sum_for_correlation_id(session, request_id=request_id))


class TestTheCorrelationSumCarriesTokensFromTheSameRows:
    def test_money_and_every_token_sum_come_from_one_statement(self, metered_session):
        spend, usage = _correlated(metered_session, "q-turn")

        assert spend == Decimal("0.85")
        assert usage == LedgerUsage(
            input_tokens=600,
            output_tokens=60,
            cache_read_input_tokens=100,
            cache_creation_input_tokens=12,
        )
        assert metered_session.statements == 1

    def test_a_cache_sum_is_unset_when_every_row_left_it_null(self, metered_session):
        _, usage = _correlated(metered_session, "q-uncached")

        assert usage.input_tokens == 120
        assert usage.output_tokens == 12
        assert usage.cache_read_input_tokens is None
        assert usage.cache_creation_input_tokens is None

    def test_no_row_is_none(self, metered_session):
        assert _correlated(metered_session, "q-streaming") is None


_UPLOAD_STATE_DDL = (
    "CREATE TABLE litellm_spend_upload_state ("
    "stream TEXT NOT NULL PRIMARY KEY, watermark TIMESTAMP NOT NULL, "
    "rows_delivered INTEGER NOT NULL DEFAULT 0, updated_at TIMESTAMP NOT NULL)"
)


def _ledger(session, coverage=ACTIVATED) -> SpendLogsLedger:
    @asynccontextmanager
    async def session_factory():
        yield session

    return SpendLogsLedger(coverage, session_factory=session_factory)


@pytest.fixture
def state_session(metered_session):
    """The metered ledger plus the uploader's position table, created by hand: the backend has no model for it."""
    raw = metered_session._session
    raw.execute(text(_UPLOAD_STATE_DDL))
    raw.commit()
    return metered_session


def _put_state(session, stream, watermark, updated_at):
    session._session.execute(
        text("INSERT INTO litellm_spend_upload_state (stream, watermark, updated_at) VALUES (:s, :w, :u)"),
        {"s": stream, "w": watermark, "u": updated_at},
    )
    session._session.commit()


class TestTheSpendLogsLedgerReadsTheCopyMark:
    def test_the_feed_row_is_the_mark_in_aware_utc(self, state_session):
        _put_state(state_session, "feed", datetime(2026, 8, 10, 12, 0, 0), datetime(2026, 8, 10, 12, 5, 0))

        mark = asyncio.run(_ledger(state_session).copied_through())

        assert mark == CopyMark(
            updated_at=datetime(2026, 8, 10, 12, 5, tzinfo=timezone.utc),
            watermark=datetime(2026, 8, 10, 12, 0, tzinfo=timezone.utc),
        )
        assert mark.updated_at.utcoffset() == timedelta(0)
        assert mark.watermark.utcoffset() == timedelta(0)

    def test_no_feed_row_is_none(self, state_session):
        assert asyncio.run(_ledger(state_session).copied_through()) is None

    def test_a_non_feed_row_is_ignored(self, state_session):
        _put_state(
            state_session, "adhoc:2026-01-01/2026-02-01", datetime(2026, 8, 10, 12, 0), datetime(2026, 8, 10, 12, 5)
        )

        assert asyncio.run(_ledger(state_session).copied_through()) is None

    def test_an_unactivated_ledger_reads_nothing(self, state_session):
        ledger = _ledger(state_session, coverage=LedgerCoverage())

        assert asyncio.run(ledger.copied_through()) is None
        assert state_session.statements == 0


class TestTheSpendLogsLedgerSumsWhatHasLandedSoFar:
    def test_ids_with_rows_carry_their_sums_and_ids_without_are_no_rows(self, metered_session):
        states = asyncio.run(_ledger(metered_session).usage_so_far(["q-turn", "q-streaming"]))

        assert states == {
            "q-turn": UsageSoFar.rows(Decimal("0.85"), LedgerUsage(600, 60, 100, 12)),
            "q-streaming": UsageSoFar.no_rows(),
        }
        assert metered_session.statements == 1

    def test_an_unactivated_ledger_is_unavailable_per_id_without_reading(self, metered_session):
        ledger = _ledger(metered_session, coverage=LedgerCoverage())

        states = asyncio.run(ledger.usage_so_far(["q-turn", "q-other"]))

        assert states == dict.fromkeys(["q-turn", "q-other"], UsageSoFar.unavailable())
        assert metered_session.statements == 0

    def test_no_ids_reads_nothing(self, metered_session):
        assert asyncio.run(_ledger(metered_session).usage_so_far([])) == {}
        assert metered_session.statements == 0

    def test_the_ledger_satisfies_the_spend_ledger_protocol(self, metered_session):
        assert isinstance(_ledger(metered_session), SpendLedger)


class TestTheSpendLogsLedgerSettlesWithUsage:
    def test_a_settled_cost_carries_the_tokens_of_its_rows(self, metered_session):
        @asynccontextmanager
        async def session_factory():
            yield metered_session

        ledger = SpendLogsLedger(ACTIVATED, session_factory=session_factory)

        cost = asyncio.run(ledger.cost_for_request(request_id="q-turn"))

        assert cost.state is CostState.SETTLED
        assert cost.figure == Decimal("0.85")
        assert cost.usage == LedgerUsage(600, 60, 100, 12)
