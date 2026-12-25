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

"""The CodeMinion live source of the conversation feed: the visible events of the conversation's session as
``turn_frames`` items, and the session's part of the conversation state.

The position is the session's event ordinal (ordinals are monotonic across turns; one session per conversation).
Without a position the scan starts at the start of the newest history entry: the earlier entries are in history.
Each page is one bounded ``visible_page`` scan, so the position can advance past hidden events with no items. An
item's ``history_ref`` is the reference of the history entry its event belongs to (``entry_extents`` and ``span_of``,
the rule a reload expands by, read from the session's turn pairing). Frames, with their request previews, are the
session owner's only (the rule of GET session, ``visible_to``): any other reader of the conversation gets none.

The state (``minion_state``) maps the owner's session view: a turn is ``running`` while the session is in a polled
state (``POLLABLE_STATES``) and a turn opener is open (the open openers of the session's turn pairing,
``codeminions_turn_boundaries.read_pairing``, the one closing rule), the rule ``turn_claim.turn_alive`` judges the
conversation's turn by; an asleep session's opener stays open but does not run. ``waiting`` with a
pending approval or an open question; the input mode is ``answer`` with an open question, ``continue`` for a stopped
session, ``closed`` for a failed or revoked one. The session is resolved once per page.

The ``detail`` also carries ``recovery`` (``snapshot_time`` and ``recovered_at`` of a host the backend restored from a
snapshot, else ``None``) and ``agent`` (the host's own newest agent.state report, ``None`` without a live host).
Authority: ``status`` and ``detail.phase`` decide the lifecycle and ``reply`` the turn indicator; ``detail.agent`` is
the host's own report, for detail text only, and never decides either.

The source follows the CodeMinions flag at call time: while it is off the source gives no items, no state and no wake
keys.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any

from codemie.repository.codeminions_lease_repository import POLLABLE_STATES
from codemie.repository.codeminions_turn_boundaries import ENTRY_OPENING_KINDS, Opener
from codemie.rest_api.models.codeminions import SessionState
from codemie.service.codeminions import feature
from codemie.service.codeminions.event_kinds import SESSION_STATUS
from codemie.service.codeminions.sessions.session_model import is_after_clear
from codemie.service.codeminions_chat.chat_projection import is_closing_status
from codemie.service.codeminions_chat.codeminion_turn_materializer import (
    CODEMINION_REF_KIND,
    EntrySpan,
    entry_extents,
    entry_starts,
    input_ref,
    newest_span,
    span_of,
)
from codemie.service.codeminions_chat import history_pairs
from codemie.service.codeminions_chat.frame_home import resolve_event_homes
from codemie.service.codeminions_chat.page_context import configured_repositories
from codemie.service.codeminions_chat.user_sessions import (
    UserEvent,
    UserSessionView,
    reader_view,
    visible_page,
    visible_to,
)
from codemie.service.conversation.feed_sources import (
    FeedConversation,
    FeedReader,
    SourcePage,
    SourceState,
    StopPhase,
    TurnFramesItem,
)
from codemie.service.feed_wake import session_key
from codemie.service.workspace_source import takes_files

MINION_SOURCE = CODEMINION_REF_KIND


@dataclass
class MinionFeedDeps:
    """The event, approval and session repositories and the setting alias lookup."""

    events: Any
    approvals: Any
    sessions: Any
    aliases: Callable[[Collection[str]], Mapping[str, str | None]]


def default_deps() -> MinionFeedDeps:
    """Repositories on the built core wiring's engine, or the application engine when no wiring is built."""
    from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository  # noqa: PLC0415
    from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository  # noqa: PLC0415
    from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository  # noqa: PLC0415
    from codemie.service.codeminions import wiring as core_wiring  # noqa: PLC0415
    from codemie.service.codeminions.integration_names import setting_aliases  # noqa: PLC0415

    core = core_wiring.current()
    if core is not None:
        return MinionFeedDeps(core.events, core.approvals, core.sessions, setting_aliases)
    return MinionFeedDeps(
        CodeMinionsEventRepository(),
        CodeMinionsApprovalRepository(),
        CodeMinionsSessionRepository(),
        setting_aliases,
    )


def _origin(event: UserEvent) -> str:
    """The item's ``origin``: the stored event row's ``source`` column. The one place that decides it."""
    return event.source


_ENDED = frozenset({SessionState.STOPPED.value, SessionState.FAILED.value})
_REVOKED = "revoked"
_AFTER_ALL = 2**31 - 1  # "before ordinal" that no event reaches
_SEVERAL_ENTRIES = 2  # a late completion can belong to an earlier entry only when there are two


def _stop_phase(view: UserSessionView) -> StopPhase | None:
    """``stopping`` while the session is stopping, ``after_step`` while a Stop is recorded for the live step."""
    if view.state == SessionState.STOPPING.value:
        return "stopping"
    return "after_step" if view.stop_requested else None


def _state_detail(view: UserSessionView, supports_files: bool) -> dict[str, Any]:
    """The ``detail`` of the session's state: its id and phase, plus each of the stop, failure, continue and
    stop-reason facts the view carries, and whether the sandbox takes file parts (EPMCDME-18557, decision 4)."""
    detail: dict[str, Any] = {
        "session_id": view.id,
        "phase": view.phase,
        "supports_files": supports_files,
        "active_background_tasks": view.agent.active_background_tasks if view.agent is not None else 0,
    }
    if view.stop_requested:
        detail["stop_requested"] = True
    if view.failure is not None:
        detail["failure"] = view.failure.model_dump()
    if view.continue_until is not None:
        detail["continue_until"] = view.continue_until.isoformat()
    if view.stop_reason is not None:
        detail["stop_reason"] = view.stop_reason
    if view.limit_scope is not None and (view.stop_reason == "limit" or view.stop_requested):
        detail["limit_scope"] = view.limit_scope
    if view.answer_saved is not None:
        detail["answer_saved"] = view.answer_saved
    if view.generation is not None:
        detail["generation"] = view.generation
    detail["recovery"] = _recovery(view)
    detail["agent"] = _agent(view)
    return detail


def _recovery(view: UserSessionView) -> dict[str, str | None] | None:
    """The recovery from a snapshot: ``recovered_at`` is None while the restore runs; None for a session never
    recovered."""
    if view.recovery_snapshot_time is None:
        return None
    recovered = view.recovered_at
    return {
        "snapshot_time": view.recovery_snapshot_time.isoformat(),
        "recovered_at": recovered.isoformat() if recovered is not None else None,
    }


def _agent(view: UserSessionView) -> dict[str, Any] | None:
    """The host's own report as sent, with the open question ids as a list; None without a current host view."""
    if view.agent is None:
        return None
    return {**asdict(view.agent), "open_question_ids": list(view.agent.open_question_ids)}


def minion_state(view: UserSessionView, openers: Sequence[Opener], *, supports_files: bool = True) -> SourceState:
    """The session's part of the conversation state, from its owner view and its open turn openers: running only while
    the session is polled and an opener is open. ``supports_files`` is the binding's capability (True until it says
    hello without the file part)."""
    ended = view.state in _ENDED or view.status == SessionState.STOPPED.value
    in_turn = view.state in POLLABLE_STATES and bool(openers)
    asked = view.open_question_id is not None or view.asleep_question_id is not None
    waiting = view.pending_approvals > 0 or asked
    if ended:
        reply = "idle"
    elif waiting:
        reply = "waiting"
    else:
        reply = "running" if in_turn else "idle"
    if view.state == SessionState.FAILED.value or view.stop_reason == _REVOKED:
        mode = "closed"
    elif ended:
        mode = "continue"
    elif asked:
        mode = "answer"
    else:
        mode = "message"
    detail = _state_detail(view, supports_files)
    # Nothing to stop once ended, while stopping, or while a Stop already waits for the live step to end.
    stop_phase = _stop_phase(view)
    can_stop = not ended and stop_phase is None
    return SourceState(
        reply=reply, can_stop=can_stop, stop_phase=stop_phase, input=mode, status=view.status, detail=detail
    )


def _reset_seq(session: Any) -> int:
    """The newest event ordinal when the chat was last cleared (0 for a chat never cleared)."""
    return getattr(session, "reset_seq", None) or 0


def _tab_epoch(session: Any) -> int:
    """The ``reset_epoch`` the tabs are told: the column itself, which the Clear's one transaction writes together with
    the empty history."""
    return getattr(session, "reset_epoch", 0) or 0


def _entry_key(spans: Sequence[EntrySpan], seq: int) -> int:
    """The key of the entry that holds the event ``seq`` (``span_of``; the first entry for an event before every
    start)."""
    return (span_of(spans, seq) or spans[0]).key


def _entry_ref(session_id: str, spans: Sequence[EntrySpan], seq: int) -> dict[str, str]:
    """The history reference of the entry that holds the event ``seq``."""
    return {"kind": CODEMINION_REF_KIND, "ref": input_ref(session_id, _entry_key(spans, seq))}


def _tool_step_homes(
    deps: MinionFeedDeps, session_id: str, spans: Sequence[EntrySpan], page: Sequence[Any]
) -> dict[int, int]:
    """Event ordinal -> home event ordinal for late tool updates, nested subagent events, and background tasks.
    Skipped when the session has fewer than two entries."""
    if len(spans) < _SEVERAL_ENTRIES:
        return {}
    return resolve_event_homes(deps.events, session_id, page)


def _is_terminal_status(event: UserEvent) -> bool:
    return (
        event.kind == SESSION_STATUS
        and event.source == "platform"
        and isinstance(event.payload, dict)
        and is_closing_status(event.payload)
    )


def _terminal_status_frames(frames: Sequence[Any]) -> list[Any]:
    """Mark terminal ``session.status`` thought frames as gateway-verified session-terminal closures."""
    marked: list[Any] = []
    for frame in frames:
        if frame.thought is not None:
            thought = frame.thought.model_copy(
                update={
                    "aborted": True,
                    "metadata": {**(frame.thought.metadata or {}), "session_terminal": True},
                }
            )
            marked.append(frame.model_copy(update={"thought": thought}))
        else:
            marked.append(frame)
    return marked


class MinionFeedSource:
    """The feed registry's ``codeminion`` live source; ``deps`` is injectable."""

    def __init__(self, deps: Callable[[], MinionFeedDeps] = default_deps) -> None:
        self._deps = deps

    def wake_keys(self, conversation: FeedConversation) -> list[str]:
        if not feature.codeminions_enabled_fresh():
            return []
        session = self._session(self._deps(), conversation.id)
        return [session_key(session.id)] if session is not None else []

    def tail_position(self, conversation: FeedConversation, reader: FeedReader) -> int | None:
        """The ordinal of the session's newest visible event (0 for a session with none yet); None without a session
        visible to ``reader`` or while the CodeMinions flag is off."""
        if not feature.codeminions_enabled_fresh():
            return None
        deps = self._deps()
        session = self._session(deps, conversation.id)
        if session is None or not visible_to(session, reader.id):
            return None
        newest = deps.events.visible_tail(session.id, _AFTER_ALL, 1)
        tail = max(newest[-1].ordinal if newest else 0, _reset_seq(session))
        # The open turn whose history reference is not written yet is no part of the first history page (the writer
        # may land between the cursor and the page): the stream from the cursor delivers it whole.
        pairing = deps.events.pairings([session.id])[session.id]
        opener = pairing.open[-1] if pairing.open else None
        if opener is not None and history_pairs.awaits_ref(session, opener.ordinal, opener.kind):
            spans = entry_extents(deps.events.markers([session.id], ENTRY_OPENING_KINDS), pairing)
            span = next((span for span in spans if span.key == opener.ordinal), None)
            if span is not None and span.start is not None:
                return min(tail, max(span.start - 1, _reset_seq(session)))
        return tail

    def page(self, conversation: FeedConversation, reader: FeedReader, position: int | None, limit: int) -> SourcePage:
        if not feature.codeminions_enabled_fresh():
            return SourcePage(position=position)
        deps = self._deps()
        session = self._session(deps, conversation.id)
        if session is None or not visible_to(session, reader.id):
            return SourcePage(position=position)
        pairing = deps.events.pairings([session.id])[session.id]
        spans = entry_extents(deps.events.markers([session.id], ENTRY_OPENING_KINDS), pairing)
        view = reader_view(deps.approvals, deps.events, session, reader.id)
        binding = deps.sessions.binding(session.id)
        state = (
            minion_state(view, list(pairing.open), supports_files=takes_files(binding)) if view is not None else None
        )
        if state is not None:
            state.reset_epoch = _tab_epoch(session)
        # A Clear leaves the events of the chat as they were but the feed starts after them: no cursor, old or new,
        # replays a frame of a cleared turn (``reset_seq`` is the newest ordinal when the Clear was marked).
        position = max(position, _reset_seq(session)) if position is not None else position
        items, cursor, more = self._items(deps, session, spans, position, limit)
        return SourcePage(items=items, position=cursor, state=state, more=more)

    @staticmethod
    def _items(
        deps: MinionFeedDeps, session: Any, spans: Sequence[EntrySpan], position: int | None, limit: int
    ) -> tuple[list[TurnFramesItem], int, bool]:
        newest = newest_span(spans)
        if position is not None:
            after = position
        else:
            first = newest.start if newest else spans[-1].key
            after = max(first - 1, _reset_seq(session), 0)
        page, cursor = visible_page(
            deps.events,
            deps.approvals,
            session.id,
            after,
            limit,
            aliases=deps.aliases,
            with_previews=True,
            repositories=lambda: configured_repositories(session.configuration),
            entry_starts=entry_starts(spans),
        )
        homes = _tool_step_homes(deps, session.id, spans, page)
        items: list[TurnFramesItem] = []
        for event in page:
            # A frame stored after the Clear was marked (``begin``) can still belong to a cleared entry (the turn was
            # stopping): the entry's key, not the frame's ordinal, says whether it is after the Clear.
            if event.chat is None or not is_after_clear(session, _entry_key(spans, homes.get(event.seq, event.seq))):
                continue
            if _is_terminal_status(event):
                items.append(
                    TurnFramesItem(
                        source=MINION_SOURCE,
                        history_ref=None,
                        seq=event.seq,
                        time=event.time,
                        kind=event.kind,
                        origin="gateway",
                        chat=_terminal_status_frames(event.chat),
                    )
                )
            else:
                items.append(
                    TurnFramesItem(
                        source=MINION_SOURCE,
                        history_ref=_entry_ref(session.id, spans, homes.get(event.seq, event.seq)),
                        seq=event.seq,
                        time=event.time,
                        kind=event.kind,
                        origin=_origin(event),
                        chat=event.chat,
                    )
                )
        # The scan stopped at its row limit (events with no frames are rows but not items), or read only hidden rows
        # and moved on: more rows may follow, and a quiet session sends no wake for them.
        more = limit > 0 and (len(page) >= limit or (not page and cursor != after))
        return items, cursor, more

    @staticmethod
    def _session(deps: MinionFeedDeps, conversation_id: str) -> Any | None:
        """The conversation's session (one per conversation), or None."""
        found = deps.sessions.list(conversation_id=conversation_id)
        return found[0] if found else None
