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

"""One human decision of a conversation: an assistant tool call waiting for allow/deny, or a CodeMinion approval.

Both kinds share the row and its life: ``pending`` -> ``approved`` / ``denied`` / ``expired`` / ``cancelled``, and an
approved row -> ``consumed`` once used. Rows are never purged; they go with their conversation.

- ``group_id``: the set decided together. An assistant pause is one group (its resume waits for every row of it); a
  CodeMinion approval is a group of its own (its id).
- ``action``: the tool name, or the approval kind (``git_push``, ``http_write``, ``http_read``).
- ``subject``: the tool arguments, or the approval scope. ``subject_key``: the step id of the call, or the scope hash.
- ``preview``: the display-only request preview of a CodeMinion approval (shown to the owner, redacted at read).
- ``expires_at``: when an approval lapses (an approved row past it is shown ``expired``); none for an assistant call.
- ``session_id``: the source's session, no foreign key (none for an assistant call). ``assistant_id``: the
  assistant that asked.
- ``source_ref``: what only the source reads back: the paused call's link to its graph (assistant), the gateway
  caller, route, tool call id and request ordinal (CodeMinion). An optional ``card`` holds the card shown for the row.

Timestamps are naive UTC.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import uuid4

from sqlalchemy import Column, ForeignKey, Index, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

DECISIONS_TABLE = "conversation_decisions"
ONE_PENDING_PER_CONVERSATION_INDEX = "uq_conversation_decisions_conversation_pending"
ONE_PENDING_PER_SESSION_INDEX = "uq_conversation_decisions_session_pending"
SESSION_OPEN_INDEX = "ix_conversation_decisions_session_open"
CONVERSATION_OPEN_INDEX = "ix_conversation_decisions_conversation_open"
GROUP_INDEX = "ix_conversation_decisions_group_id"
SESSION_INDEX = "ix_conversation_decisions_session_id"

PENDING_SQL = "state = 'pending'"
OPEN_SQL = "state IN ('pending', 'approved')"
SESSION_PENDING_SQL = "state = 'pending' AND session_id IS NOT NULL"
SESSION_OPEN_SQL = "session_id IS NOT NULL AND state IN ('pending', 'approved')"


class DecisionState(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    EXPIRED = "expired"
    CANCELLED = "cancelled"
    CONSUMED = "consumed"


class DecisionSource(StrEnum):
    ASSISTANT = "assistant"
    # Other sources (a registered agent kind) store their own name: `source` is a free string.


class DecisionAccess(StrEnum):
    READ = "read"
    WRITE = "write"


def utcnow() -> datetime:
    """Naive UTC now, the timestamp form this table stores."""
    return datetime.now(UTC).replace(tzinfo=None)


def _new_id() -> str:
    return str(uuid4())


class ConversationDecision(SQLModel, table=True):
    """One human decision; at most one ``pending`` row per conversation (and per session) and subject key."""

    __tablename__ = DECISIONS_TABLE
    __table_args__ = (
        Index(
            ONE_PENDING_PER_CONVERSATION_INDEX,
            "conversation_id",
            "subject_key",
            unique=True,
            postgresql_where=text(PENDING_SQL),
            sqlite_where=text(PENDING_SQL),
        ),
        Index(
            ONE_PENDING_PER_SESSION_INDEX,
            "session_id",
            "subject_key",
            unique=True,
            postgresql_where=text(SESSION_PENDING_SQL),
            sqlite_where=text(SESSION_PENDING_SQL),
        ),
        Index(
            SESSION_OPEN_INDEX,
            "session_id",
            "subject_key",
            postgresql_where=text(SESSION_OPEN_SQL),
            sqlite_where=text(SESSION_OPEN_SQL),
        ),
        Index(
            CONVERSATION_OPEN_INDEX,
            "conversation_id",
            postgresql_where=text(OPEN_SQL),
            sqlite_where=text(OPEN_SQL),
        ),
        Index(GROUP_INDEX, "group_id"),
        Index(SESSION_INDEX, "session_id"),
    )

    id: str = Field(default_factory=_new_id, primary_key=True)
    conversation_id: str | None = Field(
        default=None,
        sa_column=Column("conversation_id", String, ForeignKey("conversations.id", ondelete="CASCADE"), nullable=True),
    )
    group_id: str = Field(sa_column=Column("group_id", String, nullable=False))
    source: str = Field(sa_column=Column("source", String(32), nullable=False))
    turn_index: int | None = Field(default=None)
    action: str = Field(sa_column=Column("action", Text, nullable=False))
    access: str | None = Field(default=None, sa_column=Column("access", String(16), nullable=True))
    subject: dict[str, Any] = Field(default_factory=dict, sa_column=Column("subject", JSONB, nullable=False))
    subject_key: str = Field(sa_column=Column("subject_key", Text, nullable=False))
    preview: dict[str, Any] | None = Field(default=None, sa_column=Column("preview", JSONB, nullable=True), repr=False)
    state: str = Field(default=DecisionState.PENDING, sa_column=Column("state", String(16), nullable=False))
    created_at: datetime = Field(default_factory=utcnow)
    decided_by: str | None = Field(default=None)
    decided_at: datetime | None = Field(default=None)
    expires_at: datetime | None = Field(default=None)
    consumed_at: datetime | None = Field(default=None)
    consumed_by: str | None = Field(default=None)
    session_id: str | None = Field(
        default=None,
        sa_column=Column("session_id", String, nullable=True),
    )
    assistant_id: str | None = Field(default=None)
    source_ref: dict[str, Any] | None = Field(default=None, sa_column=Column("source_ref", JSONB, nullable=True))

    def ref(self, key: str) -> Any:
        """One value of ``source_ref``; None when the row has none."""
        return (self.source_ref or {}).get(key)
