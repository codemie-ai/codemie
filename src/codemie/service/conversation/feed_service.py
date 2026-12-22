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

"""One page of a conversation's live feed, and its wait for one: the loop the event stream
(``GET /v1/conversations/{id}/events``) and the send stream of a turn read pages with.

A call arms a waiter on every wake key of the conversation (``conversation:<id>`` and each live source's keys) before
it scans, so a commit landing between the scan and the wait is not lost. A page is the conversation's state when it
changed (``conversation_state``, merged from every source's state and the open decisions), then each source's live
items after its own position, then the open decision items of every source, then the items closed since the cursor's
seen ids (each once, with its final state). Open items ride on every scanned page, so they alone do not end a wait: a
call returns at once when it has live items, a changed state or a changed decision set; otherwise, with ``wait`` > 0,
it sleeps until a wake, the next lapse of an open approval (``expires_at``) or the end of ``wait``, and scans again
only after a wake or a lapse.

An idle tick reads nothing (AR-5): a wait that ends with no wake and no lapse returns an empty page with the cursor
unchanged and no scan. ``wait_any`` released its waiters, so the call re-arms the same keys before anything else runs
and keeps them, in both coalesce modes; the next call waits on them and reuses their keys (no ``_wake_keys``), and the
next scan or ``close`` releases them. A call scans on a service's first call, after a wake or on an approval lapse.
There is no liveness re-check of a turn running on another process.

The feed serves only while its wakes are reliable (``live_hub.feed_live``): before its first scan and after every
wait, a call returns as before when shutdown is set, else raises ``ListenerDown`` without scanning when the hub is
absent or its listener is down (``WakeHub.down`` ends a wait at once). The cursor may advance with no items (a scan
past hidden events). Always on: the sources follow their own flags; a failing decision read is skipped and keeps its
seen ids.

Coalescing (review AR-8, ``coalesce=True``, for one stream that reads page after page): a call that returns keeps the
waiters it armed before its last scan, and the next call waits on them before it scans. A page that returned items is
then followed by one scan per wake, not by an immediate empty re-scan; a commit landing in between already set a kept
waiter, so nothing is missed. A full page (``limit`` live items) keeps nothing: the next call scans at once. Any call
with ``wait`` > 0 may return holding waiters, so a stream calls ``close`` when it ends.

A source may give no items at all and only its state (the assistant source reports its turn as ``running`` or
``stopping`` from the conversation's turn columns); the page is then the state and the open decisions alone.

Live text (the running assistant turn this process owns): a source with an ``open`` gives each service one
``LiveTextStream``, opened lazily by a scan (never by ``current_state``). A scan attaches it on the loop (its local
``turn-text:<turn_id>`` waiter joins the armed and kept waiters), adds its snapshot (taken in the scan's thread) and
the chunks queued since, so chunks sent while no waiter was armed are not left waiting. A wait that only a
``turn-text`` waiter ended is a drain: every key is re-armed and kept (in both coalesce modes), then the page is the
chunks since, with no source page, no decision read and no database statement; a drain with nothing to show (all
dropped) keeps waiting. A drain that sees the turn's generator closed drops the tap and scans once, its last chunks
first. ``close`` and ``ListenerDown`` close every tap.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import AsyncIterator, Callable, Collection, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Literal, cast

from codemie.chains.base import StreamedGenerationResult
from codemie.configs.logger import logger
from codemie.service.conversation import feed_sources
from codemie.service.conversation.decisions import (
    DecisionFeedItem,
    DecisionReader,
    DecisionService,
    OpenItems,
    PendingDecision,
)
from codemie.service.conversation.feed_cursor import FeedCursor
from codemie.service.conversation.feed_sources import (
    ConversationState,
    ConversationStateItem,
    FeedConversation,
    FeedItem,
    FeedReader,
    LiveSource,
    LiveTextStream,
    SourceState,
    TurnFramesItem,
    merge_state,
    state_marker,
    stream_opener,
)
from codemie.service.feed_wake import conversation_key, turn_text_key
from codemie.service.live_wake import hub as live_hub, runtime as live_runtime
from codemie.service.live_wake.hub import Armed, WakeHub

MAX_LIMIT = 200
KEEP_ALIVE_S = 15.0
TURN_MAX_S = 1800.0
KEEP_ALIVE_LINE = StreamedGenerationResult().model_dump_json() + "\n"
_TEXT_KEY_PREFIX = turn_text_key("")

# What a call does after a wait: a full scan, a drain of the live-text taps only, or nothing (an idle tick).
Due = Literal["scan", "drain", "idle"]


class ListenerDown(Exception):
    """The feed's wakes are not reliable (no hub, or its listener is down): the stream ends and the client resyncs."""


@dataclass(frozen=True)
class LiveSnapshot:
    """The conversation's live position as of now, for a first history page: ``cursor`` is valid for the stream
    (every source's tail position, the state marker and the open decisions' ids and marker), ``state`` is what
    ``/state`` returns and ``decisions`` the open decision items."""

    cursor: FeedCursor
    state: ConversationState
    decisions: list[DecisionFeedItem]


@dataclass(frozen=True)
class FeedPage:
    items: list[FeedItem | DecisionFeedItem]
    cursor: FeedCursor


def _kept_page(due: Due, carried: list[FeedItem], cursor: FeedCursor) -> FeedPage | None:
    """The page a wait on the kept waiters ends with: empty when idle, the drained items when ``drain``, else None."""
    if due == "idle":
        return FeedPage([], cursor)
    if due == "drain":
        return FeedPage(carried, cursor)
    return None


@dataclass(frozen=True)
class _Round:
    """What one scan of a ``_page`` loop read."""

    items: list[FeedItem | DecisionFeedItem]
    decided: list[DecisionFeedItem]
    cursor: FeedCursor
    changed: bool
    opened: OpenItems
    live_count: int
    tap_closed: bool
    more: bool = False


def _page_is_due(
    items: list[FeedItem | DecisionFeedItem], changed: bool, remaining: float, shutdown: asyncio.Event
) -> bool:
    return bool(items) or changed or remaining <= 0 or shutdown.is_set()


def _release_waiters(hub: WakeHub | None, armed: list[Armed], kept: bool) -> None:
    """Disarm the waiters of a scan that did not hand them over."""
    if hub is not None and not kept:
        for one in armed:
            hub.disarm(one)


class FeedService:
    """The feed's page and long poll; every collaborator is injectable and read at call time. ``with_state`` False
    leaves the conversation state out. ``coalesce`` keeps the last call's waiters for the next one after a page with
    items. Any ``page`` call with ``wait`` > 0 may return holding waiters (an idle tick keeps them in both modes), so
    the service's user must call ``close`` when it is done."""

    def __init__(  # noqa: PLR0913 - every collaborator is injectable
        self,
        sources: Callable[[], Mapping[str, LiveSource]] = feed_sources.sources,
        hub: Callable[[], WakeHub | None] = live_hub.current,
        shutdown: Callable[[], asyncio.Event] = live_runtime.shutdown,
        decisions: Callable[[], DecisionReader] = DecisionService,
        with_state: bool = True,
        coalesce: bool = False,
    ) -> None:
        self._sources = sources
        self._decisions = decisions
        self._hub = hub
        self._shutdown = shutdown
        self._with_state = with_state
        self._coalesce = coalesce
        self._kept: tuple[WakeHub, list[Armed], OpenItems] | None = None
        self._streams: dict[str, LiveTextStream] = {}

    async def page(
        self, conversation: FeedConversation, reader: FeedReader, cursor: FeedCursor, limit: int, wait: float
    ) -> FeedPage:
        """The page after ``cursor``; with ``wait`` > 0 it waits up to ``wait`` seconds for live items, a state change
        or a decision change. An idle wait returns an empty page holding its re-armed waiters (see ``close``).

        Raises ``ListenerDown`` (with no scan) when the hub is absent or not reliable, unless shutdown is set; every
        live-text tap is closed then."""
        try:
            return await self._page(conversation, reader, cursor, limit, wait)
        except ListenerDown:
            self._close_streams()
            raise

    async def _page(
        self, conversation: FeedConversation, reader: FeedReader, cursor: FeedCursor, limit: int, wait: float
    ) -> FeedPage:
        deadline = time.monotonic() + wait
        shutdown = self._shutdown()
        due, carried = await self._serve_kept(deadline, shutdown, at_entry=True)
        if (kept_page := _kept_page(due, carried, cursor)) is not None:
            return kept_page
        self._live_hub(shutdown)  # before anything is read: no keys, no scan for a feed that is not live
        live = dict(self._sources())
        decision_reader = self._decisions()
        while True:
            hub = self._live_hub(shutdown)
            armed = await self._arm_keys(hub, live, conversation)
            kept = False
            try:
                armed.extend(self._attach_streams(live, conversation, hub))
                rnd = await self._round(live, conversation, reader, decision_reader, cursor, limit, carried)
                carried = []
                cursor = rnd.cursor
                page, kept = self._due_page(hub, armed, rnd, limit, deadline, shutdown)
                if page is None and rnd.more:
                    continue  # the scan stopped at its row limit with nothing to show: more rows may follow, scan on
                if page is None and not rnd.tap_closed:  # a closed tap: one full scan shows its end state, no wait
                    kept = True  # only a shutdown scans with no live hub, and a due page returned above
                    page, carried = await self._wait_page(
                        cast(WakeHub, hub), armed, rnd.opened, cursor, deadline, shutdown
                    )
                if page is not None:
                    return page
            finally:
                _release_waiters(hub, armed, kept)

    async def _arm_keys(
        self, hub: WakeHub | None, live: Mapping[str, LiveSource], conversation: FeedConversation
    ) -> list[Armed]:
        """Arm the conversation waiter, then discover the wake keys and arm them, so a wake of the conversation during
        the discovery is not lost. Read on each pass: a wake can be the creation of a source's session (a new chat's
        first turn), whose own key the waiters kept for the next call must carry. When that waiter fired during the
        discovery, the keys are read once more and the added ones armed: at most one extra read per pass."""
        conversation_waiter = hub.arm(conversation_key(conversation.id)) if hub is not None else None
        armed = [conversation_waiter] if conversation_waiter is not None else []
        try:
            keys = await asyncio.to_thread(_wake_keys, live, conversation)
            if hub is None:
                return armed
            armed.extend(hub.arm(key) for key in keys)
            if cast(Armed, conversation_waiter).event.is_set():
                known = set(keys)
                extra = [key for key in await asyncio.to_thread(_wake_keys, live, conversation) if key not in known]
                armed.extend(hub.arm(key) for key in extra)
        except BaseException:  # a failed or cancelled discovery: the waiters armed so far have no owner to release them
            _release_waiters(hub, armed, False)
            raise
        return armed

    def _due_page(  # noqa: PLR0913 - the collaborators of one scan's decision
        self,
        hub: WakeHub | None,
        armed: list[Armed],
        rnd: _Round,
        limit: int,
        deadline: float,
        shutdown: asyncio.Event,
    ) -> tuple[FeedPage | None, bool]:
        """The page of a scan that is due, and whether it hands its waiters to the next call (``self._kept`` is set
        then, before it returns); ``(None, False)`` when the scan is not due."""
        remaining = deadline - time.monotonic()
        if not _page_is_due(rnd.items, rnd.changed, remaining, shutdown):
            return None, False
        kept = self._should_keep(hub, rnd.live_count, limit, rnd.tap_closed, rnd.more)
        if kept:
            self._kept = (cast(WakeHub, hub), armed, rnd.opened)  # a closed tap: the next call scans at once
        return FeedPage([*rnd.items, *rnd.decided], rnd.cursor), kept

    async def _wait_page(  # noqa: PLR0913 - the collaborators of one wait
        self,
        hub: WakeHub,
        armed: list[Armed],
        opened: OpenItems,
        cursor: FeedCursor,
        deadline: float,
        shutdown: asyncio.Event,
    ) -> tuple[FeedPage | None, list[FeedItem]]:
        """Hand the waiters over (``self._kept``, before the wait) and wait on them: the page that ends the wait, if
        any, and the chunks carried into the next scan."""
        self._kept = (hub, armed, opened)
        due, carried = await self._serve_kept(deadline, shutdown, at_entry=False)
        return _kept_page(due, carried, cursor), carried

    async def _round(  # noqa: PLR0913 - the collaborators of one scan
        self,
        live: Mapping[str, LiveSource],
        conversation: FeedConversation,
        reader: FeedReader,
        decision_reader: DecisionReader,
        cursor: FeedCursor,
        limit: int,
        carried: list[FeedItem],
    ) -> _Round:
        """One scan: assemble the sources, drain the taps, read the decisions and add the state item. It does not
        touch the armed waiters or the kept ones."""
        streams = list(self._streams.values())
        items, states, cursor, more = await asyncio.to_thread(
            self._assemble, live, conversation, reader, cursor, limit, streams
        )
        live_count = len(items)
        drained, tap_closed = self._drain_streams()
        items = [*carried, *items, *drained]
        opened, decided, cursor, changed = await _decision_items(decision_reader, conversation, reader, cursor)
        if self._with_state:
            state_item, cursor = _state_item(states, opened, cursor)
            if state_item is not None:
                items.insert(0, state_item)
        return _Round(items, decided, cursor, changed, opened, live_count, tap_closed, more)

    def _should_keep(  # noqa: PLR0913 - the facts of one scan
        self, hub: WakeHub | None, live_count: int, limit: int, tap_closed: bool, more: bool = False
    ) -> bool:
        """Whether a page with items hands its waiters to the next call (coalescing; not after a closed tap, and not
        when a source's scan stopped at its row limit: the full page of events folded to fewer items)."""
        return self._coalesce and hub is not None and live_count < limit and not tap_closed and not more

    async def current_state(self, conversation: FeedConversation, reader: FeedReader) -> ConversationStateItem:
        """The conversation state item as of now, built as a page builds it (same sources, same open decisions, same
        ``_state_item``) on a cursor with no marker, so it is always produced, ``idle`` included."""
        item, _opened, _cursor, _decided = await self._build_state(conversation, reader, FeedCursor())
        return item

    async def live_snapshot(self, conversation: FeedConversation, reader: FeedReader) -> LiveSnapshot:
        """The conversation's live position: each source's tail position is taken first (the cursor), then the state
        and the open decisions are read on it by the same builder ``current_state`` uses. A stream opened with the
        snapshot's cursor sends nothing the cursor covers, and the history read after this call (cut at the tail
        positions) holds nothing the stream sends."""
        live = dict(self._sources())
        positions = await asyncio.to_thread(_tail_positions, live, conversation, reader)
        item, _opened, cursor, decided = await self._build_state(conversation, reader, FeedCursor(positions=positions))
        cursor = replace(cursor, positions={**cursor.positions, **positions})  # the tail, whatever a state read saw
        return LiveSnapshot(cursor=cursor, state=item.state, decisions=decided)

    async def _build_state(
        self, conversation: FeedConversation, reader: FeedReader, cursor: FeedCursor
    ) -> tuple[ConversationStateItem, OpenItems, FeedCursor, list[DecisionFeedItem]]:
        """The one state builder: the sources' states (no items), the open decisions and the state item on ``cursor``
        (which keeps its positions and gets the state and decision markers)."""
        live = dict(self._sources())
        assembled: tuple[list[FeedItem], dict[str, SourceState], FeedCursor, bool] = await asyncio.to_thread(
            self._assemble, live, conversation, reader, cursor, 0
        )
        states: dict[str, SourceState] = assembled[1]
        opened, decided, scanned, _changed = await _decision_items(
            self._decisions(), conversation, reader, assembled[2]
        )
        unmarked = cast(FeedCursor, replace(scanned, state_marker=None))
        item, marked = _state_item(states, opened, unmarked)
        return cast(ConversationStateItem, item), opened, marked, decided  # a cursor with no marker always gets it

    def close(self) -> None:
        """Release the waiters the last call kept (after a page with items while coalescing, or after any idle wait)
        and close every live-text tap; safe to repeat. Every user of a service that called ``page`` with ``wait`` > 0
        must call it."""
        self._release_kept()
        self._close_streams()

    def _release_kept(self) -> None:
        kept, self._kept = self._kept, None
        if kept is not None:
            hub, armed, _opened = kept
            for one in armed:
                hub.disarm(one)

    def _close_streams(self) -> None:
        streams, self._streams = self._streams, {}
        for stream in streams.values():
            stream.close()

    def _attach_streams(
        self, live: Mapping[str, LiveSource], conversation: FeedConversation, hub: WakeHub | None
    ) -> list[Armed]:
        """On the loop: open the taps of the sources that serve live text (once per service) and attach them; the
        ``turn-text`` waiters armed. A tap whose source left is closed. No hub (only a shutdown scans with none):
        nothing to attach."""
        if hub is None:
            return []
        for name in [name for name in self._streams if name not in live]:
            self._streams.pop(name).close()
        armed: list[Armed] = []
        for name, source in live.items():
            stream = self._streams.get(name)
            if stream is None:
                opener = stream_opener(source)
                if opener is None:
                    continue
                stream = self._streams[name] = opener()
            one = stream.attach(conversation, hub)
            if one is not None:
                armed.append(one)
        return armed

    def _drain_streams(self) -> tuple[list[FeedItem], bool]:
        """On the loop: each tap's chunks since its last drain, and whether a tap closed (it is dropped)."""
        items: list[FeedItem] = []
        closed_any = False
        for name, stream in list(self._streams.items()):
            item, closed = stream.drain()
            if item is not None:
                items.append(item)
            if closed:
                del self._streams[name]
                closed_any = True
        return items, closed_any

    def _live_hub(self, shutdown: asyncio.Event) -> WakeHub | None:
        """The hub to wait on; None only while shutdown is set. Raises ``ListenerDown`` when the feed is not live."""
        hub = self._hub()
        if live_hub.feed_live(hub):
            return hub
        if shutdown.is_set():
            return None
        raise ListenerDown

    def _scan_due(self, shutdown: asyncio.Event, armed: list[Armed], lapsing: bool, opened: OpenItems) -> Due:
        """After a wait on ``armed``: ``scan`` on shutdown, a wake of any key but a ``turn-text`` one, or an approval
        lapse; raises ``ListenerDown`` when the feed is no longer live; else re-arms every key and keeps them (no
        ``await`` since the wait) and gives ``drain`` when only ``turn-text`` waiters fired, ``idle`` when none did."""
        hub = self._live_hub(shutdown)
        if hub is None or shutdown.is_set():
            return "scan"
        fired = [one.key for one in armed if one.event.is_set()]
        if any(not key.startswith(_TEXT_KEY_PREFIX) for key in fired) or (lapsing and not fired):
            return "scan"
        self._kept = (hub, [hub.arm(one.key) for one in armed], opened)
        return "drain" if fired else "idle"

    async def _wait_kept(self, deadline: float, shutdown: asyncio.Event, at_entry: bool) -> Due:
        """Wait on the waiters kept (armed before the last scan or re-armed after a wait) until one is woken, the next
        lapse of an open approval or ``deadline``, then decide (``_scan_due``). At a call's entry, with no wait left,
        they are released and the call scans at once."""
        kept, self._kept = self._kept, None
        if kept is None:
            return "scan"
        hub, armed, opened = kept
        remaining = deadline - time.monotonic()
        if at_entry and (remaining <= 0 or shutdown.is_set()):
            for one in armed:
                hub.disarm(one)
            return "scan"
        interval, lapsing = _interval(opened, max(remaining, 0.0))
        await hub.wait_any(armed, interval, shutdown, extra=hub.down)
        return self._scan_due(shutdown, armed, lapsing, opened)

    async def _serve_kept(self, deadline: float, shutdown: asyncio.Event, at_entry: bool) -> tuple[Due, list[FeedItem]]:
        """Wait on the kept waiters, draining the live-text taps on each ``turn-text`` wake, until a drain has items
        (``drain``), a scan is due (``scan``, with the last chunks of a tap that closed) or the wait ends idle."""
        while True:
            due = await self._wait_kept(deadline, shutdown, at_entry)
            if due != "drain":
                return due, []
            items, closed = self._drain_streams()
            if closed:
                self._release_kept()
                return "scan", items
            if items:
                return "drain", items
            if deadline - time.monotonic() <= 0:
                return "idle", []  # the re-armed waiters stay kept
            at_entry = False

    @staticmethod
    def _assemble(  # noqa: PLR0913 - explicit collaborators and keyword options, no natural parameter object
        live: Mapping[str, LiveSource],
        conversation: FeedConversation,
        reader: FeedReader,
        cursor: FeedCursor,
        limit: int,
        streams: Collection[LiveTextStream] = (),
    ) -> tuple[list[FeedItem], dict[str, SourceState], FeedCursor, bool]:
        """Each source's page after its own position, then each attached tap's snapshot (once per tap): the items, the
        sources' states, the advanced cursor and whether a source's scan stopped at its row limit."""
        items: list[FeedItem] = []
        states: dict[str, SourceState] = {}
        positions = dict(cursor.positions)
        more = False
        for name, source in live.items():
            page = source.page(conversation, reader, positions.get(name), max(limit - len(items), 0))
            items.extend(page.items)
            more = more or page.more
            if page.position is not None:
                positions[name] = page.position
            if page.state is not None:
                states[name] = page.state
        for stream in streams:
            snapshot = stream.snapshot()
            if snapshot is not None:
                items.append(snapshot)
        return items, states, replace(cursor, positions=positions), more


def _state_item(
    states: dict[str, SourceState], opened: OpenItems, cursor: FeedCursor
) -> tuple[ConversationStateItem | None, FeedCursor]:
    """The conversation state item when the state changed since the cursor's marker (always on a cursor with none)."""
    state = merge_state(states, waiting=any(item.state == "pending" for item in opened.items))
    marker = state_marker(state)
    if marker == cursor.state_marker:
        return None, cursor
    return ConversationStateItem(state=state), replace(cursor, state_marker=marker)


def _interval(opened: OpenItems, remaining: float) -> tuple[float, bool]:
    """How long to wait before the next scan: until the next lapse of an open approval or the end of the wait; and
    whether the lapse comes first (a timed-out wait then scans)."""
    lapse = _next_lapse(opened)
    if lapse is not None and lapse < remaining:
        return lapse, True
    return remaining, False


def _next_lapse(opened: OpenItems, clock: Callable[[], float] = time.monotonic) -> float | None:
    """Seconds until the earliest ``expires_at`` of the open items (0.05 for one already past), or None when none
    lapses or the read carried no database time. Now is the read's database time plus the monotonic time since the
    read, so a skewed pod clock never moves the wake."""
    if opened.db_now is None:
        return None
    now = opened.db_now.replace(tzinfo=UTC) + timedelta(seconds=clock() - opened.read_at)
    lapses = []
    for item in opened.items:
        if item.expires_at is None:
            continue
        try:
            moment = datetime.fromisoformat(item.expires_at)
        except ValueError:
            continue
        lapses.append(max((moment - now).total_seconds(), 0) + 0.05)
    return min(lapses) if lapses else None


async def _decision_items(
    reader_of: DecisionReader, conversation: FeedConversation, reader: FeedReader, cursor: FeedCursor
) -> tuple[OpenItems, list[DecisionFeedItem], FeedCursor, bool]:
    """The open items; the open items then the items closed since the cursor's seen ids, as feed items; the advanced
    cursor; and whether the decision set changed against the cursor.

    The new seen set is the open ids. A read that fails is skipped and keeps the seen ids, asked again on the next page.
    """
    seen = set(cursor.seen_decision_ids)
    try:
        opened = await asyncio.to_thread(reader_of.open_items, conversation, reader)
        asked = seen - {item.item_id for item in opened.items}
        closed = (
            await asyncio.to_thread(reader_of.closed_since, conversation, reader, asked, db_now=opened.db_now)
            if asked
            else []
        )
    except Exception as e:
        logger.warning(f"Feed decisions skipped: conversation_id={conversation.id}, error_type={type(e).__name__}")
        return OpenItems([], db_now=None, read_at=time.monotonic()), [], cursor, False
    marker = _open_marker(opened.items)
    advanced = replace(
        cursor,
        seen_decision_ids=tuple(sorted({item.item_id for item in opened.items})),
        decision_marker=marker,
        decision_states={item.item_id: item.state for item in opened.items},
    )
    changed = bool(closed) or marker != cursor.decision_marker
    return opened, [DecisionFeedItem(item=item) for item in [*opened.items, *closed]], advanced, changed


def _open_marker(items: list[PendingDecision]) -> str | None:
    """A short hash of the open items' (id, state); None when nothing is open.

    ``updated_at`` is left out on purpose: only a state change is worth waking the client for.
    """
    if not items:
        return None
    rows = sorted((item.item_id, item.state) for item in items)
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()[:16]


def _tail_positions(
    live: Mapping[str, LiveSource], conversation: FeedConversation, reader: FeedReader
) -> dict[str, int]:
    """Each source's tail position (a source with none is left out)."""
    positions: dict[str, int] = {}
    for name, source in live.items():
        tail = source.tail_position(conversation, reader)
        if tail is not None:
            positions[name] = tail
    return positions


def _wake_keys(live: Mapping[str, LiveSource], conversation: FeedConversation) -> list[str]:
    return [key for source in live.values() for key in source.wake_keys(conversation)]


TurnRule = Callable[[list[FeedItem | DecisionFeedItem]], tuple[list[str], bool]]


def turn_end_rule(source: str, ending_kinds: Collection[str] = ()) -> TurnRule:
    """How a send stream reads a page of one source's turn: the NDJSON lines of its frames, and whether the page ends
    the turn (the source left the conversation state or can no longer stop, a frame with ``last``, or a batch of an
    ``ending_kinds`` kind)."""

    def read(items: list[FeedItem | DecisionFeedItem]) -> tuple[list[str], bool]:
        lines: list[str] = []
        ended = False
        for item in items:
            if isinstance(item, ConversationStateItem):
                own = item.state.sources.get(source)
                ended = ended or own is None or not own.can_stop
            elif isinstance(item, TurnFramesItem):
                lines.extend(frame.model_dump_json() + "\n" for frame in item.chat)
                ended = ended or item.kind in ending_kinds or any(frame.last for frame in item.chat)
        return lines, ended

    return read


async def follow_turn(  # noqa: PLR0913 - explicit collaborators and keyword options, no natural parameter object
    feed: FeedService,
    conversation: FeedConversation,
    reader: FeedReader,
    cursor: FeedCursor,
    rule: TurnRule,
    shutdown: Callable[[], asyncio.Event] = live_runtime.shutdown,
) -> AsyncIterator[str]:
    """One turn's frames after ``cursor`` as NDJSON lines (``rule``), a keep-alive line for a page with none, until
    the rule ends the turn (and the page was not full: the rest is read first), ``TURN_MAX_S`` or shutdown. ``feed``
    is this stream's own (it is closed at the end); give it the state for a rule that ends on it. A listener that is
    down (``ListenerDown``) ends it quietly, with no further line."""
    deadline = time.monotonic() + TURN_MAX_S
    stop = shutdown()
    ended = False
    try:
        while True:
            wait = max(0.0, min(KEEP_ALIVE_S, deadline - time.monotonic()))
            try:
                page = await feed.page(conversation, reader, cursor, MAX_LIMIT, wait)
            except ListenerDown:
                return
            cursor = page.cursor
            lines, page_ended = rule(page.items)
            ended = ended or page_ended
            full = sum(isinstance(item, TurnFramesItem) for item in page.items) >= MAX_LIMIT
            yield "".join(lines) if lines else KEEP_ALIVE_LINE
            if (ended and not full) or time.monotonic() >= deadline or stop.is_set():
                return
    finally:
        feed.close()
