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

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from codemie.agents.tool_confirmation.models import (
    AppliedDecision,
    DecisionItem,
    StoredPendingToolCall,
)
from codemie.chains.base import Thought
from codemie.core.constants import ChatRole
from codemie.core.tool_step_states import cancel_waiting_steps
from codemie.repository.conversation_pause_repository import PAUSE_GROUP_KEY, ConversationPauseRepository, PauseRead
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.models.conversation_decision import ConversationDecision, DecisionSource, DecisionState, utcnow

# The pause payload key of the calls the policy decided on its own: never shown, so never a decision row.
AUTO_ITEMS_KEY = "auto_items"
# Who a resume marks the calls of its pause used by.
RESUME_CONSUMER = "tool-call-resume"
_RECORDED: dict[str, str] = {
    DecisionState.APPROVED: "allow",
    DecisionState.CONSUMED: "allow",
    DecisionState.DENIED: "deny",
}


@dataclass
class ConsumedPause:
    """What a resume consumed, kept by the caller so a startup that fails can put it back (``restore``).

    ``ConversationCheckpointService.consume`` fills it the moment the consume returns, so a failure later in the same
    request still finds it; an empty one (no pause was consumed) restores nothing.
    """

    conversation_id: str = ""
    consumed_by: str = ""
    read: PauseRead | None = None


class ConversationCheckpointService:
    """The pause lifecycle over ``ConversationPauseRepository``: the pending row and the deletes of checkpoint rows.

    The graph state lives in ``conversation_checkpoints`` (read and written by ``ConversationCheckpointSaver``
    directly), the pause's graph link in ``conversation_pending_tool_calls`` and each shown call in
    ``conversation_decisions`` (one group per pause). ``StoredPendingToolCall`` is the pause as its resume reads it,
    put together from the two. A pause also keeps every call in ``items``, the form the previous release reads, and a
    legacy pause (one that release wrote) is read from ``items`` alone. Every write is one transaction on those tables,
    except the ordinary ``Conversation`` save of cancelled steps.
    """

    @staticmethod
    def _repository() -> ConversationPauseRepository:
        return ConversationPauseRepository()

    # --- pending row ---------------------------------------------------------------------------------------

    def get_pending(self, conversation_id: str) -> StoredPendingToolCall | None:
        """The conversation's pause, or None when it has none."""
        read = self._repository().get_pending(conversation_id)
        return _assembled(read) if read is not None else None

    def write_pause(self, conversation_id: str, record: StoredPendingToolCall) -> None:
        """Store a pause in one transaction, replacing the conversation's pause: its row, and one pending decision row
        per shown call under a new group.

        The row also carries every call in ``items`` (the previous release's ``DecisionItem`` list) and the new-form
        marker ``payload["pause_group"]``. TO-DO-DROP-ITEMS: both go with ``items``.
        """
        pause, decisions = _new_form(conversation_id, record)
        self._repository().write_pause(conversation_id, pause, decisions)

    def promote_legacy(self, conversation_id: str) -> bool:
        """Turn the conversation's legacy pause (an ``items``-only row an old pod wrote) into a new-form one, so its
        shown calls are decision rows. True when it did; False with no pause, a new-form one, or a legacy one whose
        shown calls cannot be rows (a call without a ``thought_id``, or two with the same one: it stays legacy).

        One transaction under a lock on the pause row, which re-checks the form first: of two concurrent calls
        exactly one promotes. TO-DO-DROP-ITEMS: goes with ``items``.
        """

        def build(row: dict[str, Any]) -> tuple[dict[str, Any], list[ConversationDecision]] | None:
            try:
                record = _assembled(PauseRead(row))
            except ValueError:  # an item that is not a call of today's shape
                return None
            shown = [item.thought_id for item in record.items if item.shown]
            if not shown or len(set(shown)) != len(shown):
                return None
            return _new_form(conversation_id, record)

        return self._repository().promote_legacy(conversation_id, build)

    def delete_checkpoints(self, conversation_id: str) -> int:
        """Delete the conversation's checkpoint rows only (a run's start); returns how many went."""
        return self._repository().delete_checkpoints(conversation_id)

    def consume(
        self,
        conversation_id: str,
        validate: Callable[[StoredPendingToolCall], list[AppliedDecision] | None],
        consumed_by: str = RESUME_CONSUMER,
        taken: ConsumedPause | None = None,
    ) -> StoredPendingToolCall | None:
        """Take the pause for a resume in one transaction (see ``ConversationPauseRepository.consume``).

        ``validate`` gets the pause and raises to refuse it, which leaves it as it was; it returns the action applied to
        each call (or None), and a call still pending takes it, so a resume whose body carries the decisions leaves
        them recorded. None when there is no pause (a lost race included). ``taken``, when given, is filled with what
        was consumed so ``restore`` can put it back.
        """

        def check(read: PauseRead) -> dict[str, str]:
            applied = validate(_assembled(read)) or []
            return {
                decision.item.thought_id: DecisionState.APPROVED if decision.action == "allow" else DecisionState.DENIED
                for decision in applied
                if decision.item.shown
            }

        read = self._repository().consume(conversation_id, check, consumed_by)
        if read is not None and taken is not None:
            taken.conversation_id, taken.consumed_by, taken.read = conversation_id, consumed_by, read
        return _assembled(read) if read is not None else None

    def restore(self, taken: ConsumedPause) -> bool:
        """Put back the pause a resume consumed when that resume failed before it began its stream: the pause row and
        the decision rows the consume used (see ``ConversationPauseRepository.restore``). False when nothing was
        consumed, a newer pause is there, or the checkpoint rows are gone."""
        if taken.read is None:
            return False
        return self._repository().restore(taken.conversation_id, taken.read, taken.consumed_by)

    def cancel_pause(self, conversation: Conversation) -> bool:
        """A new message arrived (rule 7): end a waiting pause and cancel the steps it leaves waiting.

        One ``DELETE ... RETURNING`` of the pending row. On a row its checkpoint rows go too and the still-waiting
        steps of every entry at its ``history_index`` become Cancelled. Without a row the still-waiting steps of the
        conversation's last assistant entry, whose pause is gone, become Cancelled. ``conversation`` is the one the
        turn start already loaded; it is saved with an ordinary ``update`` only when a step changed. Returns whether
        a pending row was found.
        """
        taken = self._repository().take_pause(conversation.id)
        if taken is None:
            self.cancel_stale_steps(conversation)
            return False
        entries = [m for m in conversation.history or [] if m.history_index == taken.get("history_index")]
        if _cancel_waiting_steps_of(entries):
            conversation.update()
        return True

    @staticmethod
    def cancel_stale_steps(conversation: Conversation) -> None:
        """Cancel the still-waiting steps of the last assistant entry, whose pause is gone (rule 7.2).

        Used with no pending row: by a new message and by a resume that found none (404), so a reload shows no
        Allow/Deny that only answers 404. Saves with an ordinary ``update`` only when a step changed.
        """
        last = next((m for m in reversed(conversation.history or []) if m.role == ChatRole.ASSISTANT.value), None)
        if last is not None and _cancel_waiting_steps_of([last]):
            conversation.update()

    def delete_checkpoints_if_no_pending(self, conversation_id: str) -> int:
        """Delete the checkpoint rows when the conversation has no pending row; returns how many went."""
        return self._repository().delete_checkpoints_if_no_pending(conversation_id)


def _new_form(conversation_id: str, record: StoredPendingToolCall) -> tuple[dict[str, Any], list[ConversationDecision]]:
    """The pause row and the decision rows (one pending row per shown call, under a new group) of a new-form pause:
    the one writer behind ``write_pause`` and ``promote_legacy``."""
    group_id = str(uuid4())
    dumped = record.model_dump(mode="json")
    positioned = list(enumerate(dumped["items"]))
    payload = {
        **(dumped["payload"] or {}),
        PAUSE_GROUP_KEY: group_id,
        AUTO_ITEMS_KEY: [
            {"position": position, "item": item}
            for position, (item, model) in enumerate(zip(dumped["items"], record.items, strict=True))
            if not model.shown
        ],
    }
    decisions = [
        _decision_row(conversation_id, group_id, record, position, item)
        for position, item in positioned
        if record.items[position].shown
    ]
    pause = {
        "group_id": group_id,
        "root_assistant_id": dumped["root_assistant_id"],
        "history_index": dumped["history_index"],
        "original_user_message": dumped["original_user_message"],
        "items": dumped["items"],
        "thoughts": dumped["thoughts"],
        "payload": payload,
    }
    return pause, decisions


def _cancel_waiting_steps_of(entries: list[Any]) -> bool:
    """Cancel the still-waiting steps of ``entries``; returns whether any step changed."""
    changed = False
    for message in entries:
        if not message.thoughts:
            continue
        thoughts = [thought.model_dump() for thought in message.thoughts]
        if cancel_waiting_steps(thoughts):
            message.thoughts = [Thought.model_validate(thought) for thought in thoughts]
            changed = True
    return changed


def _decision_row(
    conversation_id: str, group_id: str, record: StoredPendingToolCall, position: int, item: dict[str, Any]
) -> ConversationDecision:
    """The decision row of one shown call: its card is the pending event, the rest of the item is the graph link."""
    event = item["event"]
    model = record.items[position]
    recorded = record.decisions.get(model.thought_id)
    state = {"allow": DecisionState.APPROVED, "deny": DecisionState.DENIED}.get(recorded or "", DecisionState.PENDING)
    return ConversationDecision(
        conversation_id=conversation_id,
        group_id=group_id,
        source=DecisionSource.ASSISTANT,
        decided_at=utcnow() if state != DecisionState.PENDING else None,
        turn_index=record.history_index,
        action=str(event.get("tool_name") or ""),
        access=record.access.get(model.thought_id),
        subject=event.get("tool_args") if isinstance(event.get("tool_args"), dict) else {},
        subject_key=model.thought_id,
        state=state,
        assistant_id=record.root_assistant_id or None,
        source_ref={
            "position": position,
            "card": event,
            "item": {key: value for key, value in item.items() if key != "event"},
        },
    )


def _assembled_legacy(row: dict[str, Any], payload: dict[str, Any]) -> StoredPendingToolCall:
    """A legacy pause from its ``items``: no group and nothing recorded."""
    payload.pop(AUTO_ITEMS_KEY, None)
    return StoredPendingToolCall(
        items=[DecisionItem.model_validate(item) for item in row.get("items") or []],
        root_assistant_id=row.get("root_assistant_id") or "",
        history_index=row.get("history_index"),
        original_user_message=row.get("original_user_message") or "",
        thoughts=row.get("thoughts") or [],
        payload=payload,
    )


def _collect_decision(
    decision: ConversationDecision, decisions: dict[str, str], access: dict[str, str], ids: dict[str, str]
) -> tuple[int, DecisionItem]:
    """The positioned item of one decision row; records its id, decision and access under the item's thought id."""
    ref = decision.source_ref or {}
    item = DecisionItem.model_validate({**(ref.get("item") or {}), "event": ref.get("card")})
    ids[item.thought_id] = decision.id
    if decision.state in _RECORDED:
        decisions[item.thought_id] = _RECORDED[decision.state]
    if decision.access in ("read", "write"):
        access[item.thought_id] = decision.access
    return int(ref.get("position", 0)), item


def _assembled(read: PauseRead) -> StoredPendingToolCall:
    """The pause as its resume reads it: the row's columns, its calls in their order and the recorded decisions.

    A new-form pause (``read.group``) is put together from its decision rows and ``auto_items``; a legacy one from its
    ``items``, with no group and nothing recorded.
    """
    row = read.row
    payload = dict(row.get("payload") or {})
    payload.pop(PAUSE_GROUP_KEY, None)
    if read.group is None:
        return _assembled_legacy(row, payload)
    positioned: list[tuple[int, DecisionItem]] = [
        (entry["position"], DecisionItem.model_validate(entry["item"])) for entry in payload.pop(AUTO_ITEMS_KEY, [])
    ]
    decisions: dict[str, str] = {}
    access: dict[str, str] = {}
    ids: dict[str, str] = {}
    for decision in read.decisions:
        positioned.append(_collect_decision(decision, decisions, access, ids))
    return StoredPendingToolCall(
        items=[item for _, item in sorted(positioned, key=lambda pair: pair[0])],
        group_id=read.group,
        decision_ids=ids,
        root_assistant_id=row.get("root_assistant_id") or "",
        history_index=row.get("history_index"),
        original_user_message=row.get("original_user_message") or "",
        thoughts=row.get("thoughts") or [],
        payload=payload,
        decisions=decisions,
        access=access,
    )
