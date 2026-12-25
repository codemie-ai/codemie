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

"""Background-event lifecycle fencing, semantic deduplication, autonomous-turn rate/count guard, delivery-conflict
fallback, and O(1) maintenance of ``codeminions_background_tasks``."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from codemie.rest_api.models.codeminions import (
    INACTIVE_BACKGROUND_STATES,
    SESSION_EVENT_BACKGROUND_DELIVERY_INDEX_NAME,
    TERMINAL_SESSION_STATES,
    BackgroundTaskStatus,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsSessionEvent,
    EventOrigin,
    SessionState,
    utcnow,
)
from codemie.service.codeminions.event_kinds import (
    AGENT_STATE,
    AGENT_UPDATE,
    BACKGROUND_EVENT_IGNORED,
    BACKGROUND_TASK_ENDED,
    BACKGROUND_TASK_EVENT,
    BACKGROUND_TASK_STARTED,
    BACKGROUND_TURN_ENDED,
    BACKGROUND_TURN_STARTED,
)

_P = CodeMinionsChannelPosition
_E = CodeMinionsSessionEvent
_T = CodeMinionsBackgroundTask
_EVENT_KEY = ["session_id", "origin", "generation", "seq"]
_TASK_KEY = ["session_id", "generation", "task_id"]

BACKGROUND_STOPPING_SUPPRESSED = frozenset({BACKGROUND_TASK_STARTED, BACKGROUND_TASK_EVENT, BACKGROUND_TURN_STARTED})
BACKGROUND_KINDS = frozenset(
    {
        BACKGROUND_TASK_STARTED,
        BACKGROUND_TASK_EVENT,
        BACKGROUND_TASK_ENDED,
        BACKGROUND_TURN_STARTED,
        BACKGROUND_TURN_ENDED,
    }
)
FENCED_KINDS = BACKGROUND_KINDS | frozenset({AGENT_UPDATE})
BG_STATE_AFFECTING_KINDS = frozenset(
    {
        BACKGROUND_TASK_STARTED,
        BACKGROUND_TASK_ENDED,
        BACKGROUND_TURN_STARTED,
        BACKGROUND_TURN_ENDED,
        BACKGROUND_EVENT_IGNORED,
        AGENT_STATE,
    }
)

# Per-session sliding-window burst rate guard on autonomous follow-up turns (protects against runaway loops/DoS
# without breaking legitimate long-running multi-day monitors).
MAX_AUTONOMOUS_TURNS_PER_WINDOW = 60
AUTONOMOUS_TURN_WINDOW_SECONDS = 300

_KNOWN_TASK_STATUSES = frozenset(status.value for status in BackgroundTaskStatus)
_MAX_FIELD_LEN = 128


def _is_postgres(db: Session) -> bool:
    return db.get_bind().dialect.name == "postgresql"


def _insert(db: Session, table: Any) -> Any:
    return (postgresql.insert if _is_postgres(db) else sqlite.insert)(table)


def _bounded_str(value: Any, *, default: str) -> str:
    if isinstance(value, str) and value and len(value) <= _MAX_FIELD_LEN:
        return value
    return default


def _optional_id(value: Any) -> str | None:
    if isinstance(value, str) and value and len(value) <= _MAX_FIELD_LEN:
        return value
    return None


def _non_negative_int(value: Any) -> int:
    return value if type(value) is int and value > 0 else 0


def _ignore_background_row(row: dict[str, Any], reason: str) -> dict[str, Any]:
    payload = row["payload"] if isinstance(row["payload"], dict) else {}
    marker: dict[str, Any] = {"original_kind": row["kind"], "reason": reason}
    for key in ("delivery_id", "task_id", "event_id"):
        value = payload.get(key)
        if isinstance(value, str):
            marker[key] = value
    if reason == "autonomous_turn_rate_limit":
        delivery_ids = _delivery_ids_in_turn_payload(payload)
        if delivery_ids:
            marker["deliveries"] = [{"delivery_id": did} for did in delivery_ids]
    return {**row, "kind": BACKGROUND_EVENT_IGNORED, "source": "gateway", "payload": marker}


def _suppress_reason(kind: str, state: str | None, revoked: bool) -> str | None:
    if kind not in FENCED_KINDS:
        return None
    if revoked:
        return "session_revoked"
    if state in TERMINAL_SESSION_STATES:
        return f"session_{state}"
    if state == SessionState.STOPPING and kind in BACKGROUND_STOPPING_SUPPRESSED:
        return "session_stopping"
    return None


_CANDIDATE_KEY_FIELD: dict[str, str] = {
    BACKGROUND_TURN_STARTED: "delivery_id",
    BACKGROUND_TURN_ENDED: "delivery_id",
    BACKGROUND_TASK_STARTED: "task_id",
    BACKGROUND_TASK_ENDED: "task_id",
    BACKGROUND_TASK_EVENT: "task_id",
}


def _record_candidate_keys(row: dict[str, Any], keys: dict[str, set[str]], event_ids: set[str]) -> None:
    kind = row["kind"]
    field = _CANDIDATE_KEY_FIELD.get(kind)
    payload = row.get("payload")
    if field is None or not isinstance(payload, dict):
        return
    val = payload.get(field)
    if isinstance(val, str):
        keys[kind].add(val)
    if kind == BACKGROUND_TASK_EVENT and isinstance(eid := payload.get("event_id"), str):
        event_ids.add(eid)


def _collect_background_candidates(
    rows: list[dict[str, Any]],
    state: str | None,
    revoked: bool,
) -> tuple[list[dict[str, Any]], dict[str, set[str]], set[str]]:
    """Apply lifecycle fencing and collect candidate dedup keys per background kind."""
    filtered: list[dict[str, Any]] = []
    keys: dict[str, set[str]] = {kind: set() for kind in _CANDIDATE_KEY_FIELD}
    event_ids: set[str] = set()
    for row in rows:
        reason = _suppress_reason(row["kind"], state, revoked)
        if reason is not None:
            filtered.append(_ignore_background_row(row, reason))
            continue
        filtered.append(row)
        _record_candidate_keys(row, keys, event_ids)
    return filtered, keys, event_ids


def _existing_turn_deliveries(
    db: Session, session_id: str, kind: str, delivery_ids: set[str]
) -> dict[str, set[tuple[int, int]]]:
    if not delivery_ids:
        return {}
    delivery_col = _E.payload["delivery_id"].astext
    found: dict[str, set[tuple[int, int]]] = {}
    for gen, seq, did in db.exec(
        select(_E.generation, _E.seq, delivery_col).where(
            _E.session_id == session_id,
            _E.kind == kind,
            delivery_col.in_(list(delivery_ids)),
        )
    ).all():
        if did is not None:
            found.setdefault(did, set()).add((gen, seq))
    return found


def _existing_gen_tasks(
    db: Session, session_id: str, generation: int, kind: str, task_ids: set[str]
) -> dict[str, set[int]]:
    if not task_ids:
        return {}
    task_col = _E.payload["task_id"].astext
    found: dict[str, set[int]] = {}
    for seq, tid in db.exec(
        select(_E.seq, task_col).where(
            _E.session_id == session_id,
            _E.origin == EventOrigin.HOST,
            _E.generation == generation,
            _E.kind == kind,
            task_col.in_(list(task_ids)),
        )
    ).all():
        if tid is not None:
            found.setdefault(tid, set()).add(seq)
    return found


def _existing_gen_task_events(
    db: Session, session_id: str, generation: int, event_ids: set[str]
) -> dict[tuple[str, str], set[int]]:
    """Lookup existing ``background.task.event`` rows by ``event_id`` using the partial index
    ``ix_codeminions_events_background_task_event`` (O(log N) in SQL instead of scanning full generation)."""
    if not event_ids:
        return {}
    task_col = _E.payload["task_id"].astext
    event_col = _E.payload["event_id"].astext
    found: dict[tuple[str, str], set[int]] = {}
    for seq, tid, eid in db.exec(
        select(_E.seq, task_col, event_col).where(
            _E.session_id == session_id,
            _E.origin == EventOrigin.HOST,
            _E.generation == generation,
            _E.kind == BACKGROUND_TASK_EVENT,
            event_col.in_(list(event_ids)),
        )
    ).all():
        if tid is not None and eid is not None:
            found.setdefault((tid, eid), set()).add(seq)
    return found


def _autonomous_turn_recent_count(db: Session, session_id: str, now: datetime) -> int:
    """Count of ``background.turn.started`` rows for ``session_id`` within the sliding burst window."""
    window_start = now - timedelta(seconds=AUTONOMOUS_TURN_WINDOW_SECONDS)
    recent = (
        db.exec(
            select(func.count()).where(
                _E.session_id == session_id,
                _E.kind == BACKGROUND_TURN_STARTED,
                _E.stored_at >= window_start,
            )
        ).scalar()
        or 0
    )
    return int(recent)


def _is_duplicate(key: Any, self_marker: Any, existing_for_kind: dict[Any, set[Any]], seen_for_kind: set[Any]) -> bool:
    return bool(existing_for_kind.get(key, set()) - {self_marker}) or key in seen_for_kind


def _dedup_turn_delivery(
    kind: str,
    payload: dict[str, Any],
    marker: tuple[int, int],
    existing: dict[str, dict[Any, set[Any]]],
    seen: dict[str, set[Any]],
) -> str | None:
    did = payload.get("delivery_id")
    if not isinstance(did, str):
        return None
    if _is_duplicate(did, marker, existing[kind], seen[kind]):
        return "duplicate_delivery_id"
    if kind == BACKGROUND_TURN_ENDED and not (
        existing[BACKGROUND_TURN_STARTED].get(did) or did in seen[BACKGROUND_TURN_STARTED]
    ):
        return "unmatched_turn_end"
    return None


def _dedup_task_lifecycle(
    payload: dict[str, Any],
    seq: int,
    existing_for_kind: dict[Any, set[Any]],
    seen_for_kind: set[Any],
) -> str | None:
    tid = payload.get("task_id")
    if not isinstance(tid, str):
        return None
    if _is_duplicate(tid, seq, existing_for_kind, seen_for_kind):
        return "duplicate_task_id"
    seen_for_kind.add(tid)
    return None


def _dedup_task_event(
    payload: dict[str, Any],
    seq: int,
    existing_for_kind: dict[Any, set[Any]],
    seen_for_kind: set[Any],
) -> str | None:
    tid, eid = payload.get("task_id"), payload.get("event_id")
    if not (isinstance(tid, str) and isinstance(eid, str)):
        return None
    key = (tid, eid)
    if _is_duplicate(key, seq, existing_for_kind, seen_for_kind):
        return "duplicate_task_event"
    seen_for_kind.add(key)
    return None


def _check_turn_budget(
    payload: dict[str, Any],
    marker: tuple[int, int],
    existing_started: dict[Any, set[Any]],
    budget: list[int],
) -> str | None:
    """Enforce sliding-window burst rate cap on newly admitted ``background.turn.started`` rows."""
    did = payload.get("delivery_id")
    if isinstance(did, str) and marker in existing_started.get(did, set()):
        return None  # idempotent re-send of an already-stored row
    if budget[0] >= MAX_AUTONOMOUS_TURNS_PER_WINDOW:
        return "autonomous_turn_rate_limit"
    budget[0] += 1
    return None


def _dedup_reason_for_row(
    row: dict[str, Any],
    generation: int,
    existing: dict[str, dict[Any, set[Any]]],
    seen: dict[str, set[Any]],
    budget: list[int],
) -> str | None:
    kind = row["kind"]
    payload = row["payload"] if isinstance(row["payload"], dict) else {}
    seq = row["seq"]
    if kind in (BACKGROUND_TURN_STARTED, BACKGROUND_TURN_ENDED):
        reason = _dedup_turn_delivery(kind, payload, (generation, seq), existing, seen)
        if reason is not None:
            return reason
        if kind == BACKGROUND_TURN_STARTED:
            limit_reason = _check_turn_budget(payload, (generation, seq), existing[BACKGROUND_TURN_STARTED], budget)
            if limit_reason is not None:
                return limit_reason
        did = payload.get("delivery_id")
        if isinstance(did, str):
            seen[kind].add(did)
        return None
    if kind in (BACKGROUND_TASK_STARTED, BACKGROUND_TASK_ENDED):
        return _dedup_task_lifecycle(payload, seq, existing[kind], seen[kind])
    if kind == BACKGROUND_TASK_EVENT:
        return _dedup_task_event(payload, seq, existing[kind], seen[kind])
    return None


def filter_background_rows(
    db: Session,
    session_id: str,
    generation: int,
    rows: list[dict[str, Any]],
    state: str | None,
    revoked: bool,
) -> list[dict[str, Any]]:
    """Apply lifecycle fencing, autonomous-turn rate/count caps, and background-event deduplication, rewriting
    suppressed/duplicate rows to ``BACKGROUND_EVENT_IGNORED`` while preserving contiguous ``(generation, seq)``."""
    filtered, keys, event_ids = _collect_background_candidates(rows, state, revoked)
    started_ids_to_check = keys[BACKGROUND_TURN_STARTED] | keys[BACKGROUND_TURN_ENDED]
    existing: dict[str, dict[Any, set[Any]]] = {
        BACKGROUND_TURN_STARTED: _existing_turn_deliveries(
            db, session_id, BACKGROUND_TURN_STARTED, started_ids_to_check
        ),
        BACKGROUND_TURN_ENDED: _existing_turn_deliveries(
            db, session_id, BACKGROUND_TURN_ENDED, keys[BACKGROUND_TURN_ENDED]
        ),
        BACKGROUND_TASK_STARTED: _existing_gen_tasks(
            db, session_id, generation, BACKGROUND_TASK_STARTED, keys[BACKGROUND_TASK_STARTED]
        ),
        BACKGROUND_TASK_ENDED: _existing_gen_tasks(
            db, session_id, generation, BACKGROUND_TASK_ENDED, keys[BACKGROUND_TASK_ENDED]
        ),
        BACKGROUND_TASK_EVENT: _existing_gen_task_events(db, session_id, generation, event_ids),
    }
    budget = [_autonomous_turn_recent_count(db, session_id, utcnow())] if keys[BACKGROUND_TURN_STARTED] else [0]
    seen: dict[str, set[Any]] = {kind: set() for kind in existing}
    result: list[dict[str, Any]] = []
    for row in filtered:
        dup_reason = _dedup_reason_for_row(row, generation, existing, seen, budget)
        result.append(_ignore_background_row(row, dup_reason) if dup_reason is not None else row)
    return result


def is_background_delivery_conflict(db: Session, exc: IntegrityError) -> bool:
    orig = exc.orig
    constraint = getattr(getattr(orig, "diag", None), "constraint_name", None)
    if constraint == SESSION_EVENT_BACKGROUND_DELIVERY_INDEX_NAME:
        return True
    message = str(orig)
    if SESSION_EVENT_BACKGROUND_DELIVERY_INDEX_NAME in message:
        return True
    return not _is_postgres(db) and "UNIQUE constraint failed" in message


def insert_rows_with_delivery_fallback(db: Session, table: Any, rows: list[dict[str, Any]]) -> list[Any]:
    inserted: list[Any] = []
    for row in rows:
        stmt = (
            _insert(db, table)
            .values(row)
            .on_conflict_do_nothing(index_elements=_EVENT_KEY)
            .returning(table.c.ordinal, table.c.kind, table.c.turn_id)
        )
        try:
            with db.begin_nested():
                inserted.extend(db.exec(stmt).all())
        except IntegrityError as exc:
            if row["kind"] != BACKGROUND_TURN_STARTED or not is_background_delivery_conflict(db, exc):
                raise
            ignored = _ignore_background_row(row, "duplicate_delivery_id")
            fallback_stmt = (
                _insert(db, table)
                .values(ignored)
                .on_conflict_do_nothing(index_elements=_EVENT_KEY)
                .returning(table.c.ordinal, table.c.kind, table.c.turn_id)
            )
            inserted.extend(db.exec(fallback_stmt).all())
    return inserted


def _delivery_ids_in_turn_payload(payload: dict[str, Any]) -> list[str]:
    found: list[str] = []
    did = _optional_id(payload.get("delivery_id"))
    if did is not None:
        found.append(did)
    deliveries = payload.get("deliveries")
    if isinstance(deliveries, list):
        for item in deliveries:
            if isinstance(item, dict):
                item_did = _optional_id(item.get("delivery_id"))
                if item_did is not None and item_did not in found:
                    found.append(item_did)
    return found


def _upsert_task_started(db: Session, session_id: str, generation: int, payload: dict[str, Any], now: datetime) -> None:
    task_id = _optional_id(payload.get("task_id"))
    if task_id is None:
        return
    task_kind = _bounded_str(payload.get("task_kind"), default="unknown")
    stmt = (
        _insert(db, _T.__table__)
        .values(
            session_id=session_id,
            generation=generation,
            task_id=task_id,
            task_kind=task_kind,
            status=BackgroundTaskStatus.RUNNING,
            pending_delivery_id=None,
            started_at=now,
            ended_at=None,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=_TASK_KEY)
    )
    db.exec(stmt)


def _upsert_task_ended(db: Session, session_id: str, generation: int, payload: dict[str, Any], now: datetime) -> None:
    task_id = _optional_id(payload.get("task_id"))
    if task_id is None:
        return
    raw_outcome = payload.get("outcome")
    status = raw_outcome if raw_outcome in _KNOWN_TASK_STATUSES else BackgroundTaskStatus.UNKNOWN.value
    delivery_id = _optional_id(payload.get("delivery_id"))
    task_kind = _bounded_str(payload.get("task_kind"), default="unknown")
    stmt = (
        _insert(db, _T.__table__)
        .values(
            session_id=session_id,
            generation=generation,
            task_id=task_id,
            task_kind=task_kind,
            status=status,
            pending_delivery_id=delivery_id,
            started_at=now,
            ended_at=now,
            updated_at=now,
        )
        .on_conflict_do_update(
            index_elements=_TASK_KEY,
            set_={
                "status": status,
                "pending_delivery_id": delivery_id,
                "ended_at": now,
                "updated_at": now,
            },
        )
    )
    db.exec(stmt)


def _clear_pending_deliveries(
    db: Session, session_id: str, generation: int, delivery_ids: list[str], now: datetime
) -> None:
    if not delivery_ids:
        return
    db.exec(
        update(_T)
        .where(
            _T.session_id == session_id,
            _T.generation == generation,
            _T.pending_delivery_id.in_(delivery_ids),
        )
        .values(pending_delivery_id=None, updated_at=now)
        .execution_options(synchronize_session=False)
    )


def _apply_agent_state(db: Session, session_id: str, generation: int, payload: dict[str, Any], now: datetime) -> None:
    active_overflow = _non_negative_int(payload.get("active_background_tasks_overflow"))
    pending_overflow = _non_negative_int(payload.get("pending_deliveries_overflow"))
    raw_pending = payload.get("pending_delivery_ids")
    has_snapshot_pending = isinstance(raw_pending, list) and any(isinstance(i, str) and i for i in raw_pending)
    has_bounded_hold = bool(active_overflow or pending_overflow or has_snapshot_pending)
    overflow_val = func.coalesce(_P.background_overflow_at, now) if has_bounded_hold else None
    db.exec(
        update(_P)
        .where(_P.session_id == session_id, _P.generation == generation)
        .values(background_overflow_at=overflow_val)
        .execution_options(synchronize_session=False)
    )
    reported_active = payload.get("active_background_task_ids")
    if active_overflow == 0 and isinstance(reported_active, list):
        active_set = [item for item in reported_active if isinstance(item, str) and item]
        conditions = [
            _T.session_id == session_id,
            _T.generation == generation,
            _T.status == BackgroundTaskStatus.RUNNING,
        ]
        if active_set:
            conditions.append(_T.task_id.not_in(active_set))
        db.exec(
            update(_T)
            .where(*conditions)
            .values(status=BackgroundTaskStatus.UNKNOWN, ended_at=now, updated_at=now)
            .execution_options(synchronize_session=False)
        )


def clear_active_background_tasks(db: Session, session_id: str, *, clear_overflow: bool = True) -> None:
    """Close running tasks as ``stopped``, clear ``pending_delivery_id`` on already-finished tasks without
    overwriting their terminal status, and optionally clear ``background_overflow_at``.

    Caller MUST hold/update ``codeminions_sessions`` before calling so the global lock order
    ``sessions -> channel_positions -> background_tasks -> event_counters`` is preserved.
    """
    now = utcnow()
    if clear_overflow:
        db.exec(
            update(_P)
            .where(_P.session_id == session_id)
            .values(background_overflow_at=None)
            .execution_options(synchronize_session=False)
        )
    db.exec(
        update(_T)
        .where(_T.session_id == session_id, _T.status == BackgroundTaskStatus.RUNNING)
        .values(
            status=BackgroundTaskStatus.STOPPED,
            pending_delivery_id=None,
            ended_at=func.coalesce(_T.ended_at, now),
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    db.exec(
        update(_T)
        .where(
            _T.session_id == session_id,
            _T.status != BackgroundTaskStatus.RUNNING,
            _T.pending_delivery_id.is_not(None),
        )
        .values(pending_delivery_id=None, updated_at=now)
        .execution_options(synchronize_session=False)
    )


def _clears_pending_deliveries(kind: str, payload: dict[str, Any]) -> bool:
    return kind in (BACKGROUND_TURN_STARTED, BACKGROUND_TURN_ENDED) or (
        kind == BACKGROUND_EVENT_IGNORED and payload.get("reason") == "autonomous_turn_rate_limit"
    )


def apply_background_task_events(
    db: Session,
    session_id: str,
    generation: int,
    rows: list[dict[str, Any]],
    inserted_ordinals: set[int],
    retired: tuple[int, int] | None,
    *,
    state: str | None = None,
    revoked: bool = False,
) -> None:
    """Maintain ``codeminions_background_tasks`` and ``background_overflow_at`` in O(1) per inserted event."""
    if revoked or state in INACTIVE_BACKGROUND_STATES:
        clear_active_background_tasks(db, session_id)
        return
    now = utcnow()
    for row in rows:
        if row["ordinal"] not in inserted_ordinals:
            continue
        if retired is not None and (generation, row["seq"]) <= retired:
            continue
        kind = row["kind"]
        payload = row["payload"] if isinstance(row["payload"], dict) else {}
        if kind == BACKGROUND_TASK_STARTED:
            _upsert_task_started(db, session_id, generation, payload, now)
        elif kind == BACKGROUND_TASK_ENDED:
            _upsert_task_ended(db, session_id, generation, payload, now)
        elif _clears_pending_deliveries(kind, payload):
            _clear_pending_deliveries(db, session_id, generation, _delivery_ids_in_turn_payload(payload), now)
        elif kind == AGENT_STATE:
            _apply_agent_state(db, session_id, generation, payload, now)
