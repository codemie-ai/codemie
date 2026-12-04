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

from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass, field
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage

from codemie.agents.callbacks.agent_streaming_callback import AgentStreamingCallback
from codemie.agents.tools.code.tools_vars import CODE_SEARCH_TOOL, REPO_TREE_TOOL
from codemie.agents.tools.kb.search_kb import SEARCH_KB_TOOL
from codemie.agents.utils import adapt_tool_name, sanitize_datasource_name
from codemie.chains.base import ThoughtAuthorType
from codemie.configs import config
from codemie.configs.logger import logger
from codemie.core.constants import MAX_TOOL_NAME_LENGTH, ChatRole
from codemie.rest_api.models.assistant import ContextType
from codemie.rest_api.models.conversation import Conversation, GeneratedMessage
from codemie.service.constants import (
    SKILL_TOOL_NAME,
    TOOL_REPLAY_TYPE,
    TOOL_STATUS_COMPLETED,
    TOOL_STATUS_ERROR,
    TOOL_STATUS_INTERRUPTED,
    TOOL_STATUS_RUNNING,
)

TEXT_LEDGER_MODE = "text_ledger"
NATIVE_TOOLS_MODE = "native_tools"
PLAIN_CHAT_MODE = "plain_chat"
GENERIC_THOUGHT_NAMES = {"CodeMie Thoughts"}
NORMALIZED_GENERIC_THOUGHT_NAMES = {"codemie_thoughts"}
# Generic thoughts saved under an earlier brand name end with this suffix.
GENERIC_THOUGHT_SUFFIX = " Thoughts"
VALID_TOOL_NAME_PATTERN = re.compile(r"[a-zA-Z0-9_\-]+")


@dataclass(slots=True)
class ToolReplayRecord:
    call_id: str
    tool_name: str
    args: dict[str, Any]
    args_text: str
    status: str
    result_text: str
    result_summary: str
    preserve_full_output: bool = False
    image_artifacts: list[dict] = field(default_factory=list)


@dataclass(slots=True)
class ProjectedTurn:
    index: int
    user_message: GeneratedMessage | None = None
    assistant_message: GeneratedMessage | None = None
    tool_records: list[ToolReplayRecord] = field(default_factory=list)


class ConversationHistoryProjectionService:
    """Build model-facing history from stored conversation records."""

    @classmethod
    def build_for_request(
        cls,
        conversation: Conversation,
        mode: str,
        max_full_tool_turns: int | None = None,
        max_summarized_tool_turns: int | None = None,
        current_assistant_id: str | None = None,
        available_tool_names: set[str] | None = None,
    ) -> list[BaseMessage]:
        if max_full_tool_turns is None:
            max_full_tool_turns = config.AI_AGENT_HISTORY_REPLAY_FULL_TOOL_TURNS
        if max_summarized_tool_turns is None:
            max_summarized_tool_turns = config.AI_AGENT_HISTORY_REPLAY_SUMMARIZED_TOOL_TURNS
        logger.info(
            f"Building conversation replay history. ConversationId={conversation.conversation_id}, "
            f"Mode={mode}, StoredMessages={len(conversation.history or [])}"
        )
        if mode == PLAIN_CHAT_MODE:
            history = cls._build_plain_chat_history(conversation)
            cls._log_projected_history(conversation.conversation_id, mode, history)
            return history

        turns = cls._group_turns(conversation)
        if not turns:
            return []

        full_indexes, summarized_indexes = cls._resolve_tool_windows(
            turns=turns,
            max_full_tool_turns=max_full_tool_turns,
            max_summarized_tool_turns=max_summarized_tool_turns,
        )

        projected_messages: list[BaseMessage] = []
        for turn in turns:
            projected_messages.extend(
                cls._render_turn(
                    turn=turn,
                    mode=mode,
                    use_full_results=turn.index in full_indexes,
                    use_summaries=turn.index in summarized_indexes,
                    current_assistant_id=current_assistant_id,
                    available_tool_names=available_tool_names,
                )
            )

        filtered_messages: list[BaseMessage] = []
        for message in projected_messages:
            if getattr(message, "content", None):
                filtered_messages.append(message)
                continue
            if isinstance(message, ToolMessage):
                filtered_messages.append(message)
                continue
            if isinstance(message, AIMessage) and getattr(message, "tool_calls", None):
                filtered_messages.append(message)

        cls._log_projected_history(conversation.conversation_id, mode, filtered_messages)
        return filtered_messages

    @classmethod
    def get_available_tool_names(cls, assistant: Any) -> set[str] | None:
        """Names of the tools the assistant can call in this request, as stored in tool thoughts.

        Returns None when availability cannot be determined (an enabled MCP server without a tool list).
        """
        tool_names = cls._collect_toolkit_tool_names(getattr(assistant, "toolkits", []))
        tool_names.update(cls._collect_context_tool_names(getattr(assistant, "context", None), tool_names))
        mcp_tool_names, unknown_availability = cls._collect_mcp_server_tool_names(getattr(assistant, "mcp_servers", []))
        tool_names.update(mcp_tool_names)

        if cls._has_skill_tool(assistant):
            tool_names.add(SKILL_TOOL_NAME)

        if unknown_availability:
            return None

        return tool_names

    @staticmethod
    def _collect_toolkit_tool_names(toolkits: list | None) -> set[str]:
        tool_names: set[str] = set()
        for toolkit in toolkits or []:
            for tool in getattr(toolkit, "tools", []) or []:
                tool_name = getattr(tool, "name", None)
                if tool_name:
                    tool_names.add(tool_name)
        return tool_names

    @staticmethod
    def _collect_mcp_server_tool_names(mcp_servers: list | None) -> tuple[set[str], bool]:
        tool_names: set[str] = set()
        unknown_availability = False

        for mcp_server in mcp_servers or []:
            if getattr(mcp_server, "enabled", True) is False:
                continue

            server_tools = getattr(mcp_server, "tools", None)
            if not server_tools:
                unknown_availability = True
                continue

            tool_names.update(tool_name for tool_name in server_tools if tool_name)

        return tool_names, unknown_availability

    @staticmethod
    def _collect_context_tool_names(contexts: list | None, toolkit_tool_names: set[str]) -> set[str]:
        """Runtime names of datasource-bound tools, which differ from the configured toolkit tool names.

        KB names are exact; provider and code names are a superset built from the configured tool names.
        """
        if not isinstance(contexts, list | tuple):
            return set()

        tool_names: set[str] = set()
        for context in contexts:
            datasource_name = getattr(context, "name", None)
            if not datasource_name:
                continue

            context_type = getattr(context, "context_type", None)
            if context_type == ContextType.KNOWLEDGE_BASE:
                tool_names.add(adapt_tool_name(f"{SEARCH_KB_TOOL.name}_{{}}", datasource_name))
            elif context_type == ContextType.PROVIDER:
                prefix = sanitize_datasource_name(datasource_name)
                tool_names.update(f"{prefix}_{tool_name}" for tool_name in toolkit_tool_names)
            elif context_type == ContextType.CODE:
                # Repo tree and code search are bound to a code datasource even when not configured explicitly
                code_tool_names = toolkit_tool_names | {CODE_SEARCH_TOOL.name, REPO_TREE_TOOL.name}
                tool_names.update(
                    adapt_tool_name(f"{tool_name}_{{}}", datasource_name) for tool_name in code_tool_names
                )
        return tool_names

    @staticmethod
    def _has_skill_tool(assistant: Any) -> bool:
        skill_ids = getattr(assistant, "skill_ids", None)
        return isinstance(skill_ids, list | tuple | set) and bool(skill_ids)

    @classmethod
    def _build_plain_chat_history(cls, conversation: Conversation) -> list[BaseMessage]:
        messages: list[BaseMessage] = []
        for message in conversation.to_chat_history():
            if message.role == ChatRole.USER:
                messages.append(HumanMessage(content=message.message))
            elif message.role == ChatRole.ASSISTANT:
                messages.append(AIMessage(content=message.message))
        return messages

    @classmethod
    def _group_turns(cls, conversation: Conversation) -> list[ProjectedTurn]:
        grouped: dict[int, ProjectedTurn] = {}
        failed_indexes = conversation.empty_answer_failure_indexes()

        for item in conversation.history or []:
            if not isinstance(item, GeneratedMessage) or item.history_index is None:
                continue
            if item.history_index in failed_indexes:
                # EPMCDME-17344: a stored empty-answer failure is not replayed, user message included
                continue

            turn = grouped.setdefault(item.history_index, ProjectedTurn(index=item.history_index))
            if item.role == ChatRole.USER:
                turn.user_message = item
            elif item.role == ChatRole.ASSISTANT:
                turn.assistant_message = item
                turn.tool_records = cls._extract_tool_records(item)

        return [grouped[idx] for idx in sorted(grouped)]

    @classmethod
    def _extract_tool_records(cls, message: GeneratedMessage) -> list[ToolReplayRecord]:
        tool_records: list[ToolReplayRecord] = []

        for thought in message.thoughts or []:
            metadata = thought.metadata or {}
            if not cls._is_replayable_tool(thought.author_name, thought.author_type, metadata):
                continue

            tool_name = cls._replayable_tool_name(str(metadata.get("tool_name") or thought.author_name))
            args_text = str(metadata.get("tool_args_text") or thought.input_text or "")
            args = cls._coerce_tool_args(metadata.get("tool_args"), args_text)
            status = cls._normalize_status(
                metadata.get("status"),
                error=bool(thought.error),
                in_progress=bool(getattr(thought, "in_progress", False)),
            )
            result_text = cls._sanitize_tool_text(thought.message or "")
            result_summary = cls._sanitize_tool_text(
                str(metadata.get("result_summary") or cls._summarize_tool_result(tool_name, result_text))
            )
            preserve_full_output = bool(metadata.get("preserve_full_output")) or tool_name == SKILL_TOOL_NAME

            tool_records.append(
                ToolReplayRecord(
                    call_id=thought.id,
                    tool_name=tool_name,
                    args=args,
                    args_text=args_text,
                    status=status,
                    result_text=result_text,
                    result_summary=result_summary,
                    preserve_full_output=preserve_full_output,
                    image_artifacts=metadata.get("image_artifacts", []),
                )
            )

        return cls._deduplicate_tool_records(tool_records)

    @classmethod
    def _deduplicate_tool_records(cls, tool_records: list[ToolReplayRecord]) -> list[ToolReplayRecord]:
        deduplicated_records: list[ToolReplayRecord] = []
        index_by_call_id: dict[str, int] = {}

        for record in tool_records:
            if not record.call_id:
                deduplicated_records.append(record)
                continue

            existing_index = index_by_call_id.get(record.call_id)
            if existing_index is None:
                index_by_call_id[record.call_id] = len(deduplicated_records)
                deduplicated_records.append(record)
                continue

            logger.info(
                f"Skipping duplicate replay tool record. ToolCallId={record.call_id}, ToolName={record.tool_name}"
            )
            deduplicated_records[existing_index] = record

        return deduplicated_records

    @classmethod
    def _is_replayable_tool(cls, author_name: str | None, author_type: str | None, metadata: dict[str, Any]) -> bool:
        # Same label the callbacks write, fixed once at import: do not re-read the brand file per thought.
        current_label = AgentStreamingCallback.GENERIC_TOOL_NAME
        normalized_name = cls._normalize_tool_name(str(metadata.get("tool_name") or author_name or ""))
        if normalized_name in NORMALIZED_GENERIC_THOUGHT_NAMES | {cls._normalize_tool_name(current_label)}:
            return False

        if metadata.get("replay_type") == TOOL_REPLAY_TYPE:
            return True

        if author_type != ThoughtAuthorType.Tool.value:
            return False

        if not author_name or author_name in GENERIC_THOUGHT_NAMES | {current_label}:
            return False

        # A thought saved under an earlier brand name (renamed or removed brand) has no tool metadata:
        # it is generic reasoning, not a tool call.
        return not author_name.strip().endswith(GENERIC_THOUGHT_SUFFIX)

    @classmethod
    def _resolve_tool_windows(
        cls,
        turns: list[ProjectedTurn],
        max_full_tool_turns: int,
        max_summarized_tool_turns: int,
    ) -> tuple[set[int], set[int]]:
        tool_turn_indexes = [turn.index for turn in turns if turn.tool_records]
        if not tool_turn_indexes:
            return set(), set()

        full_indexes = set(tool_turn_indexes[-max_full_tool_turns:]) if max_full_tool_turns > 0 else set()
        summary_end = len(tool_turn_indexes) - max(max_full_tool_turns, 0)
        summary_start = max(0, summary_end - max(max_summarized_tool_turns, 0))
        summarized_indexes = (
            set(tool_turn_indexes[summary_start:summary_end]) if max_summarized_tool_turns > 0 else set()
        )
        return full_indexes, summarized_indexes

    @classmethod
    def _render_turn(
        cls,
        turn: ProjectedTurn,
        mode: str,
        use_full_results: bool,
        use_summaries: bool,
        current_assistant_id: str | None,
        available_tool_names: set[str] | None,
    ) -> list[BaseMessage]:
        messages: list[BaseMessage] = []

        if turn.user_message and turn.user_message.message:
            messages.append(HumanMessage(content=turn.user_message.message))

        if turn.assistant_message is None:
            return messages

        tool_records = turn.tool_records
        assistant_text = turn.assistant_message.message or ""
        should_replay_tools = use_full_results or use_summaries or cls._has_pinned_tool_records(tool_records)
        tool_messages = cls._render_tool_replay_messages(
            mode=mode,
            assistant_text=assistant_text,
            assistant_id=turn.assistant_message.assistant_id,
            tool_records=tool_records,
            use_full_results=use_full_results,
            use_summaries=use_summaries,
            should_replay_tools=should_replay_tools,
            current_assistant_id=current_assistant_id,
            available_tool_names=available_tool_names,
        )
        if tool_messages is not None:
            messages.extend(tool_messages)
            return messages

        if cls._should_append_assistant_message(assistant_text, tool_records):
            messages.append(AIMessage(content=assistant_text))

        return messages

    @classmethod
    def _render_tool_replay_messages(
        cls,
        mode: str,
        assistant_text: str,
        assistant_id: str | None,
        tool_records: list[ToolReplayRecord],
        use_full_results: bool,
        use_summaries: bool,
        should_replay_tools: bool,
        current_assistant_id: str | None,
        available_tool_names: set[str] | None,
    ) -> list[BaseMessage] | None:
        if not tool_records or not should_replay_tools:
            return None

        assistant_text_for_followup = (
            assistant_text if cls._should_append_assistant_message(assistant_text, tool_records) else ""
        )

        if mode == NATIVE_TOOLS_MODE:
            messages: list[BaseMessage] = []
            for record in tool_records:
                if cls._should_render_native_tool_replay(
                    assistant_id=assistant_id,
                    tool_name=record.tool_name,
                    current_assistant_id=current_assistant_id,
                    available_tool_names=available_tool_names,
                ):
                    messages.extend(cls._render_native_tool_messages([record], use_full_results, use_summaries))
                    continue

                messages.extend(
                    cls._render_text_ledger_messages(
                        assistant_text="",
                        tool_records=[record],
                        use_full_results=use_full_results,
                        use_summaries=use_summaries,
                    )
                )

            if assistant_text_for_followup:
                messages.append(AIMessage(content=assistant_text_for_followup))
            return messages

        if mode != TEXT_LEDGER_MODE:
            return None

        return cls._render_text_ledger_messages(
            assistant_text=assistant_text_for_followup,
            tool_records=tool_records,
            use_full_results=use_full_results,
            use_summaries=use_summaries,
        )

    @classmethod
    def _should_render_native_tool_replay(
        cls,
        *,
        assistant_id: str | None,
        tool_name: str,
        current_assistant_id: str | None,
        available_tool_names: set[str] | None,
    ) -> bool:
        if current_assistant_id is not None and (not assistant_id or assistant_id != current_assistant_id):
            return False

        if available_tool_names is None:
            return True

        normalized_available_tool_names = {
            cls._normalize_tool_name(tool_name) for tool_name in available_tool_names if tool_name
        }
        if not normalized_available_tool_names:
            return False

        return cls._normalize_tool_name(tool_name) in normalized_available_tool_names

    @classmethod
    def _render_native_tool_turn(
        cls,
        assistant_text: str,
        tool_records: list[ToolReplayRecord],
        use_full_results: bool,
        use_summaries: bool,
    ) -> list[BaseMessage]:
        messages = cls._render_native_tool_messages(tool_records, use_full_results, use_summaries)
        if cls._should_append_assistant_message(assistant_text, tool_records):
            messages.append(AIMessage(content=assistant_text))
        return messages

    @classmethod
    def _has_pinned_tool_records(cls, tool_records: list[ToolReplayRecord]) -> bool:
        for record in tool_records:
            if record.preserve_full_output:
                return True
            if record.status in {TOOL_STATUS_ERROR, TOOL_STATUS_INTERRUPTED}:
                return True
        return False

    @classmethod
    def _should_append_assistant_message(cls, assistant_text: str, tool_records: list[ToolReplayRecord]) -> bool:
        if not assistant_text:
            return False
        if not tool_records:
            return True

        normalized_assistant_text = cls._normalize_text_for_comparison(assistant_text)
        for record in tool_records:
            replay_text = record.result_text or record.result_summary
            if not replay_text:
                continue
            if normalized_assistant_text == cls._normalize_text_for_comparison(replay_text):
                logger.info(
                    "Skipping duplicate assistant replay message because it matches "
                    f"tool output. Tool={record.tool_name}"
                )
                return False
        return True

    @classmethod
    def _render_native_tool_messages(
        cls,
        tool_records: list[ToolReplayRecord],
        use_full_results: bool,
        use_summaries: bool,
    ) -> list[BaseMessage]:
        messages: list[BaseMessage] = []
        for record in tool_records:
            tool_args = record.args or {"input": record.args_text}
            tool_call = {
                "id": record.call_id,
                "name": record.tool_name,
                "args": tool_args,
                "type": "tool_call",
            }
            messages.append(AIMessage(content="", tool_calls=[tool_call]))
            tool_msg = ToolMessage(
                tool_call_id=record.call_id,
                content=cls._render_tool_result_content(record, use_full_results, use_summaries),
                additional_kwargs={"name": record.tool_name},
            )
            if record.image_artifacts:
                tool_msg.artifact = record.image_artifacts
            messages.append(tool_msg)
        return messages

    @classmethod
    def _render_text_ledger_messages(
        cls,
        assistant_text: str,
        tool_records: list[ToolReplayRecord],
        use_full_results: bool,
        use_summaries: bool,
    ) -> list[BaseMessage]:
        messages: list[BaseMessage] = []
        for record in tool_records:
            content = cls._render_text_ledger_record(record, use_full_results, use_summaries)
            if content:
                messages.append(AIMessage(content=content))

        if assistant_text:
            messages.append(AIMessage(content=assistant_text))

        return messages

    @classmethod
    def _render_text_ledger_record(
        cls,
        record: ToolReplayRecord,
        use_full_results: bool,
        use_summaries: bool,
    ) -> str:
        result = cls._render_tool_result_content(record, use_full_results, use_summaries)
        return "\n".join(
            [
                "Previous tool activity:",
                f"- {record.tool_name}({record.args_text or record.args}) -> {record.status}: {result}",
            ]
        )

    @classmethod
    def _render_tool_result_content(
        cls,
        record: ToolReplayRecord,
        use_full_results: bool,
        use_summaries: bool,
    ) -> str:
        if record.preserve_full_output:
            return record.result_text or record.result_summary

        if record.status in {TOOL_STATUS_ERROR, TOOL_STATUS_INTERRUPTED}:
            fallback_message = (
                "Tool execution was interrupted before a result was produced."
                if record.status == TOOL_STATUS_INTERRUPTED
                else "Tool execution failed."
            )
            return cls._truncate_text(
                record.result_text or record.result_summary or fallback_message,
                config.AI_AGENT_HISTORY_REPLAY_SUMMARY_TOOL_RESULT_LIMIT,
            )

        if use_full_results:
            return cls._truncate_text(
                record.result_text or record.result_summary,
                config.AI_AGENT_HISTORY_REPLAY_FULL_TOOL_RESULT_LIMIT,
            )

        if use_summaries:
            return cls._truncate_text(
                record.result_summary or record.result_text,
                config.AI_AGENT_HISTORY_REPLAY_SUMMARY_TOOL_RESULT_LIMIT,
            )

        return cls._truncate_text(
            record.result_summary or record.result_text,
            config.AI_AGENT_HISTORY_REPLAY_SUMMARY_TOOL_RESULT_LIMIT,
        )

    @classmethod
    def _normalize_status(cls, status: Any, error: bool, in_progress: bool) -> str:
        if status == TOOL_STATUS_RUNNING or in_progress:
            return TOOL_STATUS_INTERRUPTED
        if error:
            return TOOL_STATUS_ERROR
        if status in {TOOL_STATUS_COMPLETED, TOOL_STATUS_ERROR, TOOL_STATUS_INTERRUPTED}:
            return status
        return TOOL_STATUS_COMPLETED

    @classmethod
    def _replayable_tool_name(cls, name: str) -> str:
        if len(name) <= MAX_TOOL_NAME_LENGTH and VALID_TOOL_NAME_PATTERN.fullmatch(name):
            return name
        return cls._normalize_tool_name(name)

    @classmethod
    def _normalize_tool_name(cls, author_name: str | None) -> str:
        if not author_name:
            return "unknown_tool"

        # Strip and lowercase
        normalized = author_name.strip().lower()

        # Replace invalid chars with underscore
        normalized = re.sub(r'[^a-z0-9_\-]', '_', normalized)
        normalized = re.sub(r'_+', '_', normalized)
        normalized = normalized.strip('_')
        if len(normalized) >= MAX_TOOL_NAME_LENGTH:
            normalized = normalized[:MAX_TOOL_NAME_LENGTH]

        return normalized if normalized else "unknown_tool"

    @classmethod
    def _coerce_tool_args(cls, tool_args: Any, args_text: str) -> dict[str, Any]:
        if isinstance(tool_args, dict):
            return tool_args

        parsed = cls._safe_parse_args(args_text)
        if isinstance(parsed, dict):
            return parsed

        if args_text:
            return {"input": args_text}
        return {}

    @classmethod
    def _safe_parse_args(cls, args_text: str) -> dict[str, Any] | None:
        if not args_text:
            return None

        for parser in (json.loads, ast.literal_eval):
            try:
                parsed = parser(args_text)
            except (ValueError, SyntaxError, TypeError, RecursionError):
                continue
            if isinstance(parsed, dict):
                return parsed

        return None

    @classmethod
    def _summarize_tool_result(cls, tool_name: str, result_text: str) -> str:
        if not result_text:
            return ""

        limit = (
            config.AI_AGENT_HISTORY_REPLAY_FULL_TOOL_RESULT_LIMIT
            if tool_name == SKILL_TOOL_NAME
            else config.AI_AGENT_HISTORY_REPLAY_SUMMARY_TOOL_RESULT_LIMIT
        )
        return cls._truncate_text(result_text, limit)

    @classmethod
    def _sanitize_tool_text(cls, text: str) -> str:
        return text.strip()

    @classmethod
    def _truncate_text(cls, text: str, limit: int) -> str:
        if len(text) <= limit:
            return text
        truncated = text[:limit].rstrip()
        logger.debug(f"Truncated replay tool content from {len(text)} to {len(truncated)} chars")
        return f"{truncated}\n...[truncated]"

    @classmethod
    def _log_projected_history(cls, conversation_id: str, mode: str, history: list[BaseMessage]) -> None:
        logger.info(
            f"Projected conversation replay history. ConversationId={conversation_id}, "
            f"Mode={mode}, MessageCount={len(history)}"
        )
        for index, message in enumerate(history):
            logger.debug(
                f"Projected history message[{index}]. ConversationId={conversation_id}, "
                f"Payload={cls._serialize_message_for_log(message)}"
            )

    @classmethod
    def _serialize_message_for_log(cls, message: BaseMessage) -> str:
        content = message.content if isinstance(message.content, str) else str(message.content)
        payload = {
            "type": message.__class__.__name__,
            "content": cls._truncate_text(content, config.AI_AGENT_HISTORY_REPLAY_LOG_CONTENT_LIMIT),
        }
        if isinstance(message, AIMessage) and getattr(message, "tool_calls", None):
            payload["tool_calls"] = cls._serialize_tool_calls_for_log(message.tool_calls)
        if isinstance(message, ToolMessage):
            payload["tool_call_id"] = message.tool_call_id
            payload["name"] = message.name or message.additional_kwargs.get("name")
        return json.dumps(payload, ensure_ascii=True, default=str)

    @classmethod
    def _normalize_text_for_comparison(cls, text: str) -> str:
        return " ".join(text.split()).strip()

    @classmethod
    def _serialize_tool_calls_for_log(cls, tool_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
        serialized_calls = []
        for tool_call in tool_calls:
            args_text = json.dumps(tool_call.get("args", {}), ensure_ascii=True, default=str)
            serialized_calls.append(
                {
                    "id": tool_call.get("id"),
                    "name": tool_call.get("name"),
                    "args": cls._truncate_text(args_text, config.AI_AGENT_HISTORY_REPLAY_LOG_CONTENT_LIMIT),
                }
            )
        return serialized_calls
