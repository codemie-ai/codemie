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

"""The kinds of the stored session events, one name each: the runtime's (contract 8639cfa), the gateway's and the
backend's own. Every CodeMinion module takes a kind from here instead of writing its literal. The outbox message kinds
(``session.*`` the backend sends) are in ``channel.outbox``."""

from __future__ import annotations

# The agent's turn.
AGENT_START = "agent.start"
AGENT_UPDATE = "agent.update"
AGENT_TURN_END = "agent.turn_end"
AGENT_QUESTION = "agent.question"
AGENT_STATE = "agent.state"

# The host and the session lifecycle.
SETUP_LOG = "setup.log"
SETUP_DONE = "setup.done"
SETUP_PHASE = "setup.phase"
SESSION_PHASE = "session.phase"
SESSION_STOPPED = "session.stopped"
MESSAGE_REFUSED = "message.refused"
RESET_DONE = "session.reset.done"  # the host forgot its agent session (the answer to ``session.reset``)
PROCESS_STARTED = "process.started"
PROCESS_ENDED = "process.ended"

# Background tasks and autonomous post-turn deliveries.
BACKGROUND_TASK_STARTED = "background.task.started"
BACKGROUND_TASK_EVENT = "background.task.event"
BACKGROUND_TASK_ENDED = "background.task.ended"
BACKGROUND_TURN_STARTED = "background.turn.started"
BACKGROUND_TURN_ENDED = "background.turn.ended"

# Approvals and the integration gateway.
APPROVAL_REQUESTED = "approval.requested"
APPROVAL_DECIDED = "approval.decided"
GATEWAY_DECISION = "gateway.decision"
GATEWAY_SUMMARY = "gateway.summary"

# Backend-only kinds (never on the host channel).
USER_MESSAGE = "user.message"
USER_ANSWER = "user.answer"
SESSION_STATUS = "session.status"
LLM_REFUSED = "llm.refused"
QUOTA_WARNING = "quota.warning"
BACKGROUND_EVENT_IGNORED = "background.event.ignored"

BACKEND_ONLY_KINDS: frozenset[str] = frozenset(
    {
        USER_MESSAGE,
        USER_ANSWER,
        SESSION_STATUS,
        LLM_REFUSED,
        QUOTA_WARNING,
        BACKGROUND_EVENT_IGNORED,
    }
)


def is_shutdown_turn_end(kind: str, payload: object) -> bool:
    """A turn end the runtime emits when its sandbox shuts down (``stopReason: cancelled``): it answers nothing, so it
    never closes a question the agent is waiting on."""
    return kind == AGENT_TURN_END and isinstance(payload, dict) and payload.get("stopReason") == "cancelled"
