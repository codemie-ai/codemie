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

"""The CodeMinions outbox repository against a real (sqlite) database."""

from __future__ import annotations

import pytest
from sqlmodel import Session, SQLModel

from codemie.repository import codeminions_outbox_repository as outbox
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
    OutboxState,
    utcnow,
)
from tests.codemie.sqlite_harness import constrained_sqlite_engine
from tests.codemie.service.codeminions._support.admission import no_admit

TABLES = [CodeMinionsSession.__table__, CodeMinionsSessionSnapshot.__table__, CodeMinionsOutboxMessage.__table__]


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def db(engine):
    with Session(engine) as session:
        yield session


@pytest.fixture
def sid(engine):
    return (
        CodeMinionsSessionRepository(engine=engine, admit=no_admit)
        .insert_session(user_id="u1", task="t", configuration={})
        .id
    )


def _add(db, sid, message_id, kind="session.message"):
    assert outbox.insert_message(db, sid, message_id, kind, {"k": message_id}) is True
    db.commit()


def _states(db, sid):
    return {r.message_id: r.state for r in outbox.pending_in_order(db, sid, states=list(OutboxState))}


def test_insert_message_is_idempotent_on_session_and_message_id(db, sid):
    _add(db, sid, "m1")
    assert outbox.insert_message(db, sid, "m1", "session.other", {"x": 1}) is False
    db.commit()
    rows = outbox.pending_in_order(db, sid)
    assert [(r.message_id, r.kind, r.payload) for r in rows] == [("m1", "session.message", {"k": "m1"})]
    assert rows[0].state == OutboxState.PENDING and rows[0].attempts == 0


def test_pending_in_order_follows_insertion_and_skips_other_states(db, sid):
    for mid in ("a", "b", "c"):
        _add(db, sid, mid)
    first = outbox.pending_in_order(db, sid)[0]
    outbox.set_state(db, first, OutboxState.ACCEPTED)
    db.commit()
    assert [r.message_id for r in outbox.pending_in_order(db, sid)] == ["b", "c"]
    assert outbox.pending_for(db, sid) == 2


def test_set_state_counts_an_answered_attempt(db, sid):
    _add(db, sid, "a")
    _add(db, sid, "b")
    a, b = outbox.pending_in_order(db, sid)
    assert outbox.set_state(db, a.ordinal, OutboxState.ACCEPTED) is True
    assert outbox.set_state(db, b, OutboxState.LOST) is True
    db.commit()
    db.expire_all()
    rows = {r.message_id: r for r in outbox.pending_in_order(db, sid, states=list(OutboxState))}
    assert (rows["a"].state, rows["a"].attempts) == ("accepted", 1)
    assert (rows["b"].state, rows["b"].attempts) == ("lost", 0)


def test_set_state_moves_only_a_row_in_the_expected_state(db, sid):
    _add(db, sid, "a")
    (a,) = outbox.pending_in_order(db, sid)
    assert outbox.set_state(db, a, OutboxState.ACCEPTED) is True
    db.commit()

    # a late answer of a second sender expects the row pending: an accepted row is left alone
    assert outbox.set_state(db, a, OutboxState.REFUSED) is False
    outbox.requeue_after(db, sid, 0, 0)  # the host lost it: back to pending
    assert outbox.set_state(db, a, OutboxState.REFUSED) is True
    assert outbox.set_state(db, a, OutboxState.LOST, expected=OutboxState.REFUSED) is True
    db.commit()
    db.expire_all()
    assert _states(db, sid) == {"a": "lost"}


def test_cover_accepted_covers_only_accepted_rows_up_to_the_ordinal(db, sid):
    for mid in ("a", "b", "c", "d"):
        _add(db, sid, mid)
    a, b, c, d = outbox.pending_in_order(db, sid)
    for row in (a, b, d):
        outbox.set_state(db, row, OutboxState.ACCEPTED)
    db.commit()
    assert outbox.cover_accepted(db, sid, c.ordinal, 2, 17) == 2
    db.commit()
    assert _states(db, sid) == {"a": "covered", "b": "covered", "c": "pending", "d": "accepted"}
    covered = outbox.pending_in_order(db, sid, states=[OutboxState.COVERED])
    assert {(r.covered_generation, r.covered_seq) for r in covered} == {(2, 17)}


def test_requeue_after_returns_rows_after_the_checkpoint_to_pending(db, sid):
    for mid, kind in (
        ("old", "session.message"),
        ("acc", "session.message"),
        ("late", "session.message"),
        ("ans", "session.answer"),
        ("ref", "session.message"),
    ):
        _add(db, sid, mid, kind)
    old, acc, late, ans, ref = outbox.pending_in_order(db, sid)
    for row in (old, acc, late, ans):
        outbox.set_state(db, row, OutboxState.ACCEPTED)
    outbox.set_state(db, ref, OutboxState.REFUSED)
    db.commit()
    outbox.cover_accepted(db, sid, old.ordinal, 1, 5)  # covered by a checkpoint at or below the restored one
    outbox.cover_accepted(db, sid, late.ordinal, 1, 9)  # covered by a checkpoint above it: lost with the host
    db.commit()
    # acc was covered by (1, 9) as well; ans stays accepted
    assert outbox.requeue_after(db, sid, 1, 5) == (2, 1)
    db.commit()
    db.expire_all()
    assert _states(db, sid) == {"old": "covered", "acc": "pending", "late": "pending", "ans": "lost", "ref": "refused"}
    requeued = outbox.pending_in_order(db, sid)
    assert [r.message_id for r in requeued] == ["acc", "late"]
    assert all(r.covered_generation is None and r.covered_seq is None for r in requeued)


def test_requeue_after_loses_a_control_row_that_is_not_the_live_step(db, sid):
    """Stand fix 4: a ``session.stop``/``session.checkpoint`` of an earlier incarnation (not the session's live step)
    is never requeued into the next one; the live step's own control row is."""
    for mid, kind in (("old-stop", "session.stop"), ("live", "session.checkpoint"), ("msg", "session.message")):
        _add(db, sid, mid, kind)
    for row in outbox.pending_in_order(db, sid):
        outbox.set_state(db, row, OutboxState.ACCEPTED)
    session = db.get(CodeMinionsSession, sid)
    session.step_message_id, session.step_kind = "live", "session.checkpoint"
    session.snapshot_step, session.step_since = "host", utcnow()
    db.add(session)
    db.commit()

    assert outbox.requeue_after(db, sid, 0, 0) == (2, 1)
    db.commit()
    db.expire_all()
    assert _states(db, sid) == {"old-stop": "lost", "live": "pending", "msg": "pending"}


def test_requeue_after_compares_generation_before_seq(db, sid):
    _add(db, sid, "g1")
    _add(db, sid, "g2")
    g1, g2 = outbox.pending_in_order(db, sid)
    for row in (g1, g2):
        outbox.set_state(db, row, OutboxState.ACCEPTED)
    db.commit()
    outbox.cover_accepted(db, sid, g1.ordinal, 1, 99)
    outbox.cover_accepted(db, sid, g2.ordinal, 2, 3)
    db.commit()
    assert outbox.requeue_after(db, sid, 1, 99) == (1, 0)
    db.commit()
    assert [r.message_id for r in outbox.pending_in_order(db, sid)] == ["g2"]


def test_lose_accepted_turns_only_accepted_rows_lost(db, sid):
    for mid in ("pend", "acc", "cov", "ref"):
        _add(db, sid, mid)
    _, acc, cov, ref = outbox.pending_in_order(db, sid)
    outbox.set_state(db, cov, OutboxState.ACCEPTED)
    outbox.cover_accepted(db, sid, cov.ordinal, 1, 1)
    outbox.set_state(db, acc, OutboxState.ACCEPTED)
    outbox.set_state(db, ref, OutboxState.REFUSED)
    db.commit()

    assert outbox.lose_accepted(db, sid) == 1
    db.commit()
    db.expire_all()
    assert _states(db, sid) == {"pend": "pending", "acc": "lost", "cov": "covered", "ref": "refused"}
