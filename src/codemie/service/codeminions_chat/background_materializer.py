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

"""Post-window ``background.task.ended`` and terminal/historical-closure reconciliation for history materialization."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Protocol

from codemie.rest_api.models.codeminions import INACTIVE_BACKGROUND_STATES, SessionState
from codemie.service.codeminions.event_kinds import BACKGROUND_TASK_STARTED, SESSION_STATUS
from codemie.service.codeminions_chat.chat_projection import PageContext, is_closing_status, project
from codemie.service.codeminions_chat.frame_fold import (
    BG_MESSAGE_MAX_BYTES,
    apply_background_update,
    close_background_thought_as_stopped,
    is_running_background,
)
from codemie.service.codeminions_chat.user_sessions import UserEvent, user_event

_INACTIVE_STATE_VALUES = frozenset(state.value for state in INACTIVE_BACKGROUND_STATES)
_PLATFORM_SOURCE = "platform"
_PROGRESS_PAGE_SIZE = 100
_PROGRESS_MAX_PAGES = 10


class _FoldLike(Protocol):
    thoughts: list[dict[str, Any]]


class _SpanLike(Protocol):
    start: int | None


class _SourcesLike(Protocol):
    events: Any


def _running_bg_task_id(thought: dict[str, Any]) -> str | None:
    if not is_running_background(thought):
        return None
    task_id = thought["metadata"]["background_task"].get("task_id")
    return task_id if isinstance(task_id, str) and task_id else None


def _running_thoughts_by_task_id(folds: Mapping[tuple[str, int], _FoldLike]) -> dict[str, list[dict[str, Any]]]:
    by_task_id: dict[str, list[dict[str, Any]]] = {}
    for fold in folds.values():
        for thought in fold.thoughts:
            task_id = _running_bg_task_id(thought)
            if task_id is not None:
                by_task_id.setdefault(task_id, []).append(thought)
    return by_task_id


def open_background_task_ids(folds: Mapping[tuple[str, int], _FoldLike]) -> list[str]:
    """Task ids of background task thoughts still in ``state == 'running'`` across ``folds``."""
    return list(_running_thoughts_by_task_id(folds))


def _task_generations(events: Sequence[UserEvent]) -> dict[str, int]:
    """Map ``task_id -> generation`` for ``background.task.started`` events in ``events``."""
    gens: dict[str, int] = {}
    for ev in events:
        if ev.kind != BACKGROUND_TASK_STARTED or ev.generation is None:
            continue
        tid = ev.payload.get("task_id") if isinstance(ev.payload, dict) else None
        if isinstance(tid, str) and tid:
            gens[tid] = ev.generation
    return gens


def _project_ended_thought(ev: UserEvent, ctx: PageContext) -> tuple[str, dict[str, Any]] | None:
    frames = project(ev, ctx)
    if not frames or frames[0].thought is None:
        return None
    dumped = frames[0].thought.model_dump()
    bg_meta = (dumped.get("metadata") or {}).get("background_task")
    task_id = bg_meta.get("task_id") if isinstance(bg_meta, dict) else None
    if not isinstance(task_id, str):
        return None
    return task_id, dumped


def apply_background_ended(
    folds: Mapping[tuple[str, int], _FoldLike],
    ended_events: Sequence[UserEvent],
    task_gens: Mapping[str, int] | None = None,
) -> None:
    """Apply projected post-window ``background.task.ended`` frames onto matching open background thoughts using
    the shared ``frame_fold.apply_background_update`` reducer."""
    by_task_id = _running_thoughts_by_task_id(folds)
    if not by_task_id:
        return
    ctx = PageContext()
    gens = task_gens or {}
    for ev in ended_events:
        projected = _project_ended_thought(ev, ctx)
        if projected is None:
            continue
        task_id, dumped = projected
        targets = by_task_id.get(task_id)
        if not targets:
            continue
        expected_gen = gens.get(task_id)
        if expected_gen is not None and ev.generation is not None and ev.generation != expected_gen:
            continue
        for target in targets:
            apply_background_update(target, dumped)


def _session_state_value(session: Any) -> str:
    state = getattr(session, "state", None)
    return state.value if isinstance(state, SessionState) else str(state or "")


def _is_platform_closing_status(source: Any, payload: Any) -> bool:
    return source == _PLATFORM_SOURCE and isinstance(payload, dict) and is_closing_status(payload)


def _terminal_status_ordinals(sources: _SourcesLike, session: Any, events: Sequence[UserEvent]) -> list[int]:
    """Ordinals of platform-authored closing ``session.status`` events in ``events`` plus the session's latest
    platform closing status (queried whenever open tasks remain, even if the session was later continued)."""
    ordinals = [
        ev.seq for ev in events if ev.kind == SESSION_STATUS and _is_platform_closing_status(ev.source, ev.payload)
    ]
    latest_lookup = getattr(sources.events, "latest_of_kinds", None)
    if callable(latest_lookup):
        latest = latest_lookup([session.id], (SESSION_STATUS,)).get(session.id)
        if (
            latest is not None
            and _is_platform_closing_status(getattr(latest, "source", None), latest.payload)
            and latest.ordinal not in ordinals
        ):
            ordinals.append(latest.ordinal)
    return sorted(ordinals)


def _event_summary_bytes(row: Any) -> int:
    payload = row.payload if isinstance(getattr(row, "payload", None), dict) else {}
    summary = payload.get("summary")
    return len(summary.encode("utf-8")) + 1 if isinstance(summary, str) and summary else 0


def _query_progress_page(
    events_lookup: Any,
    session_id: str,
    upto: int,
    task_ids: list[str],
    *,
    bound: int | None,
    before_ordinal: int | None = None,
) -> tuple[list[Any], bool]:
    try:
        rows = list(
            events_lookup(
                session_id,
                upto,
                task_ids,
                max_ordinal=bound,
                before_ordinal=before_ordinal,
                per_task_limit=_PROGRESS_PAGE_SIZE,
            )
        )
        return rows, True
    except TypeError:
        return list(events_lookup(session_id, upto, task_ids, max_ordinal=bound)), False


def _backfill_task_progress(
    events_lookup: Any,
    session_id: str,
    upto: int,
    task_id: str,
    initial_rows: list[Any],
    *,
    bound: int | None,
) -> list[Any]:
    collected = list(initial_rows)
    total_bytes = sum(_event_summary_bytes(row) for row in collected)
    for _ in range(_PROGRESS_MAX_PAGES - 1):
        if total_bytes >= BG_MESSAGE_MAX_BYTES:
            break
        before_ordinal = min(row.ordinal for row in collected)
        older, _ = _query_progress_page(
            events_lookup, session_id, upto, [task_id], bound=bound, before_ordinal=before_ordinal
        )
        if not older:
            break
        collected = older + collected
        total_bytes += sum(_event_summary_bytes(row) for row in older)
        if len(older) < _PROGRESS_PAGE_SIZE:
            break
    return collected


def _fetch_post_window_progress(
    sources: _SourcesLike,
    session_id: str,
    upto: int,
    open_ids: list[str],
    bound: int | None,
) -> list[Any]:
    events_lookup = getattr(sources.events, "background_task_events_after", None)
    if not callable(events_lookup):
        return []
    first_page, supports_paging = _query_progress_page(events_lookup, session_id, upto, open_ids, bound=bound)
    if not supports_paging or len(first_page) < _PROGRESS_PAGE_SIZE:
        return first_page
    by_task: dict[str, list[Any]] = {}
    for row in first_page:
        tid = row.payload.get("task_id") if isinstance(row.payload, dict) else None
        if isinstance(tid, str):
            by_task.setdefault(tid, []).append(row)
    merged: list[Any] = []
    for tid, task_rows in by_task.items():
        if len(task_rows) >= _PROGRESS_PAGE_SIZE:
            merged.extend(_backfill_task_progress(events_lookup, session_id, upto, tid, task_rows, bound=bound))
        else:
            merged.extend(task_rows)
    merged.sort(key=lambda row: row.ordinal)
    return merged


def _fetch_post_window_ended(
    sources: _SourcesLike,
    session_id: str,
    upto: int,
    open_ids: list[str],
    bound: int | None,
) -> list[Any]:
    ended_lookup = getattr(sources.events, "background_task_ended_after", None)
    if not callable(ended_lookup):
        return []
    return list(ended_lookup(session_id, upto, open_ids, max_ordinal=bound))


def _apply_post_window_ended(
    sources: _SourcesLike,
    session_id: str,
    folds: Mapping[tuple[str, int], _FoldLike],
    open_ids: list[str],
    task_gens: Mapping[str, int],
    window: tuple[int | None, int | None],
) -> None:
    upto, bound = window
    if upto is None or (bound is not None and upto >= bound):
        return
    progress_rows = _fetch_post_window_progress(sources, session_id, upto, open_ids, bound)
    if progress_rows:
        apply_background_ended(folds, [user_event(row) for row in progress_rows], task_gens)
    rows = _fetch_post_window_ended(sources, session_id, upto, open_ids, bound)
    if rows:
        apply_background_ended(folds, [user_event(row) for row in rows], task_gens)


def _max_event_generation(events: Sequence[UserEvent]) -> int:
    return max((ev.generation for ev in events if ev.generation is not None and ev.generation > 0), default=0)


def _span_start(span_by_key: Mapping[int, _SpanLike], span_key: int) -> int:
    span = span_by_key.get(span_key)
    return span.start if span is not None and span.start is not None else span_key


def _close_stale_fold_thoughts(
    fold: _FoldLike,
    task_gens: Mapping[str, int],
    max_gen: int,
    *,
    close_if_inactive: bool,
    has_later_terminal: bool,
) -> None:
    for thought in fold.thoughts:
        if not is_running_background(thought):
            continue
        task_id = thought["metadata"]["background_task"].get("task_id")
        t_gen = task_gens.get(task_id) if isinstance(task_id, str) else None
        gen_advanced = t_gen is not None and max_gen > t_gen
        if has_later_terminal or gen_advanced or close_if_inactive:
            close_background_thought_as_stopped(thought)


def close_post_window_background_tasks(  # noqa: PLR0913
    sources: _SourcesLike,
    session: Any,
    folds: Mapping[tuple[str, int], _FoldLike],
    span_by_key: Mapping[int, _SpanLike],
    events: Sequence[UserEvent],
    upto: int | None,
    *,
    bound: int | None = None,
    current_generation: int | None = None,
) -> None:
    """Close open background thoughts using one bounded post-window ``background.task.ended`` query (capped at
    ``bound``), then close any still-open thoughts predating a platform terminal ``session.status`` or a generation
    advance (including when scrolling older pages after continuing a stopped session)."""
    open_ids = open_background_task_ids(folds)
    if not open_ids:
        return
    task_gens = _task_generations(events)
    _apply_post_window_ended(sources, session.id, folds, open_ids, task_gens, (upto, bound))
    if not open_background_task_ids(folds):
        return
    is_inactive = _session_state_value(session) in _INACTIVE_STATE_VALUES
    terminal_ordinals = _terminal_status_ordinals(sources, session, events)
    max_gen = max(_max_event_generation(events), current_generation or 0)

    for (_, span_key), fold in folds.items():
        span_start = _span_start(span_by_key, span_key)
        has_later_terminal = any(ord_ >= span_start for ord_ in terminal_ordinals)
        past_last_terminal = bool(terminal_ordinals) and span_start > terminal_ordinals[-1]
        _close_stale_fold_thoughts(
            fold,
            task_gens,
            max_gen,
            close_if_inactive=is_inactive and not past_last_terminal,
            has_later_terminal=has_later_terminal,
        )
