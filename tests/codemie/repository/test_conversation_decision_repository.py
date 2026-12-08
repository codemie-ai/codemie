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

"""The one decisions store against a real (sqlite) database: request, decide under the group, consume and release,
settle and cancel a group, cancel a session's pending rows, and the open set."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, SQLModel

from codemie.repository.conversation_decision_repository import ConversationDecisionRepository, is_open
from codemie.rest_api.models.conversation_decision import (
    ConversationDecision,
    DecisionSource,
    DecisionState,
    utcnow,
)
from tests.codemie.decision_rows import DECISION_TABLES
from tests.codemie.decision_clock import SKEWS, real_utcnow, skew_pod_clock
from tests.codemie.sqlite_harness import constrained_sqlite_engine

CONVERSATION = "c-1"


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=DECISION_TABLES)
    with engine.begin() as connection:
        connection.exec_driver_sql(f"INSERT INTO conversations (id) VALUES ('{CONVERSATION}'), ('c-2')")
    yield engine
    engine.dispose()


@pytest.fixture
def repo(engine):
    return ConversationDecisionRepository(engine=engine)


def _call(key: str, group: str = "g-1", conversation: str = CONVERSATION, **fields) -> ConversationDecision:
    return ConversationDecision(
        conversation_id=conversation,
        group_id=group,
        source=DecisionSource.ASSISTANT,
        action="write_file",
        subject={"path": key},
        subject_key=key,
        **fields,
    )


def _set(engine, decision_id: str, **values) -> None:
    with Session(engine) as db:
        db.exec(update(ConversationDecision).where(ConversationDecision.id == decision_id).values(**values))
        db.commit()


def test_request_inserts_pending_rows_and_runs_the_hook_in_the_transaction(repo):
    seen = []

    rows = repo.request([_call("t1"), _call("t2")], before_commit=lambda db, rows: seen.extend(r.id for r in rows))

    assert [row.state for row in rows] == [DecisionState.PENDING, DecisionState.PENDING]
    assert seen == [row.id for row in rows]
    assert [row.id for row in repo.group("g-1")] == [row.id for row in rows]


def test_a_second_pending_row_of_the_same_subject_loses_the_index_and_writes_nothing(repo):
    repo.request([_call("t1")])

    assert repo.request([_call("t2", group="g-2"), _call("t1", group="g-2")]) is None
    assert repo.group("g-2") == []


def test_an_error_raised_by_the_hook_rolls_the_rows_back_and_is_raised_as_itself(repo):
    def conflict(db, rows):
        raise IntegrityError("INSERT INTO events", {}, RuntimeError("event ordinal taken"))

    with pytest.raises(IntegrityError):
        repo.request([_call("t1")], before_commit=conflict)
    assert repo.group("g-1") == []


def test_decide_records_and_reports_the_group_complete_only_on_its_last_row(repo):
    first, last = repo.request([_call("t1"), _call("t2")])
    completed = []

    one = repo.decide(first.id, DecisionState.APPROVED, "u", on_group_complete=lambda db, g: completed.append(1))
    two = repo.decide(last.id, DecisionState.DENIED, "u", on_group_complete=lambda db, g: [r.id for r in g])

    assert (one.status, one.group_complete, one.extra) == ("recorded", False, None)
    assert (two.status, two.group_complete) == ("recorded", True)
    assert sorted(two.extra) == sorted([first.id, last.id])
    assert completed == []
    assert (two.row.state, two.row.decided_by) == (DecisionState.DENIED, "u")
    assert two.row.decided_at is not None


def test_a_repeat_is_repeated_a_flip_is_a_conflict_and_an_unknown_id_is_not_found(repo):
    [row] = repo.request([_call("t1")])
    repo.decide(row.id, DecisionState.APPROVED, "u")

    repeated = repo.decide(row.id, DecisionState.APPROVED, "u")
    flipped = repo.decide(row.id, DecisionState.DENIED, "u")

    assert (repeated.status, repeated.group_complete) == ("repeated", True)
    assert flipped.status == "conflict"
    assert repo.decide("missing", DecisionState.APPROVED, "u").status == "not_found"
    assert repo.get(row.id).state == DecisionState.APPROVED


def test_a_session_guard_of_another_session_is_not_found(repo):
    [row] = repo.request([_call("t1")])
    assert repo.decide(row.id, DecisionState.APPROVED, "u", session_id="s-other").status == "not_found"


def test_an_approval_gets_its_expiry_from_the_lifetime_and_a_denial_none(repo):
    approved, denied = repo.request([_call("t1"), _call("t2")])

    repo.decide(approved.id, DecisionState.APPROVED, "u", lifetime=lambda row: timedelta(minutes=5))
    repo.decide(denied.id, DecisionState.DENIED, "u", lifetime=lambda row: timedelta(minutes=5))

    row = repo.get(approved.id)
    assert row.expires_at == row.decided_at + timedelta(minutes=5)
    assert repo.get(denied.id).expires_at is None


def test_a_raising_completion_rolls_the_decision_back(repo):
    [row] = repo.request([_call("t1")])

    def refuse(db, group):
        raise RuntimeError("session ended")

    with pytest.raises(RuntimeError):
        repo.decide(row.id, DecisionState.APPROVED, "u", on_group_complete=refuse)
    assert repo.get(row.id).state == DecisionState.PENDING


def test_decide_refuses_a_state_that_is_not_a_decision(repo):
    [row] = repo.request([_call("t1")])
    with pytest.raises(ValueError):
        repo.decide(row.id, DecisionState.CONSUMED, "u")


def test_consume_uses_an_approved_row_once_and_release_gives_it_back(repo):
    [row] = repo.request([_call("t1")])
    repo.decide(row.id, DecisionState.APPROVED, "u")

    assert repo.consume(row.id, "req-1") is True
    assert repo.consume(row.id, "req-2") is False
    used = repo.get(row.id)
    assert (used.state, used.consumed_by) == (DecisionState.CONSUMED, "req-1")
    assert repo.release(row.id, "req-2") is False
    assert repo.release(row.id, "req-1") is True
    back = repo.get(row.id)
    assert (back.state, back.consumed_at, back.consumed_by) == (DecisionState.APPROVED, None, None)


def test_consume_refuses_a_pending_denied_or_lapsed_row(engine, repo):
    pending, denied, lapsed = repo.request([_call("t1"), _call("t2"), _call("t3")])
    repo.decide(denied.id, DecisionState.DENIED, "u")
    repo.decide(lapsed.id, DecisionState.APPROVED, "u")
    _set(engine, lapsed.id, expires_at=utcnow() - timedelta(hours=1))

    assert [repo.consume(row.id, "req") for row in (pending, denied, lapsed)] == [False, False, False]


def test_consume_group_settles_the_pending_rows_and_marks_every_row_used(engine, repo):
    allowed, denied, open_ = repo.request([_call("t1"), _call("t2"), _call("t3")])
    repo.decide(allowed.id, DecisionState.APPROVED, "u")
    repo.decide(denied.id, DecisionState.DENIED, "u")

    with Session(engine) as db:
        rows = repo.consume_group(db, "g-1", "resume", {"t3": DecisionState.APPROVED}, decided_by="resume")
        ids = {row.subject_key: row.id for row in rows}
        db.commit()

    by_key = {key: repo.get(row_id) for key, row_id in ids.items()}
    assert by_key["t1"].state == DecisionState.CONSUMED
    assert by_key["t2"].state == DecisionState.DENIED
    assert (by_key["t3"].state, by_key["t3"].decided_by) == (DecisionState.CONSUMED, "resume")
    assert all(row.consumed_by == "resume" and row.consumed_at is not None for row in by_key.values())


def test_consume_group_cancels_a_decided_row_the_resume_disagrees_with(engine, repo):
    """AC20: a public resume supersedes a recorded decision it disagrees with; an agreeing one is used as usual."""
    approved_kept, approved_flipped, denied_kept, denied_flipped = repo.request(
        [_call("t1"), _call("t2"), _call("t3"), _call("t4")]
    )
    for row, state in (
        (approved_kept, DecisionState.APPROVED),
        (approved_flipped, DecisionState.APPROVED),
        (denied_kept, DecisionState.DENIED),
        (denied_flipped, DecisionState.DENIED),
    ):
        repo.decide(row.id, state, "u")
    settle = {
        "t1": DecisionState.APPROVED,
        "t2": DecisionState.DENIED,
        "t3": DecisionState.DENIED,
        "t4": DecisionState.APPROVED,
    }

    with Session(engine) as db:
        repo.consume_group(db, "g-1", "resume", settle, decided_by="resume")
        db.commit()

    assert repo.get(approved_kept.id).state == DecisionState.CONSUMED
    assert repo.get(denied_kept.id).state == DecisionState.DENIED
    assert repo.get(denied_kept.id).consumed_at is not None
    for row in (approved_flipped, denied_flipped):
        stored = repo.get(row.id)
        assert (stored.state, stored.decided_by, stored.consumed_at) == (DecisionState.CANCELLED, "u", None)


def test_cancel_group_closes_every_unused_row_and_keeps_who_decided(engine, repo):
    pending, decided = repo.request([_call("t1"), _call("t2")])
    repo.decide(decided.id, DecisionState.DENIED, "u")

    with Session(engine) as db:
        assert repo.cancel_group(db, "g-1", "pause-cancelled") == 2
        db.commit()

    assert (repo.get(pending.id).state, repo.get(pending.id).decided_by) == (DecisionState.CANCELLED, "pause-cancelled")
    assert (repo.get(decided.id).state, repo.get(decided.id).decided_by) == (DecisionState.CANCELLED, "u")


def test_open_for_is_the_pending_and_the_usable_approved_rows_of_the_conversation(engine, repo):
    pending, approved, lapsed, denied, used = repo.request([_call(f"t{i}") for i in range(5)])
    repo.request([_call("x", group="g-2", conversation="c-2")])
    for row in (approved, lapsed, used):
        repo.decide(row.id, DecisionState.APPROVED, "u")
    repo.decide(denied.id, DecisionState.DENIED, "u")
    _set(engine, lapsed.id, expires_at=utcnow() - timedelta(hours=1))
    repo.consume(used.id, "req")

    assert [row.id for row in repo.open_for(CONVERSATION).rows] == [pending.id, approved.id]
    assert set(repo.by_ids([pending.id, denied.id, "missing"], CONVERSATION).rows) == {pending.id, denied.id}
    assert repo.by_ids([pending.id], "c-2").rows == {}
    assert repo.by_ids([]).rows == {}


def test_off_postgresql_open_for_keeps_assistant_rows_without_a_pause_and_reports_nothing(repo):
    # The pause check reads the pause table, which only PostgreSQL has: elsewhere the read is unchanged.
    [row] = repo.request([_call("t1", group="g-without-pause")])

    read = repo.open_for(CONVERSATION)

    assert [found.id for found in read.rows] == [row.id]
    assert read.extra is None


@pytest.mark.parametrize("skew", SKEWS)
def test_the_open_set_and_consume_judge_expiry_on_the_database_clock(engine, repo, monkeypatch, skew):
    ahead, past = repo.request([_call("t1"), _call("t2")])
    for row in (ahead, past):
        repo.decide(row.id, DecisionState.APPROVED, "u")
    _set(engine, ahead.id, expires_at=real_utcnow() + timedelta(hours=1))
    _set(engine, past.id, expires_at=real_utcnow() - timedelta(hours=1))
    skew_pod_clock(monkeypatch, skew)

    read = repo.open_for(CONVERSATION)
    found = repo.by_ids([ahead.id, past.id])

    assert [row.id for row in read.rows] == [ahead.id]
    assert is_open(read.rows[0], read.db_now) is True
    assert abs((read.db_now - real_utcnow()).total_seconds()) < 5
    assert is_open(found.rows[past.id], found.db_now) is False
    assert repo.consume(past.id, "req") is False
    assert repo.consume(ahead.id, "req") is True


@pytest.mark.parametrize("skew", SKEWS)
def test_decide_stamps_the_database_time_and_reports_it(repo, monkeypatch, skew):
    first, second = repo.request([_call("t1"), _call("t2")])
    skew_pod_clock(monkeypatch, skew)

    decided = repo.decide(first.id, DecisionState.APPROVED, "u", lifetime=lambda row: timedelta(minutes=5))
    repeated = repo.decide(first.id, DecisionState.APPROVED, "u")
    conflict = repo.decide(first.id, DecisionState.DENIED, "u")

    assert decided.row.decided_at == decided.db_now
    assert abs((decided.db_now - real_utcnow()).total_seconds()) < 5
    assert decided.row.expires_at == decided.row.decided_at + timedelta(minutes=5)
    assert repeated.db_now is not None and conflict.db_now is not None
    assert repo.decide(second.id, DecisionState.DENIED, "u").row.expires_at is None
