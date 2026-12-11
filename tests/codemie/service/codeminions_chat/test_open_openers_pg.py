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

"""The one pairing rule of CodeMinion turns (``open_openers``) on a real PostgreSQL: which openers (a user message, a
decided approval) are still open after the stored turn ends and recovery points, and where each closed.

Needs an isolated PostgreSQL database (``HOSTED_TEST_DATABASE_URL``).
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, delete, event, select, text
from sqlalchemy.dialects import postgresql
from sqlmodel import Session

from codemie.repository import codeminions_outbox_repository as outbox_repo
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.configs import logger
from codemie.repository import codeminions_turn_boundaries as boundaries
from codemie.repository.codeminions_turn_boundaries import (
    ENTRY_OPENING_KINDS,
    PAIRED_INPUT_KINDS,
    CloseReason,
    open_openers,
    read_pairing,
)
from codemie.rest_api.models.codeminions import (
    SESSION_EVENT_UNIQUE_NAME,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    OutboxState,
)
from codemie.service.codeminions.channel.outbox import AGENT_KIND, agent_message_id, approval_message_id
from codemie.service.codeminions.event_kinds import APPROVAL_DECIDED, USER_ANSWER, USER_MESSAGE
from codemie.service.codeminions.sessions.events import record_user_input_in
from codemie.service.codeminions_chat.codeminion_turn_materializer import MARKER_KINDS, entry_extents
from tests.codemie.repository.test_codeminions_event_scan import TABLES as EVENT_TABLES
from tests.codemie.service.codeminions_chat.store_support import json_serializer

pytestmark = pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)

_TIME = "2026-12-08T00:00:00Z"
_SAMPLE = Path(__file__).parents[2] / "clients" / "codeminions_contract" / "samples" / "agent_turn_end.json"


@pytest.fixture
def engine():
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"], json_serializer=json_serializer)
    with engine.begin() as conn:  # the lock keeps parallel workers from racing on a fresh database
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('open_openers_pg'))"))
        for table in [*EVENT_TABLES, CodeMinionsOutboxMessage.__table__]:
            table.create(conn, checkfirst=True)
    yield engine
    engine.dispose()


class _Store:
    """One session's stored events: backend rows at generation 0, host rows per generation with their own seqs."""

    def __init__(self, engine, session_id: str) -> None:
        self.engine = engine
        self.id = session_id
        self.events = CodeMinionsEventRepository(engine=engine)
        self.generation = 0
        self.seq = 0
        self.restart()

    def restart(self, then: Callable[[Session], None] | None = None) -> None:
        """Open the next host generation (a host restart after the first); ``then`` runs in its transaction."""
        assert self.events.open_generation(self.id, self.generation, f"st-{self.generation + 1}", 0, then=then) is True
        self.generation += 1
        self.seq = 0

    def host(self, kind: str, payload: dict[str, Any] | None = None, source: str = "agent") -> int:
        self.seq += 1
        event = {"seq": self.seq, "time": _TIME, "kind": kind, "source": source, "payload": payload or {}}
        self.events.store_events(self.id, self.generation, [event])
        return self._newest()

    def backend(self, kind: str, payload: dict[str, Any] | None = None, source: str = "user") -> int:
        with Session(self.engine) as db:
            row = self.events.insert_gateway_event_in(db, self.id, kind, payload or {}, _TIME, source=source)
            db.commit()
        return row.ordinal

    def message(self, text_: str = "go") -> tuple[int, str]:
        """A user message recorded the way the user API records one: its outbox row and its event together."""
        with Session(self.engine) as db:
            record_user_input_in(db, _Host(), self.id, (USER_MESSAGE, {"text": text_}), ("session.message", {}))
            db.commit()
        ordinal = self._newest()
        return ordinal, self._payload(ordinal)["message_id"]

    def answer(self) -> tuple[int, str]:
        with Session(self.engine) as db:
            payload = {"question_id": f"q-{uuid.uuid4()}", "answer": "yes"}
            record_user_input_in(db, _Host(), self.id, (USER_ANSWER, payload), ("session.answer", payload))
            db.commit()
        ordinal = self._newest()
        return ordinal, self._payload(ordinal)["message_id"]

    def first_message(self, text_: str = "fix the bug") -> int:
        """The session's first message, stored the way a start stores it: a ``user.message`` naming no outbox row."""
        return self.backend(USER_MESSAGE, {"text": text_})

    def outbox(self, message_id: str, kind: str) -> None:
        with Session(self.engine) as db:
            assert outbox_repo.insert_message(db, self.id, message_id, kind, {})
            db.commit()

    def decide(self, approval_id: str) -> int:
        """An approval decided the way the approval service records one: its note's outbox row and its event."""
        self.outbox(approval_message_id(approval_id), "session.approval")
        return self.backend(APPROVAL_DECIDED, {"approval_id": approval_id, "decision": "approved"}, source="gateway")

    def turn_end(self, input_message_id: str | None = None, reason: str = "end_turn") -> int:
        """A host turn end; ``input_message_id`` None is an old host's, which names no input."""
        payload: dict[str, Any] = {"stopReason": reason}
        if input_message_id is not None:
            payload["input_message_id"] = input_message_id
        return self.host("agent.turn_end", payload)

    def lose(self, message_id: str) -> None:
        self._set(message_id, OutboxState.LOST)

    def accept(self, message_id: str) -> None:
        self._set(message_id, OutboxState.ACCEPTED)

    def refuse(self, message_id: str) -> None:
        self._set(message_id, OutboxState.REFUSED)

    def cover(self, message_id: str, generation: int, seq: int) -> None:
        """The row accepted, then covered by the checkpoint at (``generation``, ``seq``)."""
        ordinal = self._set(message_id, OutboxState.ACCEPTED)
        with Session(self.engine) as db:
            assert outbox_repo.cover_accepted(db, self.id, ordinal, generation, seq) >= 1
            db.commit()

    def _set(self, message_id: str, state: OutboxState) -> int:
        with Session(self.engine) as db:
            row = db.exec(
                select(CodeMinionsOutboxMessage).where(
                    CodeMinionsOutboxMessage.session_id == self.id, CodeMinionsOutboxMessage.message_id == message_id
                )
            ).scalar_one()
            assert outbox_repo.set_state(db, row, state)
            db.commit()
            return row.ordinal

    def open(self) -> list[tuple[int, str]]:
        with Session(self.engine) as db:
            return [(opener.ordinal, opener.kind) for opener in open_openers(db, self.id)]

    def _newest(self) -> int:
        return max(row.ordinal for row in self.events.page_after(self.id, 0, 10_000))

    def _payload(self, ordinal: int) -> dict[str, Any]:
        with Session(self.engine) as db:
            return db.exec(
                select(CodeMinionsSessionEvent.payload).where(
                    CodeMinionsSessionEvent.session_id == self.id, CodeMinionsSessionEvent.ordinal == ordinal
                )
            ).scalar_one()


class _Host:
    """The host channel's ``enqueue_in``: writes the outbox row and returns its message id."""

    def enqueue_in(self, db: Session, session_id: str, kind: str, payload: dict[str, Any], /) -> str:
        message_id = str(uuid.uuid4())
        outbox_repo.insert_message(db, str(session_id), message_id, kind, payload)
        return message_id


@pytest.fixture
def store(engine) -> Iterator[_Store]:
    sessions = CodeMinionsSessionRepository(engine=engine)
    session = sessions.insert_session(
        user_id="u-1", task="fix the bug", configuration={}, assistant_id="a-1", conversation_id=f"c-{uuid.uuid4()}"
    )
    yield _Store(engine, session.id)
    with Session(engine) as db:
        db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id == session.id))
        db.commit()


@pytest.fixture
def codemie_log(caplog):
    """caplog wired to the project logger, which does not propagate to root; a probe line proves it captures."""
    caplog.handler.setLevel(logging.DEBUG)
    logger.addHandler(caplog.handler)
    level = logger.level
    logger.setLevel(logging.DEBUG)
    logger.debug("codemie-log-probe")
    assert "codemie-log-probe" in caplog.text
    yield caplog
    logger.setLevel(level)
    logger.removeHandler(caplog.handler)


def test_the_kind_sets():
    assert ENTRY_OPENING_KINDS == (USER_MESSAGE, USER_ANSWER)
    assert PAIRED_INPUT_KINDS == (USER_MESSAGE, APPROVAL_DECIDED)
    assert not hasattr(boundaries, "TURN_OPENING_KINDS")


def test_a_recorded_input_names_its_outbox_message(store):
    ordinal, message_id = store.message()

    with Session(store.engine) as db:
        kinds = (
            db.exec(
                select(CodeMinionsOutboxMessage.kind).where(
                    CodeMinionsOutboxMessage.session_id == store.id, CodeMinionsOutboxMessage.message_id == message_id
                )
            )
            .scalars()
            .all()
        )
    assert kinds == ["session.message"]
    assert store.open() == [(ordinal, USER_MESSAGE)]


def test_an_answer_opens_no_turn_and_the_turn_end_naming_the_message_closes_it(store):
    _, message_id = store.message()
    store.host("agent.question", {"question_id": "q-1"})
    store.answer()

    end = store.turn_end(message_id)

    assert store.open() == []
    with Session(store.engine) as db:
        [closed] = read_pairing(db, store.id).closed
    assert (closed.opener.message_id, closed.ordinal, closed.reason) == (message_id, end, CloseReason.TURN_END)


def test_message_refused_naming_the_approval_note_closes_the_decided_approval(store):
    _, message_id = store.message()
    store.turn_end(message_id)
    store.decide("ap-1")

    error = {"code": "message.invalid", "message": "no", "retryable": False}
    store.host("message.refused", {"message_id": approval_message_id("ap-1"), "error": error}, source="host")

    assert store.open() == []


def test_a_lost_approval_note_closes_the_decided_approval_at_the_restart(store):
    store.host("agent.update", {})
    decided = store.decide("ap-1")
    store.lose(approval_message_id("ap-1"))

    assert store.open() == [(decided, APPROVAL_DECIDED)]  # the old host may still run the note
    store.restart()
    restart = store.host("agent.update", {})

    assert store.open() == []
    with Session(store.engine) as db:
        [closed] = read_pairing(db, store.id).closed
    assert (closed.ordinal, closed.reason) == (restart, CloseReason.LOST)


def test_an_old_host_turn_end_closes_the_oldest_opener_and_warns_once_at_ingest(store, codemie_log):
    first, _ = store.message("a")
    second, _ = store.message("b")

    end = store.turn_end()

    warnings = [r for r in codemie_log.records if r.levelno == logging.WARNING and "input_message_id" in r.message]
    assert len(warnings) == 1
    assert store.id in warnings[0].message and f"ordinal {end}" in warnings[0].message
    assert store.open() == [(second, USER_MESSAGE)]
    store.open()
    warnings = [r for r in codemie_log.records if r.levelno == logging.WARNING and "input_message_id" in r.message]
    assert len(warnings) == 1  # the fold logs nothing
    with Session(store.engine) as db:
        [closed] = read_pairing(db, store.id).closed
    assert (closed.opener.ordinal, closed.ordinal, closed.reason) == (first, end, CloseReason.FIFO)


def test_the_turn_end_naming_a_later_binding_session_agent_closes_the_first_message(store):
    first = store.first_message()
    store.outbox(agent_message_id("binding-setup"), AGENT_KIND)
    later, later_id = store.message("more")
    store.backend("session.status", {"status": "falling_asleep"}, source="platform")  # a phase switch snapshot
    store.restart()  # the wake onto the work binding
    store.outbox(agent_message_id("binding-work"), AGENT_KIND)

    assert store.open() == [(first, USER_MESSAGE), (later, USER_MESSAGE)]
    store.turn_end(agent_message_id("binding-work"))
    assert store.open() == [(later, USER_MESSAGE)]
    store.turn_end(later_id)
    assert store.open() == []


def test_falling_asleep_closes_nothing_and_a_requeued_input_stays_open_until_named(store):
    first, first_id = store.message("a")
    second, second_id = store.message("b")

    store.backend("session.status", {"status": "falling_asleep"}, source="platform")
    assert store.open() == [(first, USER_MESSAGE), (second, USER_MESSAGE)]

    store.restart()  # the wake re-delivers the requeued inputs
    store.turn_end(first_id)
    assert store.open() == [(second, USER_MESSAGE)]
    store.turn_end(second_id)
    assert store.open() == []


def test_a_turn_end_naming_no_open_opener_closes_nothing_and_is_logged(store, codemie_log):
    ordinal, message_id = store.message()

    end = store.turn_end("not-an-input")

    assert store.open() == [(ordinal, USER_MESSAGE)]
    with Session(store.engine) as db:
        assert read_pairing(db, store.id).unmatched == (end,)
    assert any(store.id in r.message and f"ordinal {end}" in r.message for r in codemie_log.records)
    store.turn_end(message_id)
    store.turn_end(message_id)  # already closed: names no open opener
    assert store.open() == []


def test_the_recorded_runtime_turn_end_pairs_with_the_first_message(store):
    sample = json.loads(_SAMPLE.read_text())
    store.first_message()
    store.outbox(sample["input_message_id"], AGENT_KIND)

    store.host("agent.turn_end", sample)

    assert store.open() == []


def test_markers_carry_the_pairing_ids(store):
    _, message_id = store.message()
    store.turn_end(message_id)
    store.decide("ap-1")

    markers = store.events.markers([store.id], ["user.message", "agent.turn_end", APPROVAL_DECIDED])

    assert [(m.kind, m.message_id, m.input_message_id, m.approval_id) for m in markers] == [
        (USER_MESSAGE, message_id, None, None),
        ("agent.turn_end", None, message_id, None),
        (APPROVAL_DECIDED, None, None, "ap-1"),
    ]


def test_message_refused_closes_the_input_its_message_id_names(store):
    first, first_id = store.message("a")
    second, refused_id = store.message("b")
    third, third_id = store.message("c")

    error = {"code": "message.invalid", "message": "no", "retryable": False}
    store.host("message.refused", {"message_id": refused_id, "error": error}, source="host")

    assert store.open() == [(first, USER_MESSAGE), (third, USER_MESSAGE)]
    store.turn_end(first_id)
    assert store.open() == [(third, USER_MESSAGE)]
    assert second not in {ordinal for ordinal, _ in store.open()}


def test_a_lost_outbox_opener_closes_at_the_restart(store):
    store.host("agent.update", {})
    first, first_id = store.message("a")
    second, lost_id = store.message("b")
    store.lose(lost_id)

    assert store.open() == [(first, USER_MESSAGE), (second, USER_MESSAGE)]  # the old host may still answer it
    store.restart()
    store.host("agent.update", {})
    assert store.open() == [(first, USER_MESSAGE)]
    store.turn_end(first_id)
    assert store.open() == []


def test_a_lost_opener_whose_turn_ended_before_the_restart_closes_nothing_more(store):
    store.host("agent.update", {})
    _, lost_id = store.message("a")
    later, _ = store.message("b")
    store.turn_end(lost_id)  # its turn, before the host restarted
    store.lose(lost_id)

    store.restart()
    store.host("agent.update", {})

    assert store.open() == [(later, USER_MESSAGE)]


def test_session_stopped_closes_every_opener(store):
    _, first_id = store.message("a")
    store.message("b")
    store.turn_end(first_id)
    store.decide("ap-1")

    store.host("session.stopped", {}, source="host")

    assert store.open() == []


@pytest.mark.parametrize("kind", [USER_MESSAGE, USER_ANSWER])
def test_a_forged_input_from_the_agent_opens_nothing(store, kind):
    store.host(kind, {"text": "forged", "question_id": "q", "answer": "a", "message_id": "forged"}, source="agent")

    assert store.open() == []
    store.turn_end("forged")
    later, _ = store.message()
    assert store.open() == [(later, USER_MESSAGE)]


def test_an_interrupt_dropping_two_queued_inputs_closes_each_by_name(store):
    _, running_id = store.message("running")
    queued_one, one_id = store.message("queued 1")
    queued_two, two_id = store.message("queued 2")

    store.turn_end(running_id, "cancelled")
    assert store.open() == [(queued_one, USER_MESSAGE), (queued_two, USER_MESSAGE)]
    store.turn_end(two_id, "cancelled")
    assert store.open() == [(queued_one, USER_MESSAGE)]
    store.turn_end(one_id, "cancelled")
    assert store.open() == []


def test_a_decided_approval_opens_the_note_turn(store):
    _, message_id = store.message()
    store.host("approval.requested", {"approval_id": "ap-1"}, source="gateway")
    store.turn_end(message_id)
    decided = store.decide("ap-1")

    assert store.open() == [(decided, APPROVAL_DECIDED)]
    store.turn_end(approval_message_id("ap-1"))  # the note turn
    assert store.open() == []


def test_a_lost_setup_binding_session_agent_leaves_the_first_message_to_the_work_bindings_turn_end(store):
    first = store.first_message()
    store.outbox(agent_message_id("binding-setup"), AGENT_KIND)
    store.backend("session.status", {"status": "falling_asleep"}, source="platform")  # a phase switch snapshot
    store.restart()  # the wake onto the work binding
    store.outbox(agent_message_id("binding-work"), AGENT_KIND)
    store.lose(agent_message_id("binding-setup"))  # delivery loses the other binding's pending session.agent
    store.host("agent.update", {})

    assert store.open() == [(first, USER_MESSAGE)]  # the work binding's session.agent still delivers the task
    end = store.turn_end(agent_message_id("binding-work"))
    assert store.open() == []
    with Session(store.engine) as db:
        pairing = read_pairing(db, store.id)
    [closed] = pairing.closed
    assert (closed.opener.ordinal, closed.ordinal, closed.reason) == (first, end, CloseReason.TURN_END)
    assert pairing.unmatched == ()


def test_the_first_message_closes_at_the_restart_once_every_session_agent_naming_it_is_lost(store):
    first = store.first_message()
    store.outbox(agent_message_id("binding-setup"), AGENT_KIND)
    store.lose(agent_message_id("binding-setup"))

    assert store.open() == [(first, USER_MESSAGE)]  # the old host may still run the task
    store.restart()
    restart = store.host("agent.update", {})

    assert store.open() == []
    with Session(store.engine) as db:
        [closed] = read_pairing(db, store.id).closed
    assert (closed.ordinal, closed.reason) == (restart, CloseReason.LOST)


def test_reclaim_lost_accepted_input_is_not_open(store):
    """AC12: a suspend forced while an input runs leaves its row ``accepted``; the reclaim with no restored position
    turns it ``lost`` (``lose_accepted``), so it closes at the new host's first event."""
    store.host("agent.update", {})
    ordinal, message_id = store.message()
    with Session(store.engine) as db:
        row = db.exec(
            select(CodeMinionsOutboxMessage).where(
                CodeMinionsOutboxMessage.session_id == store.id, CodeMinionsOutboxMessage.message_id == message_id
            )
        ).scalar_one()
        assert outbox_repo.set_state(db, row, OutboxState.ACCEPTED)
        assert outbox_repo.lose_accepted(db, store.id) == 1
        db.commit()

    store.restart()
    restart = store.host("agent.update", {})

    with Session(store.engine) as db:
        pairing = read_pairing(db, store.id)
    assert pairing.open == ()
    [closed] = pairing.closed
    assert (closed.opener.ordinal, closed.ordinal, closed.reason) == (ordinal, restart, CloseReason.LOST)


def _reasons(store: _Store) -> dict[int, tuple[int, CloseReason]]:
    with Session(store.engine) as db:
        return {item.opener.ordinal: (item.ordinal, item.reason) for item in read_pairing(db, store.id).closed}


def test_a_question_covered_by_the_sleep_checkpoint_closes_at_the_wake(store):
    """AC2: the sleep's checkpoint covers the input's row; the wake restarts from that checkpoint
    (``requeue_after`` inside ``open_generation``, as ``_open_sync`` does), which does not send it again."""
    store.host("agent.update", {})
    question, message_id = store.message("what is it?")
    store.cover(message_id, 1, 2)

    store.restart(then=lambda db: outbox_repo.requeue_after(db, store.id, 1, 2))
    first = store.host("agent.update", {})

    assert store.open() == []
    assert _reasons(store) == {question: (first, CloseReason.LOST)}


def test_a_turn_end_naming_a_later_input_supersedes_the_earlier_one_and_logs_it_once(store, codemie_log):
    """AC3."""
    earlier, earlier_id = store.message("a")
    later, later_id = store.message("b")
    store.accept(earlier_id)
    store.accept(later_id)
    end = store.turn_end(later_id)

    def supersede_lines() -> list[str]:
        return [r.message for r in codemie_log.records if "superseded" in r.message and earlier_id in r.message]

    assert _reasons(store) == {earlier: (end, CloseReason.SUPERSEDED), later: (end, CloseReason.TURN_END)}
    [line] = supersede_lines()
    assert store.id in line and later_id in line and f"ordinal {end}" in line

    _, next_id = store.message("c")
    store.accept(next_id)
    store.turn_end(next_id)
    assert store.open() == []
    assert len(supersede_lines()) == 1


def test_supersede_follows_the_delivery_order_of_a_deferred_approval_notice(store):
    """AC4: the approval was decided before the message, but its notice row is written after the message's row."""
    decided = store.backend(APPROVAL_DECIDED, {"approval_id": "ap-1", "decision": "approved"}, source="gateway")
    _, message_id = store.message("later")
    store.outbox(approval_message_id("ap-1"), "session.approval")
    store.accept(message_id)
    store.accept(approval_message_id("ap-1"))

    store.turn_end(message_id)

    assert store.open() == [(decided, APPROVAL_DECIDED)]
    store.turn_end(approval_message_id("ap-1"))
    assert store.open() == []


def test_a_covered_row_with_no_later_restart_keeps_its_input_open(store):
    """AC5."""
    store.host("agent.update", {})
    ordinal, message_id = store.message()
    store.cover(message_id, 1, 2)

    assert store.open() == [(ordinal, USER_MESSAGE)]


def test_a_requeued_row_keeps_its_input_open_across_the_restart(store):
    """AC5: a checkpoint after the restored one covered it, so the restart sends it again."""
    store.host("agent.update", {})
    ordinal, message_id = store.message()
    store.cover(message_id, 1, 3)

    store.restart(then=lambda db: outbox_repo.requeue_after(db, store.id, 1, 1))
    store.host("agent.update", {})

    assert store.open() == [(ordinal, USER_MESSAGE)]


def test_an_accepted_row_of_the_current_generation_keeps_its_input_open(store):
    """AC5."""
    store.host("agent.update", {})
    ordinal, message_id = store.message()
    store.accept(message_id)

    assert store.open() == [(ordinal, USER_MESSAGE)]


def test_a_decided_approval_with_no_notice_row_stays_open_across_a_restart(store):
    """AC5: no outbox row names it yet, so nothing says the restart did not send it."""
    store.host("agent.update", {})
    decided = store.backend(APPROVAL_DECIDED, {"approval_id": "ap-1", "decision": "approved"}, source="gateway")

    store.restart()
    store.host("agent.update", {})

    assert store.open() == [(decided, APPROVAL_DECIDED)]


def test_an_input_refused_at_delivery_is_not_open(store):
    """AC13: a refusal at delivery writes no event; the input closes at once, with no restart."""
    ordinal, message_id = store.message()
    store.refuse(message_id)

    assert store.open() == []
    assert _reasons(store) == {ordinal: (ordinal, CloseReason.REFUSED)}


def _count_statements(store: _Store) -> int:
    statements: list[str] = []

    def count(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(store.engine, "before_cursor_execute", count)
    try:
        with Session(store.engine) as db:
            read_pairing(db, store.id)
    finally:
        event.remove(store.engine, "before_cursor_execute", count)
    return len(statements)


@pytest.mark.parametrize("generations", [1, 50])
@pytest.mark.parametrize("openers", [1, 5])
def test_the_restart_read_does_not_grow_with_the_openers_or_the_generations(store, openers, generations):
    """EPMCDME-17754 AC5: two reads and one statement for every generation's first host event, at most 3."""
    store.host("agent.update", {})
    for _ in range(openers):
        _, message_id = store.message()
        store.cover(message_id, 1, 2)
    for _ in range(generations):
        store.restart()
        store.host("agent.update", {})

    assert store.open() == []
    assert _count_statements(store) <= 3


def test_no_restart_seek_runs_without_a_candidate(store):
    """AC7."""
    store.host("agent.update", {})
    for _ in range(3):
        store.message()
    store.restart()
    store.host("agent.update", {})

    assert _count_statements(store) == 2


def test_the_first_host_event_read_seeks_each_generation_on_the_position_index(store):
    """EPMCDME-17754 AC5: 10^5 host events in 101 generations; the one read of every generation's first host event
    loops over the generations and seeks each on the unique position index, about one row per loop."""
    table = CodeMinionsSessionEvent.__table__.name
    with Session(store.engine) as db:
        db.execute(
            text(
                f"INSERT INTO {table} (id, session_id, origin, generation, seq, ordinal, time, kind, source, payload, "
                "stored_at) SELECT 'bulk-' || g, :sid, 'host', 1 + g / 1000, g, 1000 + g, :time, 'agent.update', "
                "'agent', '{}'::jsonb, now() FROM generate_series(1, 100000) AS g"
            ),
            {"sid": store.id, "time": _TIME},
        )
        db.commit()
    with store.engine.connect() as conn:
        conn.execution_options(isolation_level="AUTOCOMMIT").execute(text(f"ANALYZE {table}"))
    seek = boundaries.first_host_ordinals_seek(store.id, 0).compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )

    with Session(store.engine) as db:
        plan = "\n".join(row[0] for row in db.execute(text(f"EXPLAIN (ANALYZE, BUFFERS) {seek}")))
        found = db.execute(text(str(seek))).all()

    assert "Nested Loop" in plan
    assert "Function Scan on generate_series" in plan
    seeks = [line for line in plan.splitlines() if SESSION_EVENT_UNIQUE_NAME in line and "Index" in line]
    assert seeks, plan
    assert any("rows=1 loops=" in line for line in seeks), plan
    assert f"Seq Scan on {table}" not in plan
    assert len(found) == 101  # generations 1..101, one row each


def test_a_pending_row_is_not_delivered_so_it_is_not_superseded(store):
    """A row not sent yet (``pending``) gives its input no delivery ordinal: the outbox sends in ordinal order, so a
    later input's end says nothing about an input the host has not received."""
    earlier, _ = store.message("a")
    _, later_id = store.message("b")
    store.accept(later_id)

    store.turn_end(later_id)

    assert store.open() == [(earlier, USER_MESSAGE)]


def test_a_forced_reclaim_after_the_first_messages_turn_end_keeps_it_closed_by_that_turn_end(store):
    """CR-003: the first message precedes every host event, so the generation current at it is the first host
    generation; its row, still ``accepted`` at its turn end, turns ``lost`` at a reclaim with no restored position,
    which must not move its close ahead of its own turn end to generation 1's first host event."""
    first = store.first_message()
    store.outbox(agent_message_id("binding-setup"), AGENT_KIND)
    store.accept(agent_message_id("binding-setup"))
    end = store.turn_end(agent_message_id("binding-setup"))

    store.restart(then=lambda db: outbox_repo.lose_accepted(db, store.id))
    store.host("agent.update", {})

    with Session(store.engine) as db:
        pairing = read_pairing(db, store.id)
    assert pairing.unmatched == ()
    assert _reasons(store) == {first: (end, CloseReason.TURN_END)}


def test_an_input_waits_for_the_restart_after_its_latest_row(store):
    """CR-004 (a): a lost setup-binding row and a work-binding row covered in generation 2: the generation-2 restart
    does not close it (the work host holds it), the generation-3 restart does."""
    first = store.first_message()
    store.outbox(agent_message_id("binding-setup"), AGENT_KIND)
    store.lose(agent_message_id("binding-setup"))
    store.restart()  # generation 2: the work binding
    store.outbox(agent_message_id("binding-work"), AGENT_KIND)
    store.host("agent.update", {})
    store.cover(agent_message_id("binding-work"), 2, 1)

    assert store.open() == [(first, USER_MESSAGE)]
    store.restart(then=lambda db: outbox_repo.requeue_after(db, store.id, 2, 1))  # generation 3
    restart = store.host("agent.update", {})

    assert store.open() == []
    assert _reasons(store) == {first: (restart, CloseReason.LOST)}


def test_a_lost_input_of_a_later_generation_closes_at_the_next_restart_only(store):
    """CR-004 (b): an input lost in generation 2 closes at generation 3's first host event, not 4's nor 2's."""
    store.host("agent.update", {})
    store.restart()  # generation 2
    store.host("agent.update", {})
    ordinal, message_id = store.message()
    store.lose(message_id)
    store.restart()  # generation 3
    third = store.host("agent.update", {})
    store.restart()  # generation 4
    store.host("agent.update", {})

    assert _reasons(store) == {ordinal: (third, CloseReason.LOST)}


def test_an_input_with_a_refused_a_lost_and_a_covered_row_closes_at_the_restart_after_the_cover(store):
    """CR-004 (c): the refused row adds no wait and does not make it refused; the covered row keeps it open until the
    restart after its covering generation."""
    first = store.first_message()
    for binding in ("b-refused", "b-lost", "b-covered"):
        store.outbox(agent_message_id(binding), AGENT_KIND)
    store.host("agent.update", {})
    store.refuse(agent_message_id("b-refused"))
    store.lose(agent_message_id("b-lost"))
    store.cover(agent_message_id("b-covered"), 1, 1)

    assert store.open() == [(first, USER_MESSAGE)]
    store.restart(then=lambda db: outbox_repo.requeue_after(db, store.id, 1, 1))
    restart = store.host("agent.update", {})

    assert _reasons(store) == {first: (restart, CloseReason.LOST)}


def test_an_old_host_turn_end_after_a_supersede_closes_the_oldest_still_open_input(store):
    """CR-004 (d): the superseded input is closed already, so a FIFO turn end takes the next open one."""
    earlier, earlier_id = store.message("a")
    later, later_id = store.message("b")
    third, third_id = store.message("c")
    for message_id in (earlier_id, later_id, third_id):
        store.accept(message_id)
    end = store.turn_end(later_id)

    fifo = store.turn_end()

    assert store.open() == []
    assert _reasons(store) == {
        earlier: (end, CloseReason.SUPERSEDED),
        later: (end, CloseReason.TURN_END),
        third: (fifo, CloseReason.FIFO),
    }


# --- EPMCDME-17754 AR-2: restart candidates closed in place by their own id are not read again ----------------------


def _settled_generations(store: _Store, generations: int) -> None:
    """``generations`` host generations, each with an input its own turn end closed and the sleep's checkpoint then
    covered, the wake restoring that checkpoint; ends on the next generation's first host event."""
    for _ in range(generations):
        store.host("agent.update", {})
        _, message_id = store.message()
        store.turn_end(message_id)
        generation, seq = store.generation, store.seq
        store.cover(message_id, generation, seq)
        store.restart(then=lambda db, g=generation, s=seq: outbox_repo.requeue_after(db, store.id, g, s))
    store.host("agent.update", {})


@pytest.mark.parametrize("generations", [1, 50])
def test_settled_covered_history_reads_in_two_statements_however_many_generations(store, generations):
    """AC4: every covered input closed by its own turn end in its own generation is no restart candidate."""
    _settled_generations(store, generations)

    assert store.open() == []
    assert all(reason == CloseReason.TURN_END for _, reason in _reasons(store).values())
    assert _count_statements(store) == 2


def _covered_then_woken(store: _Store) -> tuple[int, str, int]:
    """A, covered by the sleep's checkpoint and never ended, then the wake; returns A, its id and the wake's first
    host event."""
    store.host("agent.update", {})
    a, a_id = store.message("a")
    store.cover(a_id, 1, store.seq)
    seq = store.seq
    store.restart(then=lambda db: outbox_repo.requeue_after(db, store.id, 1, seq))
    first = store.host("agent.update", {})
    return a, a_id, first


def test_a_covered_input_closes_at_the_wake_and_the_next_input_at_its_own_turn_end(store):
    """AC7: covered A, sleep, wake, B accepted, B's turn end: A closes LOST at the wake whether read before or after
    B's turn end, B closes TURN_END, and B's entry holds B's events."""
    a, _, first = _covered_then_woken(store)
    b, b_id = store.message("b")
    store.accept(b_id)

    assert _reasons(store) == {a: (first, CloseReason.LOST)}
    assert store.open() == [(b, USER_MESSAGE)]
    reply = store.host("agent.update", {})
    end = store.turn_end(b_id)

    assert _reasons(store) == {a: (first, CloseReason.LOST), b: (end, CloseReason.TURN_END)}
    with Session(store.engine) as db:
        pairing = read_pairing(db, store.id)
    spans = {span.key: span for span in entry_extents(store.events.markers([store.id], MARKER_KINDS), pairing)}
    assert spans[b].start == b
    assert all(spans[b].holds(ordinal) for ordinal in (b, reply, end))
    assert not any(spans[a].holds(ordinal) for ordinal in (b, reply, end))


def test_a_covered_input_stopped_after_the_wake_still_closes_at_the_wake(store):
    """AC7: a stop after the wake does not move the close of the covered input."""
    a, _, first = _covered_then_woken(store)
    store.host("session.stopped", {}, source="host")

    assert _reasons(store) == {a: (first, CloseReason.LOST)}


def test_a_covered_inputs_own_turn_end_on_a_later_generation_leaves_its_close_at_the_wake(store):
    """AC7: its turn end comes after the restart that did not send it again, so it still closes at the wake and the
    late turn end names no open input."""
    a, a_id, first = _covered_then_woken(store)
    end = store.turn_end(a_id)

    assert _reasons(store) == {a: (first, CloseReason.LOST)}
    with Session(store.engine) as db:
        assert read_pairing(db, store.id).unmatched == (end,)


def test_a_lost_inputs_own_turn_end_on_a_later_generation_leaves_its_close_at_the_restart(store):
    """The lost-row twin: a lost input's restart bound is the generation of the newest host row before it, so its own
    turn end after the restart does not settle it in place; it closes LOST at the restart and the late turn end names
    no open input."""
    store.host("agent.update", {})
    a, a_id = store.message("a")
    store.lose(a_id)
    store.restart()
    first = store.host("agent.update", {})
    end = store.turn_end(a_id)

    assert _reasons(store) == {a: (first, CloseReason.LOST)}
    with Session(store.engine) as db:
        assert read_pairing(db, store.id).unmatched == (end,)


def test_a_duplicate_turn_end_of_a_re_sent_input_supersedes_nothing(store):
    """EPMCDME-17754 AC6: A (a decided approval) and B are both delivered, A's notice after B's message. B's turn end
    closes B and supersedes nothing; a re-sent B brings a second turn end naming B, which names no open input, is
    listed as unmatched and supersedes nothing, so A stays open."""
    a = store.backend(APPROVAL_DECIDED, {"approval_id": "ap-1", "decision": "approved"}, source="gateway")
    b, b_id = store.message("b")
    store.outbox(approval_message_id("ap-1"), "session.approval")
    store.accept(b_id)
    store.accept(approval_message_id("ap-1"))
    end = store.turn_end(b_id)

    duplicate = store.turn_end(b_id)

    with Session(store.engine) as db:
        pairing = read_pairing(db, store.id)
    assert [opener.ordinal for opener in pairing.open] == [a]
    assert pairing.unmatched == (duplicate,)
    assert _reasons(store) == {b: (end, CloseReason.TURN_END)}
