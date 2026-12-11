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

"""``turns``: the one turn of a conversation in its four columns, claimed, cleared and stopped by targeted UPDATEs
(sqlite). The stop's NOTIFY is PostgreSQL-only (``test_turns_pg.py``)."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from sqlalchemy import event, text

from codemie.clients.postgres import PostgresClient
from codemie.rest_api.models.conversation import TURN_COLUMNS as MODEL_TURN_COLUMNS
from codemie.rest_api.models.conversation import Conversation
from codemie.service.conversation import turns
from codemie.service.conversation.turns import OwnedTurn, TurnRow, TurnRunning, TurnState
from codemie.service.feed_wake import conversation_key, turn_stop_key
from tests.codemie.sqlite_harness import constrained_sqlite_engine


@pytest.fixture
def engine(monkeypatch):
    engine = constrained_sqlite_engine()
    Conversation.__table__.create(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO conversations (id, conversation_id) VALUES ('c-1', 'c-1'), ('c-2', 'c-2'), ('c-3', 'c-3')"
        )
    monkeypatch.setattr(PostgresClient, "get_engine", lambda: engine)
    yield engine
    engine.dispose()


@pytest.fixture(autouse=True)
def registry(monkeypatch):
    """A clean liveness registry and turn registry per test."""
    monkeypatch.setattr(turns, "_LIVENESS", {})
    monkeypatch.setattr(turns, "_TURNS", {})


@pytest.fixture
def marks():
    """The wake keys each write marks (``feed_wake.mark``), in order."""
    marked: list[str] = []
    with patch("codemie.service.conversation.turns.mark", lambda _db, key: marked.append(key)):
        yield marked


def _columns(engine, conversation_id: str) -> tuple:
    with engine.begin() as connection:
        return tuple(
            connection.execute(
                text(f"SELECT {', '.join(MODEL_TURN_COLUMNS)} FROM conversations WHERE id = :c"),
                {"c": conversation_id},
            ).one()
        )


def _set(engine, conversation_id: str, turn_id: str, source: str, owner: int | None, stop: bool = False) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE conversations SET active_turn_id = :t, active_turn_source = :s, active_turn_owner = :o,"
                " turn_stop_requested = :stop WHERE id = :c"
            ),
            {"t": turn_id, "s": source, "o": owner, "stop": stop, "c": conversation_id},
        )


def test_turn_columns_are_the_models():
    assert turns.TURN_COLUMNS == MODEL_TURN_COLUMNS


def test_claim_on_a_free_row_sets_the_columns_and_fills_owned_here(engine, marks):
    turns.claim("c-1", "r-1", "assistant", 42)

    assert _columns(engine, "c-1") == ("r-1", "assistant", 42, 0)
    assert turns.owned_here() == {"r-1": "c-1"}
    assert marks == [conversation_key("c-1")]
    assert _columns(engine, "c-2") == (None, None, None, 0)


def test_claim_resets_a_stale_stop_flag(engine, marks):
    with engine.begin() as connection:
        connection.execute(text("UPDATE conversations SET turn_stop_requested = 1 WHERE id = 'c-1'"))

    turns.claim("c-1", "r-1", "assistant", None)

    assert _columns(engine, "c-1") == ("r-1", "assistant", None, 0)


def test_a_second_claim_raises_turn_running(engine, marks):
    turns.claim("c-1", "r-1", "assistant", 42)

    with pytest.raises(TurnRunning):
        turns.claim("c-1", "r-2", "assistant", 43)

    assert _columns(engine, "c-1") == ("r-1", "assistant", 42, 0)
    assert turns.owned_here() == {"r-1": "c-1"}
    assert marks == [conversation_key("c-1")]


def test_claim_over_a_dead_turn_clears_it_by_its_id_and_retries_once(engine, marks):
    _set(engine, "c-1", "r-dead", "assistant", 7)
    seen: list[TurnRow] = []
    turns.register_liveness("assistant", lambda row: seen.append(row) or False)

    turns.claim("c-1", "r-1", "assistant", 42)

    assert [row.turn_id for row in seen] == ["r-dead"]
    assert _columns(engine, "c-1") == ("r-1", "assistant", 42, 0)
    assert turns.owned_here() == {"r-1": "c-1"}
    assert marks == [conversation_key("c-1"), turn_stop_key("c-1"), conversation_key("c-1")]


def test_claim_retries_only_once(engine, marks):
    """A dead turn replaced by another between the clear and the retry: the start reports a running turn."""
    _set(engine, "c-1", "r-dead", "assistant", 7)

    def dead_then_someone_else_claims(_row):
        _set(engine, "c-1", "r-other", "assistant", 8)
        return False

    turns.register_liveness("assistant", dead_then_someone_else_claims)

    with pytest.raises(TurnRunning):
        turns.claim("c-1", "r-1", "assistant", 42)

    assert _columns(engine, "c-1")[0] == "r-other"
    assert turns.owned_here() == {}


def test_claim_over_a_live_turn_raises_without_clearing(engine, marks):
    _set(engine, "c-1", "r-live", "assistant", 7)
    turns.register_liveness("assistant", lambda _row: True)

    with pytest.raises(TurnRunning):
        turns.claim("c-1", "r-1", "assistant", 42)

    assert _columns(engine, "c-1") == ("r-live", "assistant", 7, 0)
    assert marks == []


def test_claim_on_an_unknown_conversation_raises_lookup_error(engine, marks):
    with pytest.raises(LookupError):
        turns.claim("c-missing", "r-1", "assistant", 42)

    assert turns.owned_here() == {}


def test_clear_only_clears_the_matching_row_and_empties_owned_here(engine, marks):
    turns.claim("c-1", "r-1", "assistant", 42)
    turns.claim("c-2", "r-2", "assistant", 42)
    marks.clear()

    assert turns.clear("c-1", "r-other") is False
    assert _columns(engine, "c-1") == ("r-1", "assistant", 42, 0)
    assert marks == []

    assert turns.clear("c-1", "r-1") is True
    assert _columns(engine, "c-1") == (None, None, None, 0)
    assert _columns(engine, "c-2") == ("r-2", "assistant", 42, 0)
    assert turns.owned_here() == {"r-2": "c-2"}
    assert marks == [conversation_key("c-1")]


def test_clear_resets_the_stop_flag(engine, marks):
    _set(engine, "c-1", "r-1", "assistant", 42, stop=True)

    assert turns.clear("c-1", "r-1") is True
    assert _columns(engine, "c-1") == (None, None, None, 0)


def test_clear_of_a_turn_already_gone_still_forgets_it_here(engine, marks):
    turns.claim("c-1", "r-1", "assistant", 42)
    _set(engine, "c-1", "r-other", "assistant", 8)

    assert turns.clear("c-1", "r-1") is False
    assert turns.owned_here() == {}


def test_a_clear_that_fails_keeps_the_turn_owned_here(engine):
    """CR-007: the row still holds the turn with this pod as its owner, so this pod keeps it for its next settle."""
    turns.claim("c-1", "r-1", "assistant", 42)

    def fail(_db, _key):
        raise RuntimeError("database down")

    with patch("codemie.service.conversation.turns.mark", fail), pytest.raises(RuntimeError):
        turns.clear("c-1", "r-1")

    assert _columns(engine, "c-1") == ("r-1", "assistant", 42, 0)
    assert turns.owned_here() == {"r-1": "c-1"}


def test_owned_here_is_a_copy(engine, marks):
    turns.claim("c-1", "r-1", "assistant", 42)

    turns.owned_here().clear()

    assert turns.owned_here() == {"r-1": "c-1"}


def test_request_stop_sets_the_flag_and_marks_both_keys(engine, marks):
    turns.claim("c-1", "r-1", "assistant", 42)
    marks.clear()

    row = turns.request_stop("c-1")

    assert row == TurnRow("c-1", "r-1", "assistant", 42, True)
    assert _columns(engine, "c-1") == ("r-1", "assistant", 42, 1)
    assert set(marks) == {conversation_key("c-1"), turn_stop_key("c-1")}


def test_request_stop_on_an_idle_row_writes_nothing(engine, marks):
    row = turns.request_stop("c-1")

    assert row == TurnRow("c-1", None, None, None, False)
    assert _columns(engine, "c-1") == (None, None, None, 0)
    assert marks == []


def test_request_stop_of_one_source_leaves_another_sources_turn_unchanged(engine, marks):
    """Binding fix 7: the real UPDATE filters by ``active_turn_source``; another source's turn is never flagged."""
    turns.claim("c-1", "r-1", "minion", 42)
    marks.clear()

    row = turns.request_stop("c-1", "assistant")

    assert row == TurnRow("c-1", "r-1", "minion", 42, False)
    assert _columns(engine, "c-1") == ("r-1", "minion", 42, 0)
    assert marks == []


def test_read_returns_the_row(engine):
    _set(engine, "c-1", "r-1", "assistant", 42, stop=True)

    assert turns.read("c-1") == TurnRow("c-1", "r-1", "assistant", 42, True)
    assert turns.read("c-2") == TurnRow("c-2", None, None, None, False)


def test_read_of_an_unknown_conversation_is_idle(engine):
    assert turns.read("c-missing") == TurnRow("c-missing", None, None, None, False)


def test_alive_is_false_for_an_idle_row_without_asking_a_check():
    called: list[TurnRow] = []
    turns.register_liveness("assistant", lambda row: called.append(row) or True)

    assert turns.alive(TurnRow("c-1", None, "assistant", 42, False)) is False
    assert called == []


def test_alive_dispatches_by_source():
    turns.register_liveness("assistant", lambda _row: False)
    turns.register_liveness("minion", lambda _row: True)

    assert turns.alive(TurnRow("c-1", "r-1", "assistant", 42, False)) is False
    assert turns.alive(TurnRow("c-1", "r-1", "minion", 42, False)) is True


def test_alive_reaches_the_check_whatever_the_owner():
    seen: list[int | None] = []
    turns.register_liveness("assistant", lambda row: seen.append(row.owner) or False)

    turns.alive(TurnRow("c-1", "r-1", "assistant", None, False))
    turns.alive(TurnRow("c-1", "r-1", "assistant", 42, False))

    assert seen == [None, 42]


def test_alive_of_an_unregistered_source_is_alive():
    assert turns.alive(TurnRow("c-1", "r-1", "unknown", None, False)) is True


def test_claim_records_the_turn_held_before_its_update_and_running_once_it_commits(engine, marks):
    """The registry knows the turn before the row does, so this process never judges its own claim dead."""
    seen: list[OwnedTurn | None] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _before(_conn, _cursor, statement, *_args):
        if statement.lstrip().upper().startswith("UPDATE"):
            seen.append(turns.owned("r-1"))

    turns.claim("c-1", "r-1", "assistant", 42)

    assert seen == [OwnedTurn("c-1", "assistant", TurnState.HELD)]
    assert turns.owned("r-1") == OwnedTurn("c-1", "assistant", TurnState.RUNNING)


def test_a_held_claim_stays_held_until_its_sender_releases_it(engine, marks):
    turns.claim("c-1", "r-1", "assistant", 42, hold=True)

    assert turns.owned("r-1") == OwnedTurn("c-1", "assistant", TurnState.HELD)
    turns.release("r-1")
    assert turns.owned("r-1") == OwnedTurn("c-1", "assistant", TurnState.RUNNING)


def test_a_claim_that_claims_nothing_drops_its_entry(engine, marks):
    turns.claim("c-1", "r-1", "assistant", 42)

    with pytest.raises(TurnRunning):
        turns.claim("c-1", "r-2", "assistant", 43, hold=True)
    with pytest.raises(LookupError):
        turns.claim("c-missing", "r-3", "assistant", 43)

    assert turns.owned("r-2") is None and turns.owned("r-3") is None


def test_a_claim_whose_commit_raises_drops_its_entry(engine):
    def fail(_db, _key):
        raise RuntimeError("database down")

    with patch("codemie.service.conversation.turns.mark", fail), pytest.raises(RuntimeError):
        turns.claim("c-1", "r-1", "assistant", 42)

    assert turns.owned("r-1") is None
    assert _columns(engine, "c-1") == (None, None, None, 0)


def test_end_marks_the_turn_ended_and_drops_it_once_the_clear_commits(engine, marks):
    turns.claim("c-1", "r-1", "assistant", 42)

    assert turns.end("c-1", "r-1") is True

    assert turns.owned("r-1") is None
    assert _columns(engine, "c-1") == (None, None, None, 0)


def test_an_end_whose_clear_fails_keeps_the_turn_ended(engine):
    turns.claim("c-1", "r-1", "assistant", 42)

    def fail(_db, _key):
        raise RuntimeError("database down")

    with patch("codemie.service.conversation.turns.mark", fail), pytest.raises(RuntimeError):
        turns.end("c-1", "r-1")

    assert turns.owned("r-1") == OwnedTurn("c-1", "assistant", TurnState.ENDED)
    assert turns.owned_here() == {"r-1": "c-1"}


def test_owned_here_filters_by_source(engine, marks):
    turns.claim("c-1", "r-1", "assistant", 42)
    turns.claim("c-2", "r-2", "minion", 42)

    assert turns.owned_here() == {"r-1": "c-1", "r-2": "c-2"}
    assert turns.owned_here(source="assistant") == {"r-1": "c-1"}
    assert turns.owned_here(source="minion") == {"r-2": "c-2"}


def test_only_a_notifying_clear_marks_the_turn_stop_key(engine, marks):
    """A takeover wakes this pod's own stop waiters as a stop does; the end of a turn wakes only the conversation."""
    turns.claim("c-1", "r-1", "assistant", 42)
    turns.claim("c-2", "r-2", "assistant", 42)
    marks.clear()

    assert turns.clear("c-1", "r-1", notify=True) is True
    assert turns.end("c-2", "r-2") is True
    assert marks == [conversation_key("c-1"), turn_stop_key("c-1"), conversation_key("c-2")]


def test_fence_marks_every_owned_turn_of_its_source_fenced_and_returns_them(engine, marks):
    """A listener connection loss: held, running and ended turns of the source are all fenced, with no database
    statement; another source's turns are left as they are."""
    turns.claim("c-1", "r-1", "assistant", 42, hold=True)
    turns.claim("c-2", "r-2", "assistant", 42)
    turns.claim("c-3", "r-3", "minion", 42)
    statements: list[str] = []
    event.listen(engine, "before_cursor_execute", lambda *args: statements.append(args[2]))

    fenced = turns.fence("assistant")

    assert fenced == {"r-1": "c-1", "r-2": "c-2"}
    assert statements == []
    assert turns.owned("r-1") == OwnedTurn("c-1", "assistant", TurnState.HELD, fenced=True)
    assert turns.owned("r-2") == OwnedTurn("c-2", "assistant", TurnState.RUNNING, fenced=True)
    assert turns.owned("r-3") == OwnedTurn("c-3", "minion", TurnState.RUNNING)


def test_a_fenced_held_turn_stays_fenced_once_released(engine, marks):
    turns.claim("c-1", "r-1", "assistant", 42, hold=True)
    turns.fence("assistant")

    turns.release("r-1")

    assert turns.owned("r-1") == OwnedTurn("c-1", "assistant", TurnState.RUNNING, fenced=True)


def test_claim_row_only_sets_the_columns_and_records_no_owned_turn(engine, marks):
    turns.claim_row_only("c-1", "conv-id", "codeminion")

    assert _columns(engine, "c-1") == ("conv-id", "codeminion", None, 0)
    assert turns.owned_here() == {}
    assert marks == [conversation_key("c-1")]


def test_claim_row_only_with_the_same_id_again_is_a_no_op(engine, marks):
    turns.claim_row_only("c-1", "conv-id", "codeminion")

    turns.claim_row_only("c-1", "conv-id", "codeminion")

    assert _columns(engine, "c-1") == ("conv-id", "codeminion", None, 0)
    assert marks == [conversation_key("c-1")]


def test_claim_row_only_takes_over_a_holder_whose_liveness_is_dead(engine, marks):
    _set(engine, "c-1", "r-dead", "assistant", 7)
    turns.register_liveness("assistant", lambda _row: False)

    turns.claim_row_only("c-1", "conv-id", "codeminion")

    assert _columns(engine, "c-1") == ("conv-id", "codeminion", None, 0)
    assert turns.owned_here() == {}
    assert marks == [conversation_key("c-1"), turn_stop_key("c-1"), conversation_key("c-1")]


def test_claim_row_only_over_a_live_holder_raises_turn_running(engine, marks):
    _set(engine, "c-1", "r-live", "assistant", 7)

    with pytest.raises(TurnRunning):
        turns.claim_row_only("c-1", "conv-id", "codeminion")

    assert _columns(engine, "c-1") == ("r-live", "assistant", 7, 0)
