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

"""The bridge's single wiring point: everything the bridge plugs into the assistant side and the minion core.

`register` is idempotent; `rest_api/main.py` and `tests/conftest.py` call it at import, whatever the feature flag
says. The integration gateway app does not, because nothing in the gateway consults the registry.
"""

from __future__ import annotations

from codemie.service import conversation_hooks
from codemie.service.codeminions import wiring as core_wiring
from codemie.service.codeminions.channel import routing as core_routing
from codemie.service.codeminions.sessions import reconcile_channel as core_reconcile_channel
from codemie.service.codeminions.sessions import session_inserted as core_session_inserted
from codemie.service.codeminions_chat import wiring as chat_wiring
from codemie.service.codeminions_chat.assistant_kind import CODEMINION_KIND
from codemie.service.codeminions_chat.clear_participant import CodeMinionClear
from codemie.service.codeminions_chat.codeminion_turn_materializer import (
    CODEMINION_REF_KIND,
    materialize_codeminion_costs,
    materialize_codeminion_turns,
)
from codemie.service.codeminions_chat.feed_minion_decisions import MINION_DECISIONS, MinionDecisionHooks
from codemie.service.codeminions_chat.feed_minion_source import MINION_SOURCE, MinionFeedSource
from codemie.service.codeminions_chat import turn_claim
from codemie.service.codeminions_chat.turn_sender import MinionTurnSender
from codemie.service.conversation import clear_participants, decisions, feed_sources, history_materializer, turn_senders
from codemie.service.external_agent import kinds


def register() -> None:
    """Register the CodeMinion assistant kind, the ``codeminion`` history materializer (with its light, cost-only
    form), the feed's
    ``codeminion`` live source and ``codeminion`` decision hooks, the CodeMinion turn sender of the conversation
    send route (the three follow the CodeMinions flag at call time; it decides during its own turn), the liveness
    check of the CodeMinion's conversation turns (``turn_claim``), the conversation delete hook, the core
    wiring's two reconciler slots and the core's two turn claim slots (the claim right after a session insert and
    the reconcile pass's notice gate).

    Calling it again is harmless: the kind, the materializer, the two sources and the sender replace the earlier
    entries, the delete hook is registered once and the slots are set to the same builders.
    """
    kinds.register(CODEMINION_KIND)
    history_materializer.register(CODEMINION_REF_KIND, materialize_codeminion_turns, light=materialize_codeminion_costs)
    feed_sources.register(MINION_SOURCE, MinionFeedSource())
    decisions.register(MINION_DECISIONS, MinionDecisionHooks())
    sender = MinionTurnSender()
    turn_senders.register(CODEMINION_KIND.name, sender)
    turn_senders.register_live_feed(CODEMINION_KIND.name)
    turn_senders.allow_decisions_during_own_turn(MINION_SOURCE)
    turn_claim.register()
    clear_participants.register("codeminion", lambda _conversation: True, CodeMinionClear())
    conversation_hooks.on_deleted(chat_wiring.stop_sessions_of_deleted_chats)
    core_wiring.set_chat_stops_factory(chat_wiring.chat_stops_for)
    core_wiring.set_history_repairs_factory(chat_wiring.history_repairs_for)
    core_session_inserted.set_session_inserted_hook(turn_claim.claim_after_insert)
    core_reconcile_channel.set_notice_gate(turn_claim.notice_gate)
    core_routing.set_background_turn_claimer(turn_claim.claim_for_background)
