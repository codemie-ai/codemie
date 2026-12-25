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

"""Chat projection of CodeMinion session events: each visible event becomes a list of chat frames or ``None``.

A pure module (no DB access): the caller passes a ``PageContext`` with the turn count, the setup count and the
approval rows the page needs. Frames come from the S1-1 builders in ``service/external_agent/frames.py``; where a
fixed default does not fit, the builder's output is adjusted after the call. Every id is derived from the event
(its ordinal ``seq`` or agent data), never random, so a page read from ``after_seq=0`` and a live read agree.

Security rule: only ``source: gateway`` events may produce ``interrupted``, ``aborted`` or a tool-confirmation
state, a thought id starting ``apr-``, ``gw:`` or ``llm:``, or ``metadata.kind`` ``codeminion_approval`` /
``gateway_verified`` / ``llm_refused``, or the author names "Gateway ✓" / "Gateway ✗", or a frame's error fields
(``execution_error``, ``error_details``, ``success``). Every id built from agent data starts ``agent:``, or, for a
setup step, ``<setup top>:<kind>:`` (``setup:clone:<N>``, ``setup:1:plugins:<N>``, ``setup:script``; see
``setup_child_id``): ``<N>`` is the redacted name when the whole id passes ``bounded_id`` and the name does not start
``h-``, else ``h-<first 16 hex of sha256(redacted name)>``. Such content on any other event is neutralized (flags
cleared, metadata and error fields dropped, id prefixed ``agent:``), never passed through; the final pass of
``project`` enforces it on every path.

Client merge rule: clients merge frames by thought id. For ``agent:*``, ``setup`` and the projection's own ids the
message is appended and the flags are overwritten; for ``agent:*`` thoughts ``input_text`` (the redacted tool
arguments) is replaced by a non-null value and kept when the incoming one is null; an approval frame is the whole
card and replaces it (message, ``input_text``, ``metadata``, ``author_name``, flags; accepted only from
``source: gateway``); ``last: true`` closes every step of the turn still open, ``agent:*`` included.
"""

from __future__ import annotations

from bisect import bisect_right
import hashlib
import json
import re
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, NamedTuple, Protocol

from codemie.core.tool_call_pending import ToolCallPendingEvent
from codemie.chains.base import StreamedGenerationResult, Thought, ThoughtAuthorType
from codemie.configs import config
from codemie.configs.logger import logger
from codemie.core.error_constants import BUDGET_MESSAGE_KEY, ErrorCode
from codemie.core.budget_text import budget_error_text, is_budget_line
from codemie.core.errors import lite_llm_error_payload
from codemie.core.text_redaction import redact_text, redact_values
from codemie.service.codeminions.sessions.user_kinds import (
    BUDGET_EXCEEDED,
    FAILURE_MESSAGES,
    REFUSAL_WINDOW_CLOSERS,
    USER_ANSWER,
    USER_MESSAGE,
    FailureReason,
)
from codemie.service.external_agent.frames import (
    answer_chunk,
    approval_decided,
    approval_thought,
    failed_frame,
    question_card,
    thought_frame,
)
from codemie.service.codeminions.integration_names import integration_id
from codemie.service.codeminions.repository_origin import matching_repository
from codemie.service.integration_gateway.audit import bounded_id
from codemie.service.codeminions_chat.answer_links import drop_file_links
from codemie.service.codeminions_chat.background_projection import (
    allowlisted_metadata as _allowlisted_metadata,
    background_task_ended as _bg_task_ended_impl,
    background_task_event as _bg_task_event_impl,
    background_task_started as _bg_task_started_impl,
    background_turn_started as _bg_turn_started_impl,
)
from codemie.service.codeminions.event_kinds import (
    AGENT_QUESTION,
    AGENT_START,
    AGENT_TURN_END,
    AGENT_UPDATE,
    APPROVAL_DECIDED,
    APPROVAL_REQUESTED,
    BACKGROUND_TASK_ENDED,
    BACKGROUND_TASK_EVENT,
    BACKGROUND_TASK_STARTED,
    BACKGROUND_TURN_ENDED,
    BACKGROUND_TURN_STARTED,
    GATEWAY_DECISION,
    GATEWAY_SUMMARY,
    LLM_REFUSED,
    MESSAGE_REFUSED,
    QUOTA_WARNING,
    SESSION_STATUS,
    SETUP_DONE,
    SETUP_LOG,
    SETUP_PHASE,
)

Frames = list[StreamedGenerationResult]
Placements = dict[str, str | None]  # thought id -> parent thought id (None: top level)

TURN_END = AGENT_TURN_END
_TERMINAL_TOOL_STATUSES = frozenset({"completed", "failed"})
_SYSTEM_AUTHOR = "CodeMinion"
_OVERSIZE_MESSAGE = "The content was too large to show"
_ERROR_MESSAGE = "This event could not be shown"
_SETUP_AUTHOR = "Setup"
_SETUP_FAILED_PREFIX = "failed: "
_SETUP_PHASE = SETUP_PHASE
_SETUP_LOG = SETUP_LOG
_SCRIPT_PHASE = "script"
_SETUP_STEP_AUTHORS = {"clone": "Clone", "plugins": "Plugin", _SCRIPT_PHASE: "Setup script"}
_SETUP_UNNAMED_AUTHORS = {"plugins": "Plugins"}
_SETUP_STATES = frozenset({"started", "done", "failed"})
_SETUP_HASH_PREFIX = "h-"
_SETUP_TOP_ID = re.compile(r"setup(?::[1-9]\d*)?", re.ASCII)
_RESERVED_QUESTION_PREFIXES = ("apr-", "gw:", "agent:")
_QUESTION_FALLBACK = "The agent asked a question that cannot be shown"
_GATEWAY_SOURCE = "gateway"
_APPROVAL_DECIDED = APPROVAL_DECIDED
_APPROVAL_OUTCOMES = {"approved": "allow", "denied": "deny", "expired": "expired"}
_RESERVED_ID_PREFIXES = ("apr-", "gw:", "llm:")
_AGENT_PREFIX = "agent:"
_RESERVED_AUTHOR_PREFIX = "gateway"
_GATEWAY_DECISION = GATEWAY_DECISION
_CALLER_PHASE = "phase"
_SETUP_CALLER_PHASE = "setup"
_CLONE_KIND = "clone"
_GATEWAY_SUMMARY = GATEWAY_SUMMARY
_GATEWAY_KINDS = frozenset({APPROVAL_REQUESTED, _APPROVAL_DECIDED, _GATEWAY_DECISION, _GATEWAY_SUMMARY})
_LLM_REFUSED = LLM_REFUSED
_LLM_REFUSED_MESSAGE = "The model budget is used up. Top it up, then send a message to continue."
_PARENT_TAG = "parent_id"
_OLD_TOOL_CALL_TAG = "tool_call_id"  # the tag's key on gateway events stored before contract 257a937
_BACKGROUND_TASK_KINDS = frozenset({BACKGROUND_TASK_STARTED, BACKGROUND_TASK_EVENT, BACKGROUND_TASK_ENDED})
_AGENT_START = AGENT_START
_UNSUPPORTED = "unsupported"
_AGENT_UPDATE = AGENT_UPDATE
_END_TURN = "end_turn"
_OTHER_STOP_CODE = "other"
_STOP_CODE = re.compile(r"[a-z_]{1,32}")
_HIDDEN_IN_REFUSAL = frozenset({_AGENT_UPDATE, _LLM_REFUSED})
_ERROR_FIELDS = ("execution_error", "error_details", "success")
_TEXT_AUTHOR = "Agent"
_TEXT_ID = re.compile(r"agent:text:\d+", re.ASCII)
_MESSAGE_CHUNK = "agent_message_chunk"
_STATUS_STOPPED = "stopped"
_STATUS_FAILED = "failed"
_STATUS_REVOKED = "revoked"
_STATUS_LIMIT = "limit"


@dataclass
class PageContext:
    """What a page's frames depend on beyond their own event; ``project_page`` advances the counters."""

    turn: int = 0  # agent.turn_end events before the page's first ordinal
    setups: int = 0  # setup.done events before the page's first ordinal
    approvals: dict[str, tuple[str, dict[str, Any]]] = field(default_factory=dict)  # approval_id -> (kind, scope)
    # Nesting (presentation only): the lowest stored ordinal of each tool call the page names (``toolCallId`` ->
    # ordinal), and per decided approval the tag and ``approval.requested`` ordinal its row stores.
    tool_calls: dict[str, int] = field(default_factory=dict)
    approval_tags: dict[str, tuple[str | None, int | None]] = field(default_factory=dict)
    # Card metadata: each named setting id -> its shown name (alias, else id), and per approval id the stored
    # display-only request preview (filled only for the owner's events page). ``with_previews`` is the one audience
    # switch: on only for the owner's events page, where a gateway verdict also shows its stored request preview.
    integration_names: dict[str, str] = field(default_factory=dict)
    previews: dict[str, dict[str, Any]] = field(default_factory=dict)
    with_previews: bool = False
    # Refusal window: a gateway budget refusal opened it before this point (closed by REFUSAL_WINDOW_CLOSERS), and
    # the seqs ``project_page`` hid on this page while it was open.
    refusal_open: bool = False
    hidden: set[int] = field(default_factory=set)
    # The setup step (its thought id) that is open at this point of the page: its ``setup.phase`` ``started`` came and
    # no ``done``/``failed`` yet. ``project_page`` follows it; the page's builder sets it for the page's first event.
    open_step: str | None = None
    # A frame with ``last`` was projected on this page since the last input: a later terminal status adds no second one.
    closed: bool = False
    # The session's configured repositories as ``(name, url)``: read only when the page may hold a setup-time
    # gateway record (``setup_gateway_candidates``), to place it under its clone step.
    repositories: list[tuple[str, str]] = field(default_factory=list)
    # Text segments (``TextSegments``): the open run of message chunks and the main agent's last text of the turn.
    text: TextSegments = field(default_factory=lambda: TextSegments())


@dataclass
class TextSegments:
    """The agent's text as text thoughts, one per run of message chunks of one author, in order.

    A run is the consecutive ``agent_message_chunk`` updates of one author (``key``: None for the main agent, the
    subagent's parent thought id otherwise); any other projected event ends it. The run's thought id names the
    run's first event: ``agent:text:<seq>`` for the main agent, ``<parent>:text:<seq>`` for a subagent.
    ``last_main`` is the text of the main agent's latest run since the turn opened (a history entry start, one of
    ``entry_starts`` from ``codeminion_turn_materializer.entry_extents``, or a turn end resets it): the turn's
    answer, which the closing frame carries in ``generated``. An entry start also ends the open run.
    """

    key: str | None = None
    start: int | None = None
    last_main: str = ""
    entry_starts: tuple[int, ...] = ()
    seen: int | None = None  # the last seq ``enter`` passed

    def enter(self, seq: int) -> None:
        """Before the event ``seq``: an entry start passed since the previous event opens a new entry."""
        position = 0 if self.seen is None else bisect_right(self.entry_starts, self.seen)
        if position < len(self.entry_starts) and self.entry_starts[position] <= seq:
            self.key, self.start, self.last_main = None, None, ""
        self.seen = seq

    def chunk(self, key: str | None, seq: int, text: str) -> str:
        """The thought id of a message chunk of author ``key``, opening a run when the open one is another's."""
        if self.start is None or self.key != key:
            self.key, self.start = key, seq
            if key is None:
                self.last_main = ""
        if key is None:
            self.last_main += text
        return f"agent:text:{self.start}" if key is None else f"{key}:text:{self.start}"

    def other(self, kind: str) -> None:
        """Any projected event that is not a message chunk ends the open run; a turn end closes the turn."""
        self.key, self.start = None, None
        if kind in (TURN_END, BACKGROUND_TURN_ENDED):
            self.last_main = ""


def replay_text(events: Sequence[ProjectedEvent], segments: TextSegments) -> None:
    """Advance ``segments`` over ``events`` (visible events before a page, in ordinal order) without building
    frames, so a page that starts inside a run continues its thought and its turn's answer. A subagent chunk is keyed
    by its parent tag as it stands (the tool-call existence check of ``agent_placement`` is not repeated here). The
    budget refusal window applies as in ``project_page``: an update it hides adds no text."""
    refusal_open = False
    for event in events:
        segments.enter(event.seq)
        hidden = refusal_open and event.kind in _HIDDEN_IN_REFUSAL
        if _is_budget_refusal(event):
            refusal_open = True
        elif event.kind in REFUSAL_WINDOW_CLOSERS:
            refusal_open = False
        if hidden:
            continue  # hidden by a budget refusal, as project_page hides it
        if _is_message_chunk(event):
            update = event.payload["update"]
            parent = _subagent_parent(event.payload)
            key = f"{_AGENT_PREFIX}{parent}" if parent and parent != _tool_call_id(update) else None
            segments.chunk(key, event.seq, _text(update))
        else:
            segments.other(event.kind)


def needs_text_replay(page: Sequence[ProjectedEvent], entry_starts: Sequence[int] = ()) -> bool:
    """Whether a page's frames depend on the text before it: an event that is a message chunk (it may continue a
    run) or a turn end (it carries the turn's answer) comes before any entry start (``entry_starts``) of the page."""
    for event in page:
        if any(page[0].seq <= start <= event.seq for start in entry_starts):
            return False
        if _is_message_chunk(event) or event.kind in (TURN_END, BACKGROUND_TURN_ENDED):
            return True
    return False


def is_main_text(thought_id: Any) -> bool:
    """Whether ``thought_id`` is a main-agent text run (``agent:text:<seq>``), the shape the answer comes from."""
    return isinstance(thought_id, str) and _TEXT_ID.fullmatch(thought_id) is not None


class Placement(NamedTuple):
    """Where a gateway thought goes: ``parent`` (``agent:<tag>``, a setup run's top or clone step, or ``None``), its
    valid ``tag`` (``None``: untagged or invalid) and the tagged tool call's lowest stored ordinal (``None``: no
    such tool call in the session)."""

    parent: str | None
    tag: str | None
    tool_call_ordinal: int | None


class ProjectedEvent(Protocol):
    """Only ``UserEvent`` fits: its ``seq`` is the event ordinal; a repository row's ``seq`` is the host seq."""

    seq: int
    kind: str
    source: str
    payload: dict[str, Any]


def project(event: ProjectedEvent, ctx: PageContext, *, closing_only: bool = False) -> Frames | None:
    """The chat frames of one event, or ``None``; never raises (a failure gives one placeholder thought).
    ``closing_only``: an ``agent.turn_end`` gives only its closing frame, no early-end note."""
    placed: Placements = {}
    try:
        frames = _turn_end(event, ctx, note=False) if closing_only and event.kind == TURN_END else _dispatch(event, ctx)
        placed = _nest(event, frames, ctx)
    except Exception as exc:  # noqa: BLE001  # no payload shape may fail the page (AC12)
        logger.warning(f"CodeMinions chat projection failed for an event: {type(exc).__name__}")
        frames = [_placeholder(f"error:{event.seq}", _ERROR_MESSAGE)]
        placed = {}
    _final_pass(event, frames, placed)
    return frames


def project_page(events: Sequence[ProjectedEvent], ctx: PageContext) -> list[Frames | None]:
    """Projects in order, incrementing ctx.turn after each agent.turn_end and ctx.setups after each setup.done.

    While a gateway budget refusal's window is open (``ctx.refusal_open``) an ``agent.update`` or ``llm.refused``
    gives ``None`` and its seq goes into ``ctx.hidden``, and an ``agent.turn_end`` gives only its closing frame. A
    gateway budget refusal opens the window; any kind in ``REFUSAL_WINDOW_CLOSERS`` closes it."""
    result: list[Frames | None] = []
    for event in events:
        ctx.text.enter(event.seq)
        if ctx.refusal_open and event.kind in _HIDDEN_IN_REFUSAL:
            ctx.hidden.add(event.seq)
            result.append(None)
        else:
            frames = project(event, ctx, closing_only=ctx.refusal_open)
            result.append(frames)
            _track_close(event, frames, ctx)
        _track_setup_step(event, ctx)
        if not _is_message_chunk(event):
            ctx.text.other(event.kind)
        if _is_budget_refusal(event):
            ctx.refusal_open = True
        elif event.kind in REFUSAL_WINDOW_CLOSERS:
            ctx.refusal_open = False
        if event.kind in (TURN_END, BACKGROUND_TURN_ENDED):
            ctx.turn += 1
        elif event.kind == SETUP_DONE:
            ctx.setups += 1
    return result


def _track_setup_step(event: ProjectedEvent, ctx: PageContext) -> None:
    """``ctx.open_step`` follows the setup steps: a step's ``started`` opens it, its ``done``/``failed`` and the run's
    ``setup.done`` close it."""
    if event.kind in (_SETUP_PHASE, SETUP_DONE):
        ctx.open_step = open_step_after(event.kind, event.payload, ctx.setups)


def open_step_after(kind: Any, payload: Any, setups: int) -> str | None:
    """The thought id of the setup step left open by a ``setup.phase`` event (its state is ``started``); None for
    every other event or state. ``setups`` is the ``setup.done`` count before the event (the run it belongs to)."""
    if kind != _SETUP_PHASE or not isinstance(payload, dict) or payload.get("state") != "started":
        return None
    phase = payload.get("phase")
    if not _is_step(phase):
        return None
    top = "setup" if setups == 0 else f"setup:{setups}"
    return setup_child_id(top, phase, None if phase == _SCRIPT_PHASE else _setup_name(payload))


def _track_close(event: ProjectedEvent, frames: Frames | None, ctx: PageContext) -> None:
    """``ctx.closed`` is on from a frame with ``last`` until the next input (a message, answer, or background turn)."""
    if event.kind in (USER_MESSAGE, USER_ANSWER, BACKGROUND_TURN_STARTED):
        ctx.closed = False
    if any(frame.last for frame in frames or []):
        ctx.closed = True


def _is_message_chunk(event: ProjectedEvent) -> bool:
    payload = event.payload if isinstance(event.payload, dict) else {}
    update = payload.get("update") if event.kind == _AGENT_UPDATE else None
    return isinstance(update, dict) and update.get("sessionUpdate") == _MESSAGE_CHUNK


def _tag(value: Any) -> str | None:
    """A tool-call tag as the bounded-id rule admits it, never an approval or gateway card's own id."""
    tag = bounded_id(value) if isinstance(value, str) else None
    return None if tag is None or tag.startswith(_RESERVED_ID_PREFIXES) else tag


def _parent_value(payload: dict[str, Any]) -> Any:
    """A gateway event's tool-call tag: ``parent_id`` (contract 257a937), else the ``tool_call_id`` an event stored
    before the rename carries."""
    return payload[_PARENT_TAG] if _PARENT_TAG in payload else payload.get(_OLD_TOOL_CALL_TAG)


def _is_gateway(event: ProjectedEvent) -> bool:
    return event.source == _GATEWAY_SOURCE and event.kind in _GATEWAY_KINDS


def _is_budget_refusal(event: ProjectedEvent) -> bool:
    """A gateway-source ``llm.refused`` for an exhausted budget: the only event that opens the refusal window."""
    return (
        event.source == _GATEWAY_SOURCE
        and event.kind == _LLM_REFUSED
        and isinstance(event.payload, dict)
        and event.payload.get("reason") == BUDGET_EXCEEDED
    )


def _is_verified(event: ProjectedEvent) -> bool:
    """Trust, not placement: a gateway-source event of a kind the gateway writes (``llm.refused`` included) keeps
    its gateway-only content through the final pass. ``_is_gateway`` alone decides nesting."""
    return event.source == _GATEWAY_SOURCE and event.kind in (_GATEWAY_KINDS | {_LLM_REFUSED})


def _subagent_parent(payload: Any) -> str | None:
    """The parent tool call a subagent update names: only ``update._meta.claudeCode.parentToolUseId``, as the
    bounded-id rule admits it, never an approval or gateway card's own id."""
    update = payload.get("update") if isinstance(payload, dict) else None
    meta = update.get("_meta") if isinstance(update, dict) else None
    claude_code = meta.get("claudeCode") if isinstance(meta, dict) else None
    return _tag(claude_code.get("parentToolUseId")) if isinstance(claude_code, dict) else None


def _bg_tool_tag(value: Any) -> str | None:
    """A background task's tool-call tag: passes ``_tag`` and forbids ``:`` so it stays a valid tool-step id."""
    tag = _tag(value)
    return None if tag is None or ":" in tag else tag


def _event_page_ids(event: ProjectedEvent) -> list[str]:
    if _is_gateway(event) and isinstance(event.payload, dict):
        tag = _tag(_parent_value(event.payload))
        return [tag] if tag is not None else []
    if event.kind in _BACKGROUND_TASK_KINDS and isinstance(event.payload, dict):
        return _bg_page_tool_ids(event.payload)
    if event.kind == _AGENT_UPDATE:
        tag = _subagent_parent(event.payload)
        return [tag] if tag is not None else []
    return []


def page_ids(page: Sequence[ProjectedEvent], approval_tags: dict[str, tuple[str | None, int | None]]) -> list[str]:
    """The distinct valid tool-call ids the page's nesting needs: the tag (``parent_id``, or ``tool_call_id`` on an
    older row) of every gateway event's payload, the tool/ancestor ids of every background task event, the subagent
    parent of every agent update and the tag of every decided approval row. Empty: the page needs no existence
    query."""
    ids: dict[str, None] = {}
    for event in page:
        for candidate in _event_page_ids(event):
            ids[candidate] = None
    for tag_value, _ in approval_tags.values():
        tag = _tag(tag_value)
        if tag is not None:
            ids[tag] = None
    return list(ids)


def _bg_page_tool_ids(payload: dict[str, Any]) -> list[str]:
    """Distinct valid tool-call ids referenced by a ``background.task.*`` payload."""
    found: list[str] = []
    for key in ("tool_call_id", "parent_tool_call_id"):
        tag = _bg_tool_tag(payload.get(key))
        if tag is not None and tag not in found:
            found.append(tag)
    ancestors = payload.get("ancestor_tool_call_ids")
    if isinstance(ancestors, list):
        for item in ancestors:
            tag = _bg_tool_tag(item)
            if tag is not None and tag not in found:
                found.append(tag)
    return found


def _is_setup_time(event: ProjectedEvent, setups: int) -> bool:
    """A gateway-source ``gateway.decision`` the caller wrote during setup: ``phase: "setup"``, or no ``phase`` (a
    row stored before the field existed) before the session's first ``setup.done``."""
    if not (_is_gateway(event) and event.kind == _GATEWAY_DECISION and isinstance(event.payload, dict)):
        return False
    if _CALLER_PHASE not in event.payload:
        return setups == 0
    return event.payload[_CALLER_PHASE] == _SETUP_CALLER_PHASE


def setup_gateway_candidates(page: Sequence[ProjectedEvent], setups: int) -> bool:
    """Whether the page may hold a setup-time gateway record, ``setups`` being the ``setup.done`` count before the
    page: only then does its context need the configured repositories."""
    return any(_is_setup_time(event, setups) for event in page)


def gateway_placement(event: ProjectedEvent, ctx: PageContext) -> Placement:
    """The placement of a gateway thought by its exact tag: under ``agent:<tag>`` only when that ``tool_call`` is
    stored at a lower ordinal than the thought's own event (a decided card: than its ``approval.requested`` event,
    read from its approval row). Else a setup-time record goes under its run's clone step (``_setup_parent``).
    Any other event: no tag, no parent."""
    if not _is_gateway(event):
        return Placement(None, None, None)
    payload = event.payload if isinstance(event.payload, dict) else {}
    if event.kind == _APPROVAL_DECIDED:
        tag_value, before = ctx.approval_tags.get(_str(payload.get("approval_id")), (None, None))
    else:
        tag_value, before = _parent_value(payload), event.seq
    tag = _tag(tag_value)
    ordinal = ctx.tool_calls.get(tag) if tag is not None else None
    if ordinal is not None and isinstance(before, int) and ordinal < before:
        return Placement(f"{_AGENT_PREFIX}{tag}", tag, ordinal)
    parent = _setup_parent(payload.get("url"), ctx) if _is_setup_time(event, ctx.setups) else None
    return Placement(parent, tag, ordinal)


def _setup_parent(url: Any, ctx: PageContext) -> str:
    """The parent of a setup-time record: ``<top>:clone:<N>`` when its URL falls under exactly one configured
    repository (``matching_repository``), else the setup step open when the record arrived (the runtime tags no setup
    request with its step, so the order of the events says which step made it), else the run's top."""
    top = _setup_id(ctx)
    name = matching_repository(url, ctx.repositories) if isinstance(url, str) else None
    if name is not None:
        return setup_child_id(top, _CLONE_KIND, name)
    return ctx.open_step or top


def _background_task_placement(event: ProjectedEvent, ctx: PageContext) -> str | None:
    payload = event.payload if isinstance(event.payload, dict) else {}
    own = _bg_tool_tag(payload.get("tool_call_id"))
    candidates: list[Any] = [payload.get("parent_tool_call_id")]
    ancestors = payload.get("ancestor_tool_call_ids")
    if isinstance(ancestors, list):
        candidates.extend(ancestors)
    for cand in candidates:
        tag = _bg_tool_tag(cand)
        if tag is None or tag == own:
            continue
        ordinal = ctx.tool_calls.get(tag)
        if ordinal is not None and ordinal < event.seq:
            return f"{_AGENT_PREFIX}{tag}"
    return None


def agent_placement(event: ProjectedEvent, ctx: PageContext) -> str | None:
    """The parent of a subagent update: ``agent:<parent>`` only when its ``parentToolUseId`` names a ``tool_call``
    stored at a lower ordinal than the update's own event and is not the update's own tool call; of a background
    task event (``background.task.*``): ``agent:<parent_tool_call_id>`` or the nearest ancestor in
    ``ancestor_tool_call_ids`` by the same ordinal rule. Else ``None``."""
    if _is_gateway(event):
        return None
    if event.kind in _BACKGROUND_TASK_KINDS:
        return _background_task_placement(event, ctx)
    if event.kind != _AGENT_UPDATE:
        return None
    parent = _subagent_parent(event.payload)
    if parent is None or parent == _tool_call_id(event.payload["update"]):
        return None
    ordinal = ctx.tool_calls.get(parent)
    return f"{_AGENT_PREFIX}{parent}" if ordinal is not None and ordinal < event.seq else None


def placements(event: ProjectedEvent, frames: Frames | None, ctx: PageContext) -> Placements:
    """The single placement rule: each top-level thought id of the event -> its parent. A gateway event's thoughts
    go where ``gateway_placement`` puts them, a subagent update's where ``agent_placement`` does; a setup step
    event's top (``setup`` / ``setup:<n>``) is top level and its child goes under that top; every other thought, and
    any ``gw:``/``apr-``/``llm:`` id on a non-gateway event, is top level."""
    gateway = _is_gateway(event)
    parent = gateway_placement(event, ctx).parent if gateway else agent_placement(event, ctx)
    setup_top = _setup_id(ctx) if not gateway and event.kind in (_SETUP_PHASE, _SETUP_LOG) else None
    result: Placements = {}
    for frame in frames or []:
        thought_id = frame.thought.id if frame.thought is not None else None
        if isinstance(thought_id, str):
            result[thought_id] = _placement_of(thought_id, gateway, parent, setup_top)
    return result


def _placement_of(thought_id: str, gateway: bool, parent: str | None, setup_top: str | None) -> str | None:
    """One thought id's parent: reserved ids off a gateway event are top level, a setup step's top is top level and
    its other thoughts go under it, and every other thought goes under the event's parent."""
    if thought_id.startswith(_RESERVED_ID_PREFIXES) and not gateway:
        return None
    if setup_top is not None:
        return None if thought_id == setup_top else setup_top
    return parent


def _nest(event: ProjectedEvent, frames: Frames | None, ctx: PageContext) -> Placements:
    """Sets each thought's ``parent_id`` from ``placements`` and returns them: the only parents the final pass
    keeps. Presentation only: the thought keeps its id, flags and metadata."""
    placed = placements(event, frames, ctx)
    for frame in frames or []:
        if frame.thought is not None:
            frame.thought.parent_id = _own_entry(frame.thought, placed)
    return placed


def _own_entry(thought: Thought, placed: Placements) -> str | None:
    """The thought's own placement entry; never its own id (no frame is its own parent)."""
    parent = placed.get(thought.id) if isinstance(thought.id, str) else None
    return None if parent == thought.id else parent


def _dispatch(event: ProjectedEvent, ctx: PageContext) -> Frames | None:
    kind = event.kind
    handler = _KINDS.get(kind) if isinstance(kind, str) else None
    if handler is None:
        return None
    if kind not in (TURN_END, SETUP_DONE) and _is_omitted(event.payload):
        return [_placeholder(f"oversize:{event.seq}", _OVERSIZE_MESSAGE)]
    return handler(event, ctx)


def _final_pass(event: ProjectedEvent, frames: Frames | None, placed: Placements) -> None:
    """The single last step every result goes through, the error placeholder included (AC14). A thought keeps a
    ``parent_id`` only when it equals its own entry in ``placed`` (and is not its own id), read before a reserved id
    is renamed; every child's ``parent_id`` is cleared."""
    if frames is None:
        return
    verified = _is_verified(event)
    for frame in frames:
        if not verified:
            frame.tool_call_pending = None
            for name in _ERROR_FIELDS:
                setattr(frame, name, StreamedGenerationResult.model_fields[name].default)
        if frame.thought is None:
            continue
        _keep_placed(frame.thought, placed)
        if not verified:
            _neutralise(frame.thought)


def _keep_placed(thought: Thought, placed: Placements) -> None:
    parent = _own_entry(thought, placed)
    if parent is None or thought.parent_id != parent:
        thought.parent_id = None
    for child in thought.children:
        _clear_parents(child)


def _clear_parents(thought: Thought) -> None:
    thought.parent_id = None
    for child in thought.children:
        _clear_parents(child)


def _neutralise(thought: Thought) -> None:
    """Clears the gateway-only flags and non-allowlisted metadata and prefixes reserved ids and author names,
    children included."""
    thought.interrupted = False
    thought.aborted = False
    thought.metadata = _allowlisted_metadata(thought.metadata)
    if isinstance(thought.id, str) and thought.id.startswith(_RESERVED_ID_PREFIXES):
        thought.id = _AGENT_PREFIX + thought.id
    author = thought.author_name
    if isinstance(author, str) and _comparable(author).startswith(_RESERVED_AUTHOR_PREFIX):
        thought.author_name = f"{_AGENT_PREFIX} {author}"
    for child in thought.children:
        _neutralise(child)


def _comparable(author: str) -> str:
    """The author as a reader sees it: NFKC, no format characters or whitespace, case-folded."""
    folded = unicodedata.normalize("NFKC", author)
    return "".join(ch for ch in folded if not ch.isspace() and unicodedata.category(ch) != "Cf").casefold()


def decided_approval_ids(events: Sequence[ProjectedEvent]) -> list[str]:
    """The ``approval_id`` of every gateway ``approval.decided`` event on the page, in order."""
    ids: list[str] = []
    for event in events:
        if event.kind != _APPROVAL_DECIDED or event.source != _GATEWAY_SOURCE:
            continue
        approval_id = event.payload.get("approval_id") if isinstance(event.payload, dict) else None
        if isinstance(approval_id, str) and approval_id:
            ids.append(approval_id)
    return ids


def requested_approvals(events: Sequence[ProjectedEvent]) -> list[tuple[str | None, dict[str, Any]]]:
    """``(approval_id, scope)`` of every gateway ``approval.requested`` event on the page, in order; the id is None
    when the payload has no string id and the scope ``{}`` when it has no dict scope."""
    found: list[tuple[str | None, dict[str, Any]]] = []
    for event in events:
        if event.kind != APPROVAL_REQUESTED or event.source != _GATEWAY_SOURCE:
            continue
        payload = event.payload if isinstance(event.payload, dict) else {}
        approval_id = payload.get("approval_id")
        scope = payload.get("scope")
        found.append(
            (
                approval_id if isinstance(approval_id, str) and approval_id else None,
                scope if isinstance(scope, dict) else {},
            )
        )
    return found


def _is_omitted(value: Any) -> bool:
    return isinstance(value, dict) and value.get("omitted") == "oversize"


def _placeholder(thought_id: str, message: str) -> StreamedGenerationResult:
    return thought_frame(_SYSTEM_AUTHOR, ThoughtAuthorType.System, message, id=thought_id, in_progress=False)


def _str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _text(update: dict[str, Any]) -> str:
    """``content.text`` (dict content), the joined text items (list content), else ``text``, else ""."""
    content = update.get("content")
    if isinstance(content, dict):
        return _str(content.get("text"))
    if isinstance(content, list):
        return "".join(_item_text(item) for item in content)
    return _str(update.get("text"))


def _item_text(item: Any) -> str:
    if not isinstance(item, dict):
        return ""
    inner = item.get("content")
    if item.get("type") == "content" and isinstance(inner, dict):
        return _str(inner.get("text"))
    return _str(item.get("text"))


# agent.update


def _agent_update(event: ProjectedEvent, ctx: PageContext) -> Frames | None:
    payload = event.payload
    update = payload.get("update") if isinstance(payload, dict) else None
    if not isinstance(update, dict):
        return None
    session_update = update.get("sessionUpdate")
    handler = _SESSION_UPDATES.get(session_update) if isinstance(session_update, str) else None
    if handler is None:
        return None
    frame = handler(event, update, ctx)
    return None if frame is None else [frame]


def _tool_call_id(update: dict[str, Any]) -> str | None:
    tool_call_id = update.get("toolCallId")
    return tool_call_id if isinstance(tool_call_id, str) and tool_call_id else None


def _arguments(update: dict[str, Any]) -> str | None:
    """The tool arguments (``rawInput``) as redacted JSON text, the oversize text, or None when there are none.

    A missing, null or empty-dict ``rawInput`` counts as no arguments, so an empty frame never replaces saved ones.
    """
    raw = update.get("rawInput")
    if raw is None or raw == {}:
        return None
    if _is_omitted(raw):
        return _OVERSIZE_MESSAGE
    return json.dumps(redact_values(raw), ensure_ascii=False)


def _tool_call(event: ProjectedEvent, update: dict[str, Any], ctx: PageContext) -> StreamedGenerationResult | None:  # noqa: ARG001  # shared handler signature
    tool_call_id = _tool_call_id(update)
    if tool_call_id is None:
        return None
    title = _str(update.get("title")) or "Tool"
    return thought_frame(
        title,
        ThoughtAuthorType.Tool,
        "",
        id=f"agent:{tool_call_id}",
        in_progress=True,
        input_text=_arguments(update),
    )


def _tool_output(update: dict[str, Any]) -> str:
    """The tool output text: ``content`` (or ``text``) when present, else redacted ``rawOutput``."""
    text = _text(update)
    if text:
        return text
    raw = update.get("rawOutput")
    if raw is None or raw == {} or raw == "":
        return ""
    if _is_omitted(raw):
        return _OVERSIZE_MESSAGE
    if isinstance(raw, str):
        return redact_text(raw)
    return json.dumps(redact_values(raw), ensure_ascii=False)


def _tool_call_update(
    event: ProjectedEvent,  # noqa: ARG001  # shared handler signature
    update: dict[str, Any],
    ctx: PageContext,  # noqa: ARG001  # shared handler signature
) -> StreamedGenerationResult | None:
    tool_call_id = _tool_call_id(update)
    if tool_call_id is None:
        return None
    status = update.get("status")
    terminal = isinstance(status, str) and status in _TERMINAL_TOOL_STATUSES
    title = _str(update.get("title")) or "Tool"
    return thought_frame(
        title,
        ThoughtAuthorType.Tool,
        _tool_output(update) if terminal else "",
        id=f"agent:{tool_call_id}",
        in_progress=not terminal,
        error=status == "failed",
        input_text=_arguments(update),
    )


def _thought_chunk(event: ProjectedEvent, update: dict[str, Any], ctx: PageContext) -> StreamedGenerationResult:
    """Main thinking: ``agent:thinking:{turn}``; a subagent's (a valid parent): its own thought keyed by the parent."""
    parent = agent_placement(event, ctx)
    thought_id = f"{parent}:thinking" if parent else f"agent:thinking:{ctx.turn}"
    return thought_frame("Thinking", ThoughtAuthorType.Agent, _text(update), id=thought_id)


def _message_chunk(event: ProjectedEvent, update: dict[str, Any], ctx: PageContext) -> StreamedGenerationResult:
    """A text thought of the run the chunk belongs to (``TextSegments``), the main agent's and a subagent's alike:
    every run is shown in its place among the steps; the turn's answer is the main agent's last run, which the
    turn end's closing frame carries in ``generated`` and history keeps as the answer."""
    parent = agent_placement(event, ctx)
    text = _text(update)
    thought_id = ctx.text.chunk(parent, event.seq, text)
    # A link a chunk holds whole is dropped here; one split across chunks is dropped when the entry is read back.
    return thought_frame(_TEXT_AUTHOR, ThoughtAuthorType.Agent, drop_file_links(text), id=thought_id)


def _plan(event: ProjectedEvent, update: dict[str, Any], ctx: PageContext) -> StreamedGenerationResult:  # noqa: ARG001  # shared handler signature
    entries = update.get("entries")
    lines = [
        f"[{_str(entry.get('status'))}] {_str(entry.get('content'))}"
        for entry in (entries if isinstance(entries, list) else [])
        if isinstance(entry, dict)
    ]
    return thought_frame(
        "Plan", ThoughtAuthorType.Agent, "\n".join(lines), id=f"agent:plan:{event.seq}", in_progress=False
    )


_SESSION_UPDATES: dict[
    str, Callable[[ProjectedEvent, dict[str, Any], PageContext], StreamedGenerationResult | None]
] = {
    "tool_call": _tool_call,
    "tool_call_update": _tool_call_update,
    "agent_thought_chunk": _thought_chunk,
    "agent_message_chunk": _message_chunk,
    "plan": _plan,
}


# agent.turn_end


def _turn_end(event: ProjectedEvent, ctx: PageContext, *, note: bool = True) -> Frames:
    """Closes the turn, oversize payload or not; the answer stays the one built from the chunks. A ``stopReason``
    other than ``end_turn`` (missing included) adds one neutral note naming its code, never the agent's text;
    ``note=False`` (a turn with a budget error frame) never adds it."""
    frame = answer_chunk("", 0)
    frame.last = True
    frame.generated = drop_file_links(ctx.text.last_main) or None
    reason = event.payload.get("stopReason") if isinstance(event.payload, dict) else None
    if reason == _END_TURN or not note:
        return [frame]
    code = reason if isinstance(reason, str) and _STOP_CODE.fullmatch(reason) else _OTHER_STOP_CODE
    note = thought_frame(
        _SYSTEM_AUTHOR,
        ThoughtAuthorType.System,
        f"The turn ended early: {code}.",
        id=f"turn:{event.seq}",
        error=code == "error",
        in_progress=False,
    )
    return [note, frame]


# setup.log, setup.done


def _setup_id(ctx: PageContext) -> str:
    return "setup" if ctx.setups == 0 else f"setup:{ctx.setups}"


def is_setup_top(thought_id: Any) -> bool:
    """Whether ``thought_id`` is a setup run's top (``setup`` / ``setup:<n>``, ``_setup_id``), not one of its steps."""
    return isinstance(thought_id, str) and _SETUP_TOP_ID.fullmatch(thought_id) is not None


def setup_child_id(top: str, kind: str, name: str | None) -> str:
    """The id of a setup step: ``<top>:<kind>`` with no name, else ``<top>:<kind>:<N>``. ``<N>`` is the redacted
    name when the whole id passes ``bounded_id`` and the name does not start ``h-``; otherwise
    ``h-<first 16 hex of sha256(redacted name)>``, the same on every read."""
    if name is None:
        return f"{top}:{kind}"
    redacted = redact_text(name)
    candidate = f"{top}:{kind}:{redacted}"
    if not redacted.startswith(_SETUP_HASH_PREFIX) and bounded_id(candidate) == candidate:
        return candidate
    digest = hashlib.sha256(redacted.encode("utf-8")).hexdigest()[:16]
    return f"{top}:{kind}:{_SETUP_HASH_PREFIX}{digest}"


def _is_step(phase: Any) -> bool:
    return isinstance(phase, str) and phase in _SETUP_STEP_AUTHORS


def _setup_name(payload: dict[str, Any]) -> str | None:
    name = payload.get("name")
    return name if isinstance(name, str) and name else None


def _setup_child(ctx: PageContext, phase: str, name: str | None, message: str, **flags: Any) -> Frames:
    """``[<top>, child]``: the top always open with no text, so repeating it adds nothing; no ``parent_id`` here
    (``placements`` sets it). A script step has no name."""
    top = _setup_id(ctx)
    if phase == _SCRIPT_PHASE:
        name = None
    label = _SETUP_STEP_AUTHORS[phase]
    author = _SETUP_UNNAMED_AUTHORS.get(phase, label) if name is None else f"{label} {redact_text(name)}"
    return [
        thought_frame(_SETUP_AUTHOR, ThoughtAuthorType.System, "", id=top, in_progress=True),
        thought_frame(author, ThoughtAuthorType.System, message, id=setup_child_id(top, phase, name), **flags),
    ]


def _setup_phase(event: ProjectedEvent, ctx: PageContext) -> Frames | None:
    """A step's lifecycle: ``started`` opens it (``command`` into ``input_text``), ``done`` closes it, ``failed``
    closes it with an error. Any other phase or state: no frame."""
    payload = event.payload if isinstance(event.payload, dict) else {}
    phase, state = payload.get("phase"), payload.get("state")
    if not _is_step(phase) or not isinstance(state, str) or state not in _SETUP_STATES:
        return None
    flags: dict[str, Any] = {"in_progress": state == "started", "error": state == "failed"}
    if state == "started":
        flags["input_text"] = _setup_input(payload)
    return _setup_child(ctx, phase, _setup_name(payload), "", **flags)


def _setup_input(payload: dict[str, Any]) -> str | None:
    """A started step's input: its ``input`` object (a clone's ``{name, url, branch}``, a plugin's ``{marketplace,
    plugin}``) as redacted JSON, else its ``command`` (the script), redacted; None when it has neither."""
    step_input = payload.get("input")
    if isinstance(step_input, dict) and step_input:
        return json.dumps(redact_values(step_input), ensure_ascii=False)
    command = payload.get("command")
    return redact_text(command) if isinstance(command, str) else None


def _setup_log(event: ProjectedEvent, ctx: PageContext) -> Frames:
    """A line of a step (no ``phase``: the script, as an old host writes it); an unknown phase goes to the top."""
    payload = event.payload if isinstance(event.payload, dict) else {}
    line = payload.get("line")
    message = f"{line}\n" if isinstance(line, str) else "(line too large)\n"
    phase = payload.get("phase")
    if phase is None:
        phase = _SCRIPT_PHASE
    if not _is_step(phase):
        return [thought_frame(_SETUP_AUTHOR, ThoughtAuthorType.System, message, id=_setup_id(ctx), in_progress=True)]
    return _setup_child(ctx, phase, _setup_name(payload), message, in_progress=True)


def _setup_done(event: ProjectedEvent, ctx: PageContext) -> Frames:
    result = event.payload.get("result") if isinstance(event.payload, dict) else None
    failed = isinstance(result, str) and result.startswith(_SETUP_FAILED_PREFIX)
    return [
        thought_frame(_SETUP_AUTHOR, ThoughtAuthorType.System, "", id=_setup_id(ctx), in_progress=False, error=failed)
    ]


# agent.question


def _agent_question(event: ProjectedEvent, ctx: PageContext) -> Frames:  # noqa: ARG001  # shared handler signature
    payload = event.payload
    try:
        ask = dict(payload) if isinstance(payload, dict) else payload
        question_id = ask.get("question_id") if isinstance(ask, dict) else None
        if isinstance(question_id, str) and question_id.startswith(_RESERVED_QUESTION_PREFIXES):
            ask["question_id"] = f"agent:{question_id}"
        return [StreamedGenerationResult(a2ui=envelope) for envelope in question_card(ask)]
    except ValueError:
        return [
            thought_frame(
                _SYSTEM_AUTHOR,
                ThoughtAuthorType.Agent,
                _question_title(payload),
                id=f"agent:question:{event.seq}",
                in_progress=False,
            )
        ]


def _question_title(payload: Any) -> str:
    questions = payload.get("questions") if isinstance(payload, dict) else None
    first = questions[0] if isinstance(questions, list) and questions else None
    text = first.get("question") if isinstance(first, dict) else None
    return text if isinstance(text, str) and text else _QUESTION_FALLBACK


# message.refused, session.status


def _message_refused(event: ProjectedEvent, ctx: PageContext) -> Frames:  # noqa: ARG001  # shared handler signature
    """A refused message as an error step: its ``reason`` when present; a part or option the agent cannot take
    (``error.code`` ``unsupported``, not retryable) gets a fixed text; else a generic one. The host's
    ``error.message`` is never shown."""
    payload = event.payload if isinstance(event.payload, dict) else {}
    reason = payload.get("reason")
    error = payload.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    if isinstance(reason, str) and reason:
        message = reason
    elif code == _UNSUPPORTED:
        message = "The message was refused: it holds content or an option the agent does not support"
    else:
        message = "The message was refused"
    return [
        thought_frame(
            _SYSTEM_AUTHOR, ThoughtAuthorType.System, message, id=f"refused:{event.seq}", error=True, in_progress=False
        )
    ]


def _session_status(event: ProjectedEvent, ctx: PageContext) -> Frames | None:
    """A platform note as a text frame of the turn: the session stopped (with the unpushed-work notice), failed
    (with its failure message) or was recovered from a snapshot. Every other status (sleeping, waking, working, ...)
    is shown by the conversation state, not in the chat. A failed or stopped session also closes the turn (one frame
    with ``last``, unless one was projected on the page since the last input), as the host sends no turn end then."""
    payload = event.payload if isinstance(event.payload, dict) else {}
    message = platform_note(payload)
    if message is None:
        return None
    failed = _str(payload.get("status")) == _STATUS_FAILED
    frames = [
        thought_frame(
            _SYSTEM_AUTHOR,
            ThoughtAuthorType.System,
            message,
            id=f"status:{event.seq}",
            in_progress=False,
            error=failed,
        )
    ]
    if is_closing_status(payload) and not ctx.closed:
        # The session ended the turn with no ``agent.turn_end`` (a failed setup, a stop): the live feed closes it here.
        closing = answer_chunk("", 0)
        closing.last = True
        closing.generated = ctx.text.last_main or None
        frames.append(closing)
    return frames


def _quota_warning(event: ProjectedEvent, ctx: PageContext) -> Frames | None:  # noqa: ARG001  # shared handler signature
    """The compute warning as one system text of the chat (it stays in the history, so it is there on reopen)."""
    payload = event.payload if isinstance(event.payload, dict) else {}
    message = platform_note(payload, kind=QUOTA_WARNING)
    if message is None:
        return None
    return [
        thought_frame(_SYSTEM_AUTHOR, ThoughtAuthorType.System, message, id=f"quota:{event.seq}", in_progress=False)
    ]


def is_closing_status(payload: dict[str, Any]) -> bool:
    """Whether a ``session.status`` payload ends the turn that was running: the session failed or stopped."""
    return _str(payload.get("status")) in (_STATUS_FAILED, _STATUS_STOPPED)


def platform_note(payload: dict[str, Any], *, kind: str = SESSION_STATUS) -> str | None:
    """The text of a platform note: a ``session.status`` payload that is one (None for a plain status change) or,
    with ``kind`` ``quota.warning``, the compute warning naming its scope."""
    if kind == QUOTA_WARNING:
        return _quota_warning_note(payload)
    status, reason = _str(payload.get("status")), _str(payload.get("reason"))
    snapshot = _str(payload.get("snapshot_time"))
    if status == _STATUS_STOPPED:
        return _stopped_note(payload, reason)
    if status == _STATUS_FAILED:
        try:
            detail = FAILURE_MESSAGES[FailureReason(reason)]
        except ValueError:
            detail = ""
        return f"The session failed. {detail}".strip()
    if reason == "recovered":
        source = f" from the snapshot of {snapshot}" if snapshot else ""
        return f"The session was recovered{source}; work after that point was lost."
    return None


def _stopped_note(payload: dict[str, Any], reason: str | None) -> str:
    """The note of a ``stopped`` status: revoked, limit or a plain stop, each with what happens to unpushed work."""
    if reason == _STATUS_REVOKED:
        return "The session was stopped: access to it was revoked."
    until = _str(payload.get("continue_until"))
    if reason == _STATUS_LIMIT:
        tail = f" Work that was not pushed is kept until {until}." if until else ""
        limit_scope = _str(payload.get("limit_scope"))
        if limit_scope == "project":
            headline = "The session was stopped: the project's monthly compute limit was reached."
        elif limit_scope == "member":
            headline = "The session was stopped: your monthly compute limit was reached."
        else:
            headline = "The session was stopped: the monthly compute limit was reached."
        return f"{headline} Send a message to continue once the limit allows (a new UTC month).{tail}"
    notice = (
        f" Work that was not pushed is kept until {until}; send a message to continue."
        if until
        else " Work that was not pushed may be lost."
    )
    return f"The session stopped.{notice}"


def _quota_warning_note(payload: dict[str, Any]) -> str | None:
    project, scope = _str(payload.get("project")), _str(payload.get("scope"))
    used, limit = payload.get("used_seconds"), payload.get("limit_seconds")
    if not project or scope not in ("project", "member") or not isinstance(used, int | float) or not limit:
        return None
    percent = int(100 * used / limit)
    if scope == "project":
        return f"Compute warning: project {project} has used {percent}% of its monthly compute limit."
    return f"Compute warning: you have used {percent}% of your monthly compute limit in project {project}."


# approval.requested, approval.decided, gateway.decision (source: gateway only)


def _non_gateway(event: ProjectedEvent) -> Frames:
    """A gateway-only kind from another source: a plain agent thought, never an approval card or verdict."""
    return [
        thought_frame(
            "Agent",
            ThoughtAuthorType.Agent,
            event.kind,
            id=f"{_AGENT_PREFIX}{event.kind}:{event.seq}",
            in_progress=False,
        )
    ]


def _approval_card(approval_id: str, kind: str, scope: dict[str, Any], ctx: PageContext) -> StreamedGenerationResult:
    metadata: dict[str, Any] = {"kind": "codeminion_approval", "approval_id": approval_id, "approval_kind": kind}
    setting_id = integration_id(scope)
    name = ctx.integration_names.get(setting_id) if setting_id is not None else None
    if name:
        metadata["integration_name"] = name
    preview = ctx.previews.get(approval_id)
    if preview is not None:
        metadata["request"] = preview
    frame = approval_thought(
        ToolCallPendingEvent(pending_tool_call_id=approval_id, tool_name=kind, tool_args=scope), metadata=metadata
    )
    frame.last = False
    return frame


def _approval_requested(event: ProjectedEvent, ctx: PageContext) -> Frames:
    if event.source != _GATEWAY_SOURCE:
        return _non_gateway(event)
    payload = event.payload if isinstance(event.payload, dict) else {}
    scope = payload.get("scope")
    approval_id = _str(payload.get("approval_id")) or f"approval:{event.seq}"
    return [_approval_card(approval_id, _str(payload.get("kind")), scope if isinstance(scope, dict) else {}, ctx)]


def _approval_decided(event: ProjectedEvent, ctx: PageContext) -> Frames:
    if event.source != _GATEWAY_SOURCE:
        return _non_gateway(event)
    payload = event.payload if isinstance(event.payload, dict) else {}
    approval_id = _str(payload.get("approval_id"))
    decision = _str(payload.get("decision"))
    outcome = _APPROVAL_OUTCOMES.get(decision)
    row = ctx.approvals.get(approval_id)
    if outcome is None or row is None:
        return [
            thought_frame(
                _SYSTEM_AUTHOR,
                ThoughtAuthorType.System,
                f"Approval {decision}",
                id=approval_id,
                in_progress=False,
            )
        ]
    card = _approval_card(approval_id, row[0], row[1], ctx)
    frame = approval_decided(card.thought.model_dump(), outcome)  # type: ignore[arg-type]
    if outcome == "allow":
        frame.thought.message = "Allowed"
    return [frame]


def _code_text(value: Any) -> str:
    return _str(value).replace("`", "'")


def _gateway_decision(event: ProjectedEvent, ctx: PageContext) -> Frames:
    if event.source != _GATEWAY_SOURCE:
        return _non_gateway(event)
    payload = event.payload if isinstance(event.payload, dict) else {}
    allowed = payload.get("decision") == "allow"
    text = f"{_code_text(payload.get('method'))} {_code_text(payload.get('url'))}"
    reason = _code_text(payload.get("reason"))
    if reason:
        text = f"{text} — {reason}"
    metadata: dict[str, Any] = {"kind": "gateway_verified"}
    request = payload.get("request")
    if ctx.with_previews and isinstance(request, dict):
        metadata["request"] = request
    return [
        thought_frame(
            "Gateway ✓" if allowed else "Gateway ✗",
            ThoughtAuthorType.Tool,
            f"`{text}`",
            id=f"gw:{event.seq}",
            in_progress=False,
            metadata=metadata,
        )
    ]


def _llm_refused(event: ProjectedEvent, ctx: PageContext) -> Frames:  # noqa: ARG001  # shared handler signature
    if event.source != _GATEWAY_SOURCE:
        return _non_gateway(event)
    payload = event.payload if isinstance(event.payload, dict) else {}
    if _is_budget_refusal(event):
        return [_budget_error_frame(payload)]
    return [
        thought_frame(
            _SYSTEM_AUTHOR,
            ThoughtAuthorType.System,
            _LLM_REFUSED_MESSAGE,
            id=f"llm:{event.seq}",
            in_progress=False,
            error=True,
        )
    ]


def _budget_error_frame(payload: dict[str, Any]) -> StreamedGenerationResult:
    """The assistant's budget failure for a gateway budget refusal.

    The first line comes from the assistant's message map. When the payload's ``budget_line`` passes
    ``is_budget_line`` (LiteLLM's own text, an allowed shape, bounded), ``budget_message`` is that line and the chunk
    is the assistant's two-line text, or the first line alone under ``HIDE_AGENT_STREAMING_EXCEPTIONS`` (read when
    the page is projected). Otherwise ``budget_message`` is the config message and the chunk the first line."""
    code = ErrorCode.LITE_LLM_BUDGET_EXCEEDED_ERROR
    first = lite_llm_error_payload(code, {})["message"]
    line = payload.get("budget_line")
    if is_budget_line(line):
        budget_details = {BUDGET_MESSAGE_KEY: line}
        chunk = first if config.HIDE_AGENT_STREAMING_EXCEPTIONS else budget_error_text(first, budget_details)
    else:
        budget_details = {BUDGET_MESSAGE_KEY: config.LITELLM_MSG_BUDGET_EXCEEDED}
        chunk = first
    details = {**lite_llm_error_payload(code, budget_details), "error_code": code.value}
    return failed_frame(chunk, code.value, details)


# background.task.*, background.turn.*, agent.start (host kinds, display only)


def _background_task_started(event: ProjectedEvent, ctx: PageContext) -> Frames | None:
    return _bg_task_started_impl(event, ctx, _bg_tool_tag)


def _background_task_event(event: ProjectedEvent, ctx: PageContext) -> Frames | None:
    return _bg_task_event_impl(event, ctx, _bg_tool_tag)


def _background_task_ended(event: ProjectedEvent, ctx: PageContext) -> Frames | None:
    return _bg_task_ended_impl(event, ctx, _bg_tool_tag)


def _background_turn_started(event: ProjectedEvent, _ctx: PageContext) -> Frames | None:
    return _bg_turn_started_impl(event)


def _background_turn_ended(event: ProjectedEvent, ctx: PageContext) -> Frames:
    return _turn_end(event, ctx, note=False)


_AGENT_START_TEXT = {"started": "Starting the agent", "ready": "The agent is ready"}


def _agent_start(event: ProjectedEvent, ctx: PageContext) -> Frames | None:
    """The agent coming up, one step per start (``agent:start:<turn>``): ``started`` opens it, ``ready`` closes it,
    ``failed`` closes it with an error and the host's reason (redacted). Display only: the session's state comes from
    ``session.phase``. Any other state: no frame."""
    payload = event.payload if isinstance(event.payload, dict) else {}
    state = payload.get("state")
    if state == "failed":
        reason = payload.get("error")
        message = f"The agent did not start: {redact_text(reason)}" if isinstance(reason, str) and reason else ""
        message = message or "The agent did not start"
    elif state in _AGENT_START_TEXT:
        message = _AGENT_START_TEXT[state]
    else:
        return None
    return [
        thought_frame(
            _SYSTEM_AUTHOR,
            ThoughtAuthorType.System,
            message,
            id=f"{_AGENT_PREFIX}start:{ctx.turn}",
            in_progress=state == "started",
            error=state == "failed",
        )
    ]


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _gateway_summary(event: ProjectedEvent, ctx: PageContext) -> Frames:  # noqa: ARG001  # shared handler signature
    """What the gateway decided for one tool call and host, as one compact step under that tool call
    (``gw:sum:<seq>``): ``<host>: <n> requests, <a> allowed, <d> denied``."""
    if event.source != _GATEWAY_SOURCE:
        return _non_gateway(event)
    payload = event.payload if isinstance(event.payload, dict) else {}
    host = _code_text(payload.get("host")) or "unknown host"
    requests, allowed, denied = (_count(payload.get(key)) for key in ("requests", "allowed", "denied"))
    noun = "request" if requests == 1 else "requests"
    metadata = {"kind": "gateway_summary", "host": host, "requests": requests, "allowed": allowed, "denied": denied}
    return [
        thought_frame(
            "Gateway",
            ThoughtAuthorType.Tool,
            f"`{host}`: {requests} {noun}, {allowed} allowed, {denied} denied",
            id=f"gw:sum:{event.seq}",
            in_progress=False,
            metadata=metadata,
        )
    ]


_KINDS: dict[str, Callable[[ProjectedEvent, PageContext], Frames | None]] = {
    _AGENT_UPDATE: _agent_update,
    TURN_END: _turn_end,
    _SETUP_PHASE: _setup_phase,
    _SETUP_LOG: _setup_log,
    SETUP_DONE: _setup_done,
    AGENT_QUESTION: _agent_question,
    MESSAGE_REFUSED: _message_refused,
    SESSION_STATUS: _session_status,
    APPROVAL_REQUESTED: _approval_requested,
    _APPROVAL_DECIDED: _approval_decided,
    _GATEWAY_DECISION: _gateway_decision,
    _LLM_REFUSED: _llm_refused,
    QUOTA_WARNING: _quota_warning,
    _GATEWAY_SUMMARY: _gateway_summary,
    BACKGROUND_TASK_STARTED: _background_task_started,
    BACKGROUND_TASK_EVENT: _background_task_event,
    BACKGROUND_TASK_ENDED: _background_task_ended,
    BACKGROUND_TURN_STARTED: _background_turn_started,
    BACKGROUND_TURN_ENDED: _background_turn_ended,
    _AGENT_START: _agent_start,
}
