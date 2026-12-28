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

"""What a sub-assistant build passes down and returns up (STR-4, AR-5, spec rule 6).

The channel a root is built for, the policy resolved once per assistant, the build context handed to each
sub-assistant and the handle a build returns. ``assistant_engine_builder`` builds the trees from these.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from codemie.core.models import ToolCallPolicy
from codemie.service.file_service.shared_file_text import SharedFileText
from codemie.service.llm.model_check import ModelCheck


class BuildChannel(str, Enum):
    """The channel a root agent is built for; it decides whether the run's pause can be resumed."""

    STREAM = "stream"
    RESUME = "resume"
    HEDGED = "hedged"
    SYNC = "sync"
    BACKGROUND = "background"
    WORKFLOW = "workflow"
    A2A = "a2a"
    HEALTH_CHECK = "health_check"

    @property
    def can_resume_pause(self) -> bool:
        """True where the caller streams the agent and a paused run can be decided and resumed."""
        return self in (BuildChannel.STREAM, BuildChannel.RESUME, BuildChannel.HEDGED)


@dataclass(frozen=True)
class ResolvedToolPolicy:
    """The effective tool-call policy of one assistant, resolved once per build."""

    policy: ToolCallPolicy
    requires_confirmation: bool


@dataclass(frozen=True)
class SubagentBuildContext:
    """What a build passes down to the sub-assistants it builds (STR-4).

    ``can_resume_pause`` says whether the run can be resumed (a resumable channel with history on). Where it
    cannot, every gate of the tree answers the calls needing confirmation as unavailable instead of pausing.

    ``shared_file_text`` is the request-scoped holder of converted file text. Only ``root()`` creates it and
    ``child()`` passes the same object down, so the children of one request convert a file once. A bare context
    has none and its builds convert per call. The root build runs on a worker thread: ``build_agent_handle``
    is called from synchronous handlers (FastAPI runs those in its thread pool) and the child builds run in the
    ``subagent-build`` pool. The holder uses ``threading.Lock``, so a root build on an event-loop thread would
    block the loop while another thread converts the same file.

    ``model_check`` names the project whose models the whole tree may use: the workflow's in a workflow run.
    Without it each assistant of the tree follows its own project.
    """

    can_resume_pause: bool = False
    shared_file_text: SharedFileText | None = field(default=None, compare=False, repr=False)
    model_check: ModelCheck | None = None

    @classmethod
    def root(
        cls,
        channel: BuildChannel | None = None,
        save_history: bool = True,
        model_check: ModelCheck | None = None,
    ) -> SubagentBuildContext:
        """Root context of a build for ``channel``; a run without a channel or with history off cannot resume."""
        return cls(
            can_resume_pause=channel is not None and channel.can_resume_pause and save_history,
            shared_file_text=SharedFileText(),
            model_check=model_check,
        )

    def child(self) -> SubagentBuildContext:
        """Context for a sub-assistant of this one."""
        return SubagentBuildContext(
            can_resume_pause=self.can_resume_pause,
            shared_file_text=self.shared_file_text,
            model_check=self.model_check,
        )


@dataclass(frozen=True)
class SubagentHandle:
    """What a sub-assistant build returns up to its parent.

    ``agent`` is the built agent instance (``LangGraphAgent`` for LangGraph builds); ``executor`` is its
    compiled graph, which the parent hands to the supervisor.
    """

    agent: Any
    executor: Any
    tree_requires_confirmation: bool
    name: str = ""
    description: str = ""


def built_subagent_descriptions(handles: list[SubagentHandle], descriptions: dict[str, str]) -> dict[str, str]:
    """Descriptions of the built sub-assistants only, keyed by the name each was built under (AR-5)."""
    return {
        handle.name: descriptions.get(handle.name) or handle.description or f"Assistant {handle.name}"
        for handle in handles
        if handle.name
    }
