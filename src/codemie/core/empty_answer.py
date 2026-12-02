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


"""Shared definition of an empty final answer for assistant chat turns (EPMCDME-17344).

An answer is empty when it is None or text that is blank after stripping. A structured
answer (non-empty dict or model) is not empty.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from langchain_core.messages import BaseMessage

from codemie.configs import config
from codemie.configs.logger import logger
from codemie.core.error_constants import ErrorCode

EMPTY_ANSWER_ERROR_CODE = ErrorCode.AGENT_EMPTY_ANSWER.value

_THINKING_BLOCK_TYPES = frozenset({"thinking", "reasoning", "redacted_thinking"})
_TOOL_BLOCK_TYPES = frozenset({"tool_use", "tool_call", "function_call"})
_STOP_REASONS = frozenset({"stop", "end_turn", "stop_sequence"})
_LENGTH_REASONS = frozenset({"length", "max_tokens"})
_TOOL_REASONS = frozenset({"tool_calls", "tool_use", "function_call"})


@dataclass(frozen=True)
class EmptyAnswerInfo:
    """Bounded diagnostics of the message that produced an empty answer."""

    content_kind: str = "unknown"
    finish_reason: str = "unknown"


def is_empty_answer(value: Any) -> bool:
    """True for None or blank text; any other value (including structured answers) is not empty."""
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ""
    return False


def is_empty_answer_failure(status: str | None, message: str | None) -> bool:
    """True for a stored assistant row recorded as an empty-answer failure."""
    status_value = getattr(status, "value", status)
    return status_value == "error" and message == config.AGENT_MSG_EMPTY_ANSWER


def _block_list_kind(content: list) -> str:
    types = {b.get("type") if isinstance(b, dict) else "text" for b in content if isinstance(b, dict | str)}
    if types & _TOOL_BLOCK_TYPES:
        return "tool_calls"
    if "text" in types or any(isinstance(b, str) for b in content):
        return "text_blocks"
    if types and types <= _THINKING_BLOCK_TYPES:
        return "thinking_only"
    return "other"


def _content_kind(msg: BaseMessage) -> str:
    if getattr(msg, "tool_calls", None):
        return "tool_calls"
    content = msg.content
    if isinstance(content, str):
        return "string"
    if isinstance(content, list):
        return _block_list_kind(content)
    return "other"


def _finish_reason(msg: BaseMessage) -> str:
    metadata = getattr(msg, "response_metadata", None) or {}
    raw = metadata.get("finish_reason") or metadata.get("stop_reason") or metadata.get("stopReason")
    if not raw:
        return "unknown"
    if raw in _STOP_REASONS:
        return "stop"
    if raw in _LENGTH_REASONS:
        return "length"
    if raw in _TOOL_REASONS:
        return "tool_calls"
    return "other"


def describe_final_message(msg: BaseMessage | None) -> EmptyAnswerInfo:
    """Classify the last model message into bounded content-kind and finish-reason labels."""
    if msg is None:
        return EmptyAnswerInfo(content_kind="none", finish_reason="unknown")
    return EmptyAnswerInfo(content_kind=_content_kind(msg), finish_reason=_finish_reason(msg))


def record_empty_answer(model: str, info: EmptyAnswerInfo) -> None:
    """Emit one warning log and one counter for an empty final answer. Never raises."""
    try:
        from codemie.service.monitoring.base_monitoring_service import limit_string
        from codemie.service.monitoring.conversation_monitoring_service import ConversationMonitoringService

        safe_model = limit_string(model or "unknown")
        logger.warning(
            f"empty_answer model={safe_model} content_kind={info.content_kind} finish_reason={info.finish_reason}"
        )
        ConversationMonitoringService.send_empty_answer_metric(safe_model, info.content_kind, info.finish_reason)
    except Exception as e:
        logger.warning(f"Failed to record empty answer: {e}")
