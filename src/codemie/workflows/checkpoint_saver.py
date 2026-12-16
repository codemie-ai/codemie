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

import json
import threading
from base64 import b64encode, b64decode
from datetime import datetime
from typing import Any, Optional, Iterable

from langgraph.checkpoint.base import (
    BaseCheckpointSaver,
    CheckpointTuple,
    Checkpoint,
    CheckpointMetadata,
    WRITES_IDX_MAP,
)
from langchain_core.runnables import RunnableConfig
from codemie.configs import logger

from codemie.core.workflow_models import WorkflowExecution, WorkflowExecutionCheckpoint
from codemie.workflows.ownership import Ownership
from codemie.workflows.constants import CONTEXT_STORE_VARIABLE

WORKFLOW_DEFINITION_UPDATE_DATE = "workflow_definition_update_date"


class CheckpointSaver(BaseCheckpointSaver):
    """
    Implementation of the BaseCheckpointSaver that uses Postgres as the storage backend.
    Stores only last state
    Relies on WorkflowExecution > WorkflowExecutionCheckpoint data model for storing the checkpoints.
    """

    def __init__(self, definition_update_date: datetime | None = None, ownership: Ownership | None = None):
        super().__init__()
        self.definition_update_date = definition_update_date
        self._ownership = ownership if ownership is not None else Ownership.none()
        # Parallel branches report their writes from different threads; each write is a read-modify-write of the row.
        self._writes_lock = threading.Lock()

    def bind_ownership(self, ownership: Ownership) -> None:
        self._ownership = ownership

    def _serialize(self, obj) -> str:
        """Serialize object using serde.dumps_typed and encode for string storage."""
        type_str, data_bytes = self.serde.dumps_typed(obj)
        return json.dumps({"type": type_str, "data": b64encode(data_bytes).decode('utf-8')})

    def _deserialize(self, data_str: str):
        """Deserialize string back to object using serde.loads_typed."""
        data_dict = json.loads(data_str)
        type_str = data_dict["type"]
        data_bytes = b64decode(data_dict["data"])
        return self.serde.loads_typed((type_str, data_bytes))

    @staticmethod
    def _with_namespace(config: RunnableConfig, checkpoint_id: str | None = None) -> RunnableConfig:
        """Add the keys langgraph reads from a stored checkpoint's config when its metadata has `parents`.

        A child run stores its checkpoint under the parent's sub-workflow namespace. langgraph then reads
        `checkpoint_ns` and `checkpoint_id` from the config to patch the checkpoint map. Each execution owns its
        thread, so the namespace is root and the id is the checkpoint it stores.
        """
        configurable = dict(config["configurable"])
        configurable.setdefault("checkpoint_ns", "")
        if checkpoint_id is not None:
            configurable["checkpoint_id"] = checkpoint_id
        else:
            configurable.setdefault("checkpoint_id", "")
        return {**config, "configurable": configurable}

    def get_tuple(self, config: RunnableConfig) -> Optional[CheckpointTuple] | None:
        """Returns the CheckpointTuple for the given config."""
        execution_id = config["configurable"]["thread_id"]
        timestamp = config["configurable"].get("thread_ts", None)

        workflow_execution = self._find_workflow_execution(execution_id)

        if not workflow_execution:
            return None

        checkpoints = self._find_checkpoints(workflow_execution, timestamp)

        if len(checkpoints):
            checkpoint = checkpoints[-1]
            return CheckpointTuple(
                config=self._with_namespace(config, checkpoint.timestamp),
                checkpoint=self._deserialize(checkpoint.data),
                metadata=self._deserialize(checkpoint.metadata),
                pending_writes=self._pending_writes(checkpoint),
            )

        return None

    def _pending_writes(self, checkpoint: WorkflowExecutionCheckpoint) -> list[tuple[str, str, Any]]:
        """Writes of the tasks that finished in the step this checkpoint starts, in task and write order."""
        writes = sorted(checkpoint.writes or [], key=lambda w: (w["task_id"], w["idx"]))
        return [(w["task_id"], w["channel"], self._deserialize(w["value"])) for w in writes]

    def list(self, config: RunnableConfig) -> Iterable[CheckpointTuple]:
        execution_id = config["configurable"]["thread_id"]
        timestamp = config["configurable"].get("thread_ts", None)

        workflow_execution = self._find_workflow_execution(execution_id)

        if not workflow_execution:
            return

        checkpoints = self._find_checkpoints(workflow_execution, timestamp)

        for checkpoint in checkpoints:
            yield CheckpointTuple(
                config=self._with_namespace(config, checkpoint.timestamp),
                checkpoint=self._deserialize(checkpoint.data),
                metadata=self._deserialize(checkpoint.metadata),
            )

    def put(self, config: RunnableConfig, checkpoint: Checkpoint, metadata: CheckpointMetadata, *args):
        """
        Updates checkpoints of workflow record. Overwrites all stored checkpoints with most recent one
        """
        execution_config = self._find_workflow_execution(config["configurable"]["thread_id"])
        serialized_metadata = dict(metadata)
        serialized_metadata[WORKFLOW_DEFINITION_UPDATE_DATE] = (
            self.definition_update_date.isoformat() if self.definition_update_date is not None else None
        )
        execution_config.checkpoints = [
            WorkflowExecutionCheckpoint(
                timestamp=checkpoint['ts'],
                data=self._serialize(checkpoint),
                metadata=self._serialize(serialized_metadata),
                checkpoint_id=checkpoint.get("id"),
            )
        ]
        self._ownership.write_checkpoints(execution_config)

        return self._with_namespace(
            {"configurable": {"thread_id": config["configurable"]["thread_id"], "thread_ts": checkpoint['ts']}},
            checkpoint.get("id", checkpoint["ts"]),
        )

    def put_writes(self, config: RunnableConfig, writes: Iterable[tuple[str, Any]], task_id: str, task_path: str = ""):  # noqa: ARG002 - langgraph interface
        """Keep the writes of a finished task with the checkpoint it ran from, so a resume does not run it again.

        Keyed by task and write index as in ConversationCheckpointSaver: the special channels (error, interrupt) take
        a fixed negative index and replace the earlier one. A put of the next checkpoint drops these writes.
        """
        checkpoint_id = config["configurable"].get("checkpoint_id")
        if not checkpoint_id:
            return
        with self._writes_lock:
            execution = self._find_workflow_execution(config["configurable"]["thread_id"])
            if not execution or not execution.checkpoints:
                return
            stored = execution.checkpoints[-1]
            if stored.checkpoint_id != checkpoint_id:
                return  # a write for a checkpoint that a newer one already replaced
            kept = {(w["task_id"], w["idx"]): w for w in stored.writes or []}
            for position, (channel, value) in enumerate(writes):
                idx = WRITES_IDX_MAP.get(channel, position)
                kept[(task_id, idx)] = {
                    "task_id": task_id,
                    "idx": idx,
                    "channel": channel,
                    "value": self._serialize(value),
                }
            stored.writes = list(kept.values())
            self._ownership.write_checkpoints(execution)

    def update_last_checkpoint(self, execution_id: str, output: str, output_key: str | None = None):
        """Custom method, allows to update last checkpoint output.

        Updates both the message content AND the context store within the checkpoint.
        This ensures that when the workflow resumes, both the conversation history
        and any output_key variables (e.g., {{prfaq}}) are properly updated.

        Args:
            execution_id: The workflow execution ID
            output: The new output value
            output_key: Optional key to update in CONTEXT_STORE_VARIABLE (from WorkflowState.next.output_key)
        """

        workflow_execution = self._find_workflow_execution(execution_id)

        if not workflow_execution:
            raise ValueError(f"Workflow execution {execution_id} not found")

        checkpoints = self._find_checkpoints(workflow_execution)

        if not checkpoints:
            raise ValueError(f"No checkpoints found for execution {execution_id}")

        checkpoint = checkpoints.pop()
        data = self._deserialize(checkpoint.data)

        content = data["channel_values"]["messages"][-1].content[0]
        if isinstance(content, str):
            data["channel_values"]["messages"][-1].content = output
        elif isinstance(content, dict) and content.get("text"):
            content["text"] = output
        else:
            raise ValueError("Unknown checkpoint format")

        # Also update the CONTEXT_STORE_VARIABLE if output_key is provided
        # This ensures {{variable}} resolution works after resuming from interruption
        if output_key:
            if CONTEXT_STORE_VARIABLE in data["channel_values"]:
                old_value = data["channel_values"][CONTEXT_STORE_VARIABLE].get(output_key, "None")
                logger.debug(f"Updating context_store[{output_key}]: '{old_value}' -> '{output}'")
                data["channel_values"][CONTEXT_STORE_VARIABLE][output_key] = output
            else:
                logger.warning(
                    f"output_key={output_key} provided but {CONTEXT_STORE_VARIABLE} not found "
                    + f"in '{execution_id}' workflow execution"
                )

        checkpoint.data = self._serialize(data)

        workflow_execution.checkpoints.append(checkpoint)
        self._ownership.write_checkpoints(workflow_execution)

    def _find_workflow_execution(self, execution_id: str) -> Optional[WorkflowExecution]:
        result = WorkflowExecution.get_by_execution_id(execution_id)

        if not len(result):
            return None

        return result[0]

    def _find_checkpoints(self, workflow_execution: WorkflowExecution, timestamp: Optional[str] = None):
        if not timestamp:
            return workflow_execution.checkpoints

        return [checkpoint for checkpoint in workflow_execution.checkpoints if checkpoint.timestamp <= timestamp]
