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

"""conversation_decisions: one table for every human decision of a conversation (EPMCDME-17754)

Revision ID: 5c2f8a1d7e94
Revises: 22f1d8cff3dc
Create Date: 2026-12-03 10:00:00.000000

Creates ``conversation_decisions``, the shared store of every kind's human decisions, and moves the shown calls of the
waiting assistant pauses into it (``conversation_pending_tool_calls.items``: each becomes a pending row of the pause's
new ``group_id``; the calls the policy decided alone move to ``payload.auto_items``; ``payload.pause_group`` marks the
pause as moved). ``items`` is kept.

A pause moves only when every shown call has a ``thought_id`` and no two of them share one (the pending rows are keyed
on it). Any other pause is left untouched as a legacy row (no ``group_id``, no marker) and stays readable from
``items``; the upgrade logs how many pauses it moved and how many it skipped.

``session_id`` is a plain column (the CodeMinion session delete hook removes a session's rows); its indexes are keyed
on ``session_id IS NOT NULL``.

The downgrade first ends every pause that already has an ``approved`` or ``denied`` decision: the backend it returns
to cannot see the decision table, so such a pause would wait again for a call that was decided. Its waiting steps become
Cancelled and its row is deleted, as ``cancel_pause`` does. Then it drops ``group_id`` and the table; ``items`` was never
dropped, so nothing else is rebuilt. Run it with the pods of the new code stopped.
"""

import logging
from typing import Any, Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "5c2f8a1d7e94"
down_revision: Union[str, None] = "22f1d8cff3dc"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

logger = logging.getLogger(__name__)

DECISIONS = "conversation_decisions"
PAUSES = "conversation_pending_tool_calls"

PENDING_SQL = "state = 'pending'"
OPEN_SQL = "state IN ('pending', 'approved')"
SESSION_PENDING_SQL = "state = 'pending' AND session_id IS NOT NULL"
SESSION_OPEN_SQL = "session_id IS NOT NULL AND state IN ('pending', 'approved')"

# A shown call of a pause: neither auto-allowed nor auto-denied.
_SHOWN = (
    "NOT COALESCE((t.item->>'auto_allowed')::boolean, false) AND NOT COALESCE((t.item->>'auto_denied')::boolean, false)"
)

# A pause whose shown calls can all become pending rows: each has a thought_id (the row's subject_key) and none
# shares it with another (the pending rows of a conversation are unique by subject_key).
_MOVABLE = f"""
NOT EXISTS (
    SELECT 1 FROM jsonb_array_elements(COALESCE(p.items, '[]'::jsonb)) AS t(item)
    WHERE {_SHOWN} AND t.item->>'thought_id' IS NULL
)
AND (
    SELECT count(*) = count(DISTINCT t.item->>'thought_id')
    FROM jsonb_array_elements(COALESCE(p.items, '[]'::jsonb)) AS t(item)
    WHERE {_SHOWN}
)
"""

GROUP_PAUSES = f"UPDATE {PAUSES} p SET group_id = gen_random_uuid()::text WHERE {_MOVABLE}"

MOVE_PAUSE_CALLS = f"""
INSERT INTO {DECISIONS} (
    id, conversation_id, group_id, source, turn_index, action, subject, subject_key, state,
    created_at, assistant_id, source_ref
)
SELECT
    gen_random_uuid()::text,
    p.conversation_id,
    p.group_id,
    'assistant',
    p.history_index,
    COALESCE(t.item->'event'->>'tool_name', ''),
    CASE WHEN jsonb_typeof(t.item->'event'->'tool_args') = 'object' THEN t.item->'event'->'tool_args'
         ELSE '{{}}'::jsonb END,
    t.item->>'thought_id',
    'pending',
    timezone('UTC', now()),
    NULLIF(p.root_assistant_id, ''),
    jsonb_build_object(
        'position', t.ord - 1,
        'card', t.item->'event',
        'item', t.item - 'event'
    )
FROM {PAUSES} p
CROSS JOIN LATERAL jsonb_array_elements(COALESCE(p.items, '[]'::jsonb)) WITH ORDINALITY AS t(item, ord)
WHERE p.group_id IS NOT NULL AND {_SHOWN}
"""

MOVE_AUTO_ITEMS = f"""
UPDATE {PAUSES} p SET payload = COALESCE(p.payload, '{{}}'::jsonb) || jsonb_build_object(
    'pause_group', p.group_id,
    'auto_items',
    COALESCE((
        SELECT jsonb_agg(jsonb_build_object('position', t.ord - 1, 'item', t.item) ORDER BY t.ord)
        FROM jsonb_array_elements(COALESCE(p.items, '[]'::jsonb)) WITH ORDINALITY AS t(item, ord)
        WHERE NOT ({_SHOWN})
    ), '[]'::jsonb)
)
WHERE p.group_id IS NOT NULL
"""

COUNT_PAUSES = f"SELECT count(group_id), count(*) - count(group_id) FROM {PAUSES}"

# TO-DO-DROP-ITEMS: ``conversation_pending_tool_calls.items`` is dropped in a later release. That release ends the
# legacy rows still present (pauses without ``group_id``) as cancelled pauses: it deletes the row and cancels the
# waiting steps, as ``cancel_pause`` does. It also removes the new-form predicate, the dual-write of ``items`` and the
# orphan cleanup.


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        DECISIONS,
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("conversation_id", sa.String(), nullable=True),
        sa.Column("group_id", sa.String(), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("turn_index", sa.Integer(), nullable=True),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("access", sa.String(length=16), nullable=True),
        sa.Column("subject", postgresql.JSONB(), nullable=False),
        sa.Column("subject_key", sa.Text(), nullable=False),
        sa.Column("preview", postgresql.JSONB(), nullable=True),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("decided_by", sa.String(), nullable=True),
        sa.Column("decided_at", sa.DateTime(), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("consumed_at", sa.DateTime(), nullable=True),
        sa.Column("consumed_by", sa.String(), nullable=True),
        sa.Column("session_id", sa.String(), nullable=True),
        sa.Column("assistant_id", sa.String(), nullable=True),
        sa.Column("source_ref", postgresql.JSONB(), nullable=True),
        sa.ForeignKeyConstraint(["conversation_id"], ["conversations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_conversation_decisions_conversation_pending",
        DECISIONS,
        ["conversation_id", "subject_key"],
        unique=True,
        postgresql_where=sa.text(PENDING_SQL),
    )
    op.create_index(
        "uq_conversation_decisions_session_pending",
        DECISIONS,
        ["session_id", "subject_key"],
        unique=True,
        postgresql_where=sa.text(SESSION_PENDING_SQL),
    )
    op.create_index(
        "ix_conversation_decisions_session_open",
        DECISIONS,
        ["session_id", "subject_key"],
        postgresql_where=sa.text(SESSION_OPEN_SQL),
    )
    op.create_index(
        "ix_conversation_decisions_conversation_open",
        DECISIONS,
        ["conversation_id"],
        postgresql_where=sa.text(OPEN_SQL),
    )
    op.create_index("ix_conversation_decisions_group_id", DECISIONS, ["group_id"])
    op.create_index("ix_conversation_decisions_session_id", DECISIONS, ["session_id"])

    op.add_column(PAUSES, sa.Column("group_id", sa.String(), nullable=True))
    op.execute(GROUP_PAUSES)
    op.execute(MOVE_PAUSE_CALLS)
    op.execute(MOVE_AUTO_ITEMS)
    moved, skipped = op.get_bind().execute(sa.text(COUNT_PAUSES)).one()
    logger.info("conversation_pending_tool_calls: moved=%d skipped=%d", moved, skipped)


# The text of a Cancelled step. A copy on purpose: a migration does not import runtime code.
_CANCELLED_MESSAGE = "Tool call was cancelled without a decision."
# Conversations read or written per round trip, by primary key. Small: a history can take megabytes.
_BATCH_SIZE = 50
# The states of a decision that was taken: the older code knows nothing of them.
_TAKEN_STATES = ("approved", "denied")


def _cancel_waiting_steps(thoughts: Any) -> Any:
    """The thoughts with every step still waiting (``interrupted``), at any depth, turned into a Cancelled one."""
    if not isinstance(thoughts, list):
        return thoughts
    result = []
    for thought in thoughts:
        if isinstance(thought, dict):
            if thought.get("interrupted") is True:
                thought = {
                    **thought,
                    "interrupted": False,
                    "aborted": True,
                    "in_progress": False,
                    "message": _CANCELLED_MESSAGE,
                }
            if isinstance(thought.get("children"), list):
                thought = {**thought, "children": _cancel_waiting_steps(thought["children"])}
        result.append(thought)
    return result


def _cancelled_history(history: Any) -> list[Any]:
    """The history with the waiting steps of its last Assistant entry Cancelled; every other entry is unchanged."""
    entries = list(history) if isinstance(history, list) else []
    for index in range(len(entries) - 1, -1, -1):
        entry = entries[index]
        if isinstance(entry, dict) and entry.get("role") == "Assistant":
            entries[index] = {**entry, "thoughts": _cancel_waiting_steps(entry.get("thoughts"))}
            break
    return entries


def _end_half_decided_pauses(connection: sa.engine.Connection, batch_size: int = _BATCH_SIZE) -> None:
    """End every pause of the new form (its ``payload.pause_group`` names its group) that has a taken decision: cancel its waiting steps, then delete the pause row.

    The conversations are read in batches ordered by id (keyset), a history is written back only when it changed.
    """
    conversations = sa.table("conversations", sa.column("id"), sa.column("history", postgresql.JSONB))
    pauses = sa.table(
        PAUSES,
        sa.column("conversation_id"),
        sa.column("group_id"),
        sa.column("payload", postgresql.JSONB),
    )
    decisions = sa.table(DECISIONS, sa.column("group_id"), sa.column("state"))
    taken = sa.exists().where(decisions.c.group_id == pauses.c.group_id, decisions.c.state.in_(_TAKEN_STATES))
    half_decided = (
        sa.select(conversations.c.id, conversations.c.history)
        .join(pauses, pauses.c.conversation_id == conversations.c.id)
        .where(pauses.c.group_id.is_not(None), pauses.c.payload["pause_group"].astext == pauses.c.group_id, taken)
    )
    last_id = None
    while True:
        batch = half_decided if last_id is None else half_decided.where(conversations.c.id > last_id)
        rows = connection.execute(batch.order_by(conversations.c.id).limit(batch_size)).all()
        if not rows:
            break
        for conversation_id, history in rows:
            cancelled = _cancelled_history(history)
            if isinstance(history, list) and cancelled != history:
                connection.execute(
                    sa.update(conversations).where(conversations.c.id == conversation_id).values(history=cancelled)
                )
            connection.execute(sa.delete(pauses).where(pauses.c.conversation_id == conversation_id))
        last_id = rows[-1][0]


def downgrade() -> None:
    _end_half_decided_pauses(op.get_bind())
    op.drop_column(PAUSES, "group_id")
    op.drop_table(DECISIONS)
