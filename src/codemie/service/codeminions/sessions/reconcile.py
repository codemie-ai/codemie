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

"""One pass of the CodeMinions reconciliation loop (spec "Reconciliation loop").

A pass runs only while the ``codeminions`` feature is on and the runtime reports available; a ``ProviderUnavailable``
ends it quietly. Its steps run in order: settle, busy checkpoints, diff, then the steps that read the diff
(``_after_diff``). Each item is attempted on its own (``_each``) and each step on its own (``_step``): a failure is
logged with the step, the id and the error type, and the pass goes on. A failed diff gives the later steps no
``PassView``; they skip what needs it.

The loop never restores a ``suspended`` or ``failed`` session: the lost step nominates ``work`` sessions only. The
quota step (accrual and warnings) and the limit step (the ``limit`` stop of every running or suspended session of an
exhausted scope) come next, so an exhausted session is stopped rather than suspended by the idle step, which follows
and suspends through ``service.suspend`` each ``work`` session quiet for ``CODEMINIONS_IDLE_S``
(``idle_candidate_ids``: the turn ended and the turn pairing holds no open opener, or the agent waits on a question or
an approval); a refused (409), gone or
unavailable (503) suspend is left for the next pass. The orphans step deletes, by uid, ``cm-`` actors and tags CodeMie
does not know once their provider ``create_time`` is past ``CODEMINIONS_ORPHAN_GRACE_S``;
``CODEMINIONS_ORPHAN_DELETE`` off (the default) or more than ``CODEMINIONS_ORPHAN_BRAKE`` of them deletes none and
counts them in ``codeminions_orphans_observed``. The failed step deletes the actor of a session ``failed`` for longer
than retention and ends its binding; the stopped step does the same at once for a ``stopped`` session whose stop could
not confirm its delete before the deadline.
The snapshot-row steps (retention, pending, delete failed, uncertain) list their rows here and hand each one to
``reconcile_rows.SnapshotRowSteps``. The channel steps come last (``reconcile_channel.ChannelSteps``): approval
notices recover a decision whose hook never ran or never resumed, and stray wake suspends again (durable) a
``suspended`` session's actor that reads running on a fresh read (A8). Last, deleted chats stops (``user``) each live
session whose chat row is gone, the stop the conversation delete hook left because the session was busy. Right after
the revoked step, stop intents settles each session holding a Stop recorded during a step that has ended, and settle
runs that stop (``ChannelSteps.stop_intents``).
History pairs, just before deleted chats, writes back the reference pairs a whole-history write dropped from a chat
(``HistoryPairSweep``); a pass spends at most the sweep's budget on it and the next pass resumes after the last page
it read (``SweepPosition``), so a large session table delays no later step.
Logs carry ids, states and error type names only.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Protocol, TypeVar

from codemie.configs import config
from codemie.configs.codeminions_limits import read_limit_stop_grace_seconds
from codemie.clients.postgres import get_session
from codemie.configs.logger import logger
from codemie.repository.codeminions_bulk_repository import CodeMinionsBulkRepository
from codemie.repository.codeminions_quota_repository import stranded_answer_session_ids
from codemie.rest_api.models.codeminions import SessionPhase, SessionState, SnapshotRowState, utcnow
from codemie.service.monitoring.base_monitoring_service import BaseMonitoringService
from codemie.service.codeminions import feature
from codemie.service.codeminions.quota.enforcement import stop_exhausted
from codemie.service.codeminions.quota.policy import LIMIT_PENDING_MARGIN_SECONDS, as_utc
from codemie.service.codeminions.sessions.user_kinds import LIMIT_REASON
from codemie.service.codeminions.quota.warning import warn_quota
from codemie.service.codeminions.sessions.errors import CodeMinionsUnavailable, SessionConflict, SessionNotFound
from codemie.service.codeminions.sessions.reconcile_channel import ChannelSteps
from codemie.service.codeminions.sessions.reconcile_rows import SnapshotRowSteps, row_key
from codemie.service.codeminions.sessions.settle import LostContext
from codemie.service.codeminions.sandbox.errors import NotFound, ProviderUnavailable
from codemie.service.codeminions.sessions.wake_policy import cleanup_only_scope

if TYPE_CHECKING:
    from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository, SweepCandidate
    from codemie.rest_api.models.codeminions import CodeMinionsBinding, CodeMinionsSession
    from codemie.service.codeminions.runtime import CodeMinionsRuntime
    from codemie.service.codeminions.sessions.snapshots import SnapshotEngine
    from codemie.service.codeminions.sandbox.values import Diff

ORPHANS_OBSERVED_METRIC = "codeminions_orphans_observed"
PAIR_SWEEP_PAGE = 100  # sessions per ``sweep_candidates`` page of the history pairs step
PAIR_SWEEP_BUDGET_S = 20.0  # the most one pass spends on the history pairs step before it yields to the next steps
# The most one pass spends starting stops in the stop intents step; the stops left over are honoured on the next pass.
# A stop already started is not cut by it, so the worst case of the step is this budget plus the per-stop deadline
# (``CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S``, 300 s by default). Stops run one after another, never concurrently.
LIMIT_STOP_BUDGET_S = 120.0
PENDING_APPLY_BATCH = 20  # kept answers the answers step applies per pass; a failing one never starves the rest

T = TypeVar("T")


def orphan_delete_precondition(scope: str | None) -> str:
    """The sentence logged whenever orphan deletion is on: it is safe only with one CodeMie database per scope."""
    return (
        f"CodeMinions orphan deletion is on (CODEMINIONS_ORPHAN_DELETE): safe only while exactly one CodeMie database "
        f"owns scope '{scope or ''}'"
    )


class ChatStops(Protocol):
    """Stops one session whose chat was deleted; a session that cannot stop yet (busy) is left for the next pass."""

    async def stop_one(self, session_id: str) -> None: ...


class RevokedStops(Protocol):
    """Stops one revoked session (``stop_reason="revoked"``); one that cannot stop now is left for the next pass."""

    async def stop_one(self, session_id: str) -> None: ...


class HistoryRepairs(Protocol):
    """Repairs the history reference pairs of sessions (the bridge's ``codeminions_chat.history_repair``).

    ``missing`` names, from one page of candidates and with one history read, the sessions whose chat lacks a pair of
    a finished turn; ``repair_one`` (blocking, run in a worker thread) writes them back.
    """

    def missing(self, candidates: Sequence[SweepCandidate]) -> list[str]: ...

    def repair_one(self, session_id: str) -> object: ...


class SweepPosition:
    """Where the history pairs step stopped: the ``sweep_candidates`` cursor the next pass continues after (None: from
    the newest session). Outlives the per-pass reconciler; one per process."""

    def __init__(self) -> None:
        self.after: tuple[datetime, str] | None = None


class HistoryPairSweep:
    """The history repairs, page size, per-pass budget and position of the history pairs step; built per reconciler,
    with the process's ``position`` passed in so the sweep resumes across passes."""

    def __init__(
        self,
        repairs: HistoryRepairs,
        *,
        page_size: int = PAIR_SWEEP_PAGE,
        budget_s: float = PAIR_SWEEP_BUDGET_S,
        position: SweepPosition | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.repairs = repairs
        self.page_size = page_size
        self.budget_s = budget_s
        self.position = position if position is not None else SweepPosition()
        self.clock = clock


class PendingAnswerSweep:
    """The applier, batch size and cursor of the answers step: ``apply`` is ``apply_pending_answers`` (its atomic claim
    covers a race with the turn sender). The table has no last-attempt column, so ``after`` (the last session id of the
    previous batch; None: from the first) rotates the batches across passes. Outlives the per-pass reconciler."""

    def __init__(self, apply: Callable[[str], Awaitable[object]], *, batch: int = PENDING_APPLY_BATCH) -> None:
        self.apply = apply
        self.batch = batch
        self.after: str | None = None


@dataclass(frozen=True)
class BoundActor:
    """An open binding as the diff saw it: the session it serves and the binding's id."""

    session_id: str
    binding_id: str


@dataclass(frozen=True)
class PassView:
    """What the diff step hands to the later steps: the provider diff and the open bindings it was taken against."""

    diff: Diff
    bound: Mapping[str, BoundActor]  # actor name -> its open binding


@dataclass(frozen=True)
class _Orphan:
    """A deletable orphan: an actor (``is_tag`` False) or a snapshot tag, deleted by its uid."""

    name: str
    uid: str
    is_tag: bool


def _as_utc(stamp: datetime) -> datetime:
    """The provider reports aware UTC times; a naive one is read as UTC."""
    return as_utc(stamp)


def _deletable_orphans(diff: Diff, now: datetime) -> list[_Orphan]:
    """Orphan actors and tags created before the grace; one with no ``create_time`` is never deletable."""
    cutoff = now - timedelta(seconds=config.CODEMINIONS_ORPHAN_GRACE_S)
    listed = [(a, False) for a in diff.orphan_actors] + [(t, True) for t in diff.orphan_snapshots]
    return [
        _Orphan(item.name, item.uid, is_tag)
        for item, is_tag in listed
        if item.create_time is not None and _as_utc(item.create_time) < cutoff
    ]


def _nominable(session: CodeMinionsSession | None) -> bool:
    """A not revoked ``work`` session in phase ``work`` with no step; anything else is left to settle, to its next
    resume or (revoked) to the revoked step."""
    return (
        session is not None
        and not session.revoked
        and session.state == SessionState.WORK
        and session.phase == SessionPhase.WORK
        and session.step_kind is None
    )


class Reconciler:
    """Runs one reconcile pass over the repository, the gated port and the snapshot engine.

    ``channel`` None runs stray wake only (no approval notices are recovered without an ``ApprovalNotices``).
    ``chat_stops`` None skips the deleted chats step; ``revoked_stops`` None skips the revoked step;
    ``history_repairs`` None skips the history pairs step; ``idle_suspend`` (``CodeMinionsSessionService.suspend``)
    None skips the idle step; ``limit_stop`` None skips the limit step (it only records the intents; the stop intents
    step honours them through the settle); ``pending_answers`` None skips the answers step; ``clock`` times the stop
    intents budget.
    """

    def __init__(  # noqa: PLR0913  # collaborators injected explicitly
        self,
        repository: CodeMinionsSessionRepository,
        runtime: CodeMinionsRuntime,
        engine: SnapshotEngine,
        *,
        channel: ChannelSteps | None = None,
        chat_stops: ChatStops | None = None,
        revoked_stops: RevokedStops | None = None,
        history_repairs: HistoryPairSweep | None = None,
        idle_suspend: Callable[[str], Awaitable[object]] | None = None,
        limit_stop: Callable[[str], Awaitable[object]] | None = None,
        pending_answers: PendingAnswerSweep | None = None,
        bulk_repo: CodeMinionsBulkRepository | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._repo = repository
        self._idle_suspend = idle_suspend
        self._limit_stop = limit_stop
        self._pending_answers = pending_answers
        self._bulk_repo = bulk_repo if bulk_repo is not None else CodeMinionsBulkRepository(engine=repository.engine)
        self._clock = clock
        self._chat_stops = chat_stops
        self._revoked = revoked_stops
        self._history_repairs = history_repairs
        self._runtime = runtime
        self._engine = engine
        self._rows = SnapshotRowSteps(repository, runtime, engine)
        self._channel = channel or ChannelSteps(repository, runtime, engine)

    async def run_pass(self) -> None:
        """One pass: DB-only maintenance runs first (even during provider outages), then full pass when enabled
        and provider available, or cleanup-only pass when disabled."""
        await self._step("bulk_leases", self._reclaim_expired_bulk_leases)
        await self._step("bulk_prune", self._prune_bulk_operations)
        enabled = await feature.codeminions_enabled_fresh_async()
        if not (await self._runtime.availability()).available:
            return
        try:
            if enabled:
                await self._run_steps()
            else:
                await self._run_disabled_steps()
        except ProviderUnavailable as exc:
            logger.info(f"CodeMinions reconcile pass ended: provider unavailable ({type(exc).__name__})")

    async def _enabled(self) -> bool:
        if not await feature.codeminions_enabled_fresh_async():
            return False
        return (await self._runtime.availability()).available

    async def _run_steps(self) -> None:
        await self._step("settle", self._settle)
        await self._step("busy_checkpoints", self._busy_checkpoints)
        view = await self._step("diff", self._diff)
        for name, step in self._after_diff():
            await self._step(name, step, view)

    async def _run_disabled_steps(self) -> None:
        """Cleanup-only pass while the feature is disabled: drains stopping, stop-requested and revoked work,
        cleans up leftover actors/tags, and prunes expired bulk operations without waking or replacing sandboxes."""
        with cleanup_only_scope():
            await self._step("settle", self._disabled_settle)
            await self._step("stop_intents", self._disabled_stop_intents)
            await self._step("revoked", self._revoked_sessions, None)
            await self._step("stopped", self._stopped, None)
            await self._step("failed", self._failed, None)
            await self._step("delete_failed", self._delete_failed, None)
            await self._step("uncertain", self._uncertain, None)

    def _after_diff(self) -> tuple[tuple[str, Callable[[PassView | None], Awaitable[None]]], ...]:
        """The steps after the diff, in order; each takes the pass view (None when the diff failed)."""
        return (
            ("revoked", self._revoked_sessions),
            ("lost", self._lost),
            ("quota", self._quota),
            ("limit", self._limit),
            ("failed", self._failed),
            ("stopped", self._stopped),
            ("stop_intents", self._stop_intents),
            ("answers", self._answers),
            ("idle", self._idle),
            ("orphans", self._orphans),
            ("retention", self._retention),
            ("pending", self._pending),
            ("delete_failed", self._delete_failed),
            ("uncertain", self._uncertain),
            ("approval_notices", self._approval_notices),
            ("stray_wake", self._stray_wake),
            ("history_pairs", self._history_pairs),
            ("deleted_chats", self._deleted_chats),
        )

    # --- isolation --------------------------------------------------------------------------------------------------

    async def _step(self, name: str, fn: Callable[..., Awaitable[T]], *args: object) -> T | None:
        """Run one step; a failure is logged and the pass goes on. ``ProviderUnavailable`` ends the pass."""
        try:
            return await fn(*args)
        except ProviderUnavailable:
            raise
        except Exception as exc:
            logger.warning(f"CodeMinions reconcile step {name} failed: {type(exc).__name__}")
            return None

    async def _each(
        self,
        step: str,
        items: Iterable[T],
        fn: Callable[[T], Awaitable[object]],
        key: Callable[[T], str] = str,
    ) -> None:
        """Attempt every item on its own; a failure is logged with the step and the item's id, then the next goes."""
        for item in items:
            try:
                await fn(item)
            except ProviderUnavailable:
                raise
            except Exception as exc:
                logger.warning(f"CodeMinions reconcile {step} failed for {key(item)}: {type(exc).__name__}")

    # --- steps ------------------------------------------------------------------------------------------------------

    async def _settle(self) -> None:
        await self._each("settle", await asyncio.to_thread(self._repo.settle_candidate_ids), self._engine.settle)

    async def _disabled_settle(self) -> None:
        """Settle only stopping, stop-requested suspending/resuming, and revoked resuming/starting rows while disabled,
        never waking or replacing sandboxes."""
        ids = await asyncio.to_thread(self._repo.disabled_settle_candidate_ids)
        await self._each("settle", ids, self._engine.settle)

    async def _disabled_stop_intents(self) -> None:
        """Honour recorded stop intents while disabled, without waking or replacing sandboxes."""
        deadline = self._clock() + LIMIT_STOP_BUDGET_S
        for session_id in await asyncio.to_thread(self._repo.stop_intent_ids):
            if self._clock() >= deadline:
                return
            try:
                await asyncio.wait_for(
                    self._engine.settle(session_id),
                    timeout=config.CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S,
                )
            except ProviderUnavailable:
                raise
            except Exception as exc:  # noqa: BLE001 - one session's failure must not end the step
                logger.warning(f"CodeMinions reconcile stop intent failed for {session_id}: {type(exc).__name__}")

    async def _reclaim_expired_bulk_leases(self) -> None:
        """Reclaim stale executing bulk operations whose lease expired (DB-only, no provider call)."""
        reclaimed = await asyncio.to_thread(self._bulk_repo.reclaim_expired_leases)
        if reclaimed:
            logger.info(f"CodeMinions reconcile reclaimed {reclaimed} expired bulk operation leases")

    async def _prune_bulk_operations(self, _view: PassView | None = None) -> None:
        """Prune expired admin bulk operations and their items (DB-only, no provider call)."""
        pruned = await asyncio.to_thread(self._bulk_repo.prune_expired)
        if pruned:
            logger.info(f"CodeMinions reconcile pruned {pruned} expired bulk operations")

    async def _busy_checkpoints(self) -> None:
        """Re-drive a checkpoint whose live step message was refused ``busy`` with no retry row or forced move written
        yet (``SnapshotEngine.redrive_busy``) in each ``stopping`` or ``suspending`` session with a checkpoint step in
        phase ``host``: the pre-stop one is retried or forced, a pause's is forced. Needs no provider call, so it runs
        before the diff."""
        sessions = await asyncio.to_thread(
            self._repo.checkpoint_step_session_ids, SessionState.STOPPING, SessionState.SUSPENDING
        )
        await self._each("busy_checkpoints", sessions, self._engine.redrive_busy)

    async def _diff(self) -> PassView:
        """CodeMie's names first (open bindings, uid-less included, and tag-holding rows), then the provider listing."""
        bound, tags = await asyncio.to_thread(self._names_in_codemie)
        diff = await self._runtime.port.diff(set(bound), tags)
        return PassView(diff=diff, bound=bound)

    def _names_in_codemie(self) -> tuple[dict[str, BoundActor], set[str]]:
        """The open bindings by actor name and the known snapshot tag names; one worker-thread hop."""
        bound = {b.actor_name: BoundActor(b.session_id, b.id) for b in self._repo.open_bindings()}
        return bound, self._repo.known_tag_names()

    async def _lost(self, view: PassView | None) -> None:
        if view is None:
            return
        gone = view.diff.missing_actors | view.diff.crashed_actors
        nominated = [(name, view.bound[name]) for name in sorted(gone) if name in view.bound]
        await self._each("lost", nominated, self._lost_one, key=lambda item: item[1].session_id)

    async def _lost_one(self, item: tuple[str, BoundActor]) -> None:
        """Confirm on a fresh read, then hand the session to the 2b-1 lost-actor path bound to the flagged binding."""
        actor_name, bound = item
        if not await asyncio.to_thread(self._still_on, bound):
            logger.info(f"CodeMinions reconcile left session {bound.session_id}: changed since the diff")
            return
        if not await self._engine.reads_gone(bound.session_id, actor_name):
            logger.info(f"CodeMinions reconcile left session {bound.session_id}: actor not gone on a fresh read")
            return
        await self._engine.actor_lost(bound.session_id, LostContext(binding_id=bound.binding_id))

    def _still_on(self, bound: BoundActor) -> bool:
        if not _nominable(self._repo.get(bound.session_id)):
            return False
        binding = self._repo.open_binding(bound.session_id)
        return binding is not None and binding.id == bound.binding_id

    async def _idle(self, _view: PassView | None) -> None:
        """Suspend each ``work`` session quiet for ``CODEMINIONS_IDLE_S`` (0 or less disables the step), oldest quiet
        first, at most ``IDLE_BATCH`` per pass. After a turn end the turn pairing decides: an open opener keeps the
        session up until it has seen no host event for 4 idle times (the backstop, ``IDLE_BACKSTOP_FACTOR``). A user
        message landing between the read and the suspend is accepted: a message to a suspended session wakes it."""
        suspend = self._idle_suspend
        if suspend is None or config.CODEMINIONS_IDLE_S <= 0:
            return
        quiet_before = utcnow() - timedelta(seconds=config.CODEMINIONS_IDLE_S)
        sessions = await asyncio.to_thread(self._repo.idle_candidate_ids, quiet_before)

        async def suspend_one(session_id: str) -> None:
            """409 (a live step, a lost actor that cannot go on, a lost race), 404 and 503 leave it for the next
            pass; any other error is logged by ``_each``."""
            try:
                await suspend(session_id)
            except (SessionConflict, SessionNotFound, CodeMinionsUnavailable) as exc:
                logger.info(f"CodeMinions reconcile left idle session {session_id}: {type(exc).__name__}")
                return
            logger.info(f"CodeMinions reconcile suspended idle session {session_id}")

        await self._each("idle", sessions, suspend_one)

    async def _history_pairs(self, _view: PassView | None) -> None:
        """Write back the reference pairs a whole-history write dropped (AC21): over ``sweep_candidates`` page by page,
        the repair names the sessions whose chat misses a finished turn's pair (one history read per page) and each
        is written in a worker thread. A failed repair fails no other session; a failed page read ends the step.

        The step starts after the sweep's position and stops once its budget is spent (after a whole page), keeping the
        position for the next pass; a short page ends the sweep, which then starts over from the newest session."""
        sweep = self._history_repairs
        if sweep is None:
            return
        repairs, position = sweep.repairs, sweep.position
        deadline = sweep.clock() + sweep.budget_s

        async def repair(session_id: str) -> None:
            await asyncio.to_thread(repairs.repair_one, session_id)

        while True:
            page = await asyncio.to_thread(self._repo.sweep_candidates, sweep.page_size, position.after)
            lacking = await asyncio.to_thread(repairs.missing, page) if page else []
            await self._each("history_pairs", lacking, repair)
            if len(page) < sweep.page_size:
                position.after = None
                return
            position.after = page[-1].cursor
            if sweep.clock() >= deadline:
                return

    async def _deleted_chats(self, _view: PassView | None) -> None:
        """Stop (``user``) each live session whose chat row is gone: the delete hook tries once and leaves a busy
        session here; a chat removed any other way is caught too. A still-busy one is retried next pass. The step also
        """
        if self._chat_stops is None:
            return
        sessions = await asyncio.to_thread(self._repo.live_in_deleted_chats)
        await self._each("deleted_chats", [s.id for s in sessions], self._chat_stops.stop_one)

    async def _revoked_sessions(self, _view: PassView | None) -> None:
        """Stop (``revoked``) each live revoked session, before the lost and idle steps look at the rest: the inline
        stop of a revoke tries once and leaves a busy session here. A still-busy one is retried next pass."""
        if self._revoked is None:
            return
        sessions = await asyncio.to_thread(self._repo.live_revoked)
        await self._each("revoked", [s.id for s in sessions], self._revoked.stop_one)

    async def _stop_intents(self, _view: PassView | None) -> None:
        """Honour the recorded stop intents (after the limit step recorded this pass's), within
        ``LIMIT_STOP_BUDGET_S``; the rest wait for the next pass."""
        await self._channel.stop_intents(LIMIT_STOP_BUDGET_S, self._clock)

    async def _answers(self, _view: PassView | None) -> None:
        """Apply the kept answers a lost race left unapplied in ``work`` sessions, at most ``PENDING_APPLY_BATCH`` per
        pass, each on its own. No age margin: the atomic claim in ``apply_pending_answers`` covers a race with the turn
        sender. The cursor moves past the batch, so failing rows never starve the others; a short batch wraps it."""
        sweep = self._pending_answers
        if sweep is None:
            return
        ids = await asyncio.to_thread(self._stranded_ids, sweep.after, sweep.batch)
        sweep.after = ids[-1] if len(ids) == sweep.batch else None
        await self._each("answers", ids, sweep.apply)

    def _stranded_ids(self, after: str | None, limit: int) -> list[str]:
        with get_session(self._repo.engine) as db:
            return stranded_answer_session_ids(db, after, limit)

    async def _orphans(self, view: PassView | None) -> None:
        """Delete orphans past the grace by uid, unless the switch is off or the brake holds (then only log)."""
        if view is None:
            return
        orphans = _deletable_orphans(view.diff, datetime.now(UTC))
        if not orphans:
            return
        names = ", ".join(o.name for o in orphans)
        brake = config.CODEMINIONS_ORPHAN_BRAKE
        if len(orphans) > brake:
            logger.warning(
                f"CodeMinions reconcile found {len(orphans)} deletable orphans, more than the limit of {brake} "
                f"(CODEMINIONS_ORPHAN_BRAKE); deleting none: {names}"
            )
            self._observe_orphans(orphans, "brake")
            return
        if not config.CODEMINIONS_ORPHAN_DELETE:
            self._observe_orphans(orphans, "report_only")
            return
        logger.info(orphan_delete_precondition(self._runtime.scope))
        await self._each("orphans", orphans, self._delete_orphan, key=lambda o: o.name)

    @staticmethod
    def _observe_orphans(orphans: list[_Orphan], reason: str) -> None:
        """Count this pass's sightings of orphans left alone, one metric per kind (its log line is the report)."""
        for kind, count in (
            ("actor", sum(1 for o in orphans if not o.is_tag)),
            ("snapshot", sum(1 for o in orphans if o.is_tag)),
        ):
            if count:
                BaseMonitoringService.send_count_metric(
                    ORPHANS_OBSERVED_METRIC,
                    description="Orphan actors and snapshot tags seen and not deleted, per reconcile pass",
                    attributes={"kind": kind, "reason": reason},
                    count=count,
                )

    async def _delete_orphan(self, orphan: _Orphan) -> None:
        port = self._runtime.port
        delete = port.delete_snapshot if orphan.is_tag else port.delete
        with suppress(NotFound):
            await delete(orphan.name, uid=orphan.uid)
        logger.info(f"CodeMinions reconcile deleted orphan {orphan.name}")

    async def _failed(self, _view: PassView | None) -> None:
        """Delete the live actor of a session failed for longer than retention, then end its binding."""
        before = utcnow() - timedelta(seconds=config.CODEMINIONS_RETENTION_S)
        bindings = await asyncio.to_thread(self._repo.failed_with_open_binding, before)
        await self._each("failed", bindings, self._end_failed, key=lambda b: b.session_id)

    async def _end_failed(self, binding: CodeMinionsBinding) -> None:
        """``NotFound`` counts as deleted; any other error leaves the binding for the next pass."""
        await self._delete_and_end(binding, "failed")

    async def _stopped(self, _view: PassView | None) -> None:
        """Delete the actor a stop left behind (it ended ``stopped`` past its deadline without a confirmed delete,
        the binding kept open naming the actor), then end its binding. No grace: a stopped session runs nothing."""
        bindings = await asyncio.to_thread(self._repo.stopped_with_open_binding)
        await self._each("stopped", bindings, self._end_stopped, key=lambda b: b.session_id)

    async def _end_stopped(self, binding: CodeMinionsBinding) -> None:
        """``NotFound`` counts as deleted; any other error leaves the binding for the next pass."""
        await self._delete_and_end(binding, "stopped")

    async def _delete_and_end(self, binding: CodeMinionsBinding, state: str) -> None:
        with suppress(NotFound):
            await self._runtime.port.delete(binding.actor_name, uid=binding.actor_uid)
        await asyncio.to_thread(self._repo.end_binding_by_id, binding.id)
        logger.info(f"CodeMinions reconcile ended binding {binding.id} of {state} session {binding.session_id}")

    # --- snapshot rows (per-item work in ``reconcile_rows``) --------------------------------------------------------

    async def _retention(self, _view: PassView | None) -> None:
        """Continue-source rows of any reason past ``retain_until``, of ``stopped`` (or ``failed`` with
        ``stop_reason``) sessions only."""
        rows = await asyncio.to_thread(self._repo.expired_stop_rows, utcnow())
        await self._each("retention", rows, self._rows.retain, key=row_key)

    async def _pending(self, _view: PassView | None) -> None:
        sessions = await asyncio.to_thread(self._repo.session_ids_with_rows, SnapshotRowState.PENDING)
        await self._each("pending", sessions, self._rows.reread)

    async def _quota(self, _view: PassView | None) -> None:
        """Accrue compute for every session with a usage cursor (a binding that ended outside ``transition`` shows
        up here as a session that no longer holds its slot, and the accrual clears its cursor), then warn the
        recipients whose usage crossed the configured warning threshold."""
        sessions = await asyncio.to_thread(self._repo.usage_cursor_session_ids)
        await self._each("quota", sessions, lambda sid: asyncio.to_thread(self._repo.accrue_usage, sid))
        await asyncio.to_thread(warn_quota, utcnow())

    async def _limit(self, _view: PassView | None) -> None:
        """Record the ``limit`` stop intent on the sessions of every exhausted scope, after the accrual brought the
        usage up to date; the ``stop_intents`` step honours it (grace, re-check) in the same pass. A step of its own
        so a failed warning never skips it."""
        if self._limit_stop is not None:
            await self._count_pending_limits(await stop_exhausted(self._repo))

    async def _count_pending_limits(self, handled: Sequence[str]) -> None:
        """Warn about each handled session still holding its limit intent in ``work`` (a turn keeps it from
        starting its stop) past the grace plus ``LIMIT_PENDING_MARGIN_SECONDS``; the grace is read once."""
        sessions = await asyncio.gather(*(asyncio.to_thread(self._repo.get, sid) for sid in handled))
        pending = [
            s
            for s in sessions
            if s is not None and s.state == SessionState.WORK and s.stop_requested_reason == LIMIT_REASON
        ]
        if not pending:
            return
        now = utcnow()
        allowed = timedelta(
            seconds=await asyncio.to_thread(read_limit_stop_grace_seconds) + LIMIT_PENDING_MARGIN_SECONDS
        )
        for session in pending:
            if session.stop_requested_at is not None and as_utc(now) - as_utc(session.stop_requested_at) > allowed:
                logger.warning(
                    f"CodeMinions limit stop of session {session.id} "
                    f"pending since {session.stop_requested_at.isoformat()}"
                )

    async def _delete_failed(self, _view: PassView | None) -> None:
        rows = await asyncio.to_thread(self._repo.rows_in_state, SnapshotRowState.DELETE_FAILED)
        await self._each("delete_failed", rows, self._rows.retry_delete, key=row_key)

    async def _uncertain(self, _view: PassView | None) -> None:
        rows = await asyncio.to_thread(self._repo.rows_in_state, SnapshotRowState.UNCERTAIN)
        await self._each("uncertain", rows, self._rows.resolve_uncertain, key=row_key)

    # --- channel (per-item work in ``reconcile_channel``) -----------------------------------------------------------

    async def _approval_notices(self, _view: PassView | None) -> None:
        await self._channel.approval_notices()

    async def _stray_wake(self, view: PassView | None) -> None:
        """Sessions whose bound actor the diff saw present and not crashed; ``resuspend_if_running`` keeps only
        ``suspended`` ones."""
        if view is None:
            return
        gone = view.diff.missing_actors | view.diff.crashed_actors
        sessions = sorted({bound.session_id for name, bound in view.bound.items() if name not in gone})
        await self._each("stray_wake", sessions, self._channel.resuspend_if_running)
