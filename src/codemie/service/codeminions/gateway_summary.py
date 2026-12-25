# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

"""``gateway.summary``: what the integration gateway decided for one agent tool call, per host (contract 257a937).

One event ``{parent_id, host, requests, allowed, denied}`` per (tool call, host), written by the session's owner while
it routes the host's events (``EventRouter``):

- when a tool call ends: its ``tool_call_update`` ``completed`` or ``failed``. A Bash call left running in the
  background (``run_in_background``, the host announces it with ``process.started``) ends at its ``process.ended``
  instead, since its command keeps calling the gateway; one the host never announces is summarized at the turn end;
- at ``agent.turn_end`` for every tag the turn's gateway calls carried that has no summary yet (a call still open, a
  tag naming no tool call) and, as ``parent_id`` null, for the turn's untagged calls; a background call still running
  is left to its ``process.ended``;
- on a new event generation (a changed ``stream``): the host forgets the old generation's open background commands
  and never ends them, so the owner closes them itself (``close_previous``) and writes their summaries.

Counts come from the gateway's own E7 audit rows (``integration_gateway_audit``), which every decision writes before
it answers, both lanes: the fast lane's public host calls write no ``gateway.decision`` event but are audited (one
strict ``allow`` row). So a tool call's rows are all committed before the call can end, the counters survive any pod
restart, and the gateway pods (a separate app) need no channel to the owner. A request counts once: ``release`` and an
ungated, credential-less ``allow`` (a public host) are allowed, ``deny`` and ``approval_required`` denied, and the
``allow`` row that precedes a gated write's ``release`` is not counted again. A row with no url (refused before its
address was read) names no host and is not counted. Reads stay on the audit time index: a tagged call is read from
its ``tool_call`` event's storage time (less ``SINCE_MARGIN`` for the pods' clocks), a turn from the previous turn
boundary to its ``agent.turn_end``.

Once per (tool call, host): a parent that already has a summary after its own start is skipped, and a null parent's
summary is keyed by its turn end (the summary's ``time`` is the closing event's, and one with that time after it
counts as written), so routing a window again writes nothing twice. A failure is logged and dropped: a summary is
display only and never holds up routing; a lost lease (``LeaseLost``) still stops the window.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import Engine, exists, literal_column, select
from sqlmodel import Session

from codemie.clients.postgres import get_session
from codemie.configs.logger import logger
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_lease_repository import LeaseLost
from codemie.repository.codeminions_turn_boundaries import ENDED_TURN_KINDS
from codemie.repository.integration_gateway_audit_repository import (
    DecisionCount,
    IntegrationGatewayAuditRepository,
)
from codemie.rest_api.models.codeminions import (
    SESSION_EVENT_TURN_KINDS_SQL,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
)
from codemie.service.codeminions.sessions.events import append_backend_event_in
from codemie.service.codeminions.event_kinds import (
    AGENT_TURN_END,
    AGENT_UPDATE,
    BACKGROUND_TASK_ENDED,
    BACKGROUND_TASK_STARTED,
    GATEWAY_SUMMARY,
    PROCESS_ENDED,
    PROCESS_STARTED,
)

SUMMARY_KIND = GATEWAY_SUMMARY
TURN_END = AGENT_TURN_END
SANDBOX_CALLER = "sandbox"  # the audit rows' caller kind of a session sandbox (gateway_caller_kind.KIND)
SINCE_MARGIN = timedelta(seconds=60)
_TERMINAL = frozenset({"completed", "failed"})
_DEFAULT_PORTS = {"http": 80, "https": 443}
_DENIED = frozenset({"deny", "approval_required"})

_E = CodeMinionsSessionEvent


@dataclass(frozen=True)
class HostSummary:
    """One ``gateway.summary`` payload."""

    parent_id: str | None
    host: str
    allowed: int
    denied: int

    def payload(self) -> dict[str, Any]:
        return {
            "parent_id": self.parent_id,
            "host": self.host,
            "requests": self.allowed + self.denied,
            "allowed": self.allowed,
            "denied": self.denied,
        }


def host_of(url: str | None) -> str | None:
    """``host[:port]`` of an audited url as in ``/i/<host[:port]>``: lower case, the scheme's default port dropped;
    None when there is no url or no host."""
    if not url:
        return None
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    if not host:
        return None
    if ":" in host:  # IPv6
        host = f"[{host}]"
    if port is None or _DEFAULT_PORTS.get(parts.scheme.lower()) == port:
        return host
    return f"{host}:{port}"


def tally(rows: Iterable[DecisionCount]) -> dict[tuple[str | None, str], list[int]]:
    """``(tag, host) -> [allowed, denied]`` over audit row counts (module docstring: a request counts once)."""
    counts: dict[tuple[str | None, str], list[int]] = {}
    for row in rows:
        host = host_of(row.url)
        if host is None:
            continue
        if row.decision in _DENIED:
            index = 1
        elif row.decision == "release" or (row.decision == "allow" and not row.gated and not row.credentialed):
            index = 0
        else:
            continue
        counts.setdefault((row.tool_call_id, host), [0, 0])[index] += row.count
    return counts


def is_background_call(update: Any) -> bool:
    """Whether an ACP tool-call update is a Bash call run in the background, by the rule the host announces
    ``process.started`` with (``rawInput.run_in_background`` true and a command; any tool name but Bash excluded)."""
    if not isinstance(update, dict):
        return False
    raw = update.get("rawInput")
    if not isinstance(raw, dict) or raw.get("run_in_background") is not True or not isinstance(raw.get("command"), str):
        return False
    meta = update.get("_meta")
    claude = meta.get("claudeCode") if isinstance(meta, dict) else None
    tool = claude.get("toolName") if isinstance(claude, dict) else None
    return tool is None or tool == "Bash"


def terminal_tool_call(payload: Any) -> tuple[str, str] | None:
    """``(toolCallId, status)`` of an ``agent.update`` payload that ends a tool call, else None."""
    update = payload.get("update") if isinstance(payload, dict) else None
    if not isinstance(update, dict) or update.get("sessionUpdate") != "tool_call_update":
        return None
    call_id, status = update.get("toolCallId"), update.get("status")
    if not isinstance(call_id, str) or not call_id or status not in _TERMINAL:
        return None
    return call_id, status


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


class GatewaySummaries:
    """Writes a session's ``gateway.summary`` events from the routed host events; one instance per owner process."""

    def __init__(
        self,
        events: CodeMinionsEventRepository | None = None,
        audit: IntegrationGatewayAuditRepository | None = None,
        *,
        engine: Engine | None = None,
    ) -> None:
        # engine None means the application engine (``get_session`` default); tests pass their own.
        self._events = events or CodeMinionsEventRepository(engine)
        self._audit = audit or IntegrationGatewayAuditRepository()
        self._engine = engine

    async def on_row(self, session_id: str, row: CodeMinionsSessionEvent) -> None:
        """The summaries a routed host event closes: a tool call's end, a background command's end, a turn's end."""
        if row.kind == AGENT_UPDATE and terminal_tool_call(row.payload) is None:
            return  # the common case: no thread, no read
        await self._best_effort(session_id, row.kind, self._on_row, session_id, row)

    async def close_previous(self, session_id: str, generation: int) -> None:
        """Close the background commands still open in the generations before ``generation`` (the host forgot them
        with the old stream) and write their summaries."""
        if generation <= 1:
            return
        await self._best_effort(session_id, "generation", self._close_previous, session_id, generation)

    async def _best_effort(self, session_id: str, what: str, fn: Any, *args: Any) -> None:
        try:
            await asyncio.to_thread(fn, *args)
        except LeaseLost:
            raise
        except Exception as exc:
            logger.warning(
                f"CodeMinions gateway.summary not written: session={session_id} on={what} error={type(exc).__name__}"
            )

    # --- worker thread ----------------------------------------------------------------------------------------------

    def _on_agent_update(self, sid: str, row: CodeMinionsSessionEvent) -> None:
        ended = terminal_tool_call(row.payload)
        if ended is None:
            return
        call_id, status = ended
        if status == "completed" and self._background(sid, call_id, row):
            return  # its summary waits for background.task.ended / process.ended (or turn end)
        self._summarize_tags(sid, [call_id], row.time)

    @staticmethod
    def _ended_parent(row: CodeMinionsSessionEvent) -> str | None:
        payload = row.payload or {}
        if row.kind == BACKGROUND_TASK_ENDED:
            return _str(payload.get("tool_call_id")) or _str(payload.get("task_id"))
        return _str(payload.get("parent_id")) or _str(payload.get("process_id"))

    def _on_row(self, sid: str, row: CodeMinionsSessionEvent) -> None:
        if row.kind == AGENT_UPDATE:
            self._on_agent_update(sid, row)
        elif row.kind in (BACKGROUND_TASK_ENDED, PROCESS_ENDED):
            parent = self._ended_parent(row)
            if parent is not None:
                self._summarize_tags(sid, [parent], row.time)
        elif row.kind in ENDED_TURN_KINDS:
            self._turn_ended(sid, row)

    def _close_previous(self, sid: str, generation: int) -> None:
        with get_session(self._engine) as db:
            stale = self._open_processes(db, sid, before_generation=generation)
        if stale:
            logger.info(f"CodeMinions background commands closed on a new stream: session={sid} count={len(stale)}")
            self._summarize_tags(sid, sorted(stale), None)

    def _summarize_tags(self, sid: str, tags: list[str], time: str | None) -> None:
        """Summarize each of ``tags`` over all its audit rows since its ``tool_call`` event, unless already done."""
        starts = self._events.tool_call_ordinals(sid, tags)
        with get_session(self._engine) as db:
            todo = [tag for tag in tags if not self._summarized(db, sid, tag, starts.get(tag, 0))]
            if not todo:
                return
            since = min(self._start_of(db, sid, starts.get(tag)) for tag in todo)
            rows = self._audit.decision_counts(
                db, caller_kind=SANDBOX_CALLER, session_id=sid, since=since - SINCE_MARGIN, tags=todo
            )
        counts = tally(rows)
        self._write(
            sid, [HostSummary(tag, host, *pair) for (tag, host), pair in sorted(counts.items(), key=_key)], time
        )

    def _turn_ended(self, sid: str, row: CodeMinionsSessionEvent) -> None:
        with get_session(self._engine) as db:
            boundary = self._previous_boundary(db, sid, row.ordinal)
            since = boundary.stored_at if boundary is not None else self._session_start(db, sid)
            rows = self._audit.decision_counts(
                db,
                caller_kind=SANDBOX_CALLER,
                session_id=sid,
                since=_aware(since),
                until=_aware(row.stored_at),
                tags=None,
            )
            counts = tally(rows)
            if not counts:
                return
            tags = {key[0] for key in counts if key[0] is not None}
            running = self._open_processes(db, sid, generation=row.generation) if tags else set()
            after = boundary.ordinal if boundary is not None else 0
            done = {tag for tag in tags - running if self._summarized(db, sid, tag, after)}
            null_done = self._summarized(db, sid, None, row.ordinal, time=row.time)
        summaries = [
            HostSummary(tag, host, *pair)
            for (tag, host), pair in sorted(counts.items(), key=_key)
            if (tag is None and not null_done) or (tag is not None and tag not in running and tag not in done)
        ]
        self._write(sid, summaries, row.time)

    def _write(self, sid: str, summaries: list[HostSummary], time: str | None) -> None:
        if not summaries:
            return
        with self._events.unit_of_work() as db:
            for summary in summaries:
                append_backend_event_in(db, sid, SUMMARY_KIND, summary.payload(), time=time, events=self._events)
            db.commit()
        logger.info(f"CodeMinions gateway.summary written: session={sid} count={len(summaries)}")

    # --- reads ------------------------------------------------------------------------------------------------------

    def _background(self, sid: str, call_id: str, row: CodeMinionsSessionEvent) -> bool:
        """Whether the ending call is a background Bash call, by its own updates from its ``tool_call`` on (the input
        often comes on a ``tool_call_update`` after an empty ``tool_call``)."""
        if is_background_call((row.payload or {}).get("update")):
            return True
        start = self._events.tool_call_ordinals(sid, [call_id]).get(call_id, row.ordinal)
        statement = select(_E.payload).where(
            _E.session_id == sid,
            _E.kind == AGENT_UPDATE,
            _E.ordinal >= start,
            _E.ordinal < row.ordinal,
            _E.payload["update"]["toolCallId"].astext == call_id,
        )
        with get_session(self._engine) as db:
            return any(is_background_call((payload or {}).get("update")) for payload in db.exec(statement).scalars())

    @staticmethod
    def _summarized(db: Session, sid: str, parent: str | None, after: int, *, time: str | None = None) -> bool:
        """Whether a ``gateway.summary`` of ``parent`` exists after ordinal ``after`` (for a null parent: with ``time``,
        the turn end it summarizes)."""
        parent_id = _E.payload["parent_id"].astext
        conditions = [_E.session_id == sid, _E.kind == SUMMARY_KIND, _E.ordinal > after]
        conditions.append(parent_id.is_(None) if parent is None else parent_id == parent)
        if time is not None:
            conditions.append(_E.time == time)
        return bool(db.exec(select(exists().where(*conditions))).scalar())

    def _start_of(self, db: Session, sid: str, ordinal: int | None) -> datetime:
        """When a tool call started: its ``tool_call`` event's storage time; the session's start when it has none."""
        if ordinal is not None:
            stored = db.exec(select(_E.stored_at).where(_E.session_id == sid, _E.ordinal == ordinal)).scalar()
            if stored is not None:
                return _aware(stored)
        return _aware(self._session_start(db, sid))

    @staticmethod
    def _session_start(db: Session, sid: str) -> datetime:
        created = db.exec(select(CodeMinionsSession.created_at).where(CodeMinionsSession.id == sid)).scalar()
        return created if created is not None else datetime(1970, 1, 1, tzinfo=UTC)

    @staticmethod
    def _previous_boundary(db: Session, sid: str, before: int) -> CodeMinionsSessionEvent | None:
        """The newest turn boundary (``agent.turn_end``, ``session.stopped``, ``setup.done``) before ordinal ``before``,
        read on the turn-kinds index."""
        statement = (
            select(_E)
            .where(_E.session_id == sid, literal_column(SESSION_EVENT_TURN_KINDS_SQL), _E.ordinal < before)
            .order_by(_E.ordinal.desc())
            .limit(1)
        )
        return db.exec(statement).scalars().first()

    @staticmethod
    def _open_processes(
        db: Session, sid: str, *, generation: int | None = None, before_generation: int | None = None
    ) -> set[str]:
        """The parent tool calls of background tasks (``background.task.*``) and legacy background commands
        (``process.*``) announced and not ended, per generation: in ``generation``, or in every generation before
        ``before_generation``."""
        conditions = [
            _E.session_id == sid,
            _E.kind.in_((BACKGROUND_TASK_STARTED, BACKGROUND_TASK_ENDED, PROCESS_STARTED, PROCESS_ENDED)),
        ]
        if generation is not None:
            conditions.append(_E.generation == generation)
        if before_generation is not None:
            conditions.append(_E.generation < before_generation)
        statement = select(_E.generation, _E.kind, _E.payload).where(*conditions).order_by(_E.ordinal)
        return open_parents(db.exec(statement).all())


_OPEN_PARENT_SPECS: dict[str, tuple[str, str, str, bool]] = {
    BACKGROUND_TASK_STARTED: ("task", "task_id", "tool_call_id", True),
    BACKGROUND_TASK_ENDED: ("task", "task_id", "tool_call_id", False),
    PROCESS_STARTED: ("process", "process_id", "parent_id", True),
    PROCESS_ENDED: ("process", "process_id", "parent_id", False),
}


def open_parents(rows: Iterable[tuple[int, str, Any]]) -> set[str]:
    """The parents of ``background.task.started`` / ``process.started`` rows with no matching ended row in the same
    generation, from ``(generation, kind, payload)`` rows in ordinal order. Pure."""
    open_: dict[tuple[int, str, str], str] = {}
    for generation, kind, raw in rows:
        spec = _OPEN_PARENT_SPECS.get(kind)
        if spec is None or not isinstance(raw, dict):
            continue
        family, id_field, parent_field, is_start = spec
        item_id = _str(raw.get(id_field))
        if item_id is None:
            continue
        key = (generation, family, item_id)
        if is_start:
            open_[key] = _str(raw.get(parent_field)) or item_id
        else:
            open_.pop(key, None)
    return set(open_.values())


def _key(item: tuple[tuple[str | None, str], Any]) -> tuple[str, str]:
    (tag, host), _ = item
    return (tag or "", host)
