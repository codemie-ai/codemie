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

"""Turn fencing of the end-of-turn history write.

After a listener connection loss another process may take a turn this process claimed (``turns``). The end-of-turn
write of such a turn then commits only while the conversation row still holds that turn; writes of generations that
claimed no turn, and in-progress writes, are unchanged.
"""

from __future__ import annotations

from codemie.configs import logger
from codemie.rest_api.models.conversation import Conversation, TurnFenced
from codemie.service.conversation import turns


def update_unless_fenced(conversation: Conversation, request_id: str | None, *, in_progress: bool) -> bool:
    """Write ``conversation`` (``update``); whether it was written. False only for the end-of-turn write of a turn
    this process claimed whose row holds another turn or none: nothing is written then."""
    if not in_progress and request_id and turns.owned(request_id) is not None:
        conversation.expect_turn(request_id)
    try:
        conversation.update()
    except TurnFenced:
        logger.warning(
            f"Skipped the end-of-turn history write of turn {request_id} in conversation {conversation.id}: "
            "the conversation no longer holds that turn"
        )
        return False
    finally:
        conversation.expect_turn(None)
    return True
