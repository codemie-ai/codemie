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

"""The ``codeminion`` history materializer: expands a CodeMinion history reference pair into its entry.

One history entry (a User + Assistant pair) per user input of a session: the first message, each ``user.message`` and
each ``user.answer``. A session with no input event has one entry on a virtual input at ordinal 0 (its text is the
task). The reference is ``{kind: "codeminion", ref: "<session id>:<input ordinal>"}`` (``input_ref``); the entry covers
the visible events of its extent (``entry_extents``, from the session's turn pairing: a message sent while a turn ran
starts once that turn closed; the last entry runs up to the newest event). The entry holding a turn boundary carries
that turn's id in ``turn_ids`` (every boundary of the entry, in order; ``request_id`` is the first), so a turn is
billed once and an entry is billed as the sum of its turns.

The read is batched for a whole history page, whatever its length: the conversation's sessions (one query), the input,
boundary, setup and refusal markers of those sessions (one query, no payload), the turn pairing of each referenced
session (``read_pairing``: two queries, a third only when an input still waits for a host restart: the first host
event of every generation after the lowest one an input waits beyond, whatever the number of inputs or generations), the
visible events from the first referenced input to the end of the last referenced entry (one query), then per session one
approvals query and one tool-call query (each skipped when nothing needs it) and one setting alias lookup (only when an
approval card names a setting). The events are projected in one pass (``project_page``) from a context built from the
markers before them, then folded per entry (``fold_origin_frames``). An entry that is finished (a later input exists, or
a turn boundary after its input) closes every approval card still waiting; the open entry is never closed.

The answer of a finished entry is its main agent's last run of text (``chat_projection.TextSegments``); every other run
is a text thought in its place. While an entry is unfinished its last run stays a text thought and the answer is empty.
An entry with an answer chunk (a budget failure) keeps that text as the answer.

The light materializer (``materialize_codeminion_costs``, a load that does not render history) reads nothing: each
Assistant entry gets the cost fields of its stored ``turn_ids`` and ``request_id`` (written by the turn-end step).

No CodeMinions wiring is needed: the repositories are stateless and use the built core wiring's engine when there is
one, else the application engine, so references expand whatever the feature flag says. A failing read raises, and the
registry leaves the kind's entries raw.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from codemie.core import tool_step_states
from codemie.core.constants import ChatRole
from codemie.rest_api.models.conversation_decision import DecisionState
from codemie.repository.codeminions_turn_boundaries import (
    ENDED_TURN_KINDS,
    ENTRY_OPENING_KINDS,
    OPENER_SPECS,
    TURN_BOUNDARY_KINDS,
    Closed,
    CloseReason,
    Pairing,
    boundaries,
)
from codemie.service.codeminions.sessions.user_kinds import (
    BUDGET_EXCEEDED,
    LLM_REFUSED,
    REFUSAL_WINDOW_CLOSERS,
    SESSION_STATUS,
    USER_ANSWER,
    USER_MESSAGE,
)
from codemie.service.codeminions_chat.answer_links import drop_file_links
from codemie.service.codeminions_chat.background_materializer import close_post_window_background_tasks
from codemie.service.codeminions_chat.chat_projection import (
    SETUP_DONE,
    is_closing_status,
    is_setup_top,
    project_page,
)
from codemie.service.codeminions_chat.entry_frames import entry_key_of, relocate_late_frames
from codemie.service.codeminions_chat.frame_fold import (
    _is_running_background,
    fold_origin_frames,
    nest_thoughts,
    turn_answer,
)
from codemie.service.codeminions_chat.frame_home import resolve_event_homes
from codemie.service.codeminions_chat.page_context import build_context, configured_repositories
from codemie.service.conversation.history_materializer import bound_of
from codemie.service.codeminions_chat.user_sessions import UserEvent, refuses_a_reset, user_event

if TYPE_CHECKING:
    from codemie.chains.base import StreamedGenerationResult, Thought
    from codemie.repository.codeminions_event_repository import EventMarker
    from codemie.rest_api.models.conversation import Conversation, GeneratedMessage

CODEMINION_REF_KIND = "codeminion"
CLOSED_STATE = "closed"
MARKER_KINDS: tuple[str, ...] = (*ENTRY_OPENING_KINDS, *TURN_BOUNDARY_KINDS, SETUP_DONE, LLM_REFUSED)
_APPROVAL_KIND = "codeminion_approval"
_SUCCESS = "success"
_INPUT_FIELDS = {USER_MESSAGE: "text", USER_ANSWER: "answer"}
# The ordinal of a session's first event: a first message takes it (stored with the session row).
FIRST_ORDINAL = 1


def input_ref(session_id: str, ordinal: int) -> str:
    """The ``ref`` of the entry of the session's input at ``ordinal`` (0: the virtual input of a session with none)."""
    return f"{session_id}:{ordinal}"


def parse_ref(ref: str) -> tuple[str, int] | None:
    """``(session id, input ordinal)`` of a ``codeminion`` ref, or None when it is not one."""
    session_id, sep, ordinal = ref.rpartition(":")
    if not sep or not session_id or not ordinal.isdigit():
        return None
    return session_id, int(ordinal)


@dataclass(frozen=True)
class EntrySpan:
    """One history entry of a session (``entry_extents``): its ``key`` (its input's ordinal, 0 for the virtual input),
    the ordinal its events start at (None: not started, its input waits behind a turn still open), the next entry's
    start (None: the newest entry, or one not started), the ids of the turn boundaries inside it in order (a boundary
    stored before turn ids has none) and whether it holds one."""

    key: int
    start: int | None
    end: int | None
    turn_ids: tuple[str, ...] = ()
    has_boundary: bool = False

    @property
    def turn_id(self) -> str | None:
        """The entry's first turn id: its ``request_id``."""
        return self.turn_ids[0] if self.turn_ids else None

    @property
    def finished(self) -> bool:
        return self.start is not None and (self.end is not None or self.has_boundary)

    def holds(self, ordinal: int) -> bool:
        return self.start is not None and ordinal >= self.start and (self.end is None or ordinal < self.end)


def entry_keys(markers: Sequence[Any]) -> list[int]:
    """The keys of the session's entries (``entry_extents``) from its markers, in order: the ordinals of its input
    events, after the virtual input 0 when the session did not start with one. A session started with a first
    message stores it at ordinal 1 (``FIRST_ORDINAL``), so a first input above it means events came before any input
    (an API-started session's setup and task)."""
    found = [marker.ordinal for marker in markers if marker.kind in ENTRY_OPENING_KINDS]
    if not found or found[0] > FIRST_ORDINAL:
        return [0, *found]
    return found


def entry_extents(markers: Sequence[Any], pairing: Pairing) -> list[EntrySpan]:
    """The session's entries, in key order, from its markers (rows of one session in ordinal order, holding at least
    its ``ENTRY_OPENING_KINDS`` rows; its ``TURN_BOUNDARY_KINDS`` rows give the turn ids) and its turn pairing
    (``codeminions_turn_boundaries.pair_openers``).

    A ``user.message`` starts just after the closing of the turns still open when it arrived (the host runs its inputs
    first in, first out, so that is the newest one's closing): just after the turn end, refusal or stop that closed
    them, or at the host restart that closed a lost one. It starts at its own event when no turn was open, and it has
    not started while one still is. A ``user.answer`` (folded into the running turn) and the virtual input start at
    their own event. An event belongs to the entry with the latest start at or before it; an entry ends where the next
    start begins. A start always lies after a closing, so an entry that holds a turn end keeps it."""
    keys = entry_keys(markers)
    kinds = {marker.ordinal: marker.kind for marker in markers if marker.kind in ENTRY_OPENING_KINDS}
    turns = [_TurnSpan(closed.opener.ordinal, _after(closed)) for closed in pairing.closed]
    turns += [_TurnSpan(opener.ordinal, None) for opener in pairing.open]
    starts = {key: _start(key, kinds.get(key), turns) for key in keys}
    started = sorted((key for key in keys if starts[key] is not None), key=lambda key: (starts[key], key))
    ends = {key: starts[following] for key, following in zip(started, started[1:], strict=False)}
    ended = boundaries(marker for marker in markers if marker.kind in TURN_BOUNDARY_KINDS)
    spans: list[EntrySpan] = []
    for key in keys:
        span = EntrySpan(key, starts[key], ends.get(key))
        inside = [b for b in ended if span.holds(b.ordinal)]
        turn_ids = tuple(dict.fromkeys(b.turn_id for b in inside if b.turn_id is not None))
        spans.append(EntrySpan(key, span.start, span.end, turn_ids, bool(inside)))
    return spans


@dataclass(frozen=True)
class _TurnSpan:
    opened: int
    after: int | None  # the first ordinal after its closing; None while it is open


def _after(closed: Closed) -> int:
    """The first ordinal after ``closed``'s closing: the restart itself for a lost input (it closes before that
    event), else the one after the closing event."""
    return closed.ordinal if closed.reason == CloseReason.LOST else closed.ordinal + 1


def _start(key: int, kind: str | None, turns: Sequence[_TurnSpan]) -> int | None:
    spec = OPENER_SPECS.get(kind) if kind is not None else None
    if spec is None or not spec.queues_behind_open_turn:
        return key
    waiting = [turn for turn in turns if turn.opened < key and (turn.after is None or turn.after > key)]
    if not waiting:
        return key
    if any(turn.after is None for turn in waiting):
        return None
    return max(turn.after for turn in waiting if turn.after is not None)


def span_of(spans: Sequence[EntrySpan], ordinal: int) -> EntrySpan | None:
    """The entry that holds the event at ``ordinal``, or None (an event before the first entry's start)."""
    return next((span for span in spans if span.holds(ordinal)), None)


def entry_starts(spans: Sequence[EntrySpan]) -> tuple[int, ...]:
    """The starts of the started entries, ascending (the ``TextSegments`` reset points)."""
    return tuple(sorted(span.start for span in spans if span.start is not None))


def newest_span(spans: Sequence[EntrySpan]) -> EntrySpan | None:
    """The started entry with the latest start (the one new events go to), or None when none started."""
    started = [span for span in spans if span.start is not None]
    return max(started, key=lambda span: (span.start, span.key), default=None)


@dataclass
class HistorySources:
    """What a history read uses: the event and approval repositories, the session lister and the alias lookup."""

    events: Any
    approvals: Any
    sessions_of: Callable[[str], Sequence[Any]]
    aliases: Callable[[Collection[str]], Mapping[str, str | None]]


def default_sources() -> HistorySources:
    """Repositories on the built core wiring's engine, or the application engine when no wiring is built."""
    from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository  # noqa: PLC0415
    from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository  # noqa: PLC0415
    from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository  # noqa: PLC0415
    from codemie.service.codeminions import wiring as core_wiring  # noqa: PLC0415
    from codemie.service.codeminions.integration_names import setting_aliases  # noqa: PLC0415

    core = core_wiring.current()
    if core is not None:
        events, approvals, sessions = core.events, core.approvals, core.sessions
    else:
        events = CodeMinionsEventRepository()
        approvals = CodeMinionsApprovalRepository()
        sessions = CodeMinionsSessionRepository()
    return HistorySources(
        events=events,
        approvals=approvals,
        sessions_of=lambda conversation_id: sessions.list(conversation_id=conversation_id),
        aliases=setting_aliases,
    )


def _replay_v2() -> bool:
    # heavy, lazy
    from codemie.service.external_agent import turns  # noqa: PLC0415

    return turns.is_replay_v2_enabled()


@dataclass
class _Fold:
    finished: bool
    user_text: str
    answer: str
    thoughts: list[dict[str, Any]]
    envelopes: list[dict[str, Any]]
    turn_ids: tuple[str, ...]


class CodeMinionTurnMaterializer:
    """The registry's ``codeminion`` materializer; ``sources`` and the replay mode are injectable."""

    def __init__(
        self,
        sources: Callable[[], HistorySources] = default_sources,
        *,
        replay_v2: Callable[[], bool] = _replay_v2,
    ) -> None:
        self._sources = sources
        self._replay_v2 = replay_v2

    def __call__(self, entries: list[GeneratedMessage], conversation: Conversation) -> list[GeneratedMessage]:
        keys = {key for entry in entries if (key := _key(entry)) is not None}
        if not keys:
            return list(entries)
        sources = self._sources()
        folds = _read(sources, conversation, keys)
        replay_v2: list[bool] = []  # read once, only when a fold has thoughts

        def mode() -> bool:
            if not replay_v2:
                replay_v2.append(self._replay_v2())
            return replay_v2[0]

        return [_expand(entry, folds.get(_key(entry)), conversation, mode) for entry in entries]


materialize_codeminion_turns = CodeMinionTurnMaterializer()


def materialize_codeminion_costs(entries: list[GeneratedMessage], conversation: Conversation) -> list[GeneratedMessage]:
    """The light expansion for a load that does not render history: no read; an Assistant entry with stored turn ids
    (``turn_ids``, else ``request_id``: written by the turn-end step) gets the pending cost fields the ledger settles,
    one pending cost per turn id, summed for the entry."""
    expanded: list[GeneratedMessage] = []
    for entry in entries:
        if entry.role != ChatRole.ASSISTANT:
            expanded.append(entry)
            continue
        update: dict[str, Any] = {
            "assistant_id": entry.assistant_id or conversation.initial_assistant_id,
            "status": _SUCCESS,
        }
        if turn_ids := entry.billed_request_ids():
            update |= _pending_cost(turn_ids)
        expanded.append(entry.model_copy(update=update))
    return expanded


def _key(entry: GeneratedMessage) -> tuple[str, int] | None:
    ref = entry.history_ref
    if ref is None or ref.kind != CODEMINION_REF_KIND:
        return None
    return parse_ref(ref.ref)


def _read(
    sources: HistorySources, conversation: Conversation, keys: set[tuple[str, int]]
) -> dict[tuple[str, int], _Fold]:
    sessions = {session.id: session for session in sources.sessions_of(conversation.id)}
    session_ids = sorted({session_id for session_id, _ in keys if session_id in sessions})
    if not session_ids:
        return {}
    markers: dict[str, list[EventMarker]] = {}
    for marker in sources.events.markers(session_ids, MARKER_KINDS):
        markers.setdefault(marker.session_id, []).append(marker)
    keyed = [
        session_id
        for session_id in session_ids
        if any((session_id, key) in keys for key in entry_keys(markers.get(session_id, [])))
    ]
    if not keyed:
        return {}
    pairings = sources.events.pairings(keyed)
    spans = {session_id: entry_extents(markers.get(session_id, []), pairings[session_id]) for session_id in keyed}
    wanted = {
        session_id: [span for span in spans[session_id] if (session_id, span.key) in keys] for session_id in keyed
    }
    # From the first wanted input (an entry's input event may lie before its start) to the end of the last entry.
    first = min(span.key for found in wanted.values() for span in found)
    ends = [span.end for found in wanted.values() for span in found]
    upto = None if any(end is None for end in ends) else max(end for end in ends if end is not None) - 1
    bound = bound_of(CODEMINION_REF_KIND)
    if bound is not None:  # a live cursor was taken first: stop where it stands
        upto = bound if upto is None else min(upto, bound)
    rows = sources.events.visible_between(list(wanted), first - 1, upto)
    events_of: dict[str, list[UserEvent]] = {}
    for row in rows:
        if refuses_a_reset(row):  # a reset's refusal neither ends a turn nor renders
            continue
        events_of.setdefault(row.session_id, []).append(user_event(row))
    folds: dict[tuple[str, int], _Fold] = {}
    for session_id, found in wanted.items():
        session_events = events_of.get(session_id, [])
        folds |= _fold_session(
            sources,
            sessions[session_id],
            found,
            markers.get(session_id, []),
            session_events,
            spans[session_id],
            upto=upto,
            bound=bound,
        )
    return folds


def _relocate_session_frames(  # noqa: PLR0913
    events_repo: Any,
    session_id: str,
    spans: Sequence[EntrySpan],
    events: Sequence[UserEvent],
    frames: Sequence[list[StreamedGenerationResult] | None],
    owned: dict[int, list[tuple[UserEvent, list[StreamedGenerationResult] | None]]],
) -> None:
    if len(spans) < 2:
        return
    event_ordinals = resolve_event_homes(events_repo, session_id, events)
    event_homes = {
        seq: key for seq, ordinal in event_ordinals.items() if (key := entry_key_of(spans, ordinal)) is not None
    }
    if not event_homes:
        return
    owned_seqs = {event.seq for pairs in owned.values() for event, _ in pairs}
    # Also relocate events from intermediate non-requested spans whose home is a requested span (CR-023).
    for event, page in zip(events, frames, strict=True):
        if event.seq not in owned_seqs and (home := event_homes.get(event.seq)) in owned:
            owned[home].append((event, page))
    relocate_late_frames(owned, event_homes)


def _current_generation(events_repo: Any, session_id: str) -> int | None:
    position_fn = getattr(events_repo, "position", None)
    pos = position_fn(session_id) if callable(position_fn) else None
    gen = getattr(pos, "generation", None)
    return gen if isinstance(gen, int) else None


def _fold_session(  # noqa: PLR0913
    sources: HistorySources,
    session: Any,
    found: Sequence[EntrySpan],
    markers: Sequence[EventMarker],
    session_events: Sequence[UserEvent],
    spans: Sequence[EntrySpan],
    *,
    upto: int | None = None,
    bound: int | None = None,
) -> dict[tuple[str, int], _Fold]:
    """The folds of the wanted entry ``found`` spans of one session, from its visible events and markers."""
    start = min(span.key for span in found)
    events = [event for event in session_events if event.seq >= start]
    frames = _project(sources, session, markers, start, events, entry_starts(spans))
    owned = {
        span.key: [(event, page) for event, page in zip(events, frames, strict=True) if span.holds(event.seq)]
        for span in found
    }
    _relocate_session_frames(sources.events, session.id, spans, events, frames, owned)
    folds: dict[tuple[str, int], _Fold] = {}
    span_by_key: dict[int, EntrySpan] = {}
    for span in found:
        fold = _fold(session, span, spans, owned[span.key], events)
        if fold.finished:
            close_waiting_cards(fold.thoughts, _still_pending(sources.approvals, session.id, fold.thoughts))
        folds[(session.id, span.key)] = fold
        span_by_key[span.key] = span
    close_post_window_background_tasks(
        sources,
        session,
        folds,
        span_by_key,
        events,
        upto,
        bound=bound,
        current_generation=_current_generation(sources.events, session.id),
    )
    return folds


# the sources, the session, its markers and the page with its entry starts
def _project(  # noqa: PLR0913
    sources: HistorySources,
    session: Any,
    markers: Sequence[EventMarker],
    start: int,
    events: Sequence[UserEvent],
    starts: Sequence[int],
) -> list[list[StreamedGenerationResult] | None]:
    """The frames of ``events`` (the session's visible events from ordinal ``start``), projected in one pass from the
    counts and the refusal state the markers give before ``start``; the main text resets at each entry start."""
    before = [marker for marker in markers if marker.ordinal < start]
    ctx = build_context(
        sources.events,
        sources.approvals,
        session.id,
        events,
        turn=sum(1 for marker in before if marker.kind in ENDED_TURN_KINDS),
        setups=sum(1 for marker in before if marker.kind == SETUP_DONE),
        refusal_open=_refusal_open(before),
        aliases=sources.aliases,
        with_previews=False,
        repositories=lambda: configured_repositories(session.configuration),
        entry_starts=starts,
    )
    return project_page(events, ctx)


def _refusal_open(before: Sequence[EventMarker]) -> bool:
    """Whether a gateway budget refusal's window is open after the markers ``before`` (``project_page``'s rule)."""
    open_ = False
    for marker in before:
        if marker.kind == LLM_REFUSED and marker.reason == BUDGET_EXCEEDED:
            open_ = True
        elif marker.kind in REFUSAL_WINDOW_CLOSERS:
            open_ = False
    return open_


def _fold(
    session: Any,
    span: EntrySpan,
    spans: Sequence[EntrySpan],
    own: Sequence[tuple[UserEvent, list[StreamedGenerationResult] | None]],
    events: Sequence[UserEvent],
) -> _Fold:
    chunks, thoughts, envelopes = fold_origin_frames(
        (frame, event.source) for event, page in own for frame in page or []
    )
    finished = span.finished or _ended_by_status([event for event, _ in own])
    if finished:
        answer, thoughts = turn_answer(chunks, thoughts)
    else:
        answer = chunks
    turn_ids = span.turn_ids
    if not span.finished and span is newest_span(spans) and session.current_turn_id is not None:
        turn_ids = (session.current_turn_id,)
    return _Fold(
        finished=finished,
        user_text=_user_text(session, span, events),
        answer=answer,
        thoughts=thoughts,
        envelopes=envelopes,
        turn_ids=turn_ids,
    )


def _ended_by_status(events: Sequence[UserEvent]) -> bool:
    """Whether the session's latest platform status in the entry is a failure or a stop: the host sent no turn end,
    and the live feed closed the turn there (``chat_projection._session_status``). A later status (a recovery, a
    restart) makes the entry run again."""
    statuses = [
        event.payload
        for event in events
        if event.kind == SESSION_STATUS and event.source == "platform" and isinstance(event.payload, dict)
    ]
    return bool(statuses) and is_closing_status(statuses[-1])


def _is_waiting_card(thought: dict[str, Any]) -> bool:
    metadata = thought.get("metadata")
    return isinstance(metadata, dict) and metadata.get("kind") == _APPROVAL_KIND and bool(thought.get("interrupted"))


def _still_pending(approvals: Any, session_id: str, thoughts: Sequence[dict[str, Any]]) -> frozenset[str]:
    """The ids of the waiting cards among ``thoughts`` whose approval row is still ``pending`` (one query, none when
    no card waits)."""
    ids = sorted({str(thought["id"]) for thought in thoughts if _is_waiting_card(thought)})
    if not ids:
        return frozenset()
    rows = approvals.by_ids(session_id, ids)
    return frozenset(approval_id for approval_id, row in rows.items() if row.state == DecisionState.PENDING)


def close_waiting_cards(thoughts: list[dict[str, Any]], pending: Collection[str] = ()) -> None:
    """Every approval card still waiting when its entry finished is closed: cancelled, ``metadata.state``
    ``closed``, except one whose approval is still pending (``pending``, its ids): a decision made now still resumes
    the session, so the card stays waiting, as ``live.decisions`` lists it. A decision made after the entry was
    closed belongs to a later entry, so a finished entry keeps the state it ended with."""
    for thought in thoughts:
        metadata = thought.get("metadata")
        if _is_waiting_card(thought) and thought.get("id") not in pending and isinstance(metadata, dict):
            thought.update(tool_step_states.cancelled(thought))
            thought["metadata"] = {**metadata, "state": CLOSED_STATE}


def _pending_cost(turn_ids: Sequence[str]) -> dict[str, Any]:
    # The turns' LLM calls carried these ids: the ledger fills the pending money and tokens by them, one sum per id.
    return {
        "request_id": turn_ids[0],
        "turn_ids": list(turn_ids),
        "input_tokens": None,
        "output_tokens": None,
        "money_spent": 0.0,
        "money_spent_pending": True,
    }


def _expand(
    entry: GeneratedMessage,
    fold: _Fold | None,
    conversation: Conversation,
    replay_v2: Callable[[], bool],
) -> GeneratedMessage:
    if fold is None:
        return entry
    if entry.role == ChatRole.USER:
        return entry.model_copy(update={"message": fold.user_text})
    update: dict[str, Any] = {
        "message": drop_file_links(fold.answer),
        "thoughts": persisted_thoughts(_without_file_links(fold.thoughts), replay_v2()) if fold.thoughts else [],
        "a2ui_envelopes": fold.envelopes or None,
        "assistant_id": entry.assistant_id or conversation.initial_assistant_id,
        "in_progress": not fold.finished,
        "status": _SUCCESS if fold.finished else None,
        "request_id": None,
        "turn_ids": None,
    }
    if fold.turn_ids:
        update |= _pending_cost(fold.turn_ids)
    return entry.model_copy(update=update)


def _without_file_links(thoughts: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The thoughts with each text run's links to file paths shown as their labels, as the answer is."""
    return [
        {**thought, "message": drop_file_links(thought["message"])}
        if ":text:" in str(thought.get("id")) and isinstance(thought.get("message"), str)
        else thought
        for thought in thoughts
    ]


def persisted_thoughts(thoughts: Sequence[dict[str, Any]], replay_v2: bool) -> list[Thought]:
    """``turns.filter_thoughts`` in ``replay_v2`` mode, keeping in place each setup ancestor and each active thought
    with its ancestors so collapsed ancestors show ongoing background work; the result is the tree (``nest_thoughts``):
    each thought under its parent's ``children``."""
    # heavy, lazy
    from codemie.service.external_agent import turns  # noqa: PLC0415

    keep = _setup_ancestors(thoughts, replay_v2) | _active_and_ancestors(thoughts)
    persisted: list[Thought] = []
    for thought in thoughts:
        if thought.get("id") not in keep:
            persisted.extend(turns.filter_thoughts([thought], replay_v2))
            continue
        # `aborted` only lets the filter pass it; the stored value is put back, with `in_progress` that the legacy
        # mode of the filter does not carry.
        [kept] = turns.filter_thoughts([{**thought, "aborted": True}], replay_v2)
        persisted.append(
            kept.model_copy(
                update={"aborted": thought.get("aborted", False), "in_progress": thought.get("in_progress", False)}
            )
        )
    return nest_thoughts(persisted)


def _active_and_ancestors(thoughts: Sequence[dict[str, Any]]) -> frozenset[str]:
    """Ids of active thoughts (``in_progress`` or running ``background_task``) and all of their ``parent_id``
    ancestors, so collapsed parent steps remain visible when a nested background task is still running."""
    parents = {thought.get("id"): thought.get("parent_id") for thought in thoughts}
    keep: set[str] = set()
    for thought in thoughts:
        thought_id = thought.get("id")
        if not isinstance(thought_id, str):
            continue
        if thought.get("in_progress") or _is_running_background(thought):
            current: Any = thought_id
            while isinstance(current, str) and current in parents and current not in keep:
                keep.add(current)
                current = parents[current]
    return frozenset(keep)


def setup_ancestors_to_keep(thoughts: Sequence[dict[str, Any]]) -> frozenset[str]:
    """The setup thoughts (run tops and steps) the thought filter would drop although the live feed shows them: every
    setup thought of the turn (an empty run, a quiet step) and, by the ``parent_id`` chain, each setup parent of a kept
    thought, so the stored tree has no orphan (a quiet clone step keeps its ``gw:`` record's parent, every kept step its
    top). The replay mode is read only when the turn holds a setup top."""
    if not any(is_setup_top(thought.get("id")) for thought in thoughts):
        return frozenset()
    return _setup_ancestors(thoughts, _replay_v2())


def _setup_ancestors(thoughts: Sequence[dict[str, Any]], replay_v2: bool) -> frozenset[str]:
    if not any(is_setup_top(thought.get("id")) for thought in thoughts):
        return frozenset()
    # heavy, lazy
    from codemie.service.external_agent import turns  # noqa: PLC0415

    parents = {thought.get("id"): thought.get("parent_id") for thought in thoughts}
    keep: set[str] = {
        thought_id
        for thought in thoughts
        if isinstance(thought_id := thought.get("id"), str) and _is_setup_id(thought_id)
    }
    for kept in turns.filter_thoughts(list(thoughts), replay_v2):
        parent = kept.parent_id
        while isinstance(parent, str) and parent in parents and parent not in keep and _is_setup_id(parent):
            keep.add(parent)
            parent = parents[parent]
    return frozenset(keep)


def _is_setup_id(thought_id: str) -> bool:
    return thought_id == "setup" or thought_id.startswith("setup:")


def _user_text(session: Any, span: EntrySpan, events: Sequence[UserEvent]) -> str:
    """The entry's input text, read by its key (the input event may lie before the entry's start): its input event's
    ``text`` (a message) or ``answer`` (an answer); the task for the virtual input of a session with no input
    event."""
    first = next((event for event in events if event.seq == span.key), None)
    if first is not None and first.kind in _INPUT_FIELDS:
        return input_text(first.kind, first.payload)
    return (session.task or "") if span.key == 0 else ""


def input_text(kind: str, payload: Any) -> str:
    """The text of an input event's payload (``text`` of a message, ``answer`` of an answer), "" when absent."""
    value = payload.get(_INPUT_FIELDS.get(kind, "text")) if isinstance(payload, dict) else None
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)
