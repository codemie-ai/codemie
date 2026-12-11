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

"""A CodeMinion approval row (a ``conversation_decisions`` row of source ``codeminion``) from the approval's terms."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import Column, MetaData, String, Table

from codemie.rest_api.models.conversation_decision import ConversationDecision, DecisionSource, utcnow

_ACCESS = {"http_read": "read"}


def approval_row(  # noqa: PLR0913 - every column a test may set, by the approval's own names
    *,
    id: str | None = None,  # noqa: A002 - the column's name
    session_id: str | None = None,
    kind: str = "git_push",
    scope: dict[str, Any] | None = None,
    scope_hash: str = "h",
    state: str = "pending",
    caller: str | None = None,
    route: str | None = None,
    tool_call_id: str | None = None,
    requested_ordinal: int | None = None,
    request_preview: dict[str, Any] | None = None,
    conversation_id: str | None = None,
    assistant_id: str | None = None,
    turn_index: int | None = None,
    created_at: datetime | None = None,
    decided_by: str | None = None,
    decided_at: datetime | None = None,
    expires_at: datetime | None = None,
    consumed_at: datetime | None = None,
    consumed_by_request_id: str | None = None,
) -> ConversationDecision:
    approval_id = id or f"apr-{uuid4().hex}"
    ref = {"caller": caller, "route": route, "tool_call_id": tool_call_id, "requested_ordinal": requested_ordinal}
    return ConversationDecision(
        id=approval_id,
        conversation_id=conversation_id,
        group_id=approval_id,
        source=DecisionSource.CODEMINION,
        turn_index=turn_index,
        action=str(kind),
        access=_ACCESS.get(str(kind), "write"),
        subject=scope if scope is not None else {},
        subject_key=scope_hash,
        preview=request_preview,
        state=str(state),
        created_at=created_at or utcnow(),
        decided_by=decided_by,
        decided_at=decided_at,
        expires_at=expires_at,
        consumed_at=consumed_at,
        consumed_by=consumed_by_request_id,
        session_id=session_id,
        assistant_id=assistant_id,
        source_ref={key: value for key, value in ref.items() if value is not None},
    )


# The conversations table the decisions' foreign key names, reduced to its key: enough for sqlite (which checks the
# parent table exists) and for a throwaway Postgres schema, without the real table's columns.
CONVERSATIONS_STUB = Table("conversations", MetaData(), Column("id", String, primary_key=True))
# What a test creates to store approvals: the stub conversations table, then the decisions table.
DECISION_TABLES = [CONVERSATIONS_STUB, ConversationDecision.__table__]
# The same without CodeMinions tables of its own: the sessions table the decisions' other foreign key names, reduced
# to its key, for a test of assistant decisions only.
SESSIONS_STUB = Table("codeminions_sessions", MetaData(), Column("id", String, primary_key=True))
STANDALONE_DECISION_TABLES = [CONVERSATIONS_STUB, SESSIONS_STUB, ConversationDecision.__table__]
