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

"""Chat projection and metadata sanitization for ``background.task.*`` and ``background.turn.*`` events."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from codemie.chains.base import StreamedGenerationResult, ThoughtAuthorType
from codemie.core.text_redaction import redact_text
from codemie.service.external_agent.frames import thought_frame
from codemie.service.integration_gateway.audit import bounded_id

if TYPE_CHECKING:
    from codemie.service.codeminions_chat.chat_projection import PageContext, ProjectedEvent

Frames = list[StreamedGenerationResult]

_AGENT_PREFIX = "agent:"
_OVERSIZE_MESSAGE = "Content omitted (exceeded the size limit)."
_LABEL_MAX_BYTES = 1024
_ALLOWED_TASK_STATES = frozenset({"running", "completed", "failed", "stopped", "unknown"})

BG_TASK_AUTHORS = {
    "command": "Background command",
    "subagent": "Background subagent",
    "monitor": "Background monitor",
}
BG_TASK_DEFAULT_AUTHOR = "Background task"
BG_GENERIC_AUTHORS = frozenset({*BG_TASK_AUTHORS.values(), BG_TASK_DEFAULT_AUTHOR})
_BG_TURN_AUTHOR = "Background update"
_BG_OUTCOMES = {
    "completed": ("completed", False, False, "Completed"),
    "failed": ("failed", True, False, "Failed"),
    "stopped": ("stopped", False, True, "Stopped"),
    "unknown": ("unknown", False, False, "Ended (outcome unknown)"),
}


def _str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _is_omitted(value: Any) -> bool:
    return isinstance(value, dict) and value.get("omitted") is True


def _bg_id(value: Any) -> str | None:
    """Bounded safe identifier matching ``^[^:\\s]{1,128}$`` (no colons, no whitespace, <= 128 bytes)."""
    if not isinstance(value, str) or not value or ":" in value or any(ch.isspace() for ch in value):
        return None
    return bounded_id(value)


def _bg_task_kind(value: Any) -> str | None:
    """Open bounded work-kind token (no closed allowlist; unknown kinds fall back cleanly on display)."""
    return _bg_id(value)


def _bg_stop_reason(value: Any) -> str | None:
    """Open bounded stop-reason token (no closed allowlist)."""
    return _bg_id(value)


def _bg_exit_code(value: Any) -> int | None:
    return value if type(value) is int else None


def _truncate_utf8(text: str, max_bytes: int = _LABEL_MAX_BYTES) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    ellipsis = "…".encode("utf-8")
    budget = max_bytes - len(ellipsis)
    cut = raw[:budget].decode("utf-8", errors="ignore")
    return cut + "…"


def _bg_text_field(payload: dict[str, Any], key: str) -> str | None:
    val = payload.get(key)
    if _is_omitted(val):
        return _OVERSIZE_MESSAGE
    if isinstance(val, str) and val:
        return redact_text(val)
    return None


def _validated_tool_parent(
    event: ProjectedEvent,
    payload: dict[str, Any],
    ctx: PageContext,
    tool_tag_fn: Any,
) -> str | None:
    parent_tool_id = tool_tag_fn(payload.get("parent_tool_call_id"))
    if parent_tool_id is None:
        return None
    ordinal = ctx.tool_calls.get(parent_tool_id)
    if ordinal is not None and ordinal < event.seq:
        return f"{_AGENT_PREFIX}{parent_tool_id}"
    return None


def _bg_thought_id(
    event: ProjectedEvent,
    payload: dict[str, Any],
    ctx: PageContext,
    tool_tag_fn: Any,
) -> tuple[str, str, str | None] | None:
    """Return ``(thought_id, task_id, parent_id)``: ``agent:<tool_call_id>`` if validated and opened before
    ``event.seq``, else ``agent:bg:<task_id>`` with validated ``parent_id = agent:<parent_tool_call_id>`` when
    present in ``ctx.tool_calls``."""
    task_id = _bg_id(payload.get("task_id"))
    if task_id is None:
        return None
    tool_call_id = tool_tag_fn(payload.get("tool_call_id"))
    if tool_call_id is not None:
        ordinal = ctx.tool_calls.get(tool_call_id)
        if ordinal is not None and ordinal < event.seq:
            return f"{_AGENT_PREFIX}{tool_call_id}", task_id, None
    parent_id = _validated_tool_parent(event, payload, ctx, tool_tag_fn)
    return f"{_AGENT_PREFIX}bg:{task_id}", task_id, parent_id


def _bg_author(payload: dict[str, Any]) -> str:
    label = _bg_text_field(payload, "label")
    if label:
        return _truncate_utf8(label, _LABEL_MAX_BYTES)
    return BG_TASK_AUTHORS.get(_str(payload.get("task_kind")), BG_TASK_DEFAULT_AUTHOR)


def _sanitize_bg_task_meta(bg_task: Any) -> dict[str, Any] | None:
    if not isinstance(bg_task, dict):
        return None
    task_id = _bg_id(bg_task.get("task_id"))
    kind = _bg_task_kind(bg_task.get("kind"))
    state = bg_task.get("state") if bg_task.get("state") in _ALLOWED_TASK_STATES else None
    if not (task_id and kind and state):
        return None
    clean: dict[str, Any] = {
        "task_id": task_id,
        "kind": kind,
        "state": state,
        "exit_code": _bg_exit_code(bg_task.get("exit_code")),
    }
    summary = bg_task.get("summary")
    if isinstance(summary, str) and summary:
        clean["summary"] = redact_text(summary)
    stop_reason = _bg_stop_reason(bg_task.get("stop_reason"))
    if stop_reason is not None:
        clean["stop_reason"] = stop_reason
    return clean


def _sanitize_delivery_items(raw_deliveries: Any) -> list[dict[str, str]]:
    if not isinstance(raw_deliveries, list):
        return []
    clean_items: list[dict[str, str]] = []
    for item in raw_deliveries:
        if not isinstance(item, dict):
            continue
        d_id = _bg_id(item.get("delivery_id"))
        it_id = _bg_id(item.get("task_id"))
        it_kind = _bg_task_kind(item.get("task_kind"))
        if d_id and it_id and it_kind:
            entry: dict[str, str] = {"delivery_id": d_id, "task_id": it_id, "task_kind": it_kind}
            if it_ev := _bg_id(item.get("event_id")):
                entry["event_id"] = it_ev
            clean_items.append(entry)
    return clean_items


def _sanitize_bg_delivery_meta(bg_delivery: Any) -> dict[str, Any] | None:
    if not isinstance(bg_delivery, dict):
        return None
    delivery_id = _bg_id(bg_delivery.get("delivery_id"))
    if not delivery_id:
        return None
    clean: dict[str, Any] = {"delivery_id": delivery_id}
    if t_id := _bg_id(bg_delivery.get("task_id")):
        clean["task_id"] = t_id
    if kind := _bg_task_kind(bg_delivery.get("kind")):
        clean["kind"] = kind
    if isinstance(bg_delivery.get("continuing"), bool):
        clean["continuing"] = bg_delivery["continuing"]
    if ev_id := _bg_id(bg_delivery.get("event_id")):
        clean["event_id"] = ev_id
    if clean_items := _sanitize_delivery_items(bg_delivery.get("deliveries")):
        clean["deliveries"] = clean_items
    return clean


def allowlisted_metadata(metadata: Any) -> dict[str, Any]:
    """Retain only validated, redacted backend-constructed ``background_task`` and ``background_delivery`` dicts."""
    if not isinstance(metadata, dict):
        return {}
    kept: dict[str, Any] = {}
    if clean_task := _sanitize_bg_task_meta(metadata.get("background_task")):
        kept["background_task"] = clean_task
    if clean_delivery := _sanitize_bg_delivery_meta(metadata.get("background_delivery")):
        kept["background_delivery"] = clean_delivery
    return kept


def background_task_started(event: ProjectedEvent, ctx: PageContext, tool_tag_fn: Any) -> Frames | None:
    payload = event.payload if isinstance(event.payload, dict) else {}
    resolved = _bg_thought_id(event, payload, ctx, tool_tag_fn)
    if resolved is None:
        return None
    thought_id, task_id, parent_id = resolved
    kind = _bg_task_kind(payload.get("task_kind")) or "command"
    metadata: dict[str, Any] = {
        "background_task": {
            "task_id": task_id,
            "kind": kind,
            "state": "running",
            "exit_code": None,
        }
    }
    return [
        thought_frame(
            _bg_author(payload),
            ThoughtAuthorType.Tool,
            "",
            id=thought_id,
            parent_id=parent_id,
            in_progress=True,
            metadata=metadata,
        )
    ]


def background_task_event(event: ProjectedEvent, ctx: PageContext, tool_tag_fn: Any) -> Frames | None:
    payload = event.payload if isinstance(event.payload, dict) else {}
    resolved = _bg_thought_id(event, payload, ctx, tool_tag_fn)
    if resolved is None:
        return None
    thought_id, task_id, parent_id = resolved
    kind = _bg_task_kind(payload.get("task_kind")) or "command"
    summary = _bg_text_field(payload, "summary")
    bg_meta: dict[str, Any] = {
        "task_id": task_id,
        "kind": kind,
        "state": "running",
        "exit_code": None,
    }
    if summary:
        bg_meta["summary"] = summary
    return [
        thought_frame(
            _bg_author(payload),
            ThoughtAuthorType.Tool,
            summary or "",
            id=thought_id,
            parent_id=parent_id,
            in_progress=True,
            metadata={"background_task": bg_meta},
        )
    ]


def background_task_ended(event: ProjectedEvent, ctx: PageContext, tool_tag_fn: Any) -> Frames | None:
    payload = event.payload if isinstance(event.payload, dict) else {}
    resolved = _bg_thought_id(event, payload, ctx, tool_tag_fn)
    if resolved is None:
        return None
    thought_id, task_id, parent_id = resolved
    kind = _bg_task_kind(payload.get("task_kind")) or "command"
    outcome = _str(payload.get("outcome"))
    state, is_error, is_aborted, default_msg = _BG_OUTCOMES.get(outcome, _BG_OUTCOMES["unknown"])
    summary = _bg_text_field(payload, "summary")
    error_text = _bg_text_field(payload, "error")
    stop_reason = _bg_stop_reason(payload.get("stop_reason"))
    message = (error_text or summary or default_msg) if state == "failed" else (summary or default_msg)
    bg_meta: dict[str, Any] = {
        "task_id": task_id,
        "kind": kind,
        "state": state,
        "exit_code": _bg_exit_code(payload.get("exit_code")),
    }
    if summary:
        bg_meta["summary"] = summary
    if stop_reason:
        bg_meta["stop_reason"] = stop_reason
    frame = thought_frame(
        _bg_author(payload),
        ThoughtAuthorType.Tool,
        message,
        id=thought_id,
        parent_id=parent_id,
        in_progress=False,
        error=is_error,
        metadata={"background_task": bg_meta},
    )
    if is_aborted and frame.thought is not None:
        frame = frame.model_copy(update={"thought": frame.thought.model_copy(update={"aborted": True})})
    return [frame]


def _resolve_continuing(payload: dict[str, Any], event_id: str | None, deliveries: list[dict[str, str]]) -> bool:
    continuing = payload.get("continuing")
    if isinstance(continuing, bool):
        return continuing
    return bool(event_id) or any("event_id" in item for item in deliveries)


def _build_bg_delivery(payload: dict[str, Any], delivery_id: str) -> dict[str, Any]:
    deliveries = _sanitize_delivery_items(payload.get("deliveries"))
    first = deliveries[0] if deliveries else {}
    task_id = _bg_id(payload.get("task_id")) or first.get("task_id")
    kind = _bg_task_kind(payload.get("task_kind")) or first.get("task_kind")
    event_id = _bg_id(payload.get("event_id"))
    if not deliveries and task_id and kind:
        entry = {"delivery_id": delivery_id, "task_id": task_id, "task_kind": kind}
        if event_id:
            entry["event_id"] = event_id
        deliveries.append(entry)
    bg_delivery: dict[str, Any] = {
        "delivery_id": delivery_id,
        "continuing": _resolve_continuing(payload, event_id, deliveries),
        "deliveries": deliveries,
    }
    for key, value in (("task_id", task_id), ("kind", kind), ("event_id", event_id)):
        if value:
            bg_delivery[key] = value
    return bg_delivery


def background_turn_started(event: ProjectedEvent) -> Frames | None:
    payload = event.payload if isinstance(event.payload, dict) else {}
    delivery_id = _bg_id(payload.get("delivery_id"))
    if delivery_id is None:
        return None
    bg_delivery = _build_bg_delivery(payload, delivery_id)
    return [
        thought_frame(
            _BG_TURN_AUTHOR,
            ThoughtAuthorType.System,
            "",
            id=f"{_AGENT_PREFIX}bg-turn:{delivery_id}",
            in_progress=False,
            metadata={"background_delivery": bg_delivery},
        )
    ]
