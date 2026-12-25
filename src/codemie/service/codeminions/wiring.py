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

"""Service-side construction of the CodeMinions session machinery.

The routers, the lifespan reconcile loop and the owner supervisor build their services here, so nothing under
``service/`` has to import a router. One ``CodeMinionsWiring`` per process holds the one E2 ``ChannelClient`` (over a
``RouterTransport``) and the one ``OutboxHostChannel`` that the snapshot engine, the sessions service, the admin
messages, the snapshot admin, the approval-notice hook and the reconciler all share; ``wiring_for(runtime)`` returns
the process's wiring for the runtime the lifespan stored (and builds it on first use). The owner supervisor's
``PollerDeps`` come from the same wiring, so the hooks it routes to run on that channel too.

The reconciler's deleted chats and history pairs steps are chat-facing, so the bridge
(``service/codeminions_chat``) builds them: it fills the ``chat_stops`` and ``history_repairs`` factory slots at
registration. With the feature on, an empty slot is an error, logged once per wiring and not memoised, so filling
the slot later takes effect.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from codemie.clients.postgres import PostgresClient
from codemie.configs import config
from codemie.configs.logger import logger
from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
from codemie.repository.codeminions_bulk_repository import CodeMinionsBulkRepository
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_lease_repository import CodeMinionsLeaseRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.service.codeminions import feature
from codemie.service.codeminions.approval_notice import ApprovalNotices
from codemie.service.codeminions.approvals import ApprovalService
from codemie.service.codeminions.channel import owner as owner_module
from codemie.service.codeminions.channel.client import ChannelClient, UnavailableTransport
from codemie.service.codeminions.channel.hello import HelloRunner
from codemie.service.codeminions.channel.host_channel import AddressOf, OutboxHostChannel, port_address
from codemie.service.codeminions.channel.owner import OwnerSupervisor
from codemie.service.codeminions.channel.poller import PollerDeps
from codemie.service.codeminions.channel.routing import EventRouter
from codemie.service.codeminions.gateway_summary import GatewaySummaries
from codemie.service.codeminions.quota.admission import gate as admission_gate
from codemie.service.codeminions.sessions.admin_actions import AdminSessionActions
from codemie.service.codeminions.sessions.admin_queries import AdminQueryService
from codemie.service.codeminions.sessions.batch_runner import BoundedBatchRunner
from codemie.service.codeminions.sessions.errors import CodeMinionsUnavailable, SessionConflict, SessionNotFound
from codemie.service.codeminions.sessions.events import make_status_recorder
from codemie.service.codeminions.sessions.egress import EgressNotConfigured, egress_policy_from_config
from codemie.service.codeminions.sessions.messages import SessionMessages
from codemie.service.codeminions.sessions.reconcile import (
    ChatStops,
    HistoryPairSweep,
    PendingAnswerSweep,
    Reconciler,
    orphan_delete_precondition,
)
from codemie.service.codeminions.sessions.refusals import Busy
from codemie.service.codeminions.sessions.reconcile_channel import ChannelSteps
from codemie.service.codeminions.sessions.service import STOP_REASON_REVOKED, CodeMinionsSessionService
from codemie.service.codeminions.sessions.snapshot_admin import SnapshotAdminService
from codemie.service.codeminions.sessions.snapshots import SnapshotEngine
from codemie.service.codeminions.sandbox import providers
from codemie.service.codeminions.sandbox.errors import ProviderUnavailable
from codemie.service.codeminions.sandbox.identity import SandboxIdentityVerifier
from codemie.utils.leader_lock import async_leader_lock

if TYPE_CHECKING:
    from sqlalchemy import Engine

    from codemie.service.codeminions.runtime import CodeMinionsRuntime
    from codemie.service.codeminions.sandbox.substrate.transport import RouterTransport
    from codemie.service.codeminions.sandbox.values import ChannelAddress

# Advisory lock of the CodeMinions reconcile loop (one replica reconciles per period). Must differ from
# HOSTED_STORAGE_SWEEP_LOCK_ID (hosted_applications.runtime), whose guard test forbids repeating its literal elsewhere.
CODEMINIONS_RECONCILE_LOCK_ID = 987654341


def sandbox_identity_verifier() -> SandboxIdentityVerifier | None:
    """The identity verifier of the provider CODEMINIONS_SANDBOX_PROVIDER selects; None when it names none."""
    return providers.identity_verifier(config.CODEMINIONS_SANDBOX_PROVIDER)


def _no_address(_binding: Any) -> ChannelAddress:
    raise ProviderUnavailable("CodeMinions runtime is not available")


def _log_egress_policy_kinds() -> None:
    """One startup line: the rule kinds (http or https) of the egress policy, or that it is not valid. No URLs."""
    try:
        kinds = [rule.scheme for rule in egress_policy_from_config().rules]
    except EgressNotConfigured as exc:
        logger.error(
            f"CodeMinions egress policy is not valid; sessions answer 503 until {exc.settings} are fixed: {exc}"
        )
        return
    logger.info(f"CodeMinions egress policy rules: {', '.join(kinds)}")


class RevokedStops:
    """Stops revoked sessions as a ``revoked`` stop: the reconciler's revoked step (``stop_one``) takes the ones the
    inline stop of the revoke did not end. A busy session is logged and left for the next pass; a stopped, failed,
    gone, unavailable or conflicting one is skipped (a race with the inline stop is not an error)."""

    def __init__(self, stop: Callable[..., Awaitable[object]]) -> None:
        self._stop = stop

    async def stop_one(self, session_id: str) -> None:
        try:
            await self._stop(session_id, stop_reason=STOP_REASON_REVOKED)
        except Busy:
            logger.info(f"CodeMinions revoked session {session_id} is busy; the reconciler stops it")
        except (SessionNotFound, CodeMinionsUnavailable, SessionConflict):
            return


# The bridge's builders of the chat-facing reconciler steps, filled by ``codeminions_chat.registration.register``.
ChatStopsFactory = Callable[["CodeMinionsWiring"], ChatStops]
HistoryRepairsFactory = Callable[["CodeMinionsWiring"], HistoryPairSweep]
_chat_stops_factory: ChatStopsFactory | None = None
_history_repairs_factory: HistoryRepairsFactory | None = None


def set_chat_stops_factory(fn: ChatStopsFactory) -> None:
    """Fill the slot that builds the reconciler's deleted chats step for a wiring (the bridge does, at registration)."""
    global _chat_stops_factory  # noqa: PLW0603  # one slot per process, filled by the bridge
    _chat_stops_factory = fn


def set_history_repairs_factory(fn: HistoryRepairsFactory) -> None:
    """Fill the slot that builds the reconciler's history pairs sweep for a wiring (the bridge, at registration)."""
    global _history_repairs_factory  # noqa: PLW0603  # one slot per process, filled by the bridge
    _history_repairs_factory = fn


class CodeMinionsWiring:
    """One process's channel and the services built on it. ``engine`` None means the application engine."""

    def __init__(
        self,
        runtime: CodeMinionsRuntime | None,
        client: ChannelClient,
        address_of: AddressOf,
        *,
        engine: Engine | None = None,
        transport: RouterTransport | None = None,
    ) -> None:
        self.runtime = runtime
        self.client = client
        self.address_of = address_of
        self.engine = engine
        self._transport = transport
        self.host = OutboxHostChannel(client, address_of, engine=engine)
        self.events = CodeMinionsEventRepository(engine=engine)
        self.sessions = CodeMinionsSessionRepository(
            engine=engine, recorder=make_status_recorder(self.events), admit=admission_gate
        )
        self.approvals = CodeMinionsApprovalRepository(engine=engine)
        self.snapshots = SnapshotEngine(self.sessions, runtime, self.host, self.approvals)
        # Settle runs a recorded stop intent from the first hook on, before any service is built (EPMCDME-17754 F3).
        self.snapshots.honour_stops_with(self._honour_stop)
        # Set when shutdown begins: the user events long polls answer their current page instead of waiting on.
        self.shutdown = asyncio.Event()
        self._empty_slots_logged: set[str] = set()
        # One cursor for the process, so the answers step rotates across the per-pass reconcilers.
        self._pending_answers = PendingAnswerSweep(self._apply_answers)

    @classmethod
    def from_config(cls, runtime: CodeMinionsRuntime | None) -> CodeMinionsWiring:
        """The production wiring: the router transport from config, addresses from the runtime's port."""
        _log_egress_policy_kinds()
        transport = (runtime.transport() if runtime is not None else None) or UnavailableTransport()
        address_of = port_address(runtime.port) if runtime is not None else _no_address
        return cls(runtime, ChannelClient(transport), address_of, transport=transport)

    async def close(self, drain_s: float = 0) -> None:
        """Let the background snapshot steps finish for up to ``drain_s`` seconds, log how many are still pending,
        cancel those (a cancelled step leaves its row and marker as they were; the step deadline hands them to the
        reconciler), then close the router transport (its pooled connections). A drain error is logged and does
        not stop the cancel or the transport close. Ends the user events long polls first (``shutdown``); the
        bridge stops their wake before this."""
        self.shutdown.set()
        try:
            pending = await self.snapshots.drain(drain_s)
            if pending:
                logger.warning(f"CodeMinions shutdown drain: {pending} snapshot steps still pending, cancelling")
        except Exception as exc:
            logger.warning(f"CodeMinions shutdown drain failed: {type(exc).__name__}")
        try:
            await self.snapshots.cancel_pending()
        except Exception as exc:
            logger.warning(f"CodeMinions shutdown cancel of pending steps failed: {type(exc).__name__}")
        if self._transport is not None:
            await self._transport.close()

    # --- database ---------------------------------------------------------------------------------------------------

    def database_engine(self) -> Engine:
        """The engine the rows live on: ``engine``, or the application engine when it is None."""
        return self.engine if self.engine is not None else PostgresClient.get_engine()

    def listens_on_postgres(self) -> bool:
        """Whether the events live on PostgreSQL, the only database with LISTEN/NOTIFY."""
        return self.database_engine().dialect.name == "postgresql"

    # --- services ---------------------------------------------------------------------------------------------------

    def session_service(self) -> CodeMinionsSessionService:
        # The approvals close hook (EPMCDME-17376 AR-19) needs no decision hook, so it is a plain ApprovalService.
        closer = ApprovalService(self.approvals, self.sessions)
        return CodeMinionsSessionService(
            self.sessions, self.runtime, self.host, self.snapshots, close_pending=closer.close_pending
        )

    def session_messages(self) -> SessionMessages:
        return SessionMessages(self.sessions, self.events, self.session_service(), self.host)

    def snapshot_admin(self) -> SnapshotAdminService:
        return SnapshotAdminService(self.sessions, self.runtime, self.snapshots)

    def bulk_repo(self) -> CodeMinionsBulkRepository:
        return CodeMinionsBulkRepository(self.sessions.engine)

    def admin_queries(self) -> AdminQueryService:
        return AdminQueryService(self.database_engine())

    def batch_runner(self) -> BoundedBatchRunner:
        return BoundedBatchRunner()

    def admin_actions(self) -> AdminSessionActions:
        return AdminSessionActions(
            engine=self.database_engine(),
            sessions=self.sessions,
            session_service=self.session_service(),
            bulk_repo=self.bulk_repo(),
            queries=self.admin_queries(),
            batch_runner=self.batch_runner(),
            approvals=self.approvals,
            runtime=self.runtime,
        )

    def approval_notices(self) -> ApprovalNotices:
        return ApprovalNotices(self.sessions, self.host, self._resume, engine=self.engine)

    def approval_service(self) -> ApprovalService:
        return ApprovalService(self.approvals, self.sessions, self.approval_notices())

    def chat_stops(self) -> ChatStops | None:
        """The deleted chats step from the bridge's slot; None (and an error, with the feature on) when it is empty."""
        return self._from_slot("chat_stops", _chat_stops_factory)

    def revoked_stops(self) -> RevokedStops:
        return RevokedStops(self.session_service().stop)

    def history_repairs(self) -> HistoryPairSweep | None:
        """The history pairs sweep from the bridge's slot; None (and an error, with the feature on) when it is empty."""
        return self._from_slot("history_repairs", _history_repairs_factory)

    def _from_slot(self, slot: str, factory: Callable[[CodeMinionsWiring], Any] | None) -> Any:
        if factory is not None:
            return factory(self)
        if feature.codeminions_enabled() and slot not in self._empty_slots_logged:
            self._empty_slots_logged.add(slot)
            logger.error(f"CodeMinions {slot} slot is empty with the feature on; the reconciler skips that step")
        return None

    def reconciler(self, *, bulk_repo: CodeMinionsBulkRepository | None = None) -> Reconciler:
        steps = ChannelSteps(
            self.sessions,
            self.runtime,
            self.snapshots,
            notices=self.approval_notices(),
            approvals=self.approvals,
        )
        return Reconciler(
            self.sessions,
            self.runtime,
            self.snapshots,
            channel=steps,
            chat_stops=self.chat_stops(),
            revoked_stops=self.revoked_stops(),
            history_repairs=self.history_repairs(),
            idle_suspend=self.session_service().suspend,
            limit_stop=self._honour_stop,
            pending_answers=self._pending_answers,
            bulk_repo=bulk_repo if bulk_repo is not None else CodeMinionsBulkRepository(self.sessions.engine),
        )

    async def _apply_answers(self, session_id: str) -> None:
        await self.session_service().apply_pending_answers(session_id)

    async def _honour_stop(self, session_id: str) -> None:
        await self.session_service().honour_stop_intent(session_id)

    async def _resume(self, session_id: str) -> Any:
        return await self.session_service().resume(session_id)

    # --- owner ------------------------------------------------------------------------------------------------------

    def poller_deps(self) -> PollerDeps:
        return PollerDeps(
            client=self.client,
            address_of=self.address_of,
            router=EventRouter(
                self.snapshots,
                self.events,
                self.sessions,
                engine=self.engine,
                summaries=GatewaySummaries(self.events, engine=self.engine),
            ),
            hello=HelloRunner(self.client, self.address_of, self.sessions, self.events, engine=self.engine),
            channel=self.host,
            sessions=self.sessions,
            events=self.events,
            port=self.runtime.port if self.runtime is not None else None,
        )

    def owner(
        self,
        *,
        lease_repo: CodeMinionsLeaseRepository | None = None,
        renew_lease_repo: CodeMinionsLeaseRepository | None = None,
        **options: Any,
    ) -> OwnerSupervisor:
        """The owner supervisor of this process. Leases default to the application engine, and renewal to its own
        one-connection engine (``owner.renew_engine``); ``options`` go to ``OwnerSupervisor``."""
        if lease_repo is None:
            lease_repo = CodeMinionsLeaseRepository(engine=self.engine)
        if renew_lease_repo is None:
            renew_engine = owner_module.renew_engine(config.CODEMINIONS_OWNER_RENEW_S)
            renew_lease_repo = CodeMinionsLeaseRepository(engine=renew_engine)
        return OwnerSupervisor(self.poller_deps(), lease_repo=lease_repo, renew_lease_repo=renew_lease_repo, **options)


_current: CodeMinionsWiring | None = None


def wiring_for(runtime: CodeMinionsRuntime | None) -> CodeMinionsWiring:
    """The process's wiring for ``runtime``; built on first use, rebuilt when the runtime changes."""
    global _current  # noqa: PLW0603  # one channel per process, shared by every request and the lifespan tasks
    if _current is None or _current.runtime is not runtime:
        _current = CodeMinionsWiring.from_config(runtime)
    return _current


def current() -> CodeMinionsWiring | None:
    """The process's wiring if one is built; None before the first ``wiring_for``."""
    return _current


async def close_wiring(drain_s: float = 0) -> None:
    """Drop the process's wiring, drain its background steps for up to ``drain_s`` and close its transport
    (lifespan shutdown); the user events long polls end first (the wiring's ``shutdown`` event is set)."""
    global _current  # noqa: PLW0603
    current, _current = _current, None
    if current is not None:
        await current.close(drain_s)


def snapshot_engine(runtime: CodeMinionsRuntime | None) -> SnapshotEngine:
    return wiring_for(runtime).snapshots


def session_service(runtime: CodeMinionsRuntime | None) -> CodeMinionsSessionService:
    return wiring_for(runtime).session_service()


def session_messages(runtime: CodeMinionsRuntime | None) -> SessionMessages:
    return wiring_for(runtime).session_messages()


def snapshot_admin(runtime: CodeMinionsRuntime | None) -> SnapshotAdminService:
    return wiring_for(runtime).snapshot_admin()


def bulk_repo(runtime: CodeMinionsRuntime | None) -> CodeMinionsBulkRepository:
    return wiring_for(runtime).bulk_repo()


def admin_queries(runtime: CodeMinionsRuntime | None) -> AdminQueryService:
    return wiring_for(runtime).admin_queries()


def admin_actions(runtime: CodeMinionsRuntime | None) -> AdminSessionActions:
    return wiring_for(runtime).admin_actions()


def reconciler(runtime: CodeMinionsRuntime | None) -> Reconciler:
    return wiring_for(runtime).reconciler()


def approval_service(runtime: CodeMinionsRuntime | None = None) -> ApprovalService:
    """Approvals with the notice hook: a decision writes its ``session.approval`` row and resumes the session."""
    return wiring_for(runtime).approval_service()


async def reconcile_forever(runtime: CodeMinionsRuntime | None) -> None:
    """Run one reconcile pass per period on the replica holding the leader lock; errors never stop the loop."""
    if config.CODEMINIONS_ORPHAN_DELETE:
        logger.info(orphan_delete_precondition(runtime.scope if runtime else None))
    while True:
        try:
            async with async_leader_lock(CODEMINIONS_RECONCILE_LOCK_ID) as acquired:
                if acquired:
                    await reconciler(runtime).run_pass()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"CodeMinions reconcile pass failed: {type(exc).__name__}")
        await asyncio.sleep(config.CODEMINIONS_RECONCILE_INTERVAL_S)
