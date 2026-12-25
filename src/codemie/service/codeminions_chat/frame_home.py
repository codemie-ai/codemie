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

"""Shared frame-home resolver for ``entry_frames.py`` (history materializer) and ``feed_minion_source.py`` (live feed).

Resolves the originating event ordinal for late-arriving tool updates, nested subagent events
(``ancestor_tool_call_ids`` / ``parentToolUseId`` chains), and background task events (validated ``tool_call_id`` or
fallback ``background.task.started`` ordinal for ``agent:bg:<task_id>``).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from codemie.service.codeminions.event_kinds import (
    AGENT_UPDATE,
    BACKGROUND_TASK_ENDED,
    BACKGROUND_TASK_EVENT,
    BACKGROUND_TASK_STARTED,
)

_BACKGROUND_TASK_KINDS = frozenset({BACKGROUND_TASK_STARTED, BACKGROUND_TASK_EVENT, BACKGROUND_TASK_ENDED})
_BACKGROUND_FOLLOWUP_KINDS = frozenset({BACKGROUND_TASK_EVENT, BACKGROUND_TASK_ENDED})


def _non_empty_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _parent_tool_use_id(update: dict[str, Any]) -> str | None:
    meta = update.get("_meta")
    claude_code = meta.get("claudeCode") if isinstance(meta, dict) else None
    return _non_empty_str(claude_code.get("parentToolUseId")) if isinstance(claude_code, dict) else None


def _agent_update_home_candidates(payload: dict[str, Any]) -> tuple[list[str], str | None]:
    update = payload.get("update")
    if not isinstance(update, dict):
        return [], None
    tool_ids: list[str] = []
    parent = _parent_tool_use_id(update)
    if parent is not None:
        tool_ids.append(parent)
    if update.get("sessionUpdate") == "tool_call_update":
        tool_call_id = _non_empty_str(update.get("toolCallId"))
        if tool_call_id is not None and tool_call_id not in tool_ids:
            tool_ids.append(tool_call_id)
    return tool_ids, None


def _append_bg_tool_id(tool_ids: list[str], value: Any) -> None:
    cid = _non_empty_str(value)
    if cid is not None and ":" not in cid and cid not in tool_ids:
        tool_ids.append(cid)


def _background_task_home_candidates(kind: str, payload: dict[str, Any]) -> tuple[list[str], str | None]:
    tool_ids: list[str] = []
    ancestors = payload.get("ancestor_tool_call_ids")
    if isinstance(ancestors, list):
        for ancestor in reversed(ancestors):
            _append_bg_tool_id(tool_ids, ancestor)
    _append_bg_tool_id(tool_ids, payload.get("parent_tool_call_id"))
    _append_bg_tool_id(tool_ids, payload.get("tool_call_id"))
    bg_task_id = _non_empty_str(payload.get("task_id")) if kind in _BACKGROUND_TASK_KINDS else None
    return tool_ids, bg_task_id


def event_home_candidates(event: Any) -> tuple[list[str], str | None]:
    """Return ``(tool_call_ids_in_priority_order, background_task_id)`` for locating ``event``'s home entry.

    Outermost ancestors come first so nested subagent and background task events stay attached to the entry that
    opened their enclosing tool call chain.
    """
    payload = event.payload if isinstance(getattr(event, "payload", None), dict) else None
    if payload is None:
        return [], None
    kind = getattr(event, "kind", None)
    if kind == AGENT_UPDATE:
        return _agent_update_home_candidates(payload)
    if kind in _BACKGROUND_TASK_KINDS:
        return _background_task_home_candidates(kind, payload)
    return [], None


def _tool_call_parent_map(events: Sequence[Any]) -> dict[str, str]:
    """Map ``toolCallId -> parentToolUseId`` from ``agent.update`` ``tool_call`` events in ``events``."""
    parents: dict[str, str] = {}
    for event in events:
        if getattr(event, "kind", None) != AGENT_UPDATE:
            continue
        payload = event.payload if isinstance(getattr(event, "payload", None), dict) else None
        update = payload.get("update") if payload is not None else None
        if not isinstance(update, dict) or update.get("sessionUpdate") != "tool_call":
            continue
        cid = _non_empty_str(update.get("toolCallId"))
        parent = _parent_tool_use_id(update)
        if cid is not None and parent is not None and cid not in parents:
            parents[cid] = parent
    return parents


def _expand_tool_ancestors(tool_ids: list[str], parent_map: dict[str, str]) -> list[str]:
    """Prepend transitive outer ancestors from ``parent_map`` so outermost enclosing tool calls come first."""
    expanded: list[str] = []
    for cid in tool_ids:
        chain: list[str] = []
        cursor: str | None = cid
        seen: set[str] = set()
        while cursor is not None and cursor not in seen:
            seen.add(cursor)
            chain.append(cursor)
            cursor = parent_map.get(cursor)
        for item in reversed(chain):
            if item not in expanded:
                expanded.append(item)
    return expanded


def _event_generation(event: Any) -> int | None:
    gen = getattr(event, "generation", None)
    return gen if isinstance(gen, int) else None


def _collect_home_requests(
    events: Sequence[Any],
) -> tuple[list[tuple[int, int | None, list[str], str | None]], dict[str, None], dict[str, None]]:
    parent_map = _tool_call_parent_map(events)
    per_event: list[tuple[int, int | None, list[str], str | None]] = []
    wanted_tools: dict[str, None] = {}
    wanted_tasks: dict[str, None] = {}
    for event in events:
        tool_ids, task_id = event_home_candidates(event)
        if not tool_ids and task_id is None:
            continue
        if tool_ids and parent_map:
            tool_ids = _expand_tool_ancestors(tool_ids, parent_map)
        per_event.append((event.seq, _event_generation(event), tool_ids, task_id))
        wanted_tools.update(dict.fromkeys(tool_ids))
        if task_id is not None:
            wanted_tasks[task_id] = None
    return per_event, wanted_tools, wanted_tasks


def _lookup_opened_homes(
    events_repo: Any,
    session_id: str,
    wanted_tools: dict[str, None],
    wanted_tasks: dict[str, None],
) -> tuple[dict[str, int], dict[tuple[int, str], int], dict[str, int]]:
    opened_tools: dict[str, int] = (
        events_repo.tool_call_ordinals(session_id, sorted(wanted_tools)) if wanted_tools else {}
    )
    if not wanted_tasks:
        return opened_tools, {}, {}
    task_ids = sorted(wanted_tasks)
    bg_by_gen_lookup = getattr(events_repo, "background_task_started_ordinals_by_gen", None)
    opened_tasks_by_gen: dict[tuple[int, str], int] = (
        bg_by_gen_lookup(session_id, task_ids) if callable(bg_by_gen_lookup) else {}
    )
    if opened_tasks_by_gen:
        return opened_tools, opened_tasks_by_gen, {}
    bg_lookup = getattr(events_repo, "background_task_started_ordinals", None)
    opened_tasks: dict[str, int] = bg_lookup(session_id, task_ids) if callable(bg_lookup) else {}
    return opened_tools, {}, opened_tasks


def _find_home_ordinal(
    seq: int,
    gen: int | None,
    tool_ids: list[str],
    task_id: str | None,
    opened: tuple[dict[str, int], dict[tuple[int, str], int], dict[str, int]],
) -> int | None:
    opened_tools, opened_tasks_by_gen, opened_tasks = opened
    candidates = [ord_ for cid in tool_ids if (ord_ := opened_tools.get(cid)) is not None and ord_ < seq]
    if task_id is not None:
        bg_ord = (
            opened_tasks_by_gen.get((gen, task_id))
            if gen is not None and opened_tasks_by_gen
            else opened_tasks.get(task_id)
        )
        if bg_ord is not None and bg_ord < seq:
            candidates.append(bg_ord)
    return min(candidates) if candidates else None


def _inherit_task_home(
    seq: int,
    gen: int | None,
    task_id: str | None,
    found_ordinal: int | None,
    task_homes: dict[tuple[int | None, str], int],
) -> int | None:
    if task_id is None:
        return found_ordinal
    key = (gen, task_id)
    inherited = task_homes.get(key)
    if inherited is not None and inherited < seq:
        found_ordinal = inherited if found_ordinal is None else min(found_ordinal, inherited)
    if found_ordinal is not None:
        task_homes[key] = found_ordinal if inherited is None else min(inherited, found_ordinal)
    return found_ordinal


def resolve_event_homes(events_repo: Any, session_id: str, events: Sequence[Any]) -> dict[int, int]:
    """Map each event's ``seq`` (ordinal) to the lower ordinal of its home event (tool call or background task start).

    Issues at most one ``tool_call_ordinals`` query and one ``background_task_started_ordinals`` query per call.
    Propagates a ``background.task.started`` event's resolved home to follow-up events of the same ``(gen, task_id)``
    so start and end always land in the same entry even if ``ancestor_tool_call_ids`` is omitted on end.
    """
    per_event, wanted_tools, wanted_tasks = _collect_home_requests(events)
    if not per_event:
        return {}
    opened = _lookup_opened_homes(events_repo, session_id, wanted_tools, wanted_tasks)
    homes: dict[int, int] = {}
    task_homes: dict[tuple[int | None, str], int] = {}
    for seq, gen, tool_ids, task_id in per_event:
        found_ordinal = _find_home_ordinal(seq, gen, tool_ids, task_id, opened)
        found_ordinal = _inherit_task_home(seq, gen, task_id, found_ordinal, task_homes)
        if found_ordinal is not None:
            homes[seq] = found_ordinal
    return homes
