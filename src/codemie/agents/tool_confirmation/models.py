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

from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, field_validator

from codemie.core.tool_call_pending import PendingCallLocation, ToolCallPendingEvent  # noqa: F401


class DecisionItem(BaseModel):
    """One call of a pause."""

    thought_id: str
    tool_call_id: str
    location_key: str
    checkpoint_ns: str
    event: ToolCallPendingEvent
    # Allowed by the policy when the pause was written (approve-for-me on a safe call): never shown to the user.
    auto_allowed: bool = False
    # Denied by a decision the gate carried from an earlier pause: never shown, and resumed as a deny.
    auto_denied: bool = False

    @property
    def shown(self) -> bool:
        """The user decides this call; an auto-allowed or auto-denied one is never shown."""
        return not (self.auto_allowed or self.auto_denied)


class StoredPendingToolCall(BaseModel):
    """A pause as its resume reads it: the pending row with the decision rows of its group.

    ``thoughts`` is the snapshot of the generator's thoughts, with every shown call's waiting step.
    ``payload`` carries ``carried_ids``: the allowed steps of an earlier pause still running at this one.
    ``decisions`` maps a shown item's ``thought_id`` to the ``allow`` or ``deny`` recorded on its decision row (one at
    a time, through the conversation's decide route); a new pause starts with none.
    ``access`` maps an item's ``thought_id`` to ``read`` (its tool called it safe when the pause was written) or
    ``write``; an item without one has unknown access.
    ``group_id`` is the pause's group of decision rows and ``decision_ids`` maps a shown item's ``thought_id`` to its
    row; both are set on a pause read back from storage.
    """

    items: list[DecisionItem]
    group_id: str | None = None
    decision_ids: dict[str, str] = {}
    root_assistant_id: str
    history_index: int | None = None
    original_user_message: str
    thoughts: list[dict[str, Any]]
    payload: dict[str, Any]
    decisions: dict[str, Literal["allow", "deny"]] = {}
    access: dict[str, Literal["read", "write"]] = {}

    @field_validator("decisions", "access", mode="before")
    @classmethod
    def _empty_when_null(cls, value: Any) -> Any:
        """A row written before the column existed holds NULL: nothing recorded."""
        return {} if value is None else value

    def shown_items(self) -> list[DecisionItem]:
        return [item for item in self.items if item.shown]

    def decisions_complete(self) -> bool:
        """Every shown item has a recorded decision."""
        return all(item.thought_id in self.decisions for item in self.shown_items())

    def recorded_applied(self) -> "list[AppliedDecision]":
        """Every item paired with its recorded action, for a resume whose body carries no decisions.

        Raises:
            ValueError: a shown item has no recorded decision
        """
        return applied_decisions(self.items, dict(self.decisions))


@dataclass(frozen=True)
class AppliedDecision:
    """One call of a pause with the action the resume applies to it (an auto-allowed call counts as ``allow``)."""

    item: DecisionItem
    action: Literal["allow", "deny"]


def applied_decisions(items: list[DecisionItem], requested: dict[str, str]) -> list[AppliedDecision]:
    """Pair every item of a pause with its action.

    ``requested`` maps a shown item's ``thought_id`` to ``allow`` or ``deny``; an auto-allowed item is not in it
    and allows. The set of ids is the caller's to validate; a shown item without an entry is never given a
    decision here.

    Raises:
        ValueError: a shown item has no entry in ``requested``
    """
    applied: list[AppliedDecision] = []
    for item in items:
        if item.auto_allowed:
            applied.append(AppliedDecision(item, "allow"))
            continue
        if item.auto_denied:
            applied.append(AppliedDecision(item, "deny"))
            continue
        if item.thought_id not in requested:
            raise ValueError(f"No decision requested for the shown call {item.thought_id}.")
        applied.append(AppliedDecision(item, "allow" if requested[item.thought_id] == "allow" else "deny"))
    return applied
