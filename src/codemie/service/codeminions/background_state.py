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

"""Authoritative reconciliation of a session's background tasks, pending deliveries, and channel background hold."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from codemie.service.codeminions.event_kinds import BACKGROUND_TASK_ENDED, BACKGROUND_TASK_STARTED


@dataclass(frozen=True)
class BackgroundState:
    """Reconciled background task and delivery state for the current host generation."""

    active_task_ids: tuple[str, ...] = ()
    pending_delivery_ids: tuple[str, ...] = ()
    background_turn_delivery_id: str | None = None
    active_background_tasks_overflow: int = 0
    pending_deliveries_overflow: int = 0

    @property
    def active_background_tasks(self) -> int:
        return len(self.active_task_ids) + self.active_background_tasks_overflow

    @property
    def background_hold(self) -> bool:
        return bool(
            self.active_task_ids
            or self.active_background_tasks_overflow > 0
            or self.pending_delivery_ids
            or self.pending_deliveries_overflow > 0
        )


def _non_negative_int(value: Any) -> int:
    return value if type(value) is int and value > 0 else 0


def _str_tuple(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(dict.fromkeys(item for item in value if isinstance(item, str) and item))


def _is_current_event(ev: Any, generation: int, retired: tuple[int, int] | None) -> bool:
    return ev.generation == generation and (retired is None or (ev.generation, ev.seq) > retired)


def _extract_task_id(ev: Any) -> str | None:
    if not isinstance(ev.payload, dict):
        return None
    task_id = ev.payload.get("task_id")
    return task_id if isinstance(task_id, str) and task_id else None


def _collect_active_tasks(
    generation: int,
    task_events: Sequence[Any],
    retired: tuple[int, int] | None,
) -> tuple[dict[str, None], int]:
    current_events = sorted(
        (
            ev
            for ev in task_events
            if ev.kind in (BACKGROUND_TASK_STARTED, BACKGROUND_TASK_ENDED)
            and _is_current_event(ev, generation, retired)
        ),
        key=lambda ev: ev.ordinal,
    )
    active: dict[str, None] = {}
    max_task_ordinal = 0
    for ev in current_events:
        max_task_ordinal = max(max_task_ordinal, ev.ordinal)
        task_id = _extract_task_id(ev)
        if task_id is None:
            continue
        if ev.kind == BACKGROUND_TASK_STARTED:
            active[task_id] = None
        else:
            active.pop(task_id, None)
    return active, max_task_ordinal


def _reconcile_with_snapshot(
    active: dict[str, None],
    max_task_ordinal: int,
    snapshot: Any,
    payload: dict[str, Any],
    active_overflow: int,
) -> dict[str, None]:
    reported_active = payload.get("active_background_task_ids")
    snapshot_ordinal = getattr(snapshot, "ordinal", None)
    if (
        active_overflow != 0
        or not isinstance(snapshot_ordinal, int)
        or snapshot_ordinal <= max_task_ordinal
        or not isinstance(reported_active, list)
    ):
        return active
    reported_set = {item for item in reported_active if isinstance(item, str) and item}
    return {task_id: None for task_id in active if task_id in reported_set}


def background_state_from_table(
    *,
    generation: int | None,
    active_task_ids: Sequence[str] = (),
    pending_delivery_ids: Sequence[str] = (),
    snapshot: Any | None = None,
    retired: tuple[int, int] | None = None,
) -> BackgroundState:
    """Build ``BackgroundState`` from indexed ``codeminions_background_tasks`` rows plus an optional current-gen
    ``agent.state`` snapshot (which supplies ``background_turn_delivery_id``, snapshot-only ``pending_delivery_ids``,
    and overflow counters)."""
    if generation is None:
        return BackgroundState()
    merged_tasks = tuple(dict.fromkeys(active_task_ids))
    merged_pending = list(dict.fromkeys(pending_delivery_ids))
    if snapshot is None or not _is_current_event(snapshot, generation, retired):
        return BackgroundState(active_task_ids=merged_tasks, pending_delivery_ids=tuple(merged_pending))
    payload = snapshot.payload if isinstance(snapshot.payload, dict) else {}
    for did in _str_tuple(payload.get("pending_delivery_ids")):
        if did not in merged_pending:
            merged_pending.append(did)
    turn_delivery = payload.get("background_turn_delivery_id")
    background_turn_delivery_id = turn_delivery if isinstance(turn_delivery, str) and turn_delivery else None
    active_overflow = _non_negative_int(payload.get("active_background_tasks_overflow"))
    pending_overflow = _non_negative_int(payload.get("pending_deliveries_overflow"))
    return BackgroundState(
        active_task_ids=merged_tasks,
        pending_delivery_ids=tuple(merged_pending),
        background_turn_delivery_id=background_turn_delivery_id,
        active_background_tasks_overflow=active_overflow,
        pending_deliveries_overflow=pending_overflow,
    )


def reconcile_background_state(
    *,
    generation: int | None,
    task_events: Sequence[Any],
    snapshot: Any | None = None,
    retired: tuple[int, int] | None = None,
) -> BackgroundState:
    """Reconcile active background tasks and pending deliveries for ``generation``.

    Current-generation ``background.task.{started,ended}`` events are authoritative for active tasks. A current-gen,
    non-retired ``agent.state`` snapshot supplies ``pending_delivery_ids``, ``background_turn_delivery_id``,
    ``active_background_tasks_overflow``, and ``pending_deliveries_overflow``, and reconciles stale open tasks when
    ``snapshot.ordinal > max(background.task.* ordinal)`` ONLY if ``active_background_tasks_overflow == 0``.
    """
    if generation is None:
        return BackgroundState()

    active, max_task_ordinal = _collect_active_tasks(generation, task_events, retired)

    if snapshot is None or not _is_current_event(snapshot, generation, retired):
        return BackgroundState(active_task_ids=tuple(active))

    payload = snapshot.payload if isinstance(snapshot.payload, dict) else {}
    pending_delivery_ids = _str_tuple(payload.get("pending_delivery_ids"))
    turn_delivery = payload.get("background_turn_delivery_id")
    background_turn_delivery_id = turn_delivery if isinstance(turn_delivery, str) and turn_delivery else None
    active_overflow = _non_negative_int(payload.get("active_background_tasks_overflow"))
    pending_overflow = _non_negative_int(payload.get("pending_deliveries_overflow"))
    active = _reconcile_with_snapshot(active, max_task_ordinal, snapshot, payload, active_overflow)

    return BackgroundState(
        active_task_ids=tuple(active),
        pending_delivery_ids=pending_delivery_ids,
        background_turn_delivery_id=background_turn_delivery_id,
        active_background_tasks_overflow=active_overflow,
        pending_deliveries_overflow=pending_overflow,
    )
