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

"""Routing of the stored-but-not-acked event window to the lifecycle hooks (spec "Routing", AC5)."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import update
from sqlmodel import Session, SQLModel, select

from codemie.configs import config
from codemie.repository import codeminions_outbox_repository as outbox_repo
from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository, SnapshotStart
from codemie.rest_api.models.codeminions import (
    CodeMinionsOwnerLease,
    CodeMinionsBinding,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsEventCounter,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    OutboxState,
    SessionState,
    SnapshotReason,
    SnapshotStep,
    utcnow,
)
from codemie.rest_api.security.user import User
from codemie.service.codeminions.channel import fence
from codemie.service.codeminions.channel.outbox import (
    CHECKPOINT_KIND,
    ControlMessage,
    checkpoint_retry_message_id,
    control_message_id,
    interrupt_message_id,
)
from codemie.service.codeminions.channel.routing import EventRouter
from codemie.service.codeminions.sessions.service import CodeMinionsSessionService, StartRequest
from codemie.service.codeminions.sessions.snapshots import HOST_QUIESCE_WAIT_S
from tests.codemie.service.codeminions.sessions.conftest import (
    DrainingSnapshotEngine,
    FakeHostChannel,
    FakePort,
    FakeRuntime,
    outbox_rows,
)
from tests.codemie.service.codeminions.loop_guard import watch_loop
from tests.codemie.sqlite_harness import constrained_sqlite_engine
from tests.codemie.codeminions_approval_rows import DECISION_TABLES

pytestmark = pytest.mark.asyncio

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsOutboxMessage.__table__,
    *DECISION_TABLES,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsOwnerLease.__table__,
]
USER = User(id="admin-1", username="admin")
STREAM = "st-1"


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def repo(engine):
    return CodeMinionsSessionRepository(engine=engine)


@pytest.fixture
def events(engine):
    return CodeMinionsEventRepository(engine=engine)


def _event(seq: int, kind: str, payload: dict | None = None) -> dict:
    if payload is None:
        payload = {"result": "ok"} if kind == "setup.done" else {}  # the contract requires setup.done's result
    return {
        "seq": seq,
        "time": f"2026-11-18T00:00:{seq:02d}Z",
        "kind": kind,
        "source": "host",
        "payload": payload,
    }


def _snapshots(engine, session_id: str) -> list[CodeMinionsSessionSnapshot]:
    statement = (
        select(CodeMinionsSessionSnapshot)
        .where(CodeMinionsSessionSnapshot.session_id == session_id)
        .order_by(CodeMinionsSessionSnapshot.taken_at)
    )
    with Session(engine) as db:
        return list(db.exec(statement).all())


def _accept_pending_rows(engine, session_id: str) -> None:
    """What a delivery does when the host answers 202: the pending rows turn ``accepted``."""
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsOutboxMessage)
            .where(
                CodeMinionsOutboxMessage.session_id == session_id,
                CodeMinionsOutboxMessage.state == OutboxState.PENDING,
            )
            .values(state=OutboxState.ACCEPTED)
        )
        db.commit()


class RecordingHooks:
    """Records hook calls as ``(hook, actor_name, *args)``; ``fail_on`` names hooks that raise."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.fail_on: set[str] = set()
        self.setup_results: list[str | None] = []

    async def setup_done(self, actor_name: str, ok: bool = True, result: str | None = None) -> None:
        self.setup_results.append(result)
        self._record("setup_done", actor_name, ok)

    async def checkpoint_done(self, actor_name: str, position: tuple[int, int] | None = None) -> None:
        self._record("checkpoint_done", actor_name, position)

    async def session_stopped(self, actor_name: str, position: tuple[int, int] | None = None) -> None:
        self._record("session_stopped", actor_name, position)

    async def checkpoint_busy(self, actor_name: str, message_id: str) -> None:
        self._record("checkpoint_busy", actor_name, message_id)

    def _record(self, hook: str, *args) -> None:
        self.calls.append((hook, *args))
        if hook in self.fail_on:
            raise RuntimeError("hook failed")

    def hooks(self) -> list[str]:
        return [c[0] for c in self.calls]


@pytest.fixture
def runtime():
    return FakeRuntime(FakePort())


@pytest_asyncio.fixture
async def started(repo, runtime):
    """A started session: state ``starting`` with an open binding to its actor on the fake port."""
    view = await CodeMinionsSessionService(repo, runtime, FakeHostChannel()).start(USER, StartRequest("task", {}))
    return view.id, view.actor_name


async def test_routing_a_window_twice_takes_effect_once(engine, repo, events, runtime, started, monkeypatch):
    session_id, _actor = started
    engine_hooks = DrainingSnapshotEngine(
        repo, runtime, FakeHostChannel(), CodeMinionsApprovalRepository(engine=engine)
    )
    router = EventRouter(engine_hooks, events, repo, engine=engine)
    events.open_generation(session_id, 0, STREAM, 0)
    events.store_events(session_id, 1, [_event(1, "setup.done")])

    assert await router.route_window(session_id) == 1
    _accept_pending_rows(engine, session_id)  # the host took the phase-switch checkpoint and the agent message
    events.store_events(session_id, 1, [_event(2, "checkpoint.done"), _event(3, "agent.turn_end")])
    assert await router.route_window(session_id) == 3
    assert await router.route_window(session_id) == 3

    (phase_switch,) = _snapshots(engine, session_id)  # agent.turn_end is stored and begins no snapshot (4g AC13)
    assert phase_switch.reason == SnapshotReason.PHASE_SWITCH
    assert (phase_switch.checkpoint_generation, phase_switch.checkpoint_seq) == (1, 2)
    session = repo.get(session_id)
    assert session.state == SessionState.WORK
    assert session.snapshot_in_progress is None
    (control,) = [r for r in outbox_rows(engine, session_id) if r.message_id == control_message_id(phase_switch.id)]
    assert (control.state, control.covered_generation, control.covered_seq) == (OutboxState.COVERED, 1, 2)


async def test_checkpoint_done_routed_again_after_the_stop_began_covers_the_same_rows(
    engine, repo, events, runtime, started
):
    """AR-2 / CR-006: the cover is keyed on the replied snapshot, not on the session's newest checkpoint, so a
    ``checkpoint.done`` routed a second time after the work stop began (its ``session.interrupt`` and
    ``session.checkpoint`` rows already ``accepted``) covers the same rows and leaves the stop's rows ``accepted``."""
    session_id, _actor = started
    hooks = DrainingSnapshotEngine(repo, runtime, FakeHostChannel(), CodeMinionsApprovalRepository(engine=engine))
    router = EventRouter(hooks, events, repo, engine=engine)
    events.open_generation(session_id, 0, STREAM, 0)
    events.store_events(session_id, 1, [_event(1, "setup.done")])
    assert await router.route_window(session_id) == 1
    _accept_pending_rows(engine, session_id)
    events.store_events(session_id, 1, [_event(2, "checkpoint.done"), _event(3, "agent.turn_end")])

    assert await router.route_window(session_id) == 3
    covered = {r.message_id for r in outbox_rows(engine, session_id) if r.state == OutboxState.COVERED}
    assert covered
    await hooks.drain()
    session = repo.get(session_id)
    assert session.state == SessionState.WORK
    stop_id = repo.begin_snapshot(
        session_id,
        session.version,
        SnapshotReason.STOP,
        "tag-stop",
        SnapshotStart(to_state=SessionState.STOPPING),
        message=ControlMessage(CHECKPOINT_KIND, {"reason": SnapshotReason.STOP.value}),
        interrupt=True,
        stop_reason="admin",
    )
    assert stop_id is not None
    _accept_pending_rows(engine, session_id)  # the host took the stop's interrupt and checkpoint rows

    assert await router.route_window(session_id) == 3

    rows = {r.message_id: r for r in outbox_rows(engine, session_id)}
    assert {m for m, r in rows.items() if r.state == OutboxState.COVERED} == covered
    for message_id in (interrupt_message_id(control_message_id(stop_id)), control_message_id(stop_id)):
        assert rows[message_id].state == OutboxState.ACCEPTED
    assert repo.get(session_id).step_message_id == control_message_id(stop_id)


async def test_kinds_without_a_hook_are_only_stored(engine, events, repo, started):
    session_id, actor = started
    hooks = RecordingHooks()
    router = EventRouter(hooks, events, repo, engine=engine)
    events.open_generation(session_id, 0, STREAM, 0)
    kinds = ["approval.requested", "setup.failed", "checkpoint.failed", "agent.message", "agent.turn_end"]
    events.store_events(session_id, 1, [_event(seq, kind) for seq, kind in enumerate(kinds, start=1)])

    assert await router.route_window(session_id) == 5

    assert hooks.calls == []


async def test_each_kind_reaches_its_hook_with_the_checkpoint_position(engine, events, repo, started):
    session_id, actor = started
    hooks = RecordingHooks()
    router = EventRouter(hooks, events, repo, engine=engine)
    events.open_generation(session_id, 0, STREAM, 0)
    kinds = ["setup.done", "checkpoint.done", "session.stopped"]
    events.store_events(session_id, 1, [_event(seq, kind) for seq, kind in enumerate(kinds, start=1)])

    assert await router.route_window(session_id) == 3

    assert hooks.calls == [
        ("setup_done", actor, True),
        ("checkpoint_done", actor, (1, 2)),
        ("session_stopped", actor, (1, 3)),
    ]


async def test_empty_window_or_no_position_routes_nothing(engine, events, repo, started):
    session_id, _actor = started
    hooks = RecordingHooks()
    router = EventRouter(hooks, events, repo, engine=engine)

    assert await router.route_window(session_id) is None
    events.open_generation(session_id, 0, STREAM, 0)
    events.store_events(session_id, 1, [_event(1, "setup.done")])
    events.mark_acked(session_id, 1, 1)

    assert await router.route_window(session_id) is None
    assert hooks.calls == []


async def test_hook_failure_stops_the_window_at_that_row(engine, events, repo, started, codemie_logs):
    session_id, _actor = started
    hooks = RecordingHooks()
    hooks.fail_on = {"checkpoint_done"}
    router = EventRouter(hooks, events, repo, engine=engine, max_attempts=3)
    events.open_generation(session_id, 0, STREAM, 0)
    kinds = ["setup.done", "checkpoint.done", "session.stopped"]
    events.store_events(session_id, 1, [_event(seq, kind) for seq, kind in enumerate(kinds, start=1)])

    assert await router.route_window(session_id) == 1

    assert hooks.hooks() == ["setup_done", "checkpoint_done"]
    assert "checkpoint.done seq 2 failed (attempt 1): RuntimeError" in codemie_logs.text()
    assert "hook failed" not in codemie_logs.text()


async def test_row_failing_max_attempts_times_is_skipped(engine, events, repo, started, codemie_logs):
    session_id, _actor = started
    hooks = RecordingHooks()
    hooks.fail_on = {"setup_done"}
    router = EventRouter(hooks, events, repo, engine=engine, max_attempts=2)
    events.open_generation(session_id, 0, STREAM, 0)
    events.store_events(session_id, 1, [_event(1, "setup.done"), _event(2, "session.stopped")])

    assert await router.route_window(session_id) is None
    assert await router.route_window(session_id) == 2

    assert hooks.hooks() == ["setup_done", "setup_done", "session_stopped"]
    assert "skipped setup.done seq 1 after 2 failed attempts: RuntimeError" in codemie_logs.text()


async def test_ownership_lapse_between_rows_stops_before_the_next_row_and_propagates(engine, events, repo, started):
    session_id, _actor = started
    may_send = [True]

    class LapsingHooks(RecordingHooks):
        async def setup_done(self, actor_name: str, ok: bool = True, result: str | None = None) -> None:
            await super().setup_done(actor_name, ok, result)
            may_send[0] = False

    hooks = LapsingHooks()
    router = EventRouter(hooks, events, repo, engine=engine, max_attempts=3)
    events.open_generation(session_id, 0, STREAM, 0)
    events.store_events(session_id, 1, [_event(1, "setup.done"), _event(2, "session.stopped")])

    with fence.fenced(lambda: may_send[0]):
        with pytest.raises(fence.OwnershipLapsed):
            await router.route_window(session_id)

    assert hooks.hooks() == ["setup_done"]
    assert router._attempts == {}
    assert events.position(session_id).acked_seq == 0


async def test_a_routed_window_keeps_hook_db_work_off_the_loop(engine, repo, events, runtime, started, monkeypatch):
    session_id, _actor = started
    hooks = DrainingSnapshotEngine(repo, runtime, FakeHostChannel(), CodeMinionsApprovalRepository(engine=engine))
    hooks.settle = AsyncMock(return_value=False)  # the settler is not routing's concern
    router = EventRouter(hooks, events, repo, engine=engine)
    events.open_generation(session_id, 0, STREAM, 0)
    events.store_events(session_id, 1, [_event(1, "setup.done")])

    with watch_loop() as first:
        assert await router.route_window(session_id) == 1
    _accept_pending_rows(engine, session_id)
    events.store_events(session_id, 1, [_event(2, "checkpoint.done"), _event(3, "agent.turn_end")])
    with watch_loop() as second:
        assert await router.route_window(session_id) == 3

    first.assert_clean()
    second.assert_clean()


# --- resume outcome (4c AC5): setup.done ok, session.phase, message.refused on a resume part --------------------


def _refused(seq: int, message_id: str, code: str) -> dict:
    error = {"code": code, "message": "refused", "retryable": False}
    return _event(seq, "message.refused", {"message_id": message_id, "error": error})


def _live_checkpoint_step(engine, session_id: str, message_id: str) -> None:
    """The session's live step: a ``session.checkpoint`` whose message is ``message_id``, in phase host."""
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSession)
            .where(CodeMinionsSession.id == session_id)
            .values(
                step_kind="session.checkpoint",
                step_message_id=message_id,
                step_since=utcnow(),
                snapshot_step=SnapshotStep.HOST,
            )
        )
        db.commit()


def _write_row(engine, session_id: str, message_id: str, kind: str) -> None:
    with Session(engine) as db:
        outbox_repo.insert_message(db, session_id, message_id, kind, {})
        db.commit()


@pytest.mark.parametrize(
    ("result", "ok"),
    [("ok", True), ("failed: timeout", False), ("failed: host restarted during setup", False), ("OK", False)],
)
async def test_setup_done_is_ok_only_when_its_result_is_ok(engine, events, repo, started, result, ok):
    """R-16: the contract's setup.done carries ``result`` ("ok" or "failed: <reason>"), not an ``ok`` flag."""
    session_id, actor = started
    hooks = RecordingHooks()
    router = EventRouter(hooks, events, repo, engine=engine)
    events.open_generation(session_id, 0, STREAM, 0)
    events.store_events(session_id, 1, [_event(1, "setup.done", {"result": result})])

    assert await router.route_window(session_id) == 1

    assert hooks.calls == [("setup_done", actor, ok)]


@pytest.mark.parametrize(
    ("payload", "result"),
    [({"result": "failed: clone exited 128"}, "failed: clone exited 128"), ({"result": 7}, None), ({}, None)],
)
async def test_setup_done_passes_its_result_to_the_hook(engine, events, repo, started, payload, result):
    """4h AC11: the hook gets the setup result text to log; a missing or non-string result reaches it as None."""
    session_id, actor = started
    hooks = RecordingHooks()
    router = EventRouter(hooks, events, repo, engine=engine)
    events.open_generation(session_id, 0, STREAM, 0)
    events.store_events(session_id, 1, [_event(1, "setup.done", payload)])

    assert await router.route_window(session_id) == 1

    assert hooks.calls == [("setup_done", actor, False)]
    assert hooks.setup_results == [result]


async def test_session_phase_and_an_invalid_refusal_are_only_stored(engine, events, repo, started):
    """Fork is out of S0 (AC6): ``session.phase`` and a ``message.invalid`` refusal reach no hook."""
    session_id, actor = started
    _write_row(engine, session_id, "m-start", "session.start")
    hooks = RecordingHooks()
    router = EventRouter(hooks, events, repo, engine=engine)
    events.open_generation(session_id, 0, STREAM, 0)
    batch = [
        _event(1, "session.phase", {"phase": "work"}),
        _refused(2, "m-start", "message.invalid"),
        _event(3, "setup.done"),
    ]
    events.store_events(session_id, 1, batch)

    assert await router.route_window(session_id) == 3

    assert hooks.calls == [("setup_done", actor, True)]


@pytest.mark.parametrize("error", ["busy", ["busy"], 7])
async def test_a_refusal_whose_error_is_not_an_object_is_only_stored(engine, events, repo, started, error):
    """CR-010: a malformed refusal does not raise, so it never holds up the session's later events."""
    session_id, actor = started
    _write_row(engine, session_id, "m-checkpoint", "session.checkpoint")
    hooks = RecordingHooks()
    router = EventRouter(hooks, events, repo, engine=engine)
    events.open_generation(session_id, 0, STREAM, 0)
    batch = [_event(1, "message.refused", {"message_id": "m-checkpoint", "error": error}), _event(2, "setup.done")]
    events.store_events(session_id, 1, batch)

    assert await router.route_window(session_id) == 2

    assert hooks.calls == [("setup_done", actor, True)]


# --- busy checkpoint retry: message.refused {code: busy} of a session.checkpoint row ----------------------------


async def _stopping(engine, repo, events, runtime, started) -> tuple[str, str, str, DrainingSnapshotEngine]:
    """A session stopped from ``work``: its pre-stop checkpoint (attempt 0) sent and accepted. Returns
    (session id, actor, stop row id, the snapshot engine)."""
    session_id, actor = started
    hooks = DrainingSnapshotEngine(repo, runtime, FakeHostChannel(), CodeMinionsApprovalRepository(engine=engine))
    await hooks.setup_done(actor)
    await hooks.checkpoint_done(actor)
    await CodeMinionsSessionService(repo, runtime, FakeHostChannel(), snapshots=hooks).stop(session_id)
    _accept_pending_rows(engine, session_id)
    session = repo.get(session_id)
    assert session.state == SessionState.STOPPING
    return session_id, actor, session.snapshot_in_progress, hooks


def _checkpoint_rows(engine, session_id: str, snapshot_id: str) -> list[CodeMinionsOutboxMessage]:
    return [r for r in outbox_rows(engine, session_id, kind="session.checkpoint") if r.snapshot_id == snapshot_id]


def _busy(seq: int, message_id: str) -> dict[str, object]:
    error = {"code": "busy", "message": "agent is busy", "retryable": True}
    return _event(seq, "message.refused", {"message_id": message_id, "error": error})


async def test_busy_prestop_checkpoint_retried_with_new_id(engine, repo, events, runtime, started):
    session_id, _actor, stop_row, hooks = await _stopping(engine, repo, events, runtime, started)
    step_since = repo.get(session_id).step_since
    router = EventRouter(hooks, events, repo, engine=engine)
    events.open_generation(session_id, 0, STREAM, 0)
    events.store_events(session_id, 1, [_busy(1, control_message_id(stop_row))])

    assert await router.route_window(session_id) == 1
    await hooks.drain()

    first, retry = _checkpoint_rows(engine, session_id, stop_row)
    assert first.message_id == control_message_id(stop_row)
    assert retry.message_id == checkpoint_retry_message_id(control_message_id(stop_row))
    assert (retry.state, retry.payload) == (OutboxState.PENDING, first.payload)
    assert repo.get(session_id).step_since == step_since  # a retry never moves the pre-stop deadline

    # A stale refusal (attempt 0 again) does nothing; the newest attempt's refusal writes attempt 2.
    _accept_pending_rows(engine, session_id)
    events.store_events(session_id, 1, [_busy(2, control_message_id(stop_row)), _busy(3, retry.message_id)])
    assert await router.route_window(session_id) == 3
    await hooks.drain()

    ids = [r.message_id for r in _checkpoint_rows(engine, session_id, stop_row)]
    assert ids == [first.message_id, retry.message_id, checkpoint_retry_message_id(retry.message_id)]


async def test_busy_retry_writes_an_interrupt_for_the_new_attempt_before_the_retry(
    engine, repo, events, runtime, started
):
    """AC1: each busy retry of the pre-stop checkpoint is preceded by its own ``session.interrupt``."""
    session_id, _actor, stop_row, hooks = await _stopping(engine, repo, events, runtime, started)
    router = EventRouter(hooks, events, repo, engine=engine)
    events.open_generation(session_id, 0, STREAM, 0)
    events.store_events(session_id, 1, [_busy(1, control_message_id(stop_row))])

    assert await router.route_window(session_id) == 1
    await hooks.drain()

    retry_id = checkpoint_retry_message_id(control_message_id(stop_row))
    rows = [r for r in outbox_rows(engine, session_id) if r.snapshot_id == stop_row]
    assert [(r.kind, r.message_id) for r in rows] == [
        ("session.interrupt", interrupt_message_id(control_message_id(stop_row))),
        ("session.checkpoint", control_message_id(stop_row)),
        ("session.interrupt", interrupt_message_id(retry_id)),
        ("session.checkpoint", retry_id),
    ]
    assert rows[2].payload == {"stop_background": True, "stop_reason": "session_stopped"}


async def test_checkpoint_done_after_retries_covers_every_attempt(engine, repo, events, runtime, started):
    session_id, actor, stop_row, hooks = await _stopping(engine, repo, events, runtime, started)
    router = EventRouter(hooks, events, repo, engine=engine)
    events.open_generation(session_id, 0, STREAM, 0)
    events.store_events(session_id, 1, [_busy(1, control_message_id(stop_row))])
    assert await router.route_window(session_id) == 1
    await hooks.drain()
    _accept_pending_rows(engine, session_id)

    events.store_events(session_id, 1, [_event(2, "checkpoint.done")])
    assert await router.route_window(session_id) == 2

    rows = _checkpoint_rows(engine, session_id, stop_row)
    assert len(rows) == 2
    assert all((r.state, r.covered_seq) == (OutboxState.COVERED, 2) for r in rows)


def _age_step(engine, session_id: str, seconds: float) -> None:
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSession)
            .where(CodeMinionsSession.id == session_id)
            .values(step_since=utcnow() - timedelta(seconds=seconds))
        )
        db.commit()


def _refused_target(engine, repo, session_id: str, stop_row: str, case: str) -> str:
    """The message id the host refuses ``busy`` in each case, after the case's own setup."""
    step_id = repo.get(session_id).step_message_id
    if case == "step":
        return step_id
    if case == "older":  # the step already moved to a retry; the refusal names the attempt before it
        assert repo.retry_checkpoint(session_id, stop_row, step_id, utcnow() - timedelta(days=1))
        _accept_pending_rows(engine, session_id)
        return step_id
    if case == "other":  # an outbox row of the session that is not the step's message
        _write_row(engine, session_id, "m-other-checkpoint", "session.checkpoint")
        return "m-other-checkpoint"
    assert case == "past_guard"  # less than the host's quiesce wait is left before the pre-stop deadline
    _age_step(engine, session_id, config.CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S - HOST_QUIESCE_WAIT_S + 5)
    return step_id


@pytest.mark.parametrize("case", ["step", "older", "other", "past_guard"])
@pytest.mark.parametrize("path", ["route", "redrive"])
async def test_routing_and_redrive_agree_on_which_busy_refusal_retries(
    engine, repo, events, runtime, started, path, case
):
    """AC4: one rule for both paths - a ``busy`` refusal retries only when it names the ``step_message_id`` of a
    checkpoint step in phase host under the deadline - quiesce-wait guard; the retry id differs from the refused one
    and fits 128 bytes, and the write bumps ``version``. Past the guard the same refusal forces the snapshot (4g D3);
    a stale or foreign refusal changes nothing."""
    session_id, _actor, stop_row, hooks = await _stopping(engine, repo, events, runtime, started)
    refused = _refused_target(engine, repo, session_id, stop_row, case)
    before = repo.get(session_id)
    rows_before = [r.message_id for r in _checkpoint_rows(engine, session_id, stop_row)]
    events.open_generation(session_id, 0, STREAM, 0)
    events.store_events(session_id, 1, [_busy(1, refused)])
    runtime.port.calls.clear()

    if path == "route":
        assert await EventRouter(hooks, events, repo, engine=engine).route_window(session_id) == 1
    else:  # stored and acked, never routed: what the reconciliation pass re-drives after a restart
        events.mark_acked(session_id, 1, 1)
        for stopping_id in repo.checkpoint_step_session_ids(SessionState.STOPPING):
            await hooks.redrive_busy(stopping_id)
    await hooks.drain()

    after = repo.get(session_id)
    rows_after = [r.message_id for r in _checkpoint_rows(engine, session_id, stop_row)]
    if case == "past_guard":  # 4g D3: no retry fits, so the refused attempt is forced: the backend step ran
        assert rows_after == rows_before
        assert after.version > before.version
        assert (after.step_kind, after.snapshot_in_progress) == ("session.stop", None)
        assert runtime.port.count("suspend") == 1
    elif case == "step":
        retry_id = checkpoint_retry_message_id(refused)
        assert rows_after == [*rows_before, retry_id]
        assert retry_id != refused and len(retry_id.encode("utf-8")) <= 128
        assert (after.step_message_id, after.version) == (retry_id, before.version + 1)
        assert after.step_since == before.step_since
    else:
        assert rows_after == rows_before
        assert (after.step_message_id, after.version) == (before.step_message_id, before.version)
    assert after.state == SessionState.STOPPING


@pytest.mark.parametrize("forced", [False, True], ids=["retry_wins", "force_wins"])
async def test_busy_hook_and_redrive_racing_on_one_refusal_move_the_step_once(
    engine, repo, events, runtime, started, forced
):
    """AC5: the hook and the redrive both handle one ``busy`` refusal M. Inside the guard one writes the retry M' and
    the other, its retry lost, forces nothing past it; past the guard exactly one forces M. A later
    ``checkpoint.done`` then starts no second backend step, and a forced row records no position."""
    session_id, actor, stop_row, hooks = await _stopping(engine, repo, events, runtime, started)
    refused = repo.get(session_id).step_message_id
    if forced:
        _age_step(engine, session_id, config.CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S - HOST_QUIESCE_WAIT_S + 5)
    events.open_generation(session_id, 0, STREAM, 0)
    events.store_events(session_id, 1, [_busy(1, refused)])
    runtime.port.calls.clear()

    await asyncio.gather(hooks.checkpoint_busy(actor, refused), hooks.redrive_busy(session_id))
    await hooks.drain()

    rows = [r.message_id for r in _checkpoint_rows(engine, session_id, stop_row)]
    session = repo.get(session_id)
    if forced:
        assert rows == [refused]
        assert runtime.port.count("suspend") == 1
        assert (session.step_kind, session.snapshot_in_progress) == ("session.stop", None)
    else:
        assert rows == [refused, checkpoint_retry_message_id(refused)]
        assert runtime.port.count("suspend") == 0
        assert (session.step_message_id, session.snapshot_step) == (
            checkpoint_retry_message_id(refused),
            SnapshotStep.HOST,
        )
        await hooks.checkpoint_done(actor)  # the answer to the live attempt: one backend step
        assert runtime.port.count("suspend") == 1

    await hooks.checkpoint_done(actor, position=(1, 9))  # a late answer for M

    assert runtime.port.count("suspend") == 1
    if forced:
        row = repo.get_snapshot(stop_row)
        assert (row.checkpoint_generation, row.checkpoint_seq) == (None, None)


async def test_stopped_or_other_refusal_only_stored(engine, events, repo, started):
    session_id, actor = started
    _write_row(engine, session_id, "m-checkpoint", "session.checkpoint")
    _write_row(engine, session_id, "m-agent", "session.agent")
    _live_checkpoint_step(engine, session_id, "m-checkpoint")
    hooks = RecordingHooks()
    router = EventRouter(hooks, events, repo, engine=engine)
    events.open_generation(session_id, 0, STREAM, 0)
    batch = [
        _refused(1, "m-checkpoint", "stopped"),  # final, not retryable
        _refused(2, "m-checkpoint", "message.invalid"),  # not a resume row
        _refused(3, "m-agent", "busy"),  # not the checkpoint step's message
        _refused(4, "m-unknown", "busy"),  # no such row
        _refused(5, "m-checkpoint", "busy"),
    ]
    events.store_events(session_id, 1, batch)

    assert await router.route_window(session_id) == 5

    assert hooks.calls == [("checkpoint_busy", actor, "m-checkpoint")]


class RecordingSummaries:
    def __init__(self) -> None:
        self.rows: list[tuple[str, int]] = []
        self.closed: list[int] = []

    async def on_row(self, session_id: str, row) -> None:
        self.rows.append((row.kind, row.seq))

    async def close_previous(self, session_id: str, generation: int) -> None:
        self.closed.append(generation)


async def test_the_summary_writer_sees_tool_call_process_and_turn_ends_and_each_new_generation_once(
    engine, events, repo, started
):
    session_id, _actor = started
    summaries = RecordingSummaries()
    router = EventRouter(RecordingHooks(), events, repo, engine=engine, summaries=summaries)
    events.open_generation(session_id, 0, STREAM, 0)
    kinds = ["agent.update", "process.started", "process.ended", "agent.message", "agent.turn_end"]
    events.store_events(session_id, 1, [_event(seq, kind) for seq, kind in enumerate(kinds, start=1)])

    assert await router.route_window(session_id) == 5
    events.mark_acked(session_id, 1, 5)
    events.open_generation(session_id, 1, "st-2", 0)
    events.store_events(session_id, 2, [_event(1, "agent.turn_end")])
    assert await router.route_window(session_id) == 1
    events.store_events(session_id, 2, [_event(2, "agent.turn_end")])
    assert await router.route_window(session_id) == 2

    assert summaries.rows == [
        ("agent.update", 1),
        ("process.ended", 3),
        ("agent.turn_end", 5),
        ("agent.turn_end", 1),
        ("agent.turn_end", 1),  # not acked: the window is routed again, the writer keys what it wrote
        ("agent.turn_end", 2),
    ]
    assert summaries.closed == [1, 2]
