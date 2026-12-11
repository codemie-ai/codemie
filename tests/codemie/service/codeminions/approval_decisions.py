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

"""Deciding an approval in a test, the way the generic decision route does it: ``ConversationDecisionRepository.decide``
with ``decided_in`` as its completion, then the decision hook."""

from __future__ import annotations

from codemie.service.codeminions.approvals import (
    ApprovalAction,
    ApprovalService,
    ApprovalState,
    ApprovalView,
    decided_in,
)

_STATES = {"allow": ApprovalState.APPROVED, "deny": ApprovalState.DENIED}


def record(
    service: ApprovalService, session_id: str, approval_id: str, action: ApprovalAction, decided_by: str
) -> ApprovalView:
    """The decision committed with its ``approval.decided`` event; the hook is not run."""
    decided = service._approvals.decisions.decide(
        approval_id,
        _STATES[action],
        decided_by,
        session_id=session_id,
        on_group_complete=lambda db, group: decided_in(db, group[0]),
    )
    assert decided.status == "recorded", decided.status
    assert isinstance(decided.extra, ApprovalView)
    return decided.extra


async def decide(
    service: ApprovalService, session_id: str, approval_id: str, action: ApprovalAction, decided_by: str
) -> ApprovalView:
    """``record``, then the decision hook."""
    view = record(service, session_id, approval_id, action, decided_by)
    await service.notify(view)
    return view
