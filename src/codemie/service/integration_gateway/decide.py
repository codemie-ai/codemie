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

"""Core `decide`: one E5 authorization decision through the seams, under one time budget and its lane's load bound.

Lanes: before the bound and before any database read, the request address alone (normalized as validation reads it)
and the public host groups pick the lane. The groups are the customer config's, read once per request
(`PublicHostSource`; the customer config file is re-read within 30 s of an edit, no restart; a value saved in the
admin form follows the 60 s snapshot refresh), so an admin edit applies
to running sessions and a removed group closes within that bound for lane and allow alike. An address
whose `host[:port]` is in the union of every group's hosts is a public host request and runs on the fast lane, when
one is configured; every other request, one that cannot be parsed or lies outside the route included, on the
integration lane. The integration lane refuses at once when full; the fast lane waits up to its `wait_seconds` for a
slot, and that wait counts against `DECIDE_BUDGET_SECONDS`. A public host request is served only when the host is in
the caller's current-phase groups (`CallerContext.public_host_groups`), else `Deny(public_host_not_allowed)`; a public
host reserves its whole host, so no integration is matched on it (integration settings under it are unreachable).
List a host in a group only where a GET with an arbitrary path and query neither stores nor forwards
requester-controlled data; the fast lane forwards the path and query as sent, and logs only the query's length,
never its text. On the fast lane a selected owner that is not a public host is `Deny(no_integration)` before the
write gate, so the fast lane never releases a credential. Each lane writes its rows to its own `AuditSink`;
strictness is a function of the lane and the answer kind (`_strict`), and every fast-lane row is strict.

Order: verify the caller token, `validate` (generic checks and normalization: escapes and dot segments), resolve the
caller kind, select the candidate (the longest address prefix of `/i/<host[:port]>/<path>`; one per origin of each
allowed integration's core Api), `select_path` (the Api's `route` at the candidate's origin: not served is
`bad_path`, before classification and the write gate; then the method override and partial-body checks, the Api's
`classify`, the hardening downgrade and the upstream URL), classify, gate (the caller's tool-call policy decides
whether a request asks, a read under `ASK_FOR_APPROVAL` included; in the setup phase a write is `write_denied` and a
read passes, the policy not applied; a push has no binding), the kinds check (an Api whose `credential_kinds()` is not
`{Authorization}` denies before any release), release the credential plan for the request's method and path, take its
one `Authorization` header as the allow's value and claim a single-use approval last (a push approval is never
claimed). A missing OAuth consent (`ConsentRequired`) is `Deny(consent_required)`. A public host serves GET and HEAD
alone, with no credential (nothing released, one strict `allow` row), and refuses every other method, OPTIONS
included, as `write_denied`, whatever its classification says. A seam that
raises, an undeliverable credential (another kind, or a header value that cannot travel) and a failed commit give
`Deny(internal)`; a seam that outlives `DECIDE_BUDGET_SECONDS` gives `Deny(unavailable)`, as
do a full load bound (after the lane's wait) and a failed strict audit write. Neither is a policy deny: both render
503 with Retry-After and no credential (AR-2). Errors are logged by type name only.
The seam work runs as a task: at the deadline the decision answers and the task keeps running until it ends or
`COMMIT_ALLOWANCE_SECONDS` more pass, when it is cancelled and frees its slot (a claim it took is rolled back);
`aclose` cancels the rest at shutdown. A busy or timed-out deny still
names the requested route, so it renders in that route's format, and is logged only.
An answer that came from the steps is then recorded through the lane's `AuditSink` as E7 rows, under the same
deadline and slot: the slot is freed once both the step task has ended and the record write has returned. An allow is
written strictly (`release`, preceded by `allow` with the approval id for a write), and a failed strict write answers
`Deny(unavailable)`; a deny writes one `deny` row (`approval_required` for a refusal pending approval), non-strict on
the integration lane, where it stays unchanged if that write fails, and strict on the fast lane. The rows hold a
credential fingerprint, never the credential. One log line per call carries ids, kind, sub, decision, reason and
duration; never the token, query values, body or credential. Rows and logs never hold the body, except the approval
row's display-only request preview (`ApprovalDisplay.request`); a preview that fails to build is logged by type name
only and changes no decision.
CR-003/CR-010: the approval claim is taken last, before the strict audit write, and kept (`commit`) only after it,
for an allow; a failed commit answers `Deny(internal)` and writes a corrective `deny` row. Any claim not kept is
rolled back in a tracked task off the answer path, including the claim of a step task that ends after the budget (by
its done-callback), so a failed audit never burns an approval while the store can be written. How a claim is held and
released is the sink's: it must not hold a connection across the audit write.
When the caller context carries a `DecisionHook`, each answer the steps gave is told to it after the answer, in a
tracked task bounded by `NOTE_MAX_IN_FLIGHT` (a full bound drops the note and logs); it never changes the answer.
A fast-lane note carries `lane="fast"` and is bounded by `FAST_NOTE_MAX_IN_FLIGHT` alone, taking no integration slot.
The note carries the display-only redacted request preview, built in that task after the answer: the handler's (the
card's for a write), the generic one with no handler, and url, content type and size for a deny before selection.
A preview that fails to build is logged by type name only and the note goes without it.
"""

from __future__ import annotations

import asyncio
import dataclasses
import time
from collections.abc import Callable, Coroutine, Mapping
from typing import Any
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial

from codemie.configs import logger
from codemie.core.tool_confirmation_policy import needs_confirmation
from codemie.service.integration_gateway.approvals import (
    ApprovalClaim,
    ApprovalDisplay,
    Binding,
    Granted,
    PartialBodyBinding,
    ProbeType,
    gate,
)
from codemie.service.integration_gateway.audit import (
    audit_record,
    credential_fingerprint,
    method_for_audit,
    request_id_for_audit,
)
from codemie.service.integration_gateway.callers import (
    CallerContext,
    CallerKinds,
    CallerRefusal,
    Principal,
)
from codemie.service.integration_gateway.candidates import (
    PublicHost,
    candidate_at,
    candidates_of,
    host_of,
    host_under,
    match,
)
from codemie.service.integration_gateway.catalogue import Catalogue, Route
from codemie.service.integration_gateway.lanes import Lane, LaneName
from codemie.service.integration_gateway.protocol import (
    Classification,
    ProtocolHandler,
    ProtocolRegistry,
    ProtocolRequest,
    generic_preview,
    request_preview,
)
from codemie.service.integration_gateway.protocol_registry import PROTOCOLS
from codemie.service.integration_gateway.public_hosts import (
    EMPTY,
    PublicHostGroups,
    PublicHostSource,
    no_public_hosts,
    origin_of,
)
from codemie.service.integration_gateway.refusal import unknown_host_refusal
from codemie.service.integration_gateway.seams import (
    AuditCaller,
    AuditRecord,
    AuditSink,
    CallerVerifier,
    CredentialHandle,
    CredentialReleaser,
    DecisionHook,
    DecisionNote,
)
from codemie.service.integration_gateway.types import Allow, DecisionKind, Deny, DenyReason, E5Request, Upstream
from codemie.service.integration_gateway.urls import audit_url, normalized_url
from codemie.service.integration_gateway.validate import (
    SelectedRequest,
    ValidatedRequest,
    address_of,
    locate,
    select_path,
    validate,
)
from codemie_integrations.values import ConsentRequired, CredentialFacts, CredentialNeeds

# The gateway's extAuth timeout: past it the gateway drops the answer. Budget plus commit allowance must end at least
# `EXTAUTH_TIMEOUT_MARGIN_SECONDS` before it, so an approval is never consumed for an answer already dropped (AR-6).
EXTAUTH_TIMEOUT_SECONDS = 5.0
EXTAUTH_TIMEOUT_MARGIN_SECONDS = 1.0
DECIDE_BUDGET_SECONDS = 3.0
# How long past the budget a sent COMMIT may take before the answer is logged as late. A seam task still running at
# budget plus this allowance is cancelled, so a hung seam frees its slot then.
COMMIT_ALLOWANCE_SECONDS = 1.0
# Decision notes being told to caller hooks at once; past it a note is dropped and logged, never waited for. Each holds
# an application-pool connection, so it counts in the gateway's app-pool budget (AR-5). Not below the default decision
# bound (`INTEGRATION_GATEWAY_MAX_IN_FLIGHT`, 8), so ordinary bursts keep every note (AR-15).
NOTE_MAX_IN_FLIGHT = 8
# Fast-lane decision notes being told at once, a bound of their own: they take none of `NOTE_MAX_IN_FLIGHT`. The
# session hook returns at once for them, so they hold no application-pool connection and add nothing to its budget.
FAST_NOTE_MAX_IN_FLIGHT = 64
# Threads of the fast lane's own executor, which runs its one database read. Each holds an application-pool connection,
# so they count in the app-pool budget. Three keep the default budget below the default pool and its overflow.
FAST_DB_WORKERS = 3
# How long `aclose` waits for claim rollbacks and decision notes before it cancels what is left.
ACLOSE_DRAIN_SECONDS = 10.0
AUDIT_SOURCE = "authz"

# The methods a public host serves. Not the safe-method set: OPTIONS is safe elsewhere but deliberately
# `write_denied` on a public host.
_PUBLIC_HOST_METHODS = frozenset({"GET", "HEAD"})
_INTERNAL = "internal error"
_UNAVAILABLE = "temporarily unavailable, retry later"
_UNDELIVERABLE = "credential cannot be delivered"
_CONSENT = "the integration's OAuth consent is missing; a person must give it"
# What an allow can carry: one `Authorization` header (E5). An Api or a plan with any other kind is refused.
_AUTHORIZATION = "Authorization"
_DELIVERABLE_KINDS = frozenset({_AUTHORIZATION})


def _utc_now() -> datetime:
    return datetime.now(UTC)


class _SlotHold:
    """One decision's slot, freed once both holders (the step task and the record write) have let go."""

    def __init__(self, slots: asyncio.Semaphore) -> None:
        self._slots = slots
        self._holders = 2

    def release(self) -> None:
        self._holders -= 1
        if self._holders == 0:
            self._slots.release()


@dataclass
class _Trace:
    """What one decision learned so far, for its log line and audit rows; identifiers and a fingerprint only.

    `preview` is the builder of the note's display-only request preview; it runs only when the note is told. `lane` is
    the lane the address picked, before the bound. `public` is the public host groups read for this request, and
    `public_host` the request's host key when the address is on one of their hosts.
    """

    lane: Lane
    public: PublicHostGroups = EMPTY
    public_host: str | None = None
    route: Route | None = None
    kind: str | None = None
    iss: str | None = None
    sub: str | None = None
    principal: Principal | None = None
    attributes: Mapping[str, str] = field(default_factory=dict)
    url: str | None = None  # the normalized url, unredacted; reaches a row only through `audit_url`
    selected: SelectedRequest | None = None  # the request with its integration and matched path entry
    gated: bool = False  # unsafe or asked: went through `gate`
    approval_id: str | None = None
    credential_id: str | None = None
    credential_fp: str | None = None
    error: str | None = None
    answered_in_time: bool = False
    late: bool = False  # the decision answered without the step task's result; its claim is rolled back on its end
    claim: ApprovalClaim | None = None  # taken and not yet committed or rolled back
    hook: DecisionHook | None = None
    hold: _SlotHold | None = None
    preview: Callable[[], Mapping[str, Any] | None] | None = None


class Decider:
    def __init__(  # noqa: PLR0913  # collaborators injected explicitly
        self,
        *,
        catalogue: Catalogue,
        verifier: CallerVerifier,
        kinds: CallerKinds,
        releaser: CredentialReleaser,
        audit: AuditSink,
        max_in_flight: int,
        clock: Callable[[], datetime] = _utc_now,
        protocols: ProtocolRegistry = PROTOCOLS,
        public_hosts: PublicHostSource = no_public_hosts,
        fast_lane: Lane | None = None,
    ) -> None:
        """`public_hosts` answers the public host groups; it is called once per request. The integration lane is
        `max_in_flight` slots refusing at once, written to `audit`; `fast_lane`, when set, takes the public host
        requests (without it they run on the integration lane)."""
        self._catalogue = catalogue
        self._public_hosts = public_hosts
        self._protocols = protocols
        self._verifier = verifier
        self._kinds = kinds
        self._releaser = releaser
        self._clock = clock
        self._slots = asyncio.Semaphore(max_in_flight)
        self._integration_lane = Lane(LaneName.INTEGRATION, self._slots, 0.0, audit)
        self._fast_lane = fast_lane
        self._running: set[asyncio.Task[Allow | Deny]] = set()
        self._pending: set[asyncio.Task[None]] = set()  # claim rollbacks and decision notes
        self._notes_in_flight = 0
        self._fast_notes_in_flight = 0

    def _trace_for(self, request: E5Request) -> _Trace:
        """The trace with the lane picked from the address and the public host groups alone: the fast lane (when
        configured) for an address on a public host, else the integration lane. The groups are read here, once; a
        source that raises counts as no groups (logged by error type name), so a public host is then not served."""
        try:
            public = self._public_hosts()
        except Exception as e:  # noqa: BLE001 - fail closed: no public host; logged by error type name only
            logger.warning("integration gateway public host groups not read error=%s", type(e).__name__)
            public = EMPTY
        address = address_of(request, self._catalogue)
        host = host_under(address, public.all_hosts()) if address is not None else None
        lane = self._fast_lane if host is not None and self._fast_lane is not None else self._integration_lane
        return _Trace(lane, public=public, public_host=host)

    async def decide(self, request: E5Request) -> tuple[Allow | Deny, Route | None]:
        started = time.monotonic()
        trace = self._trace_for(request)
        try:
            result = await self._bounded(request, trace, started)
            if trace.answered_in_time:
                result = await self._record(request, trace, result, started)
                result = await self._settle(request, trace, result, started)
        finally:
            if not trace.answered_in_time:
                trace.late = True  # also when cancelled: the step task rolls its claim back when it ends
            self._drop_claim(trace)
            if trace.hold is not None:
                trace.hold.release()
        self._log(request, trace, result, started)
        if trace.answered_in_time:
            self._note(request, trace, result)
        elapsed = time.monotonic() - started
        if elapsed > DECIDE_BUDGET_SECONDS + COMMIT_ALLOWANCE_SECONDS:
            logger.warning("integration gateway decision answered late duration_ms=%d", round(elapsed * 1000))
        return result, trace.route

    async def _bounded(self, request: E5Request, trace: _Trace, started: float) -> Allow | Deny:
        """Take a slot of the trace's lane (a full lane waits up to its `wait_seconds`, else is busy), then run the
        steps for what is left of the budget."""
        slots = trace.lane.slots
        if not await self._take_slot(trace.lane, started):
            trace.error = "busy"
            trace.route = self._catalogue.route(request.route_id or "")
            return Deny(DenyReason.UNAVAILABLE, _UNAVAILABLE)
        hold = trace.hold = _SlotHold(slots)
        task = asyncio.ensure_future(self._guarded(request, trace))
        self._running.add(task)
        task.add_done_callback(lambda t: self._finished(t, hold, trace))
        remaining = max(0.0, started + DECIDE_BUDGET_SECONDS - time.monotonic())
        done, _ = await asyncio.wait({task}, timeout=remaining)
        if task not in done:
            trace.late = True
            trace.error = TimeoutError.__name__
            trace.route = trace.route or self._catalogue.route(request.route_id or "")
            asyncio.get_running_loop().call_later(COMMIT_ALLOWANCE_SECONDS, task.cancel)
            return Deny(DenyReason.UNAVAILABLE, _UNAVAILABLE)
        trace.answered_in_time = True
        return task.result()

    @staticmethod
    async def _take_slot(lane: Lane, started: float) -> bool:
        """Whether a slot of the lane was taken: at once when free, else within its wait and the budget left."""
        if not lane.slots.locked():
            await lane.slots.acquire()  # free, so this does not wait
            return True
        wait = min(lane.wait_seconds, started + DECIDE_BUDGET_SECONDS - time.monotonic())
        if wait <= 0:
            return False
        try:
            await asyncio.wait_for(lane.slots.acquire(), timeout=wait)
        except TimeoutError:
            return False
        return True

    async def _record(self, request: E5Request, trace: _Trace, result: Allow | Deny, started: float) -> Allow | Deny:
        """Write the E7 rows to the lane's sink; a failed strict write answers `Deny(unavailable)`, a failed non-strict
        (integration-lane deny) row changes nothing.

        The call is not wrapped in a timer: the sink applies the deadline itself and shields a COMMIT already sent.
        """
        strict = _strict(trace.lane, result.kind)
        try:
            await trace.lane.audit.record(
                self._records(request, trace, result), strict=strict, deadline=started + DECIDE_BUDGET_SECONDS
            )
        except Exception as e:  # noqa: BLE001 - logged by error type name only
            if not strict:
                logger.warning("integration gateway audit deny row not written error=%s", type(e).__name__)
                return result
            trace.error = type(e).__name__
            return Deny(DenyReason.UNAVAILABLE, _UNAVAILABLE)
        return result

    async def _settle(self, request: E5Request, trace: _Trace, result: Allow | Deny, started: float) -> Allow | Deny:
        """Commit the claim of an allow after its audit commit; a failed commit is `Deny(internal)`, else roll back.

        The allow and release rows are already written then, so a commit that fails, or whose answer is cancelled
        (the commit itself is shielded and finishes), is followed by a corrective non-strict `deny` row. A rollback
        runs in a tracked task off the answer path (AR-14): the answer never waits for the compensating release.
        """
        claim = trace.claim
        if claim is None:
            return result
        if isinstance(result, Allow):
            commit = asyncio.ensure_future(claim.commit())
            try:
                await asyncio.shield(commit)
            except asyncio.CancelledError:
                trace.claim = None
                self._track(self._after_cancelled_commit(commit, request, trace, started))
                raise
            except Exception as e:  # noqa: BLE001 - logged by error type name only
                trace.error = type(e).__name__
                result = Deny(DenyReason.INTERNAL, _INTERNAL)
                await self._correct(request, trace, started)
            else:
                trace.claim = None
                return result
        self._drop_claim(trace)
        return result

    async def _after_cancelled_commit(
        self, commit: asyncio.Future[None], request: E5Request, trace: _Trace, started: float
    ) -> None:
        """The answer was cancelled during the claim commit: let the commit end, then correct the allow rows."""
        try:
            await commit
        except Exception as e:  # noqa: BLE001 - the claim rolled itself back; logged by error type name only
            logger.warning("integration gateway approval claim commit failed after cancel error=%s", type(e).__name__)
        await self._correct(request, trace, started)

    async def _correct(self, request: E5Request, trace: _Trace, started: float) -> None:
        """One non-strict `deny` row (internal, with the approval id) after allow rows whose write was not released."""
        deny = Deny(DenyReason.INTERNAL, _INTERNAL, approval_id=trace.approval_id)
        deadline = max(started + DECIDE_BUDGET_SECONDS, time.monotonic() + COMMIT_ALLOWANCE_SECONDS)
        try:
            await trace.lane.audit.record(
                self._records(request, trace, deny), strict=_strict(trace.lane, deny.kind), deadline=deadline
            )
        except Exception as e:  # noqa: BLE001 - logged by error type name only
            logger.warning("integration gateway corrective deny row not written error=%s", type(e).__name__)

    def _drop_claim(self, trace: _Trace) -> None:
        """Roll back a claim still held by the trace, in a tracked task; at most once per claim."""
        claim, trace.claim = trace.claim, None
        if claim is not None:
            self._track(self._rollback(claim))

    @staticmethod
    async def _rollback(claim: ApprovalClaim) -> None:
        try:
            await claim.rollback()
        except Exception as e:  # noqa: BLE001 - logged by error type name only
            logger.warning("integration gateway approval claim not rolled back error=%s", type(e).__name__)

    def _track(self, coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.ensure_future(coro)
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)
        return task

    def _where(self, request: E5Request, trace: _Trace, result: Allow | Deny) -> tuple[Route | None, str | None]:
        """The route and the E7 form of the url for this answer: values masked, kept only as an allow's handler says."""
        if isinstance(result, Allow) and trace.selected is not None and trace.url is not None:
            handler = self._protocols.handler_for(trace.selected.path_class)
            kept = handler.audit_query_values if handler is not None else frozenset()
            return trace.route, audit_url(trace.url, kept)
        if trace.route is not None and trace.url is not None:  # past validation: the request's normalized url
            return trace.route, audit_url(trace.url, frozenset())
        route, url = locate(request, self._catalogue)
        route = trace.route or route
        return route, audit_url(url, frozenset()) if url is not None and route else None

    def _note(self, request: E5Request, trace: _Trace, result: Allow | Deny) -> None:
        """Tell the caller's hook the answer, in a tracked task; a full bound drops the note and logs it.

        The drop is logged with the caller's session and the route class only (spec AC33): nothing the sandbox sent.
        """
        hook = trace.hook
        if hook is None:
            return
        route, url = self._where(request, trace, result)
        fast = trace.lane.name is LaneName.FAST
        if fast:
            in_flight, bound = self._fast_notes_in_flight, FAST_NOTE_MAX_IN_FLIGHT
        else:
            in_flight, bound = self._notes_in_flight, NOTE_MAX_IN_FLIGHT
        if in_flight >= bound:
            logger.warning(
                "integration gateway decision note dropped session=%s route_class=%s",
                trace.attributes.get("session"),
                route.route_class if route is not None else None,
            )
            return
        note = self._decision_note(request, trace, result, route, url)
        preview = self._note_preview(request, trace)
        if fast:
            self._fast_notes_in_flight += 1
        else:
            self._notes_in_flight += 1
        self._track(self._tell(hook, note, preview))

    @staticmethod
    def _decision_note(
        request: E5Request, trace: _Trace, result: Allow | Deny, route: Route | None, url: str | None
    ) -> DecisionNote:
        deny = result if isinstance(result, Deny) else None
        return DecisionNote(
            decision="deny" if deny is not None else "allow",
            reason=deny.reason.value if deny is not None else None,
            route=route.route_id if route is not None else None,
            method=method_for_audit(request.method),
            url=url,
            approval_id=deny.approval_id if deny is not None else trace.approval_id,
            request_id=request_id_for_audit(request.request_id),
            route_class=route.route_class if route is not None else None,
            tool_call_id=request.tool_call_id,
            lane=trace.lane.name.value,
        )

    def _note_preview(self, request: E5Request, trace: _Trace) -> Callable[[], Mapping[str, Any] | None] | None:
        preview = trace.preview
        if preview is None and trace.selected is None:
            _, located = locate(request, self._catalogue)
            if located is not None:
                preview = partial(_unselected_preview, request, located)
        return preview

    async def _tell(
        self, hook: DecisionHook, note: DecisionNote, preview: Callable[[], Mapping[str, Any] | None] | None
    ) -> None:
        """Build the note's preview off the answer path, then tell the hook; a builder that raises sends None."""
        try:
            shown = None
            if preview is not None:
                try:
                    built = preview()
                    shown = dict(built) if built is not None else None
                # display only, logged by error type name only
                except Exception as e:  # noqa: BLE001
                    logger.warning("integration gateway decision note preview not built error=%s", type(e).__name__)
            await hook.decided(dataclasses.replace(note, request=shown))
        # best effort, logged by error type name only
        except Exception as e:  # noqa: BLE001
            logger.warning("integration gateway decision note not written error=%s", type(e).__name__)
        finally:
            if note.lane == LaneName.FAST:
                self._fast_notes_in_flight -= 1
            else:
                self._notes_in_flight -= 1

    def _records(self, request: E5Request, trace: _Trace, result: Allow | Deny) -> list[AuditRecord]:
        """A deny is one `deny` (or `approval_required`) row; an allow is `release`, preceded by `allow` (with its
        approval id) for a gated request."""
        caller = None
        if trace.kind is not None:
            caller = AuditCaller(trace.kind, trace.iss, trace.sub, trace.principal, dict(trace.attributes))
        route, url = self._where(request, trace, result)
        now = self._clock().isoformat()

        def row(decision: str, **extra: str | None) -> AuditRecord:
            return audit_record(
                decision,
                time=now,
                source=AUDIT_SOURCE,
                caller=caller,
                method=request.method,
                url=url,
                route=route.route_id if route is not None else None,
                request_id=request.request_id,
                traceparent=request.traceparent,
                tool_call_id=request.tool_call_id,
                **extra,
            )

        if isinstance(result, Deny):
            # E7 (s3a, s3b): a refusal pending approval is its own decision, `approval_required`.
            decision = "approval_required" if result.reason is DenyReason.APPROVAL_REQUIRED else "deny"
            return [row(decision, reason=result.reason.value, approval_id=result.approval_id)]
        if result.kind is DecisionKind.ALLOW:  # a public host: nothing released, so no credential id
            return [row("allow", approval_id=trace.approval_id)]
        release = row("release", credential_id=trace.credential_id, credential_fp=trace.credential_fp)
        if trace.gated:
            return [row("allow", approval_id=trace.approval_id), release]
        return [release]

    async def aclose(self) -> None:
        """Cancel the seam tasks that outlived their decision, close the fast lane's audit sink (writing what it has
        queued), then drain the claim rollbacks and decision notes.

        The close and the drain share one `ACLOSE_DRAIN_SECONDS` bound; what is still running then is cancelled and
        its count logged.
        """
        tasks = list(self._running)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + ACLOSE_DRAIN_SECONDS
        await self._close_fast_audit(ACLOSE_DRAIN_SECONDS)
        while live := [task for task in self._pending if not task.done()]:
            remaining = deadline - loop.time()
            if remaining <= 0:
                logger.warning("integration gateway shutdown drain timed out cancelled=%d", len(live))
                for task in live:
                    task.cancel()
                await asyncio.gather(*live, return_exceptions=True)
                return
            await asyncio.wait(live, timeout=remaining)

    async def _close_fast_audit(self, seconds: float) -> None:
        """Await the fast sink's `aclose`, when it has one, for at most `seconds`; a failure is logged by type name."""
        aclose = getattr(self._fast_lane.audit, "aclose", None) if self._fast_lane is not None else None
        if aclose is None:
            return
        try:
            async with asyncio.timeout(seconds):
                await aclose()
        except Exception as e:  # noqa: BLE001 - shutdown goes on; only the type name is logged
            logger.warning("integration gateway shutdown fast audit close failed error=%s", type(e).__name__)

    def _finished(self, task: asyncio.Task[Allow | Deny], hold: _SlotHold, trace: _Trace) -> None:
        self._running.discard(task)
        hold.release()
        if trace.late:  # nobody will commit it: the decision already answered without this task's result
            self._drop_claim(trace)

    async def _guarded(self, request: E5Request, trace: _Trace) -> Allow | Deny:
        try:
            return await self._steps(request, trace)
        # any seam failure is an internal deny, logged by type name only
        except Exception as e:  # noqa: BLE001
            trace.error = type(e).__name__
            return Deny(DenyReason.INTERNAL, _INTERNAL)

    async def _steps(self, request: E5Request, trace: _Trace) -> Allow | Deny:  # noqa: PLR0911  # one early return per distinct outcome
        caller = await self._caller(request, trace)
        if isinstance(caller, Deny):
            return caller
        validated, ctx = caller
        selected = self._select(request, validated, ctx, trace)
        if isinstance(selected, Deny):
            return selected
        public = isinstance(selected.integration, PublicHost)
        if trace.lane.name is LaneName.FAST and not public:
            # The fast lane answers only public hosts: nothing is released on it.
            return Deny(DenyReason.NO_INTEGRATION, "no public host at this address")
        trace.selected, trace.url = selected, selected.normalized_url
        granted = await self._gate_writes(request, selected, public, ctx, trace)
        if isinstance(granted, Deny):
            return granted
        if public:  # a GET or HEAD on a public host: nothing is released; an approval is claimed
            refused = await self._claim(request, granted, ctx, trace)
            if refused is not None:
                return refused
            # The query is requester-controlled and goes upstream: log its length only, never its text.
            logger.info(
                "integration gateway public host request_id=%s query_length=%d",
                request.request_id,
                len(request.raw_query or ""),
            )
            return Allow(None, _upstream(selected, request.raw_query))
        authorization = await self._authorization(request, selected, ctx, trace)
        if isinstance(authorization, Deny):
            return authorization
        refused = await self._claim(request, granted, ctx, trace)
        if refused is not None:
            return refused
        return Allow(authorization, _upstream(selected, request.raw_query))

    async def _caller(self, request: E5Request, trace: _Trace) -> tuple[ValidatedRequest, CallerContext] | Deny:
        """The verified caller's context and the validated request; the caller is traced even when refused."""
        if not request.caller_token:
            return Deny(DenyReason.INVALID_CALLER, "caller token is missing")
        identity = await self._verifier.verify(request.caller_token)
        if isinstance(identity, Deny):
            return identity
        trace.kind, trace.iss, trace.sub = identity.kind, identity.iss, identity.sub
        validated = validate(request, self._catalogue)
        if isinstance(validated, Deny):
            return validated
        trace.route = validated.route
        ctx = await self._kinds.resolve(identity, lane=trace.lane.name)
        if isinstance(ctx, Deny):
            return ctx
        if isinstance(ctx, CallerRefusal):
            trace.principal, trace.attributes = ctx.principal, ctx.attributes
            return ctx.deny
        trace.principal, trace.attributes, trace.hook = ctx.principal, ctx.attributes, ctx.decision_hook
        return validated, ctx

    async def _gate_writes(
        self, request: E5Request, selected: SelectedRequest, public: bool, ctx: CallerContext, trace: _Trace
    ) -> Granted | Deny:
        """The caller's tool-call policy decides whether a request asks, through `gate` with its handler's binding.

        A request is safe when its handler says so (`is_safe`). When
        the caller has no approver (`approval_available` False), a request the policy asks about is `write_denied`
        instead of an approval card, and one it does not ask about passes: the policy itself is the caller's, applied
        the same way for every caller. On a public host the method alone decides, in place of classification: GET
        and HEAD are safe (they ask only when the policy asks of every call), any other is `write_denied`.
        A path class with no handler is `Deny(internal)`: nothing is classified, bound or approved.
        """
        handler = self._protocols.handler_for(selected.path_class)
        proto = ProtocolRequest.of(request, selected, ())
        if handler is None:
            trace.error = "no_protocol_handler"
            trace.preview = partial(generic_preview, proto)
            return Deny(DenyReason.INTERNAL, "no protocol handler for the path class")
        classification = handler.classify(proto)
        if public:
            # No classification widens the methods a public host serves.
            trace.preview = partial(self._preview, handler, proto, classification)
            if request.method not in _PUBLIC_HOST_METHODS:
                return Deny(DenyReason.WRITE_DENIED, "only GET and HEAD are served on a public host")
            is_safe = True
        else:
            is_safe = handler.is_safe(proto)
        ask = needs_confirmation(ctx.tool_call_policy, lambda: is_safe)
        if ask and not ctx.approval_available:  # nobody can approve here: a must-ask answer is a denial, not a card
            trace.preview = partial(self._preview, handler, proto, classification)
            return Deny(DenyReason.WRITE_DENIED, "writes are not allowed for this caller")
        if is_safe and not ask:
            trace.preview = partial(self._preview, handler, proto, classification)
            return Granted(None, False)
        trace.gated = True  # unsafe or asked: the audit keeps the allow row with its approval id
        binding: Binding | Callable[[], Binding | Deny | ProbeType] = handler.binding(proto, classification)
        if ask or isinstance(binding, PartialBodyBinding):  # it goes to approval: the card gets its preview now
            display = ApprovalDisplay(
                tool_call_id=request.tool_call_id, request=self._preview(handler, proto, classification)
            )
            trace.preview = lambda: display.request
        else:
            display = ApprovalDisplay(tool_call_id=request.tool_call_id)
            trace.preview = partial(self._preview, handler, proto, classification)
        gated = await gate(binding, ask, is_safe, ctx.approval_sink, display=display)
        if isinstance(gated, Deny):
            return gated
        trace.approval_id = gated.approval_id
        return gated

    @staticmethod
    def _preview(
        handler: ProtocolHandler, proto: ProtocolRequest, classification: Classification
    ) -> dict[str, Any] | None:
        """The approval card's display-only request preview; None when it cannot be built (never changes the answer)."""
        try:
            return request_preview(handler, proto, classification)
        except Exception as e:
            logger.warning("integration gateway approval request preview not built error=%s", type(e).__name__)
            return None

    async def _authorization(
        self, request: E5Request, selected: SelectedRequest, ctx: CallerContext, trace: _Trace
    ) -> str | Deny:
        """The upstream Authorization value: the kinds checked first, then the released plan's one header."""
        integration = selected.integration
        api = integration.api
        facts = _facts(api.credential_needs(), request, selected)
        if api.credential_kinds() != _DELIVERABLE_KINDS or facts is None:
            return Deny(DenyReason.INTERNAL, _UNDELIVERABLE)
        handle = integration.credential or CredentialHandle(integration.setting_id, api, None)
        plan = await self._releaser.release(ctx.principal, handle, facts)
        if isinstance(plan, Deny):
            return plan
        if isinstance(plan, ConsentRequired):
            return Deny(DenyReason.CONSENT_REQUIRED, _CONSENT)
        value = plan.header(_AUTHORIZATION)
        if plan.kinds() != _DELIVERABLE_KINDS or len(plan.headers) != 1 or value is None or not _header_safe(value):
            return Deny(DenyReason.INTERNAL, _UNDELIVERABLE)
        trace.credential_id, trace.credential_fp = integration.setting_id, credential_fingerprint(value)
        return value

    @staticmethod
    async def _claim(request: E5Request, granted: Granted, ctx: CallerContext, trace: _Trace) -> Deny | None:
        """CR-003: a consumable approval is claimed uncommitted, last; `decide` commits it after the audit commit."""
        if not granted.consume or granted.approval_id is None:
            return None
        claim = await ctx.approval_sink.claim(granted.approval_id, request.request_id)
        if claim is None:
            return Deny(DenyReason.APPROVAL_REQUIRED, "approval already used", approval_id=granted.approval_id)
        trace.claim = claim
        return None

    def _select(
        self, request: E5Request, validated: ValidatedRequest, ctx: CallerContext, trace: _Trace
    ) -> SelectedRequest | Deny:
        """The candidate whose address prefix is the longest prefix of the request address, then the path entry it
        serves the request with; the upstream is the candidate's.

        An address on a public host matches that host alone, and only when it is in the caller's current-phase groups
        (resolved from the groups read for this request), else `Deny(public_host_not_allowed)`: no integration is
        matched on a public host. Any other address is matched among the caller's integrations.
        """
        if trace.public_host is not None:
            if trace.public_host not in trace.public.hosts_of(ctx.public_host_groups):
                return Deny(
                    DenyReason.PUBLIC_HOST_NOT_ALLOWED, unknown_host_refusal("outside_groups", trace.public_host)
                )
            owner = PublicHost(trace.public_host, origin_of(trace.public_host))
            candidates = [candidate_at(owner, owner.origin, owner.base_path)]
        else:
            candidates = [c for integration in ctx.allowed_integrations for c in candidates_of(integration)]
        matched = match(candidates, validated.remainder)
        if isinstance(matched, Deny):
            return matched
        candidate, rest = matched
        return select_path(request, validated, candidate, rest, self._catalogue)

    @staticmethod
    def _log(request: E5Request, trace: _Trace, result: Allow | Deny, started: float) -> None:
        decision, reason = ("deny", result.reason.value) if isinstance(result, Deny) else ("allow", "")
        logger.info(
            "integration gateway decision request_id=%s route_id=%s kind=%s sub=%s decision=%s reason=%s "
            "duration_ms=%d error=%s",
            request.request_id,
            request.route_id,
            trace.kind,
            trace.sub,
            decision,
            reason,
            round((time.monotonic() - started) * 1000),
            trace.error,
        )


def _facts(needs: CredentialNeeds, request: E5Request, selected: SelectedRequest) -> CredentialFacts | None:
    """The request facts for `credential()`: the method and the absolute path the Api routed (its base path plus the
    remainder). None when the Api needs header values or a payload hash, which the gateway does not hold."""
    if needs.headers or needs.payload_hash:
        return None
    return CredentialFacts(method=request.method, path=f"{selected.base_path}/{selected.rest}")


def _header_safe(value: str) -> bool:
    """Whether a value can travel in a header: printable ASCII with no surrounding whitespace."""
    return bool(value) and value == value.strip() and value.isascii() and value.isprintable()


def _strict(lane: Lane, kind: DecisionKind) -> bool:
    """Whether the rows of an answer of this kind on this lane are written strictly: every fast-lane answer's are; on
    the integration lane an allow's are, a deny's are not.

    A failed strict write answers `Deny(unavailable)`; a failed non-strict one changes nothing.
    """
    return lane.name is LaneName.FAST or kind in (DecisionKind.ALLOW, DecisionKind.ALLOW_CREDENTIAL)


def _unselected_preview(request: E5Request, url: str) -> dict[str, Any]:
    """A deny before selection shows the located url, the content type and the body size, never the body."""
    return generic_preview(ProtocolRequest.unselected(request, url), body="size")


def _upstream(selected: SelectedRequest, raw_query: str | None) -> Upstream:
    """The selected upstream: host, port, TLS by scheme, base path + rest + the raw query verbatim."""
    origin = selected.origin
    path = normalized_url(f"{selected.base_path}/", selected.rest, raw_query)
    return Upstream(host_of(origin), origin.effective_port, origin.scheme == "https", path)
