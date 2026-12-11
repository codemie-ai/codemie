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

"""A conversation's pending turns settle from the ledger when its metrics are read (AD-28 rule 7)."""

import asyncio
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import ARRAY, create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlmodel import Session, SQLModel

from codemie.rest_api.models.conversation import Conversation, ConversationMetrics, GeneratedMessage, HistoryRef
from codemie.service.conversation_service import ConversationService
from codemie.configs import config
from codemie.service.spend.ledger import CopyMark, LedgerUsage, RequestCost, UsageSoFar
from codemie.service.spend.spend_service import MarkRead


@pytest.fixture
def spend_facade():
    """The service's `spend_service`: the copy mark is `absent` unless a test sets another answer.

    `usage_so_far` answers `no_rows` for every id, so a provisional read never reaches a real ledger.
    """
    facade = MagicMock()
    facade.copied_through = AsyncMock(return_value=MarkRead(state="absent"))
    facade.usage_so_far = AsyncMock(side_effect=lambda ids: {request_id: UsageSoFar.no_rows() for request_id in ids})
    with patch("codemie.service.conversation_service.spend_service", facade):
        yield facade


@pytest.fixture
def copy_mark(spend_facade):
    return spend_facade.copied_through


@pytest.fixture
def usage_so_far(spend_facade):
    return spend_facade.usage_so_far


@pytest.fixture
def ledger(copy_mark):
    """`cost_for_request` answering per request id from a dict the test fills in."""
    answers: dict[str, RequestCost] = {}
    facade = MagicMock()
    facade.cost_for_request = AsyncMock(side_effect=lambda *, request_id: answers[request_id])
    with patch("codemie.service.spend.hydration.spend_service", facade):
        yield answers, facade.cost_for_request


@pytest.fixture
def persistence():
    with (
        patch.object(ConversationService, "_write_settled_turns", autospec=True) as write_settled,
        patch.object(Conversation, "update", autospec=True) as conversation_update,
        patch.object(ConversationMetrics, "save") as metrics_save,
    ):
        yield write_settled, metrics_save
        conversation_update.assert_not_called()


def a_turn(
    request_id, money_spent=0.0, pending=True, unavailable=False, input_tokens=None, output_tokens=None, date=None
) -> GeneratedMessage:
    return GeneratedMessage(
        role="Assistant",
        request_id=request_id,
        money_spent=money_spent,
        money_spent_pending=pending,
        money_spent_unavailable=unavailable,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        date=date,
    )


def saved_ago(**delta) -> datetime:
    """A naive UTC instant, as a naive stored `date` is read: independent of the machine's timezone."""
    return datetime.now(UTC).replace(tzinfo=None) - timedelta(**delta)


def a_conversation(*turns) -> Conversation:
    return Conversation(id="conv-1", conversation_id="conv-1", history=list(turns))


def stored_metrics(conversation) -> ConversationMetrics:
    """The row exactly as `upsert_chat_history` left it."""
    metrics = ConversationMetrics(conversation_id="conv-1")
    metrics.calculate_metrics(conversation)
    return metrics


def hydrate(conversation, metrics):
    return asyncio.run(ConversationService.hydrate_conversation_metrics(conversation, metrics))


class TestSettledTurnsAreWrittenBack:
    def test_one_of_two_pending_turns_settles_and_the_total_stays_a_subtotal(self, ledger, persistence):
        answers, _ = ledger
        answers["req-1"] = RequestCost.settled(Decimal("0.0010465"))
        answers["req-2"] = RequestCost.pending()
        conversation = a_conversation(a_turn("req-1"), a_turn("req-2"))
        write_settled, metrics_save = persistence

        metrics = hydrate(conversation, stored_metrics(conversation))

        assert metrics.total_money_spent == pytest.approx(0.0010465)
        assert metrics.money_spent_pending is True, "one figure is still coming"
        assert metrics.money_spent_unavailable is False
        settled, still_pending = conversation.history
        assert (settled.money_spent, settled.money_spent_pending, settled.money_spent_unavailable) == (
            pytest.approx(0.0010465),
            False,
            False,
        )
        assert still_pending.money_spent_pending is True
        write_settled.assert_called_once_with("conv-1", {"req-1": pytest.approx(0.0010465)}, {})
        metrics_save.assert_called_once()

    def test_both_turns_settled_publishes_the_exact_total_unqualified(self, ledger, persistence):
        answers, _ = ledger
        answers["req-1"] = RequestCost.settled(Decimal("0.0010465"))
        answers["req-2"] = RequestCost.settled(Decimal("0.00087325"))
        conversation = a_conversation(a_turn("req-1"), a_turn("req-2"))

        metrics = hydrate(conversation, stored_metrics(conversation))

        assert metrics.total_money_spent == pytest.approx(0.0010465 + 0.00087325)
        assert metrics.money_spent_pending is False
        assert metrics.money_spent_unavailable is False

    def test_the_persisted_row_is_computed_before_any_presentation_flag_is_applied(self, ledger, persistence):
        """The row keeps only what the ledger settled; a keyless turn stays pending in storage."""
        answers, _ = ledger
        answers["req-1"] = RequestCost.settled(Decimal("2"))
        conversation = a_conversation(a_turn("req-1"), a_turn(None))
        _, metrics_save = persistence
        persisted = {}
        metrics_save.side_effect = lambda self=None, **_: persisted.update(
            pending=metrics.money_spent_pending, unavailable=metrics.money_spent_unavailable
        )
        metrics = stored_metrics(conversation)

        returned = hydrate(conversation, metrics)

        assert persisted == {"pending": True, "unavailable": False}, "stored: a figure is still coming"
        assert returned.money_spent_unavailable is True, "shown: none is coming for the keyless turn"
        assert returned.money_spent_pending is False


class TestNothingIsWrittenForATurnThatDidNotSettle:
    def test_a_pending_answer_leaves_the_row_and_the_conversation_alone(self, ledger, persistence):
        answers, _ = ledger
        answers["req-1"] = RequestCost.pending()
        conversation = a_conversation(a_turn("req-1"))
        write_settled, metrics_save = persistence

        metrics = hydrate(conversation, stored_metrics(conversation))

        assert metrics.total_money_spent is None
        assert metrics.money_spent_pending is True
        write_settled.assert_not_called()
        metrics_save.assert_not_called()

    def test_an_unavailable_answer_is_presented_on_the_response_only(self, ledger, persistence):
        answers, _ = ledger
        answers["req-1"] = RequestCost.unavailable()
        conversation = a_conversation(a_turn("req-1"))
        write_settled, metrics_save = persistence

        metrics = hydrate(conversation, stored_metrics(conversation))

        assert metrics.money_spent_unavailable is True
        assert metrics.money_spent_pending is False
        write_settled.assert_not_called()
        metrics_save.assert_not_called()

    def test_a_turn_without_a_key_is_presented_unavailable_and_never_asked(self, ledger, persistence):
        _, cost_for_request = ledger
        conversation = a_conversation(a_turn(None))
        write_settled, metrics_save = persistence

        metrics = hydrate(conversation, stored_metrics(conversation))

        assert metrics.money_spent_unavailable is True
        assert metrics.money_spent_pending is False
        cost_for_request.assert_not_awaited()
        write_settled.assert_not_called()
        metrics_save.assert_not_called()


class TestOnlyPendingRecordsAreAsked:
    def test_a_settled_row_is_returned_as_stored_without_a_ledger_read(self, ledger, persistence):
        _, cost_for_request = ledger
        conversation = a_conversation(a_turn("req-1", money_spent=1.25, pending=False))
        metrics = stored_metrics(conversation)

        assert hydrate(conversation, metrics) is metrics
        cost_for_request.assert_not_awaited()

    def test_settled_turns_beside_a_pending_one_are_not_re_asked(self, ledger, persistence):
        answers, cost_for_request = ledger
        answers["req-2"] = RequestCost.pending()
        conversation = a_conversation(
            a_turn("req-1", money_spent=1.25, pending=False),
            a_turn("req-2"),
            a_turn("req-3", money_spent=0.5, pending=False, unavailable=True),
        )

        hydrate(conversation, stored_metrics(conversation))

        cost_for_request.assert_awaited_once_with(request_id="req-2")

    def test_a_turn_still_generating_is_not_asked(self, ledger, persistence):
        """Its completing upsert replaces it; a ledger answer now would settle a partial cost."""
        answers, cost_for_request = ledger
        answers["req-1"] = RequestCost.settled(Decimal("0.5"))
        answers["req-2"] = RequestCost.pending()
        generating = a_turn("req-1")
        generating.in_progress = True
        conversation = a_conversation(a_turn("req-2"), generating)

        hydrate(conversation, stored_metrics(conversation))

        cost_for_request.assert_awaited_once_with(request_id="req-2")
        assert (generating.money_spent, generating.money_spent_pending) == (0.0, True)

    def test_exactly_one_read_per_pending_turn(self, ledger, persistence):
        answers, cost_for_request = ledger
        answers.update({"req-1": RequestCost.pending(), "req-2": RequestCost.pending()})
        conversation = a_conversation(a_turn("req-1"), a_turn("req-2"))

        hydrate(conversation, stored_metrics(conversation))

        assert cost_for_request.await_count == 2


USAGE = LedgerUsage(input_tokens=1200, output_tokens=340, cache_read_input_tokens=800, cache_creation_input_tokens=None)


class TestWithTheCopyMarkAbsentATurnWithUnsetTokensFillsAfterTheIngestAllowance:
    @pytest.fixture(autouse=True)
    def mark_absent(self, copy_mark):
        copy_mark.return_value = MarkRead(state="absent")

    def test_a_turn_saved_inside_the_allowance_stays_pending_and_no_ledger_call_is_made(self, ledger, persistence):
        _, cost_for_request = ledger
        conversation = a_conversation(a_turn("req-1", date=saved_ago(seconds=30)))
        write_settled, metrics_save = persistence

        metrics = hydrate(conversation, stored_metrics(conversation))

        cost_for_request.assert_not_awaited()
        assert metrics.money_spent_pending is True
        assert metrics.money_spent_unavailable is False
        write_settled.assert_not_called()
        metrics_save.assert_not_called()

    def test_rows_found_after_the_allowance_settle_money_and_tokens_together(self, ledger, persistence):
        answers, _ = ledger
        answers["req-1"] = RequestCost.settled(Decimal("0.5"), USAGE)
        turn = a_turn("req-1", date=saved_ago(hours=1))
        conversation = a_conversation(turn)
        write_settled, metrics_save = persistence

        metrics = hydrate(conversation, stored_metrics(conversation))

        assert (turn.money_spent, turn.money_spent_pending) == (0.5, False)
        assert (turn.input_tokens, turn.output_tokens) == (1200, 340)
        assert (turn.cache_read_input_tokens, turn.cache_creation_input_tokens) == (800, None)
        assert (metrics.total_input_tokens, metrics.total_output_tokens) == (1200, 340)
        assert metrics.total_money_spent == pytest.approx(0.5)
        write_settled.assert_called_once_with("conv-1", {"req-1": 0.5}, {"req-1": USAGE})
        metrics_save.assert_called_once()

    def test_no_rows_on_an_activated_ledger_stays_pending_then_a_later_read_settles_it(self, ledger, persistence):
        answers, _ = ledger
        answers["req-1"] = RequestCost.pending()
        turn = a_turn("req-1", date=saved_ago(hours=1))
        conversation = a_conversation(turn)
        write_settled, metrics_save = persistence

        first = hydrate(conversation, stored_metrics(conversation))

        assert first.money_spent_pending is True
        assert (turn.input_tokens, turn.output_tokens) == (None, None)
        write_settled.assert_not_called()
        metrics_save.assert_not_called()

        answers["req-1"] = RequestCost.settled(Decimal("0.25"), USAGE)
        second = hydrate(conversation, stored_metrics(conversation))

        assert (turn.money_spent, turn.input_tokens) == (0.25, 1200)
        assert second.money_spent_pending is False
        write_settled.assert_called_once()

    def test_an_unavailable_ledger_shows_unavailable_and_stores_nothing(self, ledger, persistence):
        answers, _ = ledger
        answers["req-1"] = RequestCost.unavailable()
        turn = a_turn("req-1", date=saved_ago(hours=1))
        conversation = a_conversation(turn)
        write_settled, metrics_save = persistence

        metrics = hydrate(conversation, stored_metrics(conversation))

        assert metrics.money_spent_unavailable is True
        assert turn.input_tokens is None
        write_settled.assert_not_called()
        metrics_save.assert_not_called()

    def test_a_pending_ordinary_turn_with_measured_tokens_settles_money_only(self, ledger, persistence, copy_mark):
        answers, _ = ledger
        answers["req-1"] = RequestCost.settled(Decimal("0.5"), USAGE)
        turn = a_turn("req-1", input_tokens=7, output_tokens=3, date=saved_ago(seconds=5))
        conversation = a_conversation(turn)
        write_settled, _ = persistence

        hydrate(conversation, stored_metrics(conversation))

        assert (turn.money_spent, turn.money_spent_pending) == (0.5, False)
        assert (turn.input_tokens, turn.output_tokens) == (7, 3)
        assert turn.cache_read_input_tokens is None
        write_settled.assert_called_once_with("conv-1", {"req-1": 0.5}, {})
        copy_mark.assert_not_awaited()


MARGIN = timedelta(seconds=config.SPEND_LEDGER_TURN_SETTLE_MARGIN_S)
LAG = timedelta(seconds=config.SPEND_LEDGER_TURN_WATERMARK_LAG_S)
SAVED = datetime(2026, 1, 15, 9, 0, tzinfo=UTC)  # far older than the ingest allowance


def present(updated_at: datetime, watermark: datetime) -> MarkRead:
    return MarkRead(state="present", mark=CopyMark(updated_at=updated_at, watermark=watermark))


class TestATurnWithUnsetTokensIsFinalOnlyOnceTheCopyMarkPassesIt:
    def settles(self, ledger, persistence, copy_mark, mark, date=SAVED) -> bool:
        answers, cost_for_request = ledger
        answers["req-1"] = RequestCost.settled(Decimal("0.5"), USAGE)
        copy_mark.return_value = mark
        turn = a_turn("req-1", date=date)
        conversation = a_conversation(turn)
        write_settled, metrics_save = persistence

        hydrate(conversation, stored_metrics(conversation))

        if cost_for_request.await_count == 0:
            assert turn.money_spent_pending is True
            assert turn.input_tokens is None
            write_settled.assert_not_called()
            metrics_save.assert_not_called()
            return False
        assert (turn.money_spent, turn.money_spent_pending, turn.input_tokens) == (0.5, False, 1200)
        write_settled.assert_called_once_with("conv-1", {"req-1": 0.5}, {"req-1": USAGE})
        return True

    def test_a_mark_short_of_the_margin_holds_a_turn_far_older_than_the_allowance(self, ledger, persistence, copy_mark):
        stuck = present(updated_at=SAVED + MARGIN - timedelta(seconds=1), watermark=SAVED + MARGIN)

        assert self.settles(ledger, persistence, copy_mark, stuck) is False

    def test_a_mark_exactly_at_the_margin_with_the_watermark_exactly_at_the_lag_settles(
        self, ledger, persistence, copy_mark
    ):
        assert self.settles(ledger, persistence, copy_mark, present(SAVED + MARGIN, SAVED - LAG)) is True

    def test_a_watermark_behind_the_lag_holds_the_turn_though_updated_at_is_past_the_margin(
        self, ledger, persistence, copy_mark
    ):
        behind = present(SAVED + MARGIN + timedelta(hours=1), SAVED - LAG - timedelta(seconds=1))

        assert self.settles(ledger, persistence, copy_mark, behind) is False

    def test_on_a_quiet_deployment_a_watermark_within_the_lag_settles(self, ledger, persistence, copy_mark):
        quiet = present(SAVED + MARGIN + timedelta(seconds=30), SAVED - LAG / 2)

        assert self.settles(ledger, persistence, copy_mark, quiet) is True

    def test_a_failed_mark_read_never_settles_however_old_the_turn(self, ledger, persistence, copy_mark):
        assert self.settles(ledger, persistence, copy_mark, MarkRead(state="failed"), date=saved_ago(days=30)) is False

    def test_a_naive_date_is_read_as_the_equal_utc_instant(self, ledger, persistence, copy_mark):
        naive = SAVED.replace(tzinfo=None)

        assert self.settles(ledger, persistence, copy_mark, present(SAVED + MARGIN, SAVED - LAG), date=naive) is True

    def test_a_naive_date_is_held_like_the_equal_aware_one(self, ledger, persistence, copy_mark):
        naive = SAVED.replace(tzinfo=None)
        short = present(SAVED + MARGIN - timedelta(seconds=1), SAVED)

        assert self.settles(ledger, persistence, copy_mark, short, date=naive) is False

    def test_the_mark_is_read_once_for_all_pending_turns(self, ledger, persistence, copy_mark):
        answers, _ = ledger
        answers.update({"req-1": RequestCost.pending(), "req-2": RequestCost.pending()})
        copy_mark.return_value = present(SAVED + MARGIN, SAVED)
        conversation = a_conversation(a_turn("req-1", date=SAVED), a_turn("req-2", date=SAVED))

        hydrate(conversation, stored_metrics(conversation))

        copy_mark.assert_awaited_once()


class TestATurnNotYetFinalShowsProvisionalFiguresAndStoresNothing:
    """The ledger rows copied so far are shown on the response; no path writes them."""

    @pytest.fixture(autouse=True)
    def mark_absent(self, copy_mark):
        copy_mark.return_value = MarkRead(state="absent")

    def test_two_rows_show_the_sums_with_money_still_pending_and_nothing_is_stored(
        self, ledger, persistence, usage_so_far
    ):
        usage_so_far.side_effect = None
        usage_so_far.return_value = {"req-1": UsageSoFar.rows(Decimal("0.75"), USAGE)}
        turn = a_turn("req-1", money_spent=0.1, date=saved_ago(seconds=30))
        conversation = a_conversation(turn)
        write_settled, metrics_save = persistence

        metrics = hydrate(conversation, stored_metrics(conversation))

        assert (turn.money_spent, turn.money_spent_pending, turn.money_spent_unavailable) == (0.75, True, False)
        assert (turn.input_tokens, turn.output_tokens) == (1200, 340)
        assert (turn.cache_read_input_tokens, turn.cache_creation_input_tokens) == (800, None)
        assert metrics.total_money_spent == pytest.approx(0.75)
        assert (metrics.total_input_tokens, metrics.total_output_tokens) == (1200, 340)
        assert metrics.money_spent_pending is True
        write_settled.assert_not_called()
        metrics_save.assert_not_called()

    def test_no_rows_leaves_the_turn_as_stored(self, ledger, persistence):
        turn = a_turn("req-1", money_spent=0.1, date=saved_ago(seconds=30))
        conversation = a_conversation(turn)
        write_settled, metrics_save = persistence

        metrics = hydrate(conversation, stored_metrics(conversation))

        assert (turn.money_spent, turn.money_spent_pending, turn.money_spent_unavailable) == (0.1, True, False)
        assert (turn.input_tokens, turn.output_tokens) == (None, None)
        assert metrics.money_spent_pending is True
        write_settled.assert_not_called()
        metrics_save.assert_not_called()

    def test_an_unavailable_read_shows_unavailable_and_stores_nothing(self, ledger, persistence, usage_so_far):
        usage_so_far.side_effect = None
        usage_so_far.return_value = {"req-1": UsageSoFar.unavailable()}
        turn = a_turn("req-1", date=saved_ago(seconds=30))
        conversation = a_conversation(turn)
        write_settled, metrics_save = persistence

        metrics = hydrate(conversation, stored_metrics(conversation))

        assert (turn.money_spent_pending, turn.money_spent_unavailable) == (False, True)
        assert turn.input_tokens is None
        assert metrics.money_spent_unavailable is True
        assert metrics.money_spent_pending is False
        write_settled.assert_not_called()
        metrics_save.assert_not_called()

    def test_a_final_turn_is_saved_without_the_provisional_one_and_the_response_includes_it(
        self, ledger, persistence, usage_so_far
    ):
        answers, _ = ledger
        answers["req-1"] = RequestCost.settled(Decimal("0.5"), USAGE)
        usage_so_far.side_effect = None
        usage_so_far.return_value = {"req-2": UsageSoFar.rows(Decimal("0.25"), LedgerUsage(10, 5, None, None))}
        final, not_final = a_turn("req-1", date=saved_ago(hours=1)), a_turn("req-2", date=saved_ago(seconds=30))
        conversation = a_conversation(final, not_final)
        _, metrics_save = persistence
        saved = {}
        metrics = stored_metrics(conversation)
        metrics_save.side_effect = lambda *_, **__: saved.update(
            money=metrics.total_money_spent, tokens=(metrics.total_input_tokens, metrics.total_output_tokens)
        )

        returned = hydrate(conversation, metrics)

        assert saved["money"] == pytest.approx(0.5)
        assert saved["tokens"] == (1200, 340)
        assert returned.total_money_spent == pytest.approx(0.75)
        assert (returned.total_input_tokens, returned.total_output_tokens) == (1210, 345)

    def test_the_rows_are_read_once_for_all_not_final_turns(self, ledger, persistence, usage_so_far):
        conversation = a_conversation(
            a_turn("req-1", date=saved_ago(seconds=30)), a_turn("req-2", date=saved_ago(seconds=20))
        )

        hydrate(conversation, stored_metrics(conversation))

        usage_so_far.assert_awaited_once_with(["req-1", "req-2"])

    def test_without_a_not_final_turn_the_rows_are_not_read(self, ledger, persistence, usage_so_far):
        answers, _ = ledger
        answers["req-3"] = RequestCost.pending()
        measured = a_conversation(a_turn("req-3", input_tokens=7, output_tokens=3, date=saved_ago(seconds=5)))

        hydrate(measured, stored_metrics(measured))

        usage_so_far.assert_not_awaited()


class TestAStaleFeedRowIsLogged:
    @pytest.fixture
    def warnings(self):
        logger = MagicMock()
        with patch("codemie.service.conversation_service.logger", logger):
            yield logger.warning

    def test_a_mark_older_than_three_margins_logs_one_warning_without_user_data(
        self, ledger, persistence, copy_mark, warnings
    ):
        answers, _ = ledger
        answers["req-1"] = RequestCost.pending()
        stale_at = datetime.now(UTC) - 3 * MARGIN - timedelta(minutes=1)
        copy_mark.return_value = present(stale_at, stale_at)
        conversation = a_conversation(a_turn("req-1", date=saved_ago(hours=2)))

        hydrate(conversation, stored_metrics(conversation))

        warnings.assert_called_once()
        message = warnings.call_args.args[0]
        assert "feed" in message
        assert "stale" in message
        assert "conv-1" not in message
        assert "req-1" not in message

    def test_a_fresh_mark_logs_nothing(self, ledger, persistence, copy_mark, warnings):
        answers, _ = ledger
        answers["req-1"] = RequestCost.pending()
        now = datetime.now(UTC)
        copy_mark.return_value = present(now, now)
        conversation = a_conversation(a_turn("req-1", date=saved_ago(hours=2)))

        hydrate(conversation, stored_metrics(conversation))

        warnings.assert_not_called()


@compiles(JSONB, "sqlite")
@compiles(ARRAY, "sqlite")
def _as_json(_type, _compiler, **_kw):
    return "JSON"


@pytest.fixture
def stored():
    """A real `conversations` table on SQLite, reached through the service's own `get_session`."""
    engine = create_engine("sqlite:///:memory:")
    table = Conversation.__table__
    schema, table.schema = table.schema, None
    try:
        SQLModel.metadata.create_all(engine, tables=[table])
    finally:
        table.schema = schema

    @contextmanager
    def session():
        with Session(engine) as owned:
            yield owned

    def read() -> Conversation:
        with Session(engine) as owned:
            return owned.get(Conversation, "conv-1")

    with patch("codemie.service.conversation_service.get_session", session):
        yield engine, read


class TestTheSettledFigureIsWrittenOntoTheStoredHistory:
    LAST_USED = datetime(2026, 1, 2, 3, 4, 5)

    def store(self, engine, *turns):
        with Session(engine) as owned:
            owned.add(
                Conversation(id="conv-1", conversation_id="conv-1", history=list(turns), update_date=self.LAST_USED)
            )
            owned.commit()

    def test_a_metrics_read_that_settles_a_turn_persists_it_and_keeps_a_turn_saved_meanwhile(self, ledger, stored):
        answers, _ = ledger
        answers["req-1"] = RequestCost.settled(Decimal("0.5"))
        engine, read = stored
        self.store(engine, a_turn("req-1"), a_turn("req-2"))
        loaded_before_the_chat_saved_req_2 = a_conversation(a_turn("req-1"))

        with patch.object(ConversationMetrics, "save"):
            metrics = hydrate(loaded_before_the_chat_saved_req_2, stored_metrics(loaded_before_the_chat_saved_req_2))

        assert metrics.total_money_spent == pytest.approx(0.5)
        first, saved_meanwhile = read().history
        assert (first.money_spent, first.money_spent_pending) == (0.5, False)
        assert (saved_meanwhile.request_id, saved_meanwhile.money_spent_pending) == ("req-2", True)

    def test_a_turn_saved_after_the_conversation_was_loaded_is_kept(self, stored):
        engine, read = stored
        self.store(engine, a_turn("req-1"), a_turn("req-2"))

        ConversationService._write_settled_turns("conv-1", {"req-1": 0.5})

        first, saved_meanwhile = read().history
        assert (first.money_spent, first.money_spent_pending, first.money_spent_unavailable) == (0.5, False, False)
        assert (saved_meanwhile.request_id, saved_meanwhile.money_spent_pending) == ("req-2", True)

    def test_a_read_does_not_touch_update_date(self, stored):
        engine, read = stored
        self.store(engine, a_turn("req-1"))

        ConversationService._write_settled_turns("conv-1", {"req-1": 0.5})

        assert read().update_date == self.LAST_USED

    def test_a_turn_regenerating_since_the_read_is_left_to_its_upsert(self, stored):
        engine, read = stored
        regenerating = a_turn("req-1")
        regenerating.in_progress = True
        self.store(engine, regenerating)

        ConversationService._write_settled_turns("conv-1", {"req-1": 0.5})

        assert read().history[0].money_spent_pending is True

    def test_usage_is_written_only_onto_a_stored_turn_whose_tokens_are_unset(self, stored):
        engine, read = stored
        self.store(engine, a_turn("req-1"), a_turn("req-2", input_tokens=7, output_tokens=3))

        ConversationService._write_settled_turns(
            "conv-1", {"req-1": 0.5, "req-2": 0.5}, {"req-1": USAGE, "req-2": USAGE}
        )

        unset, measured = read().history
        assert (unset.input_tokens, unset.output_tokens) == (1200, 340)
        assert (unset.cache_read_input_tokens, unset.cache_creation_input_tokens) == (800, None)
        assert (measured.input_tokens, measured.output_tokens, measured.cache_read_input_tokens) == (7, 3, None)
        assert measured.money_spent_pending is False

    def test_a_deleted_conversation_is_not_recreated(self, stored):
        _, read = stored

        ConversationService._write_settled_turns("conv-1", {"req-1": 0.5})

        assert read() is None


def a_reference_turn(request_id) -> GeneratedMessage:
    """A CodeMinion turn's Assistant entry as the materializer expands it: pending, tokens unset."""
    return a_turn(request_id).model_copy(update={"history_ref": HistoryRef(kind="codeminion", ref="s-1:0")})


class TestAReferenceTurnSettlesIntoTheMetricsRowOnly:
    """Reference entries persist reference fields only, so their settled money lives in the metrics row."""

    def test_reading_a_settled_reference_turn_twice_writes_no_history(self, ledger, persistence):
        answers, _ = ledger
        answers["turn-1"] = RequestCost.settled(Decimal("0.5"))
        write_settled, metrics_save = persistence
        metrics = stored_metrics(a_conversation(a_reference_turn("turn-1")))

        first = hydrate(a_conversation(a_reference_turn("turn-1")), metrics)
        second = hydrate(a_conversation(a_reference_turn("turn-1")), first)

        write_settled.assert_not_called()
        metrics_save.assert_called_once()
        assert (second.total_money_spent, second.money_spent_pending) == (pytest.approx(0.5), False)

    def test_only_the_assistant_turn_without_a_reference_is_written_back(self, ledger, persistence):
        answers, _ = ledger
        answers["turn-1"] = RequestCost.settled(Decimal("0.5"))
        answers["req-2"] = RequestCost.settled(Decimal("0.25"))
        write_settled, _ = persistence
        conversation = a_conversation(a_reference_turn("turn-1"), a_turn("req-2"))

        metrics = hydrate(conversation, stored_metrics(conversation))

        write_settled.assert_called_once_with("conv-1", {"req-2": pytest.approx(0.25)}, {})
        assert metrics.total_money_spent == pytest.approx(0.75)
