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

import uuid
from uuid import UUID
from typing import Dict, Any, List

from langchain_core.agents import AgentAction, AgentFinish
from langchain_core.callbacks import StreamingStdOutCallbackHandler
from langchain_core.messages import AIMessage
from langchain_core.outputs import LLMResult

from codemie.agents.callbacks.utils.name_resolver import (
    NameResolver,
    NoOpNameResolver,
    resolve_tool_display_name,
)
from codemie.agents.callbacks.utils.parent_context import CallbackParentTracker
from codemie.agents.callbacks.callback_utils import (
    _build_tool_metadata,
    _build_tool_message,
    _classify_execution_error,
    _escape_callback_message,
    _truncate_for_log,
    _has_replay_state,
    _update_tool_replay_metadata,
)
from codemie.chains.base import StreamedGenerationResult, Thought, ThoughtOutputFormat, ThoughtAuthorType
from codemie.core.constants import OUTPUT_FORMAT, ToolNamePrefix, ToolMetadataKeys, ToolType, StreamingEventType
from codemie.configs import logger
from codemie.configs.logger import current_username, set_logging_info
from codemie.core.routing_info import LastRoutingTracker, RoutingInfo
from codemie.core.thread import ThreadedGenerator
from codemie.core.thought_queue import ThoughtQueue
from codemie.service.brand_label import is_brand_label, generic_thoughts_label
from codemie.service.llm_service.llm_service import llm_service
from codemie.service.mcp.models import MCPToolInvocationResponse


FUNCTION_TOOL_TYPE = "function"


def _streamed_tool_type(raw_type: Any) -> str:
    """The streamed contract only distinguishes datasource tools; every other tool is a plain function."""
    if raw_type in (ToolType.DATASOURCE, ToolType.DATASOURCE.value):
        return ToolType.DATASOURCE.value
    return FUNCTION_TOOL_TYPE


class ThoughtInMemoryStorage(dict[str, Thought]):
    parent_id: str | None

    def __init__(self, parent_id: str | None = None, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.parent_id = parent_id

    def create_thought(
        self,
        run_id: UUID,
        tool_name: str,
        input_text: str = '',
        output_format: ThoughtOutputFormat | None = None,
        by_run_id: bool = False,
        event_type: str | None = None,
        replay_tool_name: str | None = None,
    ) -> Thought:
        """Create and store a new in-progress thought for run_id.

        ``replay_tool_name`` overrides the display-derived name stored in replay metadata.
        """
        output_format = output_format or ThoughtOutputFormat.TEXT
        is_agent_tool = tool_name.startswith(ToolNamePrefix.AGENT.value)
        if is_agent_tool:
            tool_name = tool_name[len(ToolNamePrefix.AGENT.value) :]
        if not is_brand_label(tool_name, AgentStreamingCallback.GENERIC_TOOL_NAME):
            tool_name = tool_name.replace('_', ' ').title()
        author_type = ThoughtAuthorType.Agent.value if is_agent_tool else ThoughtAuthorType.Tool.value

        thought_id = str(run_id) if by_run_id else str(uuid.uuid4())

        thought = Thought(
            id=thought_id,
            author_name=tool_name,
            event_type=event_type,
            parent_id=self.parent_id,
            author_type=author_type,
            output_format=output_format,
            input_text=input_text,
            message='',
            in_progress=True,
            metadata=_build_tool_metadata(replay_tool_name or tool_name, input_text) if input_text else {},
        )
        self[str(run_id)] = thought
        return thought

    def update_thought(self, run_id: UUID | str, **fields: Any) -> Thought | None:
        """Update thought fields by run_id and emit the current state."""
        thought = self.get(str(run_id))
        if thought is None:
            return None
        for key, value in fields.items():
            setattr(thought, key, value)
        return thought

    def delete_thought(self, run_id: UUID | str) -> None:
        """Remove a thought from storage without emitting."""
        self.pop(str(run_id), None)


class AgentStreamingCallback(StreamingStdOutCallbackHandler):
    GENERIC_TOOL_NAME = generic_thoughts_label()

    def __init__(self, gen: ThoughtQueue | ThreadedGenerator, name_resolver: NameResolver | None = None):
        super().__init__()
        self.gen = gen
        self.name_resolver: NameResolver = name_resolver or NoOpNameResolver()
        self.context = None
        self._parent_tracker = CallbackParentTracker()
        # Per-author storage: None key is the default (no author).
        self._storages: dict[str | None, ThoughtInMemoryStorage] = {
            None: ThoughtInMemoryStorage(parent_id=self._parent_tracker.get())
        }
        # Maps author -> Thought.id of that author's in-flight consecutive tool-error streak,
        # so repeated errors update one visible thought instead of spawning a new one each time.
        self._active_error_streak: dict[str | None, str] = {}
        # Maps author -> set of run_ids currently in flight (started but not yet ended/errored).
        # Used to tell a genuine sequential retry (one call fully resolved before the next
        # starts) apart from concurrent same-author tool calls (e.g. parallel_tool_calls),
        # which must never be aliased onto the same streak thought id.
        self._inflight_run_ids: dict[str | None, set[str]] = {}
        # Routing info (routed model / classifier cost) from the most recent Switchyard- or
        # LiteLLM-router-routed call. Updated in on_llm_end, stamped onto thoughts in on_tool_start.
        self._routing_tracker = LastRoutingTracker()

    @property
    def parent_id(self) -> str | None:
        return self._parent_tracker.default_parent_id

    @parent_id.setter
    def parent_id(self, value: str | UUID | None) -> None:
        parent_thought_id = str(value) if value is not None else None
        self._parent_tracker.default_parent_id = parent_thought_id

    def _get_storage(self, author: str | None = None) -> ThoughtInMemoryStorage:
        """Return (lazily creating) the ThoughtInMemoryStorage for *author*."""
        if author not in self._storages:
            self._storages[author] = ThoughtInMemoryStorage(parent_id=self._parent_tracker.get(author))
        return self._storages[author]

    @property
    def thoughts_storage(self) -> ThoughtInMemoryStorage:
        """Backward-compatible accessor for the default (author=None) storage."""
        return self._storages[None]

    def _send_thought(self, thought: Thought, execution_error: str | None = None) -> None:
        self.gen.send(
            StreamedGenerationResult(
                thought=thought,
                context=self.context,
                execution_error=execution_error,
            ).model_dump_json()
        )

    def on_llm_start(
        self, serialized: Dict[str, Any], prompts: List[str], *, run_id: UUID, author: str | None = None, **kwargs: Any
    ) -> None:
        storage = self._get_storage(author)
        thought = storage.create_thought(
            run_id=run_id,
            tool_name=self.GENERIC_TOOL_NAME,
            event_type=StreamingEventType.LLM_START.value,
        )
        self._send_thought(thought)

    def _extract_response_routing(self, response: "LLMResult | AIMessage | str") -> tuple[str | None, float | None]:
        """Extract routed-model and classifier-cost from *response* alone (NOT the merged
        running state — see LastRoutingTracker.observe), while still feeding the observation
        into the tracker for later tool thoughts to read via .current.

        Reads the canonical RoutingInfo via RoutingInfo.from_response — duck-typed, so a
        plain ``str`` response (no ``response_metadata``/``generations`` attributes) resolves
        to an empty RoutingInfo without needing a separate branch.
        """
        info = self._routing_tracker.observe(response)
        return info.routed_model, info.classifier_cost_usd

    def _build_routing_update_fields(
        self,
        response_tier: str | None,
        response_cost: float | None,
        existing_thought: "Thought | None",
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Return (routing_fields, metadata_updates) to be merged into the thought update."""
        metadata: dict[str, Any] = (
            dict(existing_thought.metadata) if existing_thought and existing_thought.metadata else {}
        )
        routing_fields: dict[str, Any] = {}
        if response_tier is not None:
            routing_fields["routed_model"] = response_tier
            metadata["llm_tier"] = response_tier
            label = llm_service.get_model_label(response_tier)
            if label:
                routing_fields["routed_model_label"] = label
        if response_cost is not None:
            routing_fields["classifier_cost_usd"] = response_cost
            metadata["classifier_cost_usd"] = response_cost
        return routing_fields, metadata

    def on_llm_new_token(self, token: str, *, run_id: UUID, author: str | None = None, **kwargs: Any) -> None:
        storage = self._get_storage(author)
        if not storage.get(str(run_id)):
            storage.create_thought(
                run_id=run_id,
                tool_name=self.GENERIC_TOOL_NAME,
                event_type=StreamingEventType.LLM_NEW_TOKEN.value,
            )
        thought = storage.update_thought(
            run_id,
            message=self._escape_message(token),
            event_type=StreamingEventType.LLM_NEW_TOKEN.value,
        )
        if thought is None:
            return
        self._send_thought(thought)

    def on_llm_end(
        self,
        response: LLMResult | AIMessage | str,
        *,
        run_id: UUID,
        author: str | None = None,
        **kwargs: Any,
    ) -> None:
        # Extract the routed model and classifier cost from the response itself. We
        # intentionally keep this separate from ``self._routing_tracker.current`` (the merged
        # running state) so that we do not stamp a stale base name onto the thought before the
        # real routed model is known.
        response_tier, response_cost = self._extract_response_routing(response)

        storage = self._get_storage(author)
        existing_thought = storage.get(str(run_id))
        update_kwargs: dict[str, Any] = {"in_progress": False}

        # A redundant finalize is a second on_llm_end for a run_id that was already
        # finalized (in_progress False) by a previous call. Without new routing
        # metadata to add, there is nothing left to send.
        already_finalized = existing_thought is not None and existing_thought.in_progress is False

        # Only stamp the routed model when it was actually present in the
        # response. This avoids briefly showing a stale base name when the
        # LangGraph "messages" final chunk arrives before the "updates" chunk
        # that carries the model metadata.
        model_resolved = response_tier is not None
        routing_fields, metadata = self._build_routing_update_fields(response_tier, response_cost, existing_thought)
        # Derived from the raw inputs, not from `metadata`: _build_routing_update_fields
        # seeds `metadata` from existing_thought's already-stored metadata, so using the
        # metadata dict here would treat carried-over prior routing info as "new".
        has_new_routing = response_tier is not None or response_cost is not None

        if already_finalized and not has_new_routing:
            storage.delete_thought(run_id)
            return

        existing_message = getattr(existing_thought, "message", "") or ""
        update_kwargs["message"] = self._resolve_llm_end_message(already_finalized, existing_message, response)

        if routing_fields:
            update_kwargs["routing"] = RoutingInfo(**routing_fields)
        if metadata:
            update_kwargs["metadata"] = metadata
        update_kwargs["event_type"] = StreamingEventType.LLM_END.value

        thought = storage.update_thought(run_id, **update_kwargs)
        if thought is None:
            return
        self._send_thought(thought)
        # Keep the thought around if we haven't resolved the model yet; a
        # later LangGraph update with metadata will finish it. A redundant
        # call always leaves the thought removed afterward.
        if model_resolved or isinstance(response, str) or already_finalized:
            storage.delete_thought(run_id)

    def _resolve_llm_end_message(
        self,
        already_finalized: bool,
        existing_message: str,
        response: LLMResult | AIMessage | str,
    ) -> str:
        """Resolve the thought text for on_llm_end.

        Avoids duplicating streamed text: if tokens were already emitted, or this is a
        redundant finalize carrying only new routing metadata, there is no new text to add.
        """
        if already_finalized or existing_message:
            return ""
        if not isinstance(response, AIMessage):
            return ""
        content = response.content
        if isinstance(content, list):
            content = " ".join(str(block) for block in content)
        return self._escape_message(str(content))

    def on_llm_error(self, error: BaseException, *, run_id: UUID, author: str | None = None, **kwargs: Any) -> None:
        self._debug(f"Error in LLM response generation: {error}")
        storage = self._get_storage(author)
        if not storage.get(str(run_id)):
            storage.create_thought(
                run_id=run_id,
                tool_name=self.GENERIC_TOOL_NAME,
                event_type=StreamingEventType.LLM_ERROR.value,
            )
        execution_error = _classify_execution_error(error)
        thought = storage.update_thought(
            run_id,
            message=self._escape_message(str(error)),
            error=True,
            in_progress=False,
            event_type=StreamingEventType.LLM_ERROR.value,
        )
        if thought is None:
            return
        self._send_thought(thought, execution_error)
        storage.delete_thought(run_id)

    def on_thought_failed(self, *, run_id: UUID | str, author: str | None = None) -> None:
        """Flag the still-open thought for *run_id* as failed (error=True, closed) and send it.

        Used when the agent knows exactly which LLM call failed (e.g. its response was truncated
        at the output-token limit). Does nothing when no such thought is open, so a call that
        streamed no thought is never invented. EPMCDME-14855.
        """
        storage = self._get_storage(author)
        if not storage.get(str(run_id)):
            return
        thought = storage.update_thought(run_id, error=True, in_progress=False)
        if thought is None:
            return
        # The text was already streamed token by token; resending it would duplicate it client-side.
        self._send_thought(thought.model_copy(update={"message": ""}))
        storage.delete_thought(run_id)

    # ── Chain callbacks ────────────────────────────────────────────────────

    def on_chain_start(self, serialized: Dict[str, Any], inputs: Dict[str, Any], **kwargs: Any) -> None:
        self._debug(f"On Chain start: {inputs}")

    def on_chain_end(self, outputs: Dict[str, Any], **kwargs: Any) -> None:
        # No thought needed to send on chain end. For now
        pass

    def on_chain_error(self, error: BaseException, **kwargs: Any) -> None:
        # No thought needed to send on chain error. For now
        pass

    # ── Tool callbacks ─────────────────────────────────────────────────────

    def on_tool_start(
        self,
        serialized: Dict[str, Any],
        input_str: str,
        *,
        run_id: UUID,
        parent_thought_id: UUID | None = None,
        author: str | None = None,
        **kwargs: Any,
    ) -> None:
        self._inflight_run_ids.setdefault(author, set()).add(str(run_id))
        storage = self._get_storage(author)
        meta = kwargs.get('metadata') or {}
        output_format = meta.get(OUTPUT_FORMAT)
        tool_name = serialized['name']
        tool_display_name = resolve_tool_display_name(tool_name, self.name_resolver)
        thought = storage.create_thought(
            run_id=run_id,
            tool_name=tool_display_name,
            input_text=input_str,
            output_format=output_format,
            by_run_id=True,
            event_type=StreamingEventType.TOOL_START.value,
            replay_tool_name=serialized.get('tool_name'),
        )
        if thought.metadata is None:
            thought.metadata = {}
        tool_type_key = ToolMetadataKeys.TOOL_TYPE.value
        thought.metadata[tool_type_key] = _streamed_tool_type(meta.get(tool_type_key))
        last_routing = self._routing_tracker.current
        if last_routing is not None and last_routing.routed_model is not None and thought.metadata is not None:
            thought.metadata["llm_tier"] = last_routing.routed_model
        if last_routing is not None and not last_routing.is_empty():
            label = (
                llm_service.get_model_label(last_routing.routed_model)
                if last_routing.routed_model is not None
                else None
            )
            new_routing = RoutingInfo(
                routed_model=last_routing.routed_model,
                routed_model_label=label,
                classifier_cost_usd=last_routing.classifier_cost_usd,
            )
            thought.routing = new_routing.merged_over(thought.routing) if thought.routing else new_routing
        logger.debug(
            f"Streaming callback tool start. Tool={thought.author_name or serialized['name']}, "
            f"Input={_truncate_for_log(input_str)}, ReplayMetadata={thought.metadata}"
        )
        self._send_thought(thought)

    def on_tool_end(
        self,
        output: Any,
        *,
        run_id: UUID,
        author: str | None = None,
        **kwargs: Any,
    ) -> None:
        self._active_error_streak.pop(author, None)
        # Remove from every bucket, not just this callback's author: the resume
        # replay path starts the tool under author=None while the real end event
        # carries the adapter-resolved author (R3-CR-002).
        for inflight in self._inflight_run_ids.values():
            inflight.discard(str(run_id))
        storage = self._get_storage(author)
        output = self._tool_result_preprocessing(output)
        thought = storage.get(str(run_id))
        if thought is None:
            return

        message = _build_tool_message(output)
        thought = storage.update_thought(
            run_id,
            message=self._escape_message(message),
            in_progress=False,
            event_type=StreamingEventType.TOOL_END.value,
        )
        if thought:
            _update_tool_replay_metadata(thought.metadata, output, is_error=False)
            artifact = kwargs.get("artifact")
            if artifact and isinstance(artifact, list) and _has_replay_state(thought.metadata):
                image_data = [
                    {"data": item["data"], "mime_type": item["mime_type"]}
                    for item in artifact
                    if isinstance(item, dict) and "data" in item and "mime_type" in item
                ]
                if image_data:
                    thought.metadata["image_artifacts"] = image_data
        logger.debug(
            f"Streaming callback tool end. Tool={getattr(thought, 'author_name', None)}, "
            f"Output={_truncate_for_log(str(output))}, ReplayMetadata={getattr(thought, 'metadata', None)}"
        )
        self._send_thought(thought)
        storage.delete_thought(run_id)

    def on_tool_error(
        self,
        error: BaseException,
        *,
        run_id: UUID,
        author: str | None = None,
        **kwargs: Any,
    ) -> None:
        self._debug(f"Error in tool calling: {error}")
        storage = self._get_storage(author)
        thought = storage.get(str(run_id))
        # Discard this run_id from in-flight bookkeeping regardless of whether a
        # matching thought still exists in storage -- otherwise a run_id whose thought
        # is already gone (e.g. an author reassignment) leaks in _inflight_run_ids[author]
        # forever (CR-001). Cleanup spans ALL author buckets: replay starts the tool
        # under author=None, the error event may arrive under a resolved author (R3-CR-002).
        for inflight in self._inflight_run_ids.values():
            inflight.discard(str(run_id))
        if thought is None:
            self._active_error_streak.pop(author, None)
            return
        message = self._escape_message(str(error))
        execution_error = _classify_execution_error(error, from_tool=True)
        thought = storage.update_thought(
            run_id,
            message=message,
            in_progress=False,
            error=True,
            event_type=StreamingEventType.TOOL_ERROR.value,
        )
        # Other run_ids from this author still in flight (started, not yet ended/errored)
        # mean this error is concurrent with them, not a sequential retry of the same
        # call chain. Concurrent errors must never be aliased onto a shared thought id.
        concurrent_siblings = self._inflight_run_ids.get(author, set())
        if thought:
            if concurrent_siblings:
                self._active_error_streak.pop(author, None)
            else:
                existing_streak_id = self._active_error_streak.get(author)
                if existing_streak_id:
                    # thought was opened under its own id (run_id) via on_tool_start and
                    # sent to the client as in_progress=True. Close it under that original
                    # id before aliasing below, otherwise the client-side entry for this
                    # run_id never receives a matching update and stays in_progress
                    # forever (the aliased send below only updates existing_streak_id).
                    self._send_thought(thought.model_copy(update={"message": ""}))
                    thought.id = existing_streak_id
                else:
                    self._active_error_streak[author] = thought.id
            _update_tool_replay_metadata(thought.metadata, error, is_error=True)
        logger.debug(
            f"Streaming callback tool error. Tool={getattr(thought, 'author_name', None)}, "
            f"Error={_truncate_for_log(str(error))}, ReplayMetadata={getattr(thought, 'metadata', None)}"
        )
        self._send_thought(thought, execution_error)
        storage.delete_thought(run_id)

    def on_agent_action(self, action: AgentAction, **kwargs: Any) -> Any:
        # No thought needed to send on agent action. For now
        pass

    def on_agent_finish(self, finish: AgentFinish, **kwargs: Any) -> None:
        self._debug(f"On Agent end: {finish}")

    def on_text(self, text: str, **kwargs: Any) -> None:
        self._debug(f"On Text: {text}")

    # ── Helpers ────────────────────────────────────────────────────────────

    def _debug(self, msg: str) -> None:
        set_logging_info(
            uuid=self.gen.context.request_uuid,
            user_id=self.gen.context.user_id,
            conversation_id=getattr(self.gen, "conversation_id", None) or "-",
            username=current_username.get(),
        )
        logger.debug(msg)

    def _escape_message(self, message: str) -> str:
        return _escape_callback_message(message)

    def _tool_result_preprocessing(self, tool_result: Any) -> Any:
        """Preprocess the tool result before sending it to the generator."""
        if isinstance(tool_result, MCPToolInvocationResponse):
            return "\n".join(str(item) for item in tool_result.content)
        return tool_result

    def set_context(self, context: dict, parent_thought_id: str | UUID | None, author: str | None = None):
        # Only update the instance-level context/parent_id for the default (supervisor) author.
        # Subagent authors must not overwrite the top-level context used by supervisor thoughts,
        # otherwise the handoff thought is opened with context=None but closed with context={},
        # and the UI fails to recognise the closing event as belonging to the same thought.
        if author is None:
            self.context = context
        normalized_parent_id = str(parent_thought_id) if parent_thought_id is not None else None
        self._parent_tracker.set(normalized_parent_id, author=author)
        if author in self._storages:
            # Update parent_id in-place so thoughts already in this storage are preserved.
            self._storages[author].parent_id = self._parent_tracker.get(author)
        else:
            self._storages[author] = ThoughtInMemoryStorage(parent_id=self._parent_tracker.get(author))
