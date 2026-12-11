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

"""Shared helpers for tests that run over real ``Conversation`` rows: the chat tables, the process engine's JSON
serializer, a store with the billing and monitoring side effects of ``upsert_chat_history`` stubbed, and readers of the
stored history."""

from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock, patch

from pydantic.deprecated.json import pydantic_encoder
from sqlmodel import Session

from codemie.rest_api.models.conversation import Conversation, ConversationMetrics
from codemie.rest_api.models.share.shared_conversation import SharedConversation
from codemie.service.conversation_service import ConversationService

CONVERSATION = "c-1"
USER = "u-1"
ASSISTANT = "a-1"
TABLES = [Conversation.__table__, SharedConversation.__table__, ConversationMetrics.__table__]


def json_serializer(value: Any) -> str:
    """The process engine's serializer (``PostgresClient``): the history holds datetimes."""
    return json.dumps(value, default=pydantic_encoder)


def _workspace() -> MagicMock:
    workspace = MagicMock()
    workspace.turn_artifact_tokens.return_value = []
    return workspace


@contextmanager
def real_store(engine):
    """``Conversation`` reads and writes go to ``engine``; what ``upsert_chat_history`` does beyond the row is
    stubbed."""
    with (
        patch("codemie.clients.postgres.PostgresClient.get_engine", return_value=engine),
        patch("codemie.service.llm_service.utils.set_llm_context"),
        patch("codemie.service.conversation_service.ConversationMonitoringService.send_conversation_metric"),
        patch.object(ConversationService, "_emit_routing_metrics"),
        patch.object(ConversationService, "_schedule_naming_background_task"),
        patch("codemie.service.conversation_service.AgentWorkspaceService", return_value=_workspace()),
        patch("codemie.service.external_agent.turns.is_replay_v2_enabled", return_value=False),
    ):
        yield


def add_chat(engine, **overrides: Any) -> None:
    values = {
        "id": CONVERSATION,
        "conversation_id": CONVERSATION,
        "user_id": USER,
        "initial_assistant_id": ASSISTANT,
        "assistant_ids": [ASSISTANT],
        "conversation_name": "chat",
    }
    values.update(overrides)
    with Session(engine) as db:
        db.add(Conversation(**values))
        db.commit()


def stored_history(engine, conversation_id: str = CONVERSATION) -> list[dict[str, Any]]:
    """The stored messages as plain dicts, in stored order."""
    with Session(engine) as db:
        row = db.get(Conversation, conversation_id)
        return [message.model_dump(mode="json") for message in row.history] if row else []
