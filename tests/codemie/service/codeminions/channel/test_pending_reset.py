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

"""The owed reset at delivery (EPMCDME-19144, AC4, AC6): a session with ``reset_owed`` ``reset`` sends one
``session.reset`` and no turn input until it is confirmed; the oldest message then goes as the ``session.agent``, the
rest in order."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlmodel import Session, SQLModel, select

from codemie.configs.logger import logger as codemie_logger
from codemie.repository import codeminions_outbox_repository as outbox_repo
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsEventCounter,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    EventOrigin,
    OutboxState,
    SessionState,
    SnapshotStep,
    utcnow,
)
from codemie.rest_api.models import codeminions as codeminions_models
from codemie.rest_api.models.codeminions_quota import CodeMinionsPendingAnswer
from codemie.service.codeminions.channel import pending_reset, reset_marks, tokens
from codemie.service.codeminions.channel.hello import HelloOutcome, HelloRunner
from codemie.service.codeminions.channel.host_channel import OutboxHostChannel
from codemie.service.codeminions.channel.outbox import (
    CHECKPOINT_KIND,
    approval_message_id,
    epoch_reset_message_id,
    interrupt_message_id,
    is_reset_message_id,
    reset_message_id,
)
from codemie.service.codeminions.channel.reset_marks import AGENT_START_DEADLINE_S, RESET_DEADLINE_S
from codemie.service.codeminions.channel.routing import EventRouter
from codemie.service.codeminions_chat.clear_participant import CodeMinionClear
from codemie.service.encryption.encryption_factory import EncryptionFactory
from tests.codemie.decision_rows import DECISION_TABLES
from tests.codemie.service.codeminions.channel.fake_host import FakeRouter
from tests.codemie.service.codeminions.channel.test_delivery import TABLES, FakeKms, World
from tests.codemie.sqlite_harness import constrained_sqlite_engine

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def kms(monkeypatch):
    service = FakeKms()
    monkeypatch.setattr(EncryptionFactory, "get_current_encryption_service", classmethod(lambda cls: service))
    tokens.clear_cache()
    yield service
    tokens.clear_cache()


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=[*TABLES, CodeMinionsEventCounter.__table__])
    yield engine
    engine.dispose()


@pytest.fixture
def router():
    return FakeRouter()


@pytest.fixture
def world(engine, router):
    return World(engine, router)


def _owe(world, epoch: int = 1) -> None:
    """What the Clear's transaction leaves (``CodeMinionClear``): the reset is owed in a new epoch."""
    world.update_session(reset_epoch=epoch, reset_seq=0, reset_owed="reset")


def _session(world) -> CodeMinionsSession:
    with Session(world.engine) as db:
        row = db.get(CodeMinionsSession, world.sid)
        db.expunge(row)
        return row


def _owed(world) -> str | None:
    return _session(world).reset_owed


def _confirm(world) -> None:
    """What the ingest of ``session.reset.done`` leaves: the reset is confirmed, the agent start is owed."""
    world.update_session(reset_owed="start")


def _rid(world, n: int, epoch: int = 1) -> str:
    return epoch_reset_message_id(world.sid, epoch, n)


def _set_row(world, message_id: str, **fields) -> None:
    with Session(world.engine) as db:
        row = db.exec(select(CodeMinionsOutboxMessage).where(CodeMinionsOutboxMessage.message_id == message_id)).one()
        for key, value in fields.items():
            setattr(row, key, value)
        db.add(row)
        db.commit()


def _raw_kinds_and_ids(world) -> list[tuple[str, str]]:
    return [(m["kind"], m["message_id"]) for m in world.host.received]


def _kinds_and_ids(world) -> list[tuple[str, str]]:
    """What the host received except the interrupts that go ahead of a reset (their own tests read the raw wire)."""
    return [(kind, message_id) for kind, message_id in _raw_kinds_and_ids(world) if kind != "session.interrupt"]


def _reset_kinds(host) -> list[str]:
    return [kind for kind in host.received_kinds() if kind != "session.interrupt"]


def _rows(world) -> list[CodeMinionsOutboxMessage]:
    with Session(world.engine) as db:
        return list(db.exec(select(CodeMinionsOutboxMessage).order_by(CodeMinionsOutboxMessage.ordinal)))


def _reset_rows(world) -> list[CodeMinionsOutboxMessage]:
    return [r for r in _rows(world) if r.kind == "session.reset"]


async def test_an_owed_reset_goes_first_and_no_turn_input_goes_until_it_is_confirmed(world):
    _owe(world)
    world.add("m-1")
    world.add("m-2")
    _add_answer(world, "a-1")

    await world.channel.deliver(world.uid)

    assert _reset_kinds(world.host) == ["session.reset"]
    assert _kinds_and_ids(world)[0][1] == _rid(world, 0)  # reset:<epoch>:<n>
    assert world.states()["m-1"] == "pending" and _owed(world) == "reset"

    await world.channel.deliver(world.uid)  # nothing more goes and no second reset is created
    assert _reset_kinds(world.host) == ["session.reset"]
    assert [r.kind for r in _rows(world)].count("session.reset") == 1


async def test_once_confirmed_the_oldest_message_goes_as_the_agent_with_its_own_id_and_nothing_else_until_it_is_ready(
    world, engine
):
    _owe(world)
    world.add("m-1")
    world.add("m-2")
    _add_answer(world, "a-1")
    await world.channel.deliver(world.uid)
    _confirm(world)
    world.host.script_agent_start("ready")

    await world.channel.deliver(world.uid)

    assert _kinds_and_ids(world)[1:] == [("session.agent", "m-1")]  # the 202 settles nothing
    assert _owed(world) == "start"
    assert {r.message_id: r.kind for r in _rows(world)}["m-1"] == "session.message"  # the stored kind stays
    assert world.states()["m-1"] == "accepted" and world.states()["m-2"] == "pending"

    await _route(engine, world, *_host_events(world))  # agent.start ready, mode new

    assert _owed(world) is None
    await world.channel.deliver(world.uid)
    assert _kinds_and_ids(world)[2:] == [("session.message", "m-2"), ("session.answer", "a-1")]


async def test_a_turn_input_is_held_while_confirmed_until_the_agent_start_is_accepted(world):
    _owe(world)
    world.add("m-1")
    await world.channel.deliver(world.uid)
    _confirm(world)
    world.host.script("messages", 503, {"code": "unavailable"})  # the agent start is not answered

    await world.channel.deliver(world.uid)
    world.add("m-2")
    _add_answer(world, "a-1")
    world.host.script("messages", 503, {"code": "unavailable"})
    await world.channel.deliver(world.uid)

    assert [k for k, _ in _kinds_and_ids(world)] == ["session.reset"]
    await world.channel.deliver(world.uid)
    assert _kinds_and_ids(world)[1:] == [("session.agent", "m-1")]  # accepted, not yet ready: the rest waits
    assert world.states()["m-2"] == "pending" and world.states()["a-1"] == "pending"


@pytest.mark.parametrize("how", ["lost", "covered"])
async def test_a_lost_reset_row_of_the_epoch_owes_the_reset_again_with_the_next_n(world, how):
    """A host restart or a move ends the reset row without an answer: the next pass writes row ``n + 1``."""
    _owe(world)
    world.add("m-1")
    await world.channel.deliver(world.uid)
    _set_row(world, _rid(world, 0), state=how)

    await world.channel.deliver(world.uid)

    assert [r.message_id for r in _reset_rows(world)] == [_rid(world, 0), _rid(world, 1)]
    assert _reset_kinds(world.host) == ["session.reset", "session.reset"]
    assert _owed(world) == "reset" and world.states()["m-1"] == "pending"


async def test_a_session_reset_row_that_is_not_the_attempt_is_lost(world):
    """A reset row of another epoch (or a foreign id) is lost, and so is one of a session that owes nothing."""
    _owe(world, epoch=2)
    world.add(_rid(world, 0, epoch=1), "session.reset")
    world.add("stale-reset", "session.reset")
    world.add("m-1")

    result = await world.channel.deliver(world.uid)

    assert set(result.lost) == {_rid(world, 0, epoch=1), "stale-reset"}
    assert [k for k, _ in _kinds_and_ids(world)] == ["session.reset"]
    assert _kinds_and_ids(world)[0][1] == _rid(world, 0, epoch=2)

    world.update_session(reset_owed=None)
    world.add("late-reset", "session.reset")
    assert (await world.channel.deliver(world.uid)).lost == ("late-reset",)


async def test_a_new_channel_instance_after_a_restart_neither_resends_nor_creates_a_second_reset(world, router, engine):
    _owe(world)
    world.add("m-1")
    await world.channel.deliver(world.uid)

    restarted = OutboxHostChannel(router.client(), router.address_of, engine=engine)
    await restarted.deliver(world.uid)
    _confirm(world)
    await restarted.deliver(world.uid)

    assert _kinds_and_ids(world)[1:] == [("session.agent", "m-1")]
    assert [r.kind for r in _rows(world)].count("session.reset") == 1


def _wire(world) -> list[tuple[str, dict]]:
    return [(m["kind"], m["payload"]) for m in world.host.received]


async def test_an_owed_reset_to_a_live_work_host_sends_the_dropping_interrupt_then_the_reset_then_the_agent(world):
    _owe(world)
    world.add("m-1")
    world.add("m-2")

    await world.channel.deliver(world.uid)

    assert _wire(world) == _reset_wire(1)
    _confirm(world)
    await world.channel.deliver(world.uid)
    assert [k for k, _ in _raw_kinds_and_ids(world)] == [
        "session.interrupt",
        "session.reset",
        "session.agent",
    ]  # m-2 waits for agent.start
    assert _raw_kinds_and_ids(world)[2][1] == "m-1"  # the next input goes as the agent, never as a message


async def test_an_owed_reset_to_a_host_still_starting_sends_no_interrupt(world):
    world.update_session(state="starting", phase="setup")
    _owe(world)
    world.add("m-1")

    await world.channel.deliver(world.uid)

    assert world.host.received_kinds() == ["session.reset"]


async def test_a_restart_of_delivery_before_the_interrupt_was_answered_sends_the_interrupt_then_the_reset_once(
    world, router, engine
):
    _owe(world)
    world.add("m-1")
    world.host.script("messages", 503, {"code": "unavailable"})  # the interrupt is not answered: kept pending
    await world.channel.deliver(world.uid)
    assert world.host.received == []

    restarted = OutboxHostChannel(router.client(), router.address_of, engine=engine)
    await restarted.deliver(world.uid)

    kinds = world.host.received_kinds()
    assert kinds.count("session.reset") == 1 and kinds.index("session.interrupt") < kinds.index("session.reset")


async def test_an_owed_session_with_no_host_to_reach_creates_no_reset_row(world):
    _owe(world)
    world.update_binding(claimed_at=None)
    world.add("m-1")

    await world.channel.deliver(world.uid)

    assert [r.kind for r in _rows(world)] == ["session.message"]


async def test_an_enqueued_message_is_an_ordinary_message_with_its_own_id(world, engine, router):
    _owe(world)
    with Session(engine) as db:
        message_id = world.channel.enqueue_in(
            db, world.sid, "session.message", {"content": [{"type": "text", "text": "hi"}], "options": {}}
        )
        db.commit()

    kinds = {r.message_id: r.kind for r in _rows(world)}
    assert kinds == {message_id: "session.message"}
    assert _owed(world) == "reset"  # the obligation is the delivery's, not the enqueue's


def _add_answer(world, message_id: str) -> None:
    with Session(world.engine) as db:
        outbox_repo.insert_message(db, world.sid, message_id, "session.answer", {"question_id": "q-1", "answer": "yes"})
        db.commit()


def second_host(router):
    return router.hosts["cm-actor-2"]


# --- the host's answers to the deferred reset (AC4, AC5: sent -> confirmed / sent again / owed) ------------------------


async def _send_reset(world) -> str:
    """The reset row (n = 0) sent for a waiting input m-1; its message id."""
    _owe(world)
    world.add("m-1")
    await world.channel.deliver(world.uid)
    return _rid(world, 0)


def _done(world, *, reset_id: object = "row-0", reset_epoch: object = 1) -> bool:
    """Ingest a ``session.reset.done`` that names the command it answers (``reset_id``: the epoch's row n=0 by default)
    and echoes the request's ``reset_epoch``."""
    payload = {"reset_id": _rid(world, 0) if reset_id == "row-0" else reset_id, "reset_epoch": reset_epoch}
    return pending_reset.on_reset_done(world.engine, world.sid, payload)


async def test_a_done_naming_the_accepted_reset_row_confirms_it_and_ends_the_accepted_inputs_as_lost(world):
    await _send_reset(world)
    world.add("m-run")
    _set_row(world, "m-run", state="accepted")  # an input of the discarded agent: the host's busy guard ended it

    assert _done(world) is True

    session = _session(world)
    assert session.reset_owed == "start"
    assert world.states()["m-run"] == "lost" and world.states()["m-1"] == "pending"
    await world.channel.deliver(world.uid)
    assert _kinds_and_ids(world)[1:] == [("session.agent", "m-1")]
    assert _owed(world) == "start"  # settled by agent.start, not by the 202


async def test_a_done_settles_from_a_row_that_is_still_pending(world):
    first = await _send_reset(world)
    _set_row(world, first, state="pending")  # the answer was routed before the pass recorded the 202

    assert _done(world) is True

    assert _owed(world) == "start"


@pytest.mark.parametrize(
    "case",
    [
        "unknown-id",
        "no-id",
        "old-epoch",
        "newer-epoch",
        "no-epoch",
        "lost-row",
        "refused-row",
        "nothing-owed",
        "replay",
    ],
)
async def test_an_unmatched_or_settled_reset_done_is_ignored_with_a_debug_log(world, case, monkeypatch):
    """``session.reset.done`` settles only by the id of an epoch row and the epoch: anything else changes nothing."""
    first = await _send_reset(world)
    debug = []
    monkeypatch.setattr(pending_reset.logger, "debug", debug.append)
    kwargs: dict = {}
    if case == "unknown-id":
        kwargs["reset_id"] = "someone-else"
    elif case == "no-id":
        kwargs["reset_id"] = None
    elif case == "old-epoch":
        kwargs["reset_epoch"] = 0
    elif case == "newer-epoch":
        kwargs["reset_epoch"] = 2
    elif case == "no-epoch":
        kwargs["reset_epoch"] = None
    elif case == "lost-row":
        _set_row(world, first, state="lost")
    elif case == "refused-row":
        _set_row(world, first, state="refused")
    elif case == "nothing-owed":
        world.update_session(reset_owed=None)
    else:
        assert _done(world) is True
        debug.clear()
        world.update_session(reset_owed=None)  # the agent started; the done is replayed (at-least-once)

    before = world.states()

    assert _done(world, **kwargs) is False

    assert world.states() == before and _owed(world) != "start"
    assert debug and "reset" in debug[0]


def test_the_transition_table_is_data_the_done_handler_reads():
    """The spec's rows for the reset: the table is the one place that says where a ``reset.done`` leads."""
    assert pending_reset.TRANSITIONS[("reset", pending_reset.EV_RESET_DONE)] == "start"
    assert pending_reset.next_owed("reset", pending_reset.EV_RESET_DONE) == "start"
    assert pending_reset.next_owed("start", pending_reset.EV_START_READY) is None
    assert pending_reset.next_owed(None, pending_reset.EV_RESET_DONE) is None  # not in the table: unchanged


async def test_a_busy_retry_of_an_attempt_keeps_the_clock_and_counts_one_more(world):
    """AC2: a busy refusal within the bound writes row ``n + 1``; the clock stays the first row's."""
    first = await _send_reset(world)

    assert pending_reset.on_refused(world.engine, world.sid, first, "busy") is True

    assert [r.message_id for r in _reset_rows(world)] == [first, _rid(world, 1)]
    assert world.states()[first] == "refused" and world.states()[_rid(world, 1)] == "pending"
    assert _owed(world) == "reset"
    await world.channel.deliver(world.uid)
    assert _kinds_and_ids(world) == [("session.reset", first), ("session.reset", _rid(world, 1))]
    assert world.states()["m-1"] == "pending"  # the input is still held behind the retry
    pending_reset.on_refused(world.engine, world.sid, _rid(world, 1), "busy")  # a retry of a retry counts again
    assert [r.message_id for r in _reset_rows(world)][-1] == _rid(world, 2)
    assert pending_reset.on_refused(world.engine, world.sid, first, "busy") is False  # an older row's echo: ignored
    assert len(_reset_rows(world)) == 3


async def test_a_busy_retry_sends_the_interrupt_again_before_the_resent_reset(world):
    first = await _send_reset(world)
    assert world.host.received_kinds() == ["session.interrupt", "session.reset"]

    pending_reset.on_refused(world.engine, world.sid, first, "busy")
    await world.channel.deliver(world.uid)

    assert _wire(world)[2:] == _reset_wire(1)
    assert _raw_kinds_and_ids(world)[3][1] == _rid(world, 1)
    assert len(world.host.interrupts) == 2 and len(set(world.host.interrupts)) == 2
    assert world.host.interrupts[1] == interrupt_message_id(_rid(world, 1))


def _store_host_event(world, kind: str, ordinal: int, payload: dict) -> None:
    with Session(world.engine) as db:
        db.add(
            CodeMinionsSessionEvent(
                session_id=world.sid,
                origin=EventOrigin.HOST,
                time=utcnow(),
                source="agent",
                kind=kind,
                ordinal=ordinal,
                seq=ordinal,
                generation=1,
                payload=payload,
            )
        )
        db.commit()


_FINAL_SNAPSHOT = {"request_id": "s-1", "part": 0, "parts": 1}


def _snapshot_busy(world, row_id: str, ordinal: int) -> bool:
    """The host refused ``row_id`` ``busy`` with ``error.cause: snapshot``: the refusal event is stored, then handled."""
    error = {"code": "busy", "cause": "snapshot"}
    _store_host_event(world, "message.refused", ordinal, {"message_id": row_id, "error": error})
    return pending_reset.on_refused(world.engine, world.sid, row_id, "busy", cause="snapshot")


async def test_a_snapshot_busy_holds_the_row_until_a_later_host_event_then_writes_row_n_plus_1(world):
    """AC3: the refused id is never sent again (the host remembers it); row n + 1 goes after the snapshot's events."""
    first = await _send_reset(world)

    assert _snapshot_busy(world, first, 50) is True

    assert [r.message_id for r in _reset_rows(world)] == [first] and _owed(world) == "reset"
    assert world.states()["m-1"] == "pending" and _failures(world) == []
    await world.channel.deliver(world.uid)  # no host event after the refusal yet: still held
    assert [r.message_id for r in _reset_rows(world)] == [first] and world.states()[first] == "refused"
    _store_host_event(world, "workspace.snapshot", 51, _FINAL_SNAPSHOT)

    await world.channel.deliver(world.uid)

    assert [r.message_id for r in _reset_rows(world)] == [first, _rid(world, 1)]
    assert world.states()[first] == "refused" and world.states()[_rid(world, 1)] == "accepted"
    assert world.states()["m-1"] == "pending" and _failures(world) == []


@pytest.mark.parametrize(
    ("kind", "payload"),
    [
        ("agent.state", {"state": "idle"}),
        ("workspace.snapshot", {"request_id": "s-1", "part": 0, "parts": 2}),
        ("workspace.snapshot", {"request_id": None, "part": 0, "parts": 1}),
        ("workspace.snapshot", {"request_id": "s-1", "part": 0, "parts": None}),
        ("workspace.snapshot", {"request_id": "s-1", "part": None, "parts": 1}),
    ],
    ids=["other-host-event", "part-0-of-2", "final-part-without-request-id", "parts-null", "part-null"],
)
async def test_a_held_snapshot_busy_row_stays_held_until_a_final_snapshot_part_answers_a_request(world, kind, payload):
    """CR-010: only a final ``workspace.snapshot`` part with a ``request_id`` ends the hold."""
    first = await _send_reset(world)
    assert _snapshot_busy(world, first, 50) is True
    _store_host_event(world, kind, 51, payload)

    await world.channel.deliver(world.uid)

    assert [r.message_id for r in _reset_rows(world)] == [first] and _failures(world) == []


async def test_a_newer_final_snapshot_part_after_a_partial_one_writes_row_n_plus_1(world):
    first = await _send_reset(world)
    assert _snapshot_busy(world, first, 50) is True
    _store_host_event(world, "workspace.snapshot", 51, {"request_id": "s-1", "part": 0, "parts": 2})
    _store_host_event(world, "workspace.snapshot", 52, {"request_id": "s-1", "part": 1, "parts": 2})

    await world.channel.deliver(world.uid)

    assert [r.message_id for r in _reset_rows(world)] == [first, _rid(world, 1)]


async def test_newer_host_refusals_do_not_hide_the_cause_of_the_held_row(world):
    """CR-011: the refusal of the held row is found by its message id, however many newer refusals there are."""
    first = await _send_reset(world)
    assert _snapshot_busy(world, first, 50) is True
    for n in range(25):
        _store_host_event(world, "message.refused", 51 + n, {"message_id": f"other-{n}", "error": {"code": "stopped"}})
    _store_host_event(world, "workspace.snapshot", 100, _FINAL_SNAPSHOT)

    await world.channel.deliver(world.uid)

    assert [r.message_id for r in _reset_rows(world)] == [first, _rid(world, 1)]


async def test_snapshot_busy_refusals_count_against_the_reset_row_limit_and_then_fail_the_held_inputs(world):
    row = await _send_reset(world)

    for n in range(pending_reset.MAX_RESET_ROWS - 1):
        assert _snapshot_busy(world, row, 50 + 2 * n) is True
        _store_host_event(world, "workspace.snapshot", 51 + 2 * n, _FINAL_SNAPSHOT)
        await world.channel.deliver(world.uid)
        row = _reset_rows(world)[-1].message_id
        assert len(_reset_rows(world)) == n + 2 and _failures(world) == []

    assert _snapshot_busy(world, row, 500) is True
    _store_host_event(world, "workspace.snapshot", 501, _FINAL_SNAPSHOT)
    await world.channel.deliver(world.uid)

    assert len(_reset_rows(world)) == pending_reset.MAX_RESET_ROWS
    assert world.states()["m-1"] == "refused" and _failures(world) == [_failure("m-1")]


@pytest.mark.parametrize("how", ["lost", "refused"])
async def test_a_spent_reset_row_budget_with_a_waiting_input_fails_the_held_inputs(world, how):
    """CR-009: ``MAX_RESET_ROWS`` rows written, the last one ended without a snapshot busy: the input must not wait for
    a row that can never be written."""
    await _send_reset(world)
    for n in range(pending_reset.MAX_RESET_ROWS - 1):
        _set_row(world, _rid(world, n), state="lost")
        await world.channel.deliver(world.uid)
    assert len(_reset_rows(world)) == pending_reset.MAX_RESET_ROWS and _failures(world) == []
    _set_row(world, _rid(world, pending_reset.MAX_RESET_ROWS - 1), state=how)

    await world.channel.deliver(world.uid)

    assert world.states()["m-1"] == "refused" and _failures(world) == [_failure("m-1")]
    assert len(_reset_rows(world)) == pending_reset.MAX_RESET_ROWS and _owed(world) == "reset"


async def test_a_held_snapshot_busy_row_fails_the_held_inputs_after_the_deadline(world):
    first = await _send_reset(world)
    assert _snapshot_busy(world, first, 50) is True
    _store_host_event(world, "workspace.snapshot", 51, _FINAL_SNAPSHOT)
    _set_row(world, first, created_at=utcnow() - timedelta(seconds=RESET_DEADLINE_S + 5))

    await world.channel.deliver(world.uid)

    assert world.states()["m-1"] == "refused" and _failures(world) == [_failure("m-1")]
    assert len(_reset_rows(world)) == 1 and _owed(world) == "reset"


async def test_a_busy_with_another_cause_follows_the_table_and_writes_row_n_plus_1(world):
    first = await _send_reset(world)

    assert pending_reset.on_refused(world.engine, world.sid, first, "busy", cause="checkpoint") is True

    assert [r.message_id for r in _reset_rows(world)] == [first, _rid(world, 1)]


async def test_busy_after_the_deadline_is_not_retried_but_fails_the_held_inputs(world):
    first = await _send_reset(world)  # the Clear itself returned long ago; the host's answer comes with the send
    _set_row(world, first, created_at=utcnow() - timedelta(seconds=RESET_DEADLINE_S + 5))

    assert pending_reset.on_refused(world.engine, world.sid, first, "busy") is True  # no checkpoint rule applies

    assert world.states()["m-1"] == "refused" and _failures(world) == [_failure("m-1")]
    assert len(_reset_rows(world)) == 1 and _owed(world) == "reset"  # the obligation stays: the next send tries again
    world.add("m-3")
    await world.channel.deliver(world.uid)
    assert [r.message_id for r in _reset_rows(world)] == [first, _rid(world, 1)] and world.states()["m-3"] == "pending"


async def test_an_accepted_reset_nobody_answered_fails_the_held_inputs_after_the_deadline(world):
    first = await _send_reset(world)
    assert world.states()[first] == "accepted"
    await world.channel.deliver(world.uid)  # within the deadline: still waiting for the host's answer
    assert _failures(world) == [] and world.states()["m-1"] == "pending"

    old = utcnow() - timedelta(seconds=RESET_DEADLINE_S + 5)
    _set_row(world, first, created_at=old, updated_at=old)
    await world.channel.deliver(world.uid)

    assert world.states()[first] == "refused" and world.states()["m-1"] == "refused"
    assert _failures(world) == [_failure("m-1")] and _owed(world) == "reset"
    world.add("m-3")  # the next send retries the reset
    await world.channel.deliver(world.uid)
    assert [r.message_id for r in _reset_rows(world)] == [first, _rid(world, 1)]


def _pod_clock_ahead(monkeypatch, hours: int = 1) -> None:
    """The pod's clock runs ``hours`` ahead of the database's, in every module that reads the pod's clock.

    Patches ``datetime`` in ``reset_marks``, ``pending_reset`` and in the models module that defines ``utcnow`` (the
    ``default_factory`` of every stamp column calls that function, so its module's ``datetime`` is the clock it reads),
    and ``utcnow`` in the outbox repository (bound there by name). The database's stamps (``db_now``) stay unpatched.
    """
    real = datetime

    class Ahead(real):
        @classmethod
        def now(cls, tz=None):
            return real.now(tz) + timedelta(hours=hours)

    for module in (reset_marks, pending_reset, codeminions_models):
        monkeypatch.setattr(module, "datetime", Ahead)
    monkeypatch.setattr(outbox_repo, "utcnow", lambda: real.now(UTC).replace(tzinfo=None) + timedelta(hours=hours))


def test_the_pod_clock_skew_helper_makes_every_pod_clock_read_an_hour_ahead(monkeypatch):
    """Canary: each patched clock is observed to read +1 h, so a skew test below cannot pass on a patch that took no
    effect (``default_factory=utcnow`` is bound at class definition: only the ``datetime`` its module reads reaches it)."""
    real_now = datetime.now(UTC).replace(tzinfo=None)
    _pod_clock_ahead(monkeypatch)
    one_hour = timedelta(hours=1)

    def ahead(moment: datetime) -> bool:
        return abs(moment.replace(tzinfo=None) - real_now - one_hour) < timedelta(minutes=1)

    assert ahead(reset_marks.datetime.now(UTC))
    assert ahead(pending_reset.datetime.now(UTC))
    assert ahead(codeminions_models.utcnow())
    assert ahead(outbox_repo.utcnow())
    stamped = CodeMinionsOutboxMessage(session_id="s", message_id="m", kind="k")  # the models' default_factory stamps
    assert ahead(stamped.created_at) and ahead(stamped.updated_at)


async def test_the_deadlines_read_db_now_not_the_pods_clock(world, monkeypatch):
    """AC9: an accepted reset within the deadline is still waited for when the pod's clock is an hour ahead."""
    first = await _send_reset(world)
    _pod_clock_ahead(monkeypatch)

    await world.channel.deliver(world.uid)

    assert world.states()[first] == "accepted" and _failures(world) == [] and world.states()["m-1"] == "pending"


async def test_a_skewed_db_now_flips_the_deadline_outcome(world, monkeypatch):
    """The deadline compare reads ``pending_reset.db_now``: an hour ahead it is past the deadline, so the accepted reset
    that the test above still waits for fails the held input (the skew tests above can fail, they are not vacuous)."""
    first = await _send_reset(world)
    real_db_now = pending_reset.db_now
    monkeypatch.setattr(pending_reset, "db_now", lambda db: real_db_now(db) + timedelta(hours=1))

    await world.channel.deliver(world.uid)

    assert world.states()[first] == "refused" and world.states()["m-1"] == "refused"
    assert _failures(world) == [_failure("m-1")]


async def test_a_busy_refusal_within_the_bound_is_retried_whatever_the_pods_clock(world, monkeypatch):
    first = await _send_reset(world)
    _pod_clock_ahead(monkeypatch)

    assert pending_reset.on_refused(world.engine, world.sid, first, "busy") is True

    assert [r.message_id for r in _reset_rows(world)] == [first, _rid(world, 1)] and _failures(world) == []


async def test_an_accepted_start_within_its_deadline_is_in_flight_whatever_the_pods_clock(world, monkeypatch):
    await _start_after_clear(world)
    _pod_clock_ahead(monkeypatch)
    world.add("m-2")

    await world.channel.deliver(world.uid)

    assert world.states()["m-1"] == "accepted" and world.states()["m-2"] == "pending"


async def test_reset_and_start_rows_are_stamped_by_the_database_not_the_pod(world, monkeypatch):
    real_now = datetime.now(UTC).replace(tzinfo=None)
    _pod_clock_ahead(monkeypatch)
    await _start_after_clear(world)

    with Session(world.engine) as db:
        rows = db.exec(select(CodeMinionsOutboxMessage).where(CodeMinionsOutboxMessage.session_id == world.sid)).all()
    assert rows
    for row in rows:
        assert abs((row.created_at.replace(tzinfo=None) - real_now).total_seconds()) < 60
        assert abs((row.updated_at.replace(tzinfo=None) - real_now).total_seconds()) < 60


async def test_stopped_returns_the_session_to_owed_with_the_input_kept(world):
    first = await _send_reset(world)

    assert pending_reset.on_refused(world.engine, world.sid, first, "stopped") is True

    assert _owed(world) == "reset" and world.states()[first] == "refused" and world.states()["m-1"] == "pending"
    await world.channel.deliver(world.uid)  # an input waits: the next live host gets the next row
    assert [r.message_id for r in _reset_rows(world)] == [first, _rid(world, 1)]


def _failures(world) -> list[tuple[str, dict]]:
    """The ``message.refused`` events the backend wrote (source and payload), in order; the host's own are not."""
    with Session(world.engine) as db:
        rows = db.exec(
            select(CodeMinionsSessionEvent)
            .where(CodeMinionsSessionEvent.kind == "message.refused", CodeMinionsSessionEvent.origin == "gateway")
            .order_by(CodeMinionsSessionEvent.ordinal)
        )
        return [(r.source, r.payload) for r in rows]


def _failure(message_id: str) -> tuple[str, dict]:
    return "platform", {"message_id": message_id, "reason": pending_reset.RESET_FAILED_REASON}


async def test_any_other_refusal_of_the_attempt_fails_every_held_input_and_keeps_the_obligation(world):
    first = await _send_reset(world)
    world.add("m-2")
    _add_answer(world, "a-1")

    assert pending_reset.on_refused(world.engine, world.sid, first, "unsupported") is True

    assert world.states()["m-1"] == world.states()["m-2"] == world.states()["a-1"] == "refused"
    assert _failures(world) == [_failure("m-1"), _failure("m-2"), _failure("a-1")]
    assert _owed(world) == "reset"


async def test_the_failure_of_an_approval_names_its_approval_message_id(world):
    first = await _send_reset(world)
    with Session(world.engine) as db:
        outbox_repo.insert_message(db, world.sid, approval_message_id("ap-1"), "session.approval", {"decision": "yes"})
        db.commit()

    pending_reset.on_refused(world.engine, world.sid, first, "x")

    assert _failures(world) == [_failure("m-1"), _failure(approval_message_id("ap-1"))]


async def test_the_next_send_after_a_failure_makes_a_new_attempt(world):
    first = await _send_reset(world)
    pending_reset.on_refused(world.engine, world.sid, first, "unsupported")
    world.add("m-3")

    await world.channel.deliver(world.uid)

    assert [r.message_id for r in _reset_rows(world)] == [first, _rid(world, 1)]
    assert _reset_kinds(world.host) == ["session.reset", "session.reset"]
    assert world.states()["m-3"] == "pending"


async def test_an_immediate_refusal_of_the_reset_row_fails_the_held_inputs(world):
    world.update_session(state="starting", phase="setup")  # a host with no turn: the reset is the first message
    _owe(world)
    world.add("m-1")
    world.host.script("messages", 422)

    await world.channel.deliver(world.uid)

    assert world.states()["m-1"] == "refused"
    assert _failures(world) == [_failure("m-1")]
    assert _owed(world) == "reset" and world.states()[_rid(world, 0)] == "refused"


async def test_every_reset_id_has_the_fixed_prefix_and_no_other_id_does(world):
    first = await _send_reset(world)
    await world.channel.send_unrecorded(world.uid, "session.reset", {})
    unrecorded = world.host.received[-1]["message_id"]

    assert is_reset_message_id(first) and is_reset_message_id(unrecorded)
    assert is_reset_message_id(reset_message_id()) and is_reset_message_id(reset_message_id("seed"))
    assert is_reset_message_id(_rid(world, 1)) and _rid(world, 1) != _rid(world, 1, epoch=2) != first
    assert reset_message_id("seed") == reset_message_id("seed") != reset_message_id()
    assert not is_reset_message_id("m-1") and not is_reset_message_id(None) and not is_reset_message_id(str(uuid4()))
    other = await _send_other(world)
    assert not is_reset_message_id(other)


async def _send_other(world) -> str:
    await world.channel.send_unrecorded(world.uid, "session.stop", {})
    return world.host.received[-1]["message_id"]


async def test_a_refusal_naming_another_message_is_not_handled(world):
    await _send_reset(world)

    assert pending_reset.on_refused(world.engine, world.sid, "m-1", "busy") is False
    assert pending_reset.on_refused(world.engine, world.sid, None, "busy") is False

    assert _owed(world) == "reset" and len(_reset_rows(world)) == 1


def test_the_answer_classification_is_shared():
    assert pending_reset.refusal_code({"error": {"code": "busy"}}) == "busy"
    assert pending_reset.refusal_code({"error": "busy"}) is None and pending_reset.refusal_code(None) is None
    assert pending_reset.event_answer("session.reset.done", None) == pending_reset.DONE
    assert pending_reset.event_answer("message.refused", {"error": {"code": "stopped"}}) == "stopped"
    assert pending_reset.event_answer("agent.update", {}) is None
    assert [pending_reset.outcome(a) for a in (pending_reset.DONE, "busy", "stopped", "gone")] == [
        pending_reset.DONE,
        pending_reset.BUSY,
        pending_reset.STOPPED,
        pending_reset.OTHER,
    ]


def _event_row(kind: str, ordinal: int, payload: dict, sid: str) -> CodeMinionsSessionEvent:
    return CodeMinionsSessionEvent(
        session_id=sid, kind=kind, ordinal=ordinal, seq=ordinal, generation=1, payload=payload
    )


def _router(engine) -> tuple[EventRouter, Mock]:
    sessions = Mock()
    hooks = Mock(checkpoint_busy=AsyncMock())
    return EventRouter(hooks, Mock(), sessions, engine=engine), hooks


async def test_the_router_routes_done_and_the_attempts_refusals_before_the_checkpoint_rule(world, engine):
    first = await _send_reset(world)
    router, hooks = _router(engine)

    refused = _event_row("message.refused", 50, {"message_id": first, "error": {"code": "busy"}}, world.sid)
    await router._message_refused(world.sid, refused)
    assert [r.message_id for r in _reset_rows(world)] == [first, _rid(world, 1)]
    hooks.checkpoint_busy.assert_not_awaited()

    await world.channel.deliver(world.uid)  # the retry is accepted: only then does a done count
    await router._reset_done(
        world.sid, _event_row("session.reset.done", 51, {"reset_id": _rid(world, 1), "reset_epoch": 1}, world.sid)
    )
    assert _owed(world) == "start"


async def test_the_router_still_gives_a_checkpoint_busy_to_the_hook(world, engine):
    router, hooks = _router(engine)
    router._sessions.get = Mock(
        return_value=Mock(step_kind="session.checkpoint", snapshot_step="host", step_message_id="c-1")
    )
    router._sessions.open_binding = Mock(return_value=Mock(actor_name="cm-actor"))

    await router._message_refused(
        world.sid, _event_row("message.refused", 9, {"message_id": "c-1", "error": {"code": "busy"}}, world.sid)
    )

    hooks.checkpoint_busy.assert_awaited_once()


# --- the agent start settles on agent.start, not on the 202 (AR-1, AC2.6, AC2.7, AC2.12) -------------------------------


def _host_events(world) -> list[tuple[str, dict]]:
    """The events the fake host emitted so far, as (kind, payload), once each."""
    seen = getattr(world, "_routed", 0)
    world._routed = len(world.host.events)
    return [(e["kind"], e["payload"]) for e in world.host.events[seen:]]


async def _route(engine, world, *events: tuple[str, dict]) -> None:
    router, _ = _router(engine)
    for kind, payload in events:
        world._ordinal = getattr(world, "_ordinal", 100) + 1
        await router._route_row(world.sid, _event_row(kind, world._ordinal, payload, world.sid))


async def _start_after_clear(world, *outcomes: str) -> None:
    """A Clear owed, m-1 waiting; the reset sent and confirmed; the agent start (m-1) sent with its scripted outcomes."""
    _owe(world)
    world.add("m-1")
    await world.channel.deliver(world.uid)
    _confirm(world)
    world.host.script_agent_start(*outcomes)
    await world.channel.deliver(world.uid)


_READY_M1 = {"state": "ready", "mode": "new", "input_message_id": "m-1"}


async def test_agent_start_ready_with_mode_new_naming_the_start_row_settles_the_obligation(world, engine):
    await _start_after_clear(world)
    assert _owed(world) == "start"

    await _route(engine, world, ("agent.start", _READY_M1))

    assert _owed(world) is None and world.states()["m-1"] == "accepted"


async def test_the_agent_start_and_reset_done_payloads_as_the_real_host_stores_them_settle(world, engine):
    """Payloads copied from the stand's stored events (the real runtime's key set, extra keys included), not assumed."""
    await _send_reset(world)
    real_done = {
        "reset_id": _rid(world, 0),
        "reset_epoch": 1,
        "previous_agent_session_id": "1d1d7b5c-6363-48c0-adbc-37f3f5a13e6c",
    }
    assert pending_reset.on_reset_done(world.engine, world.sid, real_done) is True
    await world.channel.deliver(world.uid)  # the start goes out as session.agent under m-1
    real_ready = {
        "mode": "new",
        "agent": "claude-code",
        "model": "gpt-5.4-2026-03-05",
        "state": "ready",
        "agent_session_id": "628222b5-da4a-4457-82b0-91472296d8e8",
        "input_message_id": "m-1",
    }

    await _route(engine, world, ("agent.start", real_ready))

    assert _owed(world) is None


@pytest.mark.parametrize("named", ["m-9", "m-2", None])
async def test_agent_start_ready_naming_another_id_or_none_changes_nothing(world, engine, named):
    await _start_after_clear(world)
    world.add("m-2")  # pending behind the start in flight: not the start row
    payload = {"state": "ready", "mode": "new"} | ({} if named is None else {"input_message_id": named})

    await _route(engine, world, ("agent.start", payload))

    assert _owed(world) == "start" and world.states()["m-1"] == "accepted"


@pytest.mark.parametrize(
    "payload",
    [
        {"state": "ready", "mode": "load", "input_message_id": "m-1"},
        {"state": "failed", "mode": "load", "error": "x", "input_message_id": "m-1"},
        {"state": "started", "mode": "new", "input_message_id": "m-1"},
    ],
)
async def test_other_agent_start_events_change_nothing(world, engine, payload):
    await _start_after_clear(world)

    await _route(engine, world, ("agent.start", payload))

    assert _owed(world) == "start" and world.states()["m-1"] == "accepted"


async def test_agent_start_failed_mode_new_naming_the_start_row_ends_it_and_the_next_message_starts_the_agent(
    world, engine
):
    await _start_after_clear(world)
    world.add("m-2")

    await _route(engine, world, ("agent.start", {"state": "failed", "mode": "new", "input_message_id": "m-1"}))

    assert world.states()["m-1"] == "lost" and _owed(world) == "start"
    await world.channel.deliver(world.uid)
    assert _kinds_and_ids(world)[2:] == [("session.agent", "m-2")]


async def test_agent_start_failed_naming_another_id_changes_nothing(world, engine):
    await _start_after_clear(world)

    await _route(engine, world, ("agent.start", {"state": "failed", "mode": "new", "input_message_id": "m-9"}))

    assert world.states()["m-1"] == "accepted" and _owed(world) == "start"


async def test_agent_start_ready_naming_the_start_row_settles_it_while_the_row_is_still_pending(world, engine):
    _owe(world)
    world.add("m-1")
    await world.channel.deliver(world.uid)
    _confirm(world)  # the start row m-1 is written and sent, but its acceptance is not recorded yet

    await _route(engine, world, ("agent.start", _READY_M1))

    assert _owed(world) is None and world.states()["m-1"] == "pending"


@pytest.mark.parametrize("state", ["refused", "covered"])
async def test_agent_start_ready_naming_a_refused_or_covered_row_changes_nothing(world, engine, state):
    await _start_after_clear(world)
    _set_row(world, "m-1", state=state)

    await _route(engine, world, ("agent.start", _READY_M1))

    assert _owed(world) == "start"


async def test_a_ready_naming_a_deadline_lost_start_row_is_ignored_and_the_next_send_recovers(world, engine):
    await _start_after_clear(world)
    _set_row(world, "m-1", updated_at=utcnow() - timedelta(seconds=AGENT_START_DEADLINE_S + 5))
    await world.channel.deliver(world.uid)
    assert world.states()["m-1"] == "lost" and _owed(world) == "start"

    await _route(engine, world, ("agent.start", _READY_M1))
    assert _owed(world) == "start" and world.states()["m-1"] == "lost"  # ignored: not the start row any more

    world.add("m-2")
    world.host.agent_recorded = True  # the host did start the agent for m-1
    await world.channel.deliver(world.uid)
    assert _kinds_and_ids(world)[-1] == ("session.agent", "m-2")
    await _route(engine, world, *_host_events(world))  # message.refused already_started of m-2
    assert _owed(world) == "reset"


async def test_a_ready_naming_an_older_lost_input_is_ignored(world, engine):
    world.add("m-old")
    _set_row(world, "m-old", state="lost", attempts=1)
    await _start_after_clear(world)

    await _route(engine, world, ("agent.start", {**_READY_M1, "input_message_id": "m-old"}))

    assert _owed(world) == "start"


async def test_a_cancelled_turn_end_of_the_start_row_ends_it_and_keeps_the_start_owed(world, engine):
    await _start_after_clear(world)

    await _route(engine, world, ("agent.turn_end", {"stopReason": "cancelled", "input_message_id": "m-1"}))

    assert world.states()["m-1"] == "lost" and _owed(world) == "start"


async def test_the_start_deadline_outlasts_the_host_load_timeout(world):
    """The host waits up to ``LOAD_TIMEOUT`` (400 s, ``session_host.handler``) for the agent session to open, so an
    accepted start is not ended before that."""
    assert AGENT_START_DEADLINE_S > 400


async def test_agent_start_ready_settles_once_and_a_replay_changes_nothing(world, engine):
    await _start_after_clear(world)
    assert pending_reset.on_agent_start(engine, world.sid, _READY_M1) is True

    assert pending_reset.on_agent_start(engine, world.sid, _READY_M1) is False
    assert _owed(world) is None


async def test_an_agent_start_ready_when_nothing_is_owed_changes_nothing(world, engine):
    await _route(engine, world, ("agent.start", _READY_M1))
    assert _owed(world) is None


async def test_a_failed_first_start_ends_its_row_at_agent_start_failed_and_the_next_message_starts_again(world, engine):
    await _start_after_clear(world, "failed", "ready")
    world.add("m-2")
    failure_events = _host_events(world)  # agent.start failed, session.phase setup_done, the error turn_end
    await _route(engine, world, *failure_events[:2])

    assert world.states()["m-1"] == "lost" and _owed(world) == "start"
    await world.channel.deliver(world.uid)
    assert _kinds_and_ids(world)[2:] == [("session.agent", "m-2")]  # a new id; no second reset, no resend of m-1
    assert world.states()["m-2"] == "accepted"

    await _route(engine, world, *failure_events[2:])  # the error turn_end of m-1: its row is spent, m-2 is not named
    assert world.states()["m-2"] == "accepted" and _owed(world) == "start"
    await _route(engine, world, *_host_events(world))  # agent.start ready of m-2
    assert _owed(world) is None
    assert _reset_kinds(world.host) == ["session.reset", "session.agent", "session.agent"]


async def test_the_next_message_after_a_failed_start_takes_it_when_none_was_waiting(world, engine):
    await _start_after_clear(world, "failed", "ready")
    await _route(engine, world, *_host_events(world))
    await world.channel.deliver(world.uid)
    assert _reset_kinds(world.host) == ["session.reset", "session.agent"]

    world.add("m-2")
    await world.channel.deliver(world.uid)

    assert _kinds_and_ids(world)[2:] == [("session.agent", "m-2")]


async def test_an_error_turn_end_of_another_message_changes_nothing(world, engine):
    await _start_after_clear(world)

    await _route(engine, world, ("agent.turn_end", {"stopReason": "error", "input_message_id": "m-9"}))
    await _route(engine, world, ("agent.turn_end", {"stopReason": "end_turn"}))

    assert world.states()["m-1"] == "accepted" and _owed(world) == "start"


async def test_an_already_started_refusal_of_the_retry_leads_to_a_reset_then_the_agent_again(world, engine):
    await _start_after_clear(world, "failed_recorded", "ready")
    world.add("m-2")
    await _route(engine, world, *_host_events(world))
    await world.channel.deliver(world.uid)
    assert _kinds_and_ids(world)[2:] == [("session.agent", "m-2")]  # refused already_started by the host
    world.add("m-3")

    await _route(engine, world, *_host_events(world))  # message.refused of m-2

    assert _owed(world) == "reset"
    await world.channel.deliver(world.uid)
    assert _kinds_and_ids(world)[3] == ("session.reset", _rid(world, 1))  # the next row of the epoch
    _confirm(world)
    await world.channel.deliver(world.uid)
    assert _kinds_and_ids(world)[4:] == [("session.agent", "m-3")]


@pytest.mark.parametrize("code", ["invalid", "unsupported"])
async def test_another_refusal_of_the_agent_start_releases_the_hold(world, engine, code):
    await _start_after_clear(world)
    world.add("m-2")

    await _route(
        engine,
        world,
        ("message.refused", {"message_id": "m-1", "error": {"code": code, "message": "x", "retryable": False}}),
    )

    assert world.states()["m-1"] == "lost" and _owed(world) == "start"
    await world.channel.deliver(world.uid)
    assert _kinds_and_ids(world)[2:] == [("session.agent", "m-2")]


async def test_a_refusal_of_another_message_leaves_the_hold(world, engine):
    await _start_after_clear(world)

    await _route(engine, world, ("message.refused", {"message_id": "m-9", "error": {"code": "invalid"}}))

    assert world.states()["m-1"] == "accepted"


async def test_an_immediate_refusal_of_the_agent_start_releases_the_hold(world):
    _owe(world)
    world.add("m-1")
    await world.channel.deliver(world.uid)
    _confirm(world)
    world.host.script("messages", 422)

    await world.channel.deliver(world.uid)

    assert world.states()["m-1"] == "refused" and _owed(world) == "start"


async def test_session_stopped_releases_the_hold(world, engine):
    await _start_after_clear(world)
    router, hooks = _router(engine)
    hooks.session_stopped = AsyncMock()
    router._sessions.open_binding = Mock(return_value=Mock(actor_name="cm-actor"))

    await router._session_stopped(world.sid, _event_row("session.stopped", 7, {}, world.sid))

    assert world.states()["m-1"] == "lost" and _owed(world) == "start"
    hooks.session_stopped.assert_awaited_once()


async def test_a_new_stream_releases_the_hold(world, engine):
    await _start_after_clear(world)
    with Session(engine) as db:
        assert pending_reset.release_agent_start(db, world.sid) is True
        db.commit()
    assert world.states()["m-1"] == "lost" and _owed(world) == "start"
    with Session(engine) as db:
        assert pending_reset.release_agent_start(db, world.sid) is False  # nothing left to release


async def test_a_resend_of_the_unanswered_agent_start_keeps_its_id(world):
    _owe(world)
    world.add("m-1")
    await world.channel.deliver(world.uid)
    _confirm(world)
    world.host.script("messages", 503, {"code": "unavailable"})
    await world.channel.deliver(world.uid)
    world.add("m-0b")  # a later message does not take the start from the unanswered one

    await world.channel.deliver(world.uid)

    assert _kinds_and_ids(world)[1:] == [("session.agent", "m-1")]


async def test_a_successful_turn_end_of_the_agent_start_settles_the_obligation(world, engine):
    await _start_after_clear(world)

    await _route(engine, world, ("agent.turn_end", {"stopReason": "end_turn", "input_message_id": "m-1"}))

    assert _owed(world) is None


async def test_an_accepted_agent_start_never_answered_is_released_past_its_deadline(world):
    """The delivery pass ends a start unanswered for ``AGENT_START_DEADLINE_S``; ``reset_owed`` stays ``start``."""
    await _start_after_clear(world)
    world.add("m-2")
    await world.channel.deliver(world.uid)
    assert world.states()["m-1"] == "accepted" and world.states()["m-2"] == "pending"  # within the deadline

    _set_row(world, "m-1", updated_at=utcnow() - timedelta(seconds=AGENT_START_DEADLINE_S + 5))
    await world.channel.deliver(world.uid)

    assert world.states()["m-1"] == "lost" and _owed(world) == "start"
    assert _kinds_and_ids(world)[2:] == [("session.agent", "m-2")]  # the next message starts the agent again


async def test_a_covered_start_counts_as_ended(world):
    await _start_after_clear(world)
    _set_row(world, "m-1", state="covered")
    world.add("m-2")

    await world.channel.deliver(world.uid)

    assert _kinds_and_ids(world)[2:] == [("session.agent", "m-2")]


def _host_works(world, ordinal: int = 1) -> None:
    """The host's own newest ``agent.state`` says ``work``: it holds an agent (``host_holds_agent``)."""
    with Session(world.engine) as db:
        db.add(
            CodeMinionsSessionEvent(
                session_id=world.sid,
                origin=EventOrigin.HOST,
                time=utcnow(),
                source="agent",
                kind="agent.state",
                ordinal=ordinal,
                seq=ordinal,
                generation=1,
                payload={"state": "work", "turn": "t"},
            )
        )
        db.commit()


def _reset_wire(epoch: int) -> list[tuple[str, dict]]:
    return [
        ("session.interrupt", {"drop_approvals": True, "stop_background": True, "stop_reason": "session_stopped"}),
        ("session.reset", {"reset_epoch": epoch}),
    ]


async def test_the_reset_row_carries_the_reset_epoch_it_asks_the_host_to_persist(world):
    _owe(world, epoch=3)
    _host_works(world)

    await world.channel.deliver(world.uid)

    assert _wire(world) == _reset_wire(3)


async def test_a_host_that_does_not_report_work_gets_no_input_less_reset_and_a_send_starts_the_agent(world):
    """S1: a sleeping or woken host reports no ``work`` agent state; the reset waits for the first input."""
    _owe(world)

    await world.channel.deliver(world.uid)
    assert world.host.received == [] and _reset_rows(world) == []

    world.add("m-1")
    await world.channel.deliver(world.uid)
    assert _wire(world) == _reset_wire(1)
    _confirm(world)
    await world.channel.deliver(world.uid)
    assert _raw_kinds_and_ids(world)[2] == ("session.agent", "m-1")


@pytest.mark.parametrize("how", ["hello_due", "step", "claimed_at"])
async def test_a_clear_during_a_hello_or_a_step_is_repaired_by_the_next_pass(world, how):
    _owe(world)
    _host_works(world)
    _no_idle_host(world, how)
    await world.channel.deliver(world.uid)
    assert world.host.received == []

    world.update_binding(hello_due=False, claimed_at=utcnow())
    world.update_session(
        snapshot_in_progress=None, snapshot_step=None, step_since=None, step_kind=None, step_message_id=None
    )
    await world.channel.deliver(world.uid)

    assert _wire(world) == _reset_wire(1)


async def test_a_lost_epoch_row_is_not_written_again_for_a_holding_host_with_no_input(world):
    _owe(world)
    _host_works(world)
    await world.channel.deliver(world.uid)
    with Session(world.engine) as db:
        outbox_repo.lose_reset_rows(db, world.sid)
        db.commit()
    sent = len(world.host.received)

    await world.channel.deliver(world.uid)

    assert len(world.host.received) == sent and len(_reset_rows(world)) == 1


# --- an owed reset reaches a live host with no input waiting (EPMCDME-19144, finding 165cd751) -------------------------


async def test_an_owed_reset_goes_to_a_claimed_work_host_with_no_input_and_ends_its_turn(world):
    _owe(world)
    _host_works(world)

    await world.channel.deliver(world.uid)

    assert _wire(world) == _reset_wire(1)
    rows = _rows(world)
    interrupt, reset = rows[0], rows[1]
    assert interrupt.ordinal < reset.ordinal
    assert interrupt.message_id == interrupt_message_id(reset.message_id)
    assert reset.message_id == _rid(world, 0)

    _confirm(world)
    await world.channel.deliver(world.uid)
    assert _owed(world) == "start"
    assert len(world.host.received) == 2  # nothing more is sent

    world.add("m-1")  # AC4: the next input starts the agent
    await world.channel.deliver(world.uid)
    assert _raw_kinds_and_ids(world)[2] == ("session.agent", "m-1")


async def test_an_input_added_right_after_the_clear_goes_after_the_interrupt_and_the_reset(world):
    _owe(world)
    world.add("m-1")

    await world.channel.deliver(world.uid)
    assert [k for k, _ in _raw_kinds_and_ids(world)] == ["session.interrupt", "session.reset"]
    _confirm(world)
    await world.channel.deliver(world.uid)

    assert [k for k, _ in _raw_kinds_and_ids(world)] == ["session.interrupt", "session.reset", "session.agent"]


def _no_idle_host(world, how: str) -> None:
    if how == "claimed_at":
        world.update_binding(claimed_at=None)
    elif how == "hello_due":
        world.update_binding(hello_due=True)
    elif how == "step":
        world.update_session(
            snapshot_in_progress=world.snapshot(),
            snapshot_step=SnapshotStep.HOST,
            step_since=utcnow(),
            step_kind=CHECKPOINT_KIND,
            step_message_id="control",
        )
    elif how == "starting":
        world.update_session(state="starting", phase="setup")
    else:
        world.update_session(state=how)


@pytest.mark.parametrize(
    "how",
    [
        SessionState.SUSPENDED,
        SessionState.SUSPENDING,
        SessionState.RESUMING,
        SessionState.STOPPING,
        SessionState.STOPPED,
        "starting",
        "claimed_at",
        "hello_due",
        "step",
    ],
)
async def test_an_owed_reset_with_no_input_is_not_sent_to_a_host_that_is_not_idle(world, how):
    _owe(world)
    _no_idle_host(world, how)

    await world.channel.deliver(world.uid)

    assert _reset_rows(world) == []
    assert world.host.received == []


@pytest.mark.parametrize("refusal", ["stopped", "unsupported"])
async def test_a_refused_input_less_reset_is_not_sent_again_until_a_new_send_or_clear(world, refusal):
    _owe(world)
    _host_works(world)
    await world.channel.deliver(world.uid)
    assert pending_reset.on_refused(world.engine, world.sid, _rid(world, 0), refusal) is True

    assert _owed(world) == "reset" and world.states()[_rid(world, 0)] == "refused"
    for _ in range(3):
        await world.channel.deliver(world.uid)
    assert len(_reset_rows(world)) == 1

    world.add("m-2")  # a new input tries the reset again
    await world.channel.deliver(world.uid)
    assert [r.message_id for r in _reset_rows(world)] == [_rid(world, 0), _rid(world, 1)]


async def test_with_the_flag_off_a_clear_still_ends_the_running_turn_of_a_claimed_work_host(world):
    _owe(world)  # the Clear itself sends nothing, with the flag on or off: only the obligation is written
    _host_works(world)
    assert world.host.received == [] and _owed(world) == "reset"

    await world.channel.deliver(world.uid)

    assert _wire(world) == _reset_wire(1)


async def test_an_owed_reset_with_no_input_arriving_in_the_window_is_delivered_as_before(world):
    """AC2: nothing arrives between the unlocked read and the session lock; the interrupt and the reset go as ever."""
    _owe(world)
    _host_works(world)

    await world.channel.deliver(world.uid)

    assert "session.reset" in world.host.received_kinds()


# --- a host that was asleep at the Clear gets no input-less reset (EPMCDME-19144 S1, AC1-AC4) ---------------------------


def _store_event(
    world, ordinal: int, stored_at, kind: str = "agent.message", payload: dict | None = None
) -> CodeMinionsSessionEvent:
    """A host event stored at ``stored_at`` with the given ordinal (the cut of the Clear, or an answer of the host)."""
    with Session(world.engine) as db:
        event = _event_row(kind, ordinal, payload or {}, world.sid)
        event.origin, event.stored_at, event.time, event.source = EventOrigin.HOST, stored_at, stored_at, "agent"
        db.add(event)
        db.commit()
        db.refresh(event)
        db.expunge(event)
        return event


def _woken(world, *, stored_before: timedelta = timedelta(minutes=5)) -> None:
    """A Clear of a sleeping chat: the reset is owed, the newest event (the cut) is older than the wake (``state_since``),
    and the woken host was asked for a workspace snapshot (one accepted row)."""
    _owe(world)
    _store_event(world, 7, utcnow() - stored_before)
    world.update_session(reset_seq=7, state_since=utcnow())
    world.add("snap-1", "workspace.snapshot")
    _set_row(world, "snap-1", state="accepted")


async def test_a_host_woken_after_the_clear_is_not_sent_the_input_less_reset(world):
    _woken(world)

    await world.channel.deliver(world.uid)

    assert [r.kind for r in _rows(world)] == ["workspace.snapshot"]
    assert world.host.received_kinds() == []
    assert _owed(world) == "reset"


async def test_the_first_input_of_a_woken_host_sends_the_interrupt_the_reset_then_the_agent(world):
    _woken(world)
    await world.channel.deliver(world.uid)
    assert world.host.received == []  # nothing before the input

    world.add("m-1")
    await world.channel.deliver(world.uid)
    assert [k for k, _ in _raw_kinds_and_ids(world)] == ["session.interrupt", "session.reset"]
    _confirm(world)
    await world.channel.deliver(world.uid)

    assert _raw_kinds_and_ids(world)[2] == ("session.agent", "m-1")
    assert {r.message_id: r.kind for r in _rows(world)}["m-1"] == "session.message"


async def test_a_new_stream_after_the_reset_of_a_woken_host_still_starts_the_agent_under_its_own_id(
    world, engine, router
):
    _woken(world)
    world.add("m-1")
    await world.channel.deliver(world.uid)
    _confirm(world)
    await world.channel.deliver(world.uid)
    assert _raw_kinds_and_ids(world)[2] == ("session.agent", "m-1")

    sessions = CodeMinionsSessionRepository(engine=engine)  # the host moved: a hello on its new stream
    runner = HelloRunner(
        router.client(), router.address_of, sessions, CodeMinionsEventRepository(engine=engine), engine=engine
    )
    world.host.restart()
    sessions.mark_hello_due(world.binding_id)
    assert await runner.run_hello(world.sid) == HelloOutcome.OPENED
    assert _owed(world) == "start"

    world.add("m-2")
    await world.channel.deliver(world.uid)

    starts = [m for m in _raw_kinds_and_ids(world) if m[0] == "session.agent"]
    assert starts[-1] == ("session.agent", "m-1") and len(starts) == 2  # the start goes again, never plain
    assert "session.message" not in world.host.received_kinds()


# --- host events that arrive before the row is accepted still settle (EPMCDME-19144 S1, AC5) --------------------------


def _host_answers_during_send(world, engine, sent_kind: str, *events: tuple[str, dict]) -> None:
    """The host's events (stored, then routed like the ingest does) reach the backend before ``_record_answer`` marks
    the row it answers as accepted: the answer is stored while the send of ``sent_kind`` is still in flight."""
    router, _ = _router(engine)
    original = world.channel._send

    async def send(sid, target, row):
        error = await original(sid, target, row)
        if row.kind == sent_kind and error is None:
            for kind, payload in events:
                world._ordinal = getattr(world, "_ordinal", 100) + 1
                stored = _store_event(world, world._ordinal, utcnow() + timedelta(seconds=1), kind, payload)
                await router._route_row(world.sid, stored)
        return error

    world.channel._send = send


async def test_a_reset_done_stored_before_the_reset_row_is_accepted_still_confirms_it(world, engine):
    _owe(world)
    world.add("m-1")
    _host_answers_during_send(
        world, engine, "session.reset", ("session.reset.done", {"reset_id": _rid(world, 0), "reset_epoch": 1})
    )

    await world.channel.deliver(world.uid)

    assert _owed(world) == "start"


@pytest.mark.parametrize(
    ("event", "owed", "state"),
    [
        (("agent.start", {"state": "ready", "mode": "new", "input_message_id": "m-1"}), None, "accepted"),
        (("agent.turn_end", {"stopReason": "end_turn", "input_message_id": "m-1"}), None, "accepted"),
        (("agent.turn_end", {"stopReason": "error", "input_message_id": "m-1"}), "start", "lost"),
    ],
    ids=["agent_start", "turn_end_success", "turn_end_error"],
)
async def test_an_agent_answer_stored_before_the_start_row_is_accepted_still_settles_it(
    world, engine, event, owed, state
):
    _owe(world)
    world.add("m-1")
    await world.channel.deliver(world.uid)
    _confirm(world)
    _host_answers_during_send(world, engine, "session.agent", event)

    await world.channel.deliver(world.uid)

    assert _owed(world) == owed and world.states()["m-1"] == state


async def test_an_accepted_write_does_not_read_stored_events_so_an_unrouted_reset_done_settles_nothing(world, engine):
    """No second path (EPMCDME-19144 AC5): a done stored but never routed is not found by the accepted write."""
    _owe(world)
    world.add("m-1")
    original = world.channel._send

    async def send(sid, target, row):
        error = await original(sid, target, row)
        if row.kind == "session.reset" and error is None:  # stored, routing skipped
            _store_event(
                world,
                5,
                utcnow() + timedelta(seconds=1),
                "session.reset.done",
                {"reset_id": _rid(world, 0), "reset_epoch": 1},
            )
        return error

    world.channel._send = send

    await world.channel.deliver(world.uid)

    assert world.states()[_rid(world, 0)] == "accepted" and _owed(world) == "reset"


# --- start with no message, and stale accepted rows (EPMCDME-19144 S1, AC6-AC8) -----------------------------------------


def _confirmed_at(world, confirmed_at, *, ordinal: int = 5) -> None:
    """The reset confirmed at ``confirmed_at``: ``reset_owed`` start, the confirming event stored at that moment."""
    _store_event(world, ordinal, confirmed_at, "session.reset.done")
    world.update_session(reset_epoch=1, reset_owed="start")


def _add_accepted(world, message_id: str, updated_at) -> None:
    world.add(message_id)
    _set_row(world, message_id, state="accepted", updated_at=updated_at)


async def test_a_start_owed_with_no_message_goes_with_the_next_message_as_the_agent(world):
    world.update_session(reset_epoch=1, reset_owed="start")
    await world.channel.deliver(world.uid)
    assert world.host.received == []  # nothing is owed from the host and nothing to send

    world.add("m-1")
    await world.channel.deliver(world.uid)

    assert _raw_kinds_and_ids(world) == [("session.agent", "m-1")]
    assert {r.message_id: r.kind for r in _rows(world)}["m-1"] == "session.message"


async def test_an_accepted_message_row_after_the_confirming_reset_done_is_a_start_in_flight(world):
    _confirmed_at(world, utcnow() - timedelta(minutes=1))
    _add_accepted(world, "m-1", utcnow())
    world.add("m-2")

    await world.channel.deliver(world.uid)

    assert world.states()["m-1"] == "accepted" and world.states()["m-2"] == "pending"
    assert world.host.received == []


async def test_with_no_event_at_the_confirmation_every_accepted_message_row_counts(world):
    world.update_session(reset_epoch=1, reset_owed="start")  # what ``_confirm`` writes: no event row
    _add_accepted(world, "m-old", utcnow() - timedelta(seconds=90))
    world.add("m-2")

    await world.channel.deliver(world.uid)

    assert world.states()["m-old"] == "accepted" and world.host.received == []


async def test_a_second_send_waits_for_the_start_in_flight_then_goes_as_the_agent_under_its_own_id(world):
    _confirmed_at(world, utcnow() - timedelta(minutes=1))
    _add_accepted(world, "m-1", utcnow())
    world.add("m-2")

    await world.channel.deliver(world.uid)  # the start in flight holds the send
    assert world.states() == {"m-1": "accepted", "m-2": "pending"}
    assert world.host.received == []

    _set_row(world, "m-1", updated_at=utcnow() - timedelta(seconds=AGENT_START_DEADLINE_S + 5))
    await world.channel.deliver(world.uid)  # the start expired

    assert world.states()["m-1"] == "lost"
    assert _raw_kinds_and_ids(world) == [("session.agent", "m-2")]
    assert "session.message" not in world.host.received_kinds()


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and "reset" in r.getMessage()]


def _assert_one_warning(caplog, world, reason: str, count: int) -> None:
    (line,) = _warnings(caplog)
    assert world.sid in line and f"reason={reason}" in line and f"attempts={count}" in line
    assert "m-1" not in line and "text" not in line


@pytest.fixture
def warned(caplog):
    codemie_logger.addHandler(caplog.handler)  # the application logger does not propagate to the root
    yield caplog
    codemie_logger.removeHandler(caplog.handler)


def _fail_input_less(world, how: str) -> None:
    """Fail the sent input-less reset by an ``unsupported`` ("refused") or a ``stopped`` refusal."""
    code = "unsupported" if how == "refused" else how
    assert pending_reset.on_refused(world.engine, world.sid, _rid(world, 0), code) is True


@pytest.mark.parametrize("how", ["refused", "stopped"])
async def test_an_input_less_failed_reset_warns_once_stays_owed_and_is_not_sent_again(world, warned, how):
    _owe(world)
    _host_works(world)
    await world.channel.deliver(world.uid)
    _fail_input_less(world, how)

    _assert_one_warning(warned, world, how, 1)
    assert _owed(world) == "reset" and world.states()[_rid(world, 0)] == "refused"
    for _ in range(3):
        await world.channel.deliver(world.uid)
    assert len(_reset_rows(world)) == 1
    assert len(_warnings(warned)) == 1

    world.add("m-2")  # a new input is held and the reset is sent again
    await world.channel.deliver(world.uid)
    assert len(_reset_rows(world)) == 2 and world.states()["m-2"] == "pending"


async def test_a_failed_reset_with_held_inputs_logs_no_input_less_warning(world, warned):
    first = await _send_reset(world)

    pending_reset.on_refused(world.engine, world.sid, first, "stopped")

    assert world.states()["m-1"] == "pending" and _warnings(warned) == []


@pytest.mark.parametrize("how", ["refused", "stopped"])
async def test_a_new_clear_after_an_input_less_failed_reset_arms_it_again(world, how):
    """AC5: after an input-less failure of any kind, a new Clear re-arms the reset."""
    _owe(world)
    _host_works(world)
    await world.channel.deliver(world.uid)
    _fail_input_less(world, how)
    await world.channel.deliver(world.uid)
    assert len(_reset_rows(world)) == 1

    _owe(world, epoch=2)  # the new Clear: a new epoch, so the rows of the older one do not count
    await world.channel.deliver(world.uid)

    assert [r.message_id for r in _reset_rows(world)] == [_rid(world, 0), _rid(world, 0, epoch=2)]


# --- advisories of the S1 review (EPMCDME-19144) -------------------------------------------------------------------


def _live_silent_host(world, *, ended_at) -> None:
    """The host woke after the newest event of the Clear (``reset_seq``), then its running turn input was ended."""
    _owe(world)
    _store_event(world, 7, utcnow() - timedelta(minutes=5))
    world.update_session(reset_seq=7, state_since=utcnow() - timedelta(minutes=1))
    world.add("m-1")
    _set_row(world, "m-1", state="lost", updated_at=ended_at)


async def test_a_host_asleep_at_the_clear_with_an_input_lost_before_the_wake_is_not_sent_the_reset(world):
    _live_silent_host(world, ended_at=utcnow() - timedelta(minutes=2))

    await world.channel.deliver(world.uid)

    assert world.host.received == []


_READY_NEW = {"state": "ready", "mode": "new", "agent": "claude", "model": None, "input_message_id": "m-1"}


async def test_an_agent_start_naming_an_older_start_does_not_settle_this_start(world):
    _confirmed_at(world, utcnow() - timedelta(minutes=5), ordinal=5)
    _store_event(
        world, 6, utcnow() - timedelta(seconds=60), "agent.start", {**_READY_NEW, "input_message_id": "m-0"}
    )  # a late answer of an older start
    world.add("m-1")

    await world.channel.deliver(world.uid)

    assert _owed(world) == "start" and world.states()["m-1"] == "accepted"


async def test_an_agent_start_stored_while_this_send_is_in_flight_settles_the_start(world, engine):
    _confirmed_at(world, utcnow() - timedelta(minutes=5), ordinal=5)
    world.add("m-1")
    _host_answers_during_send(world, engine, "session.agent", ("agent.start", _READY_NEW))

    await world.channel.deliver(world.uid)

    assert _owed(world) is None and world.states()["m-1"] == "accepted"


async def test_a_start_owed_with_no_row_starts_the_next_message_and_settles(world, engine):
    _confirmed_at(world, utcnow())

    await world.channel.deliver(world.uid)
    assert world.host.received == []

    world.add("m-2")
    await world.channel.deliver(world.uid)
    assert _raw_kinds_and_ids(world) == [("session.agent", "m-2")]
    assert {r.message_id: r.kind for r in _rows(world)}["m-2"] == "session.message"

    await _route(engine, world, ("agent.start", {**_READY_M1, "input_message_id": "m-2"}))

    assert _owed(world) is None and world.states()["m-2"] == "accepted"


# --- AC8: every row of the transition table, driven through the real handlers --------------------------------------


def _clear(world, engine) -> None:
    """The Clear of the chat (``CodeMinionClear``) on the world's session, in its own transaction."""
    SQLModel.metadata.create_all(engine, tables=[*DECISION_TABLES, CodeMinionsPendingAnswer.__table__])
    with engine.begin() as connection:
        connection.exec_driver_sql("INSERT OR IGNORE INTO conversations (id) VALUES ('c-walk')")
    world.update_session(conversation_id="c-walk")
    with Session(engine) as db:
        CodeMinionClear().clear_in(db, SimpleNamespace(id="c-walk"))
        db.commit()


def _hello(world, hello_epoch: int) -> bool:
    with Session(world.engine) as db:
        moved = pending_reset.on_hello(db, world.sid, hello_epoch)
        db.commit()
        return moved


async def _in_reset(world) -> str:
    return await _send_reset(world)


async def _in_start(world) -> None:
    await _start_after_clear(world)


async def _walk_clear_from_null(world, engine):
    _host_works(world)
    _clear(world, engine)
    assert [r.message_id for r in _reset_rows(world)][-1] == _rid(world, 0, epoch=1)  # the Clear wrote the rows


async def _walk_clear_from_reset(world, engine):
    await _in_reset(world)
    _clear(world, engine)


async def _walk_clear_from_start(world, engine):
    await _in_start(world)
    _clear(world, engine)


async def _walk_hello_behind_from_null(world, engine):
    world.update_session(reset_epoch=2, reset_owed=None)
    assert _hello(world, 1) is True


async def _walk_hello_behind_from_start(world, engine):
    await _in_start(world)
    assert _hello(world, 0) is True


async def _walk_hello_current(world, engine):
    _owe(world)
    assert _hello(world, 1) is True


async def _walk_reset_done(world, engine):
    first = await _in_reset(world)
    await _route(engine, world, ("session.reset.done", {"reset_id": first, "reset_epoch": 1}))


async def _refuse_reset(world, engine, error: dict) -> None:
    first = await _in_reset(world)
    await _route(engine, world, ("message.refused", {"message_id": first, "error": error}))


async def _walk_refused_snapshot(world, engine):
    await _refuse_reset(world, engine, {"code": "busy", "cause": "snapshot"})


async def _walk_refused_busy(world, engine):
    await _refuse_reset(world, engine, {"code": "busy"})


async def _walk_refused_final(world, engine):
    await _refuse_reset(world, engine, {"code": "internal"})


async def _walk_start_event(world, engine, kind: str, payload: dict):
    await _in_start(world)
    await _route(engine, world, (kind, payload))


async def _walk_start_ready(world, engine):
    await _walk_start_event(world, engine, "agent.start", _READY_M1)


async def _walk_turn_end_ok(world, engine):
    await _walk_start_event(world, engine, "agent.turn_end", {"input_message_id": "m-1", "stopReason": "end_turn"})


async def _walk_start_failed(world, engine):
    await _walk_start_event(world, engine, "agent.start", {"state": "failed", "mode": "new", "input_message_id": "m-1"})


async def _walk_already_started(world, engine):
    await _walk_start_event(
        world, engine, "message.refused", {"message_id": "m-1", "error": {"code": pending_reset.ALREADY_STARTED}}
    )


async def _walk_start_refused(world, engine):
    await _walk_start_event(world, engine, "message.refused", {"message_id": "m-1", "error": {"code": "internal"}})


async def _walk_stopped(world, engine):
    await _in_start(world)
    router, hooks = _router(engine)
    hooks.session_stopped = AsyncMock()
    router._sessions.open_binding = Mock(return_value=Mock(actor_name="cm-actor"))
    await router._session_stopped(world.sid, _event_row("session.stopped", 7, {}, world.sid))


# One driver per row of ``TRANSITIONS``: it builds the row's from-state and delivers the row's event.
_WALK = {
    (None, pending_reset.EV_CLEAR): _walk_clear_from_null,
    (None, pending_reset.EV_HELLO_BEHIND): _walk_hello_behind_from_null,
    ("start", pending_reset.EV_HELLO_BEHIND): _walk_hello_behind_from_start,
    ("reset", pending_reset.EV_RESET_DONE): _walk_reset_done,
    ("reset", pending_reset.EV_HELLO_CURRENT): _walk_hello_current,
    ("reset", pending_reset.EV_REFUSED_SNAPSHOT): _walk_refused_snapshot,
    ("reset", pending_reset.EV_REFUSED_BUSY): _walk_refused_busy,
    ("reset", pending_reset.EV_REFUSED_FINAL): _walk_refused_final,
    ("reset", pending_reset.EV_CLEAR): _walk_clear_from_reset,
    ("start", pending_reset.EV_CLEAR): _walk_clear_from_start,
    ("start", pending_reset.EV_START_READY): _walk_start_ready,
    ("start", pending_reset.EV_TURN_END_OK): _walk_turn_end_ok,
    ("start", pending_reset.EV_START_FAILED): _walk_start_failed,
    ("start", pending_reset.EV_START_ALREADY_STARTED): _walk_already_started,
    ("start", pending_reset.EV_START_REFUSED): _walk_start_refused,
    ("start", pending_reset.EV_STOPPED): _walk_stopped,
}


async def test_the_walk_has_a_driver_for_every_row_of_the_table_and_no_other():
    assert set(_WALK) == set(pending_reset.TRANSITIONS)


# What a row that keeps its state (or only moves it to the state it implies) must also have done, so a handler that
# ignored the event would not pass: the side effect the table's suffix names.
_EFFECT = {
    ("reset", pending_reset.EV_REFUSED_SNAPSHOT): lambda w: (
        [r.message_id for r in _reset_rows(w)] == [_rid(w, 0)] and w.states()[_rid(w, 0)] == "refused"
    ),
    ("reset", pending_reset.EV_REFUSED_BUSY): lambda w: [r.message_id for r in _reset_rows(w)][-1] == _rid(w, 1),
    ("reset", pending_reset.EV_REFUSED_FINAL): lambda w: w.states()["m-1"] == "refused",
    ("reset", pending_reset.EV_CLEAR): lambda w: _session(w).reset_epoch == 2 and w.states()["m-1"] == "lost",
    ("start", pending_reset.EV_CLEAR): lambda w: _session(w).reset_epoch == 2 and w.states()["m-1"] == "lost",
    ("start", pending_reset.EV_HELLO_BEHIND): lambda w: w.states()["m-1"] == "lost",
    ("start", pending_reset.EV_START_FAILED): lambda w: w.states()["m-1"] == "lost",
    ("start", pending_reset.EV_START_REFUSED): lambda w: w.states()["m-1"] == "lost",
    ("start", pending_reset.EV_STOPPED): lambda w: w.states()["m-1"] == "lost",
}


@pytest.mark.parametrize("row", sorted(pending_reset.TRANSITIONS, key=str), ids=str)
async def test_every_row_of_the_transition_table_is_reached_through_the_handlers(world, engine, row):
    """AC8: the row's event, delivered to the real handler in the row's from-state, leaves the table's next state."""
    await _WALK[row](world, engine)

    assert _owed(world) == pending_reset.TRANSITIONS[row]
    assert _EFFECT.get(row, lambda w: True)(world)


# --- the removed clock-based names stay removed (EPMCDME-19144, AC5, AC12) ------------------------------------------------

_REMOVED_NAMES = (
    "recheck_after_accept",
    "CLOCK_SKEW_S",
    "_is_stale",
    "_stale_starts",
    "_confirmed_at",
    "_cut_stored_at",
    "_input_ended_since_wake",
    "_idle_host",
    "owe_after_restore",
    "sent_at",
    "_stored_reset_done",
    "_stored_start_answers",
    "_accepted_starts",
)
_CHANNEL_PACKAGE = Path(pending_reset.__file__).parent  # ``sent_at`` may name an unrelated field elsewhere in src


def test_no_removed_clock_based_name_is_left_in_the_channel_package():
    pattern = re.compile(r"\b(" + "|".join(_REMOVED_NAMES) + r")\b")
    found = [
        f"{path.name}:{number}: {line.strip()}"
        for path in sorted(_CHANNEL_PACKAGE.glob("*.py"))
        for number, line in enumerate(path.read_text().splitlines(), 1)
        if pattern.search(line)
    ]
    assert found == []


class _CapturingSession:
    """A session double on the PostgreSQL dialect that keeps the statement it is given."""

    def __init__(self):
        self.statement = None

    def get_bind(self):
        return SimpleNamespace(dialect=postgresql.dialect())

    def exec(self, statement):
        self.statement = statement
        return SimpleNamespace(rowcount=1)


def _compiled_on_postgres(statement) -> str:
    return str(statement.compile(dialect=postgresql.dialect()))


def test_the_outbox_writers_stamp_utc_on_postgres_never_bare_now():
    db = _CapturingSession()
    outbox_repo.insert_message(db, "s", "m", "input", {})
    insert_sql = _compiled_on_postgres(db.statement)
    outbox_repo.set_state(db, 1, OutboxState.ACCEPTED)
    update_sql = _compiled_on_postgres(db.statement)
    for sql in (insert_sql, update_sql):
        assert "timezone(" in sql
        assert "now()" not in re.sub(r"timezone\(%\(timezone_\d+\)s, now\(\)\)", "", sql)


def test_db_now_reads_an_aware_value_as_the_utc_instant():
    from codemie.service.codeminions.channel.reset_marks import db_now

    moment = datetime(2026, 12, 19, 15, 0, tzinfo=timezone(timedelta(hours=3)))
    fake = SimpleNamespace(exec=lambda _statement: SimpleNamespace(one=lambda: moment))
    assert db_now(fake) == datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
