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

"""codeminions_schema: the CodeMinions tables and the CODEMINION assistant type (EPMCDME-17754)

Revision ID: 8b1d5e6f2a90
Revises: 3f7a91c2d4e8
Create Date: 2026-12-09 10:05:00.000000

Creates the CodeMinions tables and extends the tables they depend on.

* ``codeminions_sessions`` and ``codeminions_session_snapshots`` are joined both ways: the snapshot rows by
  ``session_id``, the session's ``snapshot_in_progress`` by ``fk_codeminions_sessions_snapshot_in_progress``, which is
  added once both tables exist.
* ``codeminions_bindings``, ``codeminions_channel_positions``, ``codeminions_owner_leases``, ``codeminions_outbox``,
  ``codeminions_event_counters`` and ``codeminions_turn_ends`` are keyed on a session; ``codeminions_projects`` stands
  alone.
* ``codeminions_session_events`` carries the partial indexes ``ix_codeminions_session_events_turn_kinds``,
  ``..._activity_kinds``, ``..._opener_kinds`` and ``..._agent_state`` and the expression index ``ix_codeminions_events_tool_call_id``.
* ``conversations`` gains ``history_tombstones``, a ``JSONB`` column that is ``NOT NULL`` and defaults to ``'[]'``.
* ``assistanttype`` gains the ``CODEMINION`` label; ``assistants`` and ``assistant_configurations`` gain the nullable
  ``codeminion`` ``JSONB`` column.

Transaction notes:

* The revision runs in the single transaction ``env.py`` opens for the whole upgrade. It first sets a 5 second
  ``lock_timeout``, which lasts until that transaction commits, so it also covers any later revision in the same run
  but not ``3f7a91c2d4e8``, which runs before it.
* The locks taken on ``conversations``, ``assistants`` and ``assistant_configurations`` are held until that commit too.
* ``ALTER TYPE ... ADD VALUE`` inside a transaction needs PostgreSQL 12 or later, and nothing in the same transaction
  uses the new value.
* The indexes are plain ``CREATE INDEX`` statements on new tables, neither ``CONCURRENTLY`` nor inside
  ``autocommit_block()``.

Downgrade drops the foreign key and the CodeMinions tables, moves ``CODEMINION`` assistants back to ``CODEMIE``,
removes the label while keeping every other label the database has, and drops the three added columns.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from alembic_postgresql_enum import TableReference
from sqlalchemy.dialects import postgresql

revision: str = "8b1d5e6f2a90"
down_revision: Union[str, None] = "3f7a91c2d4e8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SESSIONS = "codeminions_sessions"
SNAPSHOTS = "codeminions_session_snapshots"
BINDINGS = "codeminions_bindings"
EVENTS = "codeminions_session_events"
POSITIONS = "codeminions_channel_positions"
LEASES = "codeminions_owner_leases"
OUTBOX = "codeminions_outbox"
COUNTERS = "codeminions_event_counters"
PROJECTS = "codeminions_projects"
TURN_ENDS = "codeminions_turn_ends"

MARKER_FK = "fk_codeminions_sessions_snapshot_in_progress"
SINGLE_TAKING_INDEX = "uq_codeminions_session_snapshots_one_taking"
TAKING_ROW = "state = 'taking'"

PHASE_CHECK_SQL = (
    "(phase = 'work' OR state IN ('starting', 'stopping', 'stopped', 'failed')) "
    "AND (phase = 'setup' OR state <> 'starting')"
)
STEP_CHECK_SQL = (
    "(step_kind IS NULL) = (step_message_id IS NULL) "
    "AND (step_kind IS NULL) = (step_since IS NULL) "
    "AND (step_kind IS NULL) = (snapshot_step IS NULL) "
    "AND (snapshot_in_progress IS NULL OR (step_kind IS NOT NULL AND step_kind = 'session.checkpoint')) "
    "AND (step_kind IS NULL OR state NOT IN ('stopped', 'failed'))"
)
TRANSCRIPT_CHECK_SQL = "(transcript_generation IS NULL) = (transcript_seq IS NULL)"
ORIGIN_CHECK_SQL = "(origin = 'host' AND generation >= 1) OR (origin = 'gateway' AND generation = 0)"
EMPTY_PHASE_LISTS_SQL = """'{"setup": [], "work": []}'"""

TURN_KINDS_INDEX = "ix_codeminions_session_events_turn_kinds"
TURN_KINDS_SQL = "kind IN ('agent.turn_end', 'session.stopped', 'setup.done')"
ACTIVITY_KINDS_INDEX = "ix_codeminions_session_events_activity_kinds"
ACTIVITY_KINDS_SQL = (
    "kind IN ('user.message', 'user.answer', 'agent.turn_end', 'agent.question', "
    "'approval.requested', 'approval.decided')"
)
OPENER_KINDS_INDEX = "ix_codeminions_session_events_opener_kinds"
OPENER_KINDS_SQL = (
    "kind IN ('user.message', 'user.answer', 'approval.decided', 'agent.turn_end', 'session.stopped', "
    "'message.refused', 'session.status')"
)
AGENT_STATE_INDEX = "ix_codeminions_session_events_agent_state"
AGENT_STATE_SQL = "kind = 'agent.state'"
TOOL_CALL_INDEX = "ix_codeminions_events_tool_call_id"
TOOL_CALL_ID = "(payload->'update'->>'toolCallId')"
TOOL_CALL_KINDS_SQL = "kind = 'agent.update' AND payload->'update'->>'sessionUpdate' = 'tool_call'"

# (index name, table, columns, unique)
PLAIN_INDEXES = [
    ("ix_codeminions_sessions_user_id", SESSIONS, ["user_id"], False),
    ("ix_codeminions_sessions_state", SESSIONS, ["state"], False),
    ("ix_codeminions_sessions_assistant_id", SESSIONS, ["assistant_id"], False),
    ("ix_codeminions_sessions_conversation_id", SESSIONS, ["conversation_id"], True),
    ("ix_codeminions_session_snapshots_session_id", SNAPSHOTS, ["session_id"], False),
    ("ix_codeminions_bindings_session_id", BINDINGS, ["session_id"], False),
    ("ix_codeminions_bindings_actor_uid", BINDINGS, ["actor_uid"], False),
    ("ix_codeminions_outbox_session_id", OUTBOX, ["session_id"], False),
]

ASSISTANT_TYPE = "assistanttype"
CODEMINION_TYPE = "CODEMINION"
ASSISTANT_TYPE_LABELS_SQL = (
    "SELECT e.enumlabel FROM pg_enum e JOIN pg_type t ON t.oid = e.enumtypid "
    "JOIN pg_namespace n ON n.oid = t.typnamespace "
    f"WHERE t.typname = '{ASSISTANT_TYPE}' AND n.nspname = 'codemie' ORDER BY e.enumsortorder"
)
CODEMINION_COLUMN_TABLES = ("assistants", "assistant_configurations")


def _session_fk() -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(["session_id"], [f"{SESSIONS}.id"], ondelete="CASCADE")


def _create_sessions() -> None:
    op.create_table(
        SESSIONS,
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("user_id", sa.String(), nullable=False),
        sa.Column("task", sa.String(), nullable=False),
        sa.Column("configuration", postgresql.JSONB(), nullable=False),
        sa.Column("configuration_version", sa.Integer(), nullable=False),
        sa.Column("template", sa.String(), nullable=True),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("phase", sa.String(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("state_since", sa.DateTime(), nullable=False),
        sa.Column("stop_reason", sa.String(), nullable=True),
        sa.Column("snapshot_in_progress", sa.String(), nullable=True),
        sa.Column("snapshot_step", sa.String(), nullable=True),
        sa.Column("step_since", sa.DateTime(), nullable=True),
        sa.Column("continue_until", sa.DateTime(), nullable=True),
        sa.Column("project", sa.Text(), nullable=True),
        sa.Column("setting_ids", postgresql.JSONB(), nullable=False, server_default=sa.text(EMPTY_PHASE_LISTS_SQL)),
        sa.Column("revoked", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("step_kind", sa.String(), nullable=True),
        sa.Column("step_message_id", sa.String(), nullable=True),
        sa.Column("assistant_id", sa.String(), nullable=True),
        sa.Column("conversation_id", sa.String(), nullable=True),
        sa.Column("model", sa.String(), nullable=True),
        sa.Column("failure_reason", sa.String(length=64), nullable=True),
        sa.Column("recovery_snapshot_time", sa.DateTime(), nullable=True),
        sa.Column("recovered_at", sa.DateTime(), nullable=True),
        sa.Column("resuming_since", sa.DateTime(), nullable=True),
        sa.Column("current_turn_id", sa.String(), nullable=True),
        sa.Column("tool_call_policy", sa.String(), nullable=False, server_default="approve_for_me"),
        sa.Column("public_hosts", postgresql.JSONB(), nullable=False, server_default=sa.text(EMPTY_PHASE_LISTS_SQL)),
        sa.Column("stop_requested_reason", sa.Text(), nullable=True),
        sa.CheckConstraint(PHASE_CHECK_SQL, name="ck_codeminions_sessions_phase_invariant"),
        sa.CheckConstraint(STEP_CHECK_SQL, name="ck_codeminions_sessions_step_invariant"),
        sa.PrimaryKeyConstraint("id"),
    )


def _create_snapshots() -> None:
    op.create_table(
        SNAPSHOTS,
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("tag_name", sa.String(), nullable=False),
        sa.Column("uid", sa.String(), nullable=True),
        sa.Column("template_name", sa.String(), nullable=True),
        sa.Column("reason", sa.String(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("taken_at", sa.DateTime(), nullable=False),
        sa.Column("retain_until", sa.DateTime(), nullable=True),
        sa.Column("claimed_token_enc", sa.String(), nullable=True),
        sa.Column("checkpoint_generation", sa.Integer(), nullable=True),
        sa.Column("checkpoint_seq", sa.BigInteger(), nullable=True),
        sa.Column("contract_version", sa.Integer(), nullable=True),
        sa.Column("transcript_generation", sa.Integer(), nullable=True),
        sa.Column("transcript_seq", sa.BigInteger(), nullable=True),
        sa.CheckConstraint(TRANSCRIPT_CHECK_SQL, name="ck_codeminions_snapshots_transcript_position"),
        _session_fk(),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tag_name"),
    )


def _create_bindings() -> None:
    op.create_table(
        BINDINGS,
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("actor_name", sa.String(), nullable=False),
        sa.Column("actor_uid", sa.String(), nullable=True),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("ended_at", sa.DateTime(), nullable=True),
        sa.Column("token_enc", sa.String(), nullable=True),
        sa.Column("bound_session_id", sa.String(), nullable=True),
        sa.Column("claimed_at", sa.DateTime(), nullable=True),
        sa.Column("hello_due", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("source_snapshot_id", sa.String(), nullable=True),
        sa.Column("contract_version", sa.Integer(), nullable=True),
        _session_fk(),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("actor_name"),
    )


def _create_events() -> None:
    op.create_table(
        EVENTS,
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("seq", sa.BigInteger(), nullable=False),
        sa.Column("time", sa.Text(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("stored_at", sa.DateTime(), nullable=False),
        sa.Column("origin", sa.Text(), nullable=False),
        sa.Column("ordinal", sa.BigInteger(), nullable=False),
        sa.Column("turn_id", sa.String(), nullable=True),
        sa.CheckConstraint(ORIGIN_CHECK_SQL, name="ck_codeminions_session_events_origin_generation"),
        _session_fk(),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "session_id",
            "origin",
            "generation",
            "seq",
            name="uq_codeminions_session_events_session_origin_generation_seq",
        ),
        sa.UniqueConstraint("session_id", "ordinal", name="uq_codeminions_session_events_session_ordinal"),
    )
    op.create_index(TURN_KINDS_INDEX, EVENTS, ["session_id", "ordinal"], postgresql_where=sa.text(TURN_KINDS_SQL))
    op.create_index(
        ACTIVITY_KINDS_INDEX, EVENTS, ["session_id", "ordinal"], postgresql_where=sa.text(ACTIVITY_KINDS_SQL)
    )
    op.create_index(OPENER_KINDS_INDEX, EVENTS, ["session_id", "ordinal"], postgresql_where=sa.text(OPENER_KINDS_SQL))
    op.create_index(AGENT_STATE_INDEX, EVENTS, ["session_id", "ordinal"], postgresql_where=sa.text(AGENT_STATE_SQL))
    op.create_index(
        TOOL_CALL_INDEX, EVENTS, ["session_id", sa.text(TOOL_CALL_ID)], postgresql_where=sa.text(TOOL_CALL_KINDS_SQL)
    )


def _create_channel_tables() -> None:
    op.create_table(
        POSITIONS,
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("stream", sa.String(), nullable=False),
        sa.Column("stored_seq", sa.BigInteger(), nullable=False),
        sa.Column("acked_seq", sa.BigInteger(), nullable=False),
        sa.Column("retired_generation", sa.Integer(), nullable=True),
        sa.Column("retired_seq", sa.BigInteger(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        _session_fk(),
        sa.PrimaryKeyConstraint("session_id"),
    )
    op.create_table(
        LEASES,
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("owner_id", sa.String(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("epoch", sa.BigInteger(), nullable=False, server_default=sa.text("1")),
        _session_fk(),
        sa.PrimaryKeyConstraint("session_id"),
    )
    op.create_table(
        OUTBOX,
        sa.Column("ordinal", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("message_id", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("snapshot_id", sa.String(), nullable=True),
        sa.Column("covered_generation", sa.Integer(), nullable=True),
        sa.Column("covered_seq", sa.BigInteger(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        _session_fk(),
        sa.ForeignKeyConstraint(["snapshot_id"], [f"{SNAPSHOTS}.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("ordinal"),
        sa.UniqueConstraint("session_id", "message_id", name="uq_codeminions_outbox_session_message"),
    )
    op.create_table(
        COUNTERS,
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("next_ordinal", sa.BigInteger(), nullable=False),
        sa.Column("next_gateway_seq", sa.BigInteger(), nullable=False),
        _session_fk(),
        sa.PrimaryKeyConstraint("session_id"),
    )


def _create_projects_and_turn_ends() -> None:
    op.create_table(
        PROJECTS,
        sa.Column("project", sa.String(), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("updated_by", sa.String(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("project"),
    )
    op.create_table(
        TURN_ENDS,
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("turn_index", sa.Integer(), nullable=False),
        sa.Column("done_at", sa.DateTime(), nullable=False),
        _session_fk(),
        sa.PrimaryKeyConstraint("session_id", "turn_index"),
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")

    # Section B: the CodeMinions tables.
    _create_sessions()
    _create_snapshots()
    op.create_foreign_key(MARKER_FK, SESSIONS, SNAPSHOTS, ["snapshot_in_progress"], ["id"], ondelete="SET NULL")
    _create_bindings()
    _create_events()
    _create_channel_tables()
    _create_projects_and_turn_ends()
    for name, table, columns, unique in PLAIN_INDEXES:
        op.create_index(name, table, columns, unique=unique)
    op.create_index(SINGLE_TAKING_INDEX, SNAPSHOTS, ["session_id"], unique=True, postgresql_where=sa.text(TAKING_ROW))

    # Section A: the existing tables CodeMinions extends.
    op.add_column(
        "conversations",
        sa.Column("history_tombstones", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
    )
    op.execute(f"ALTER TYPE codemie.{ASSISTANT_TYPE} ADD VALUE IF NOT EXISTS '{CODEMINION_TYPE}'")
    for table in CODEMINION_COLUMN_TABLES:
        op.add_column(table, sa.Column("codeminion", postgresql.JSONB(astext_type=sa.Text()), nullable=True))


def _sync_assistant_types(new_values: list[str]) -> None:
    op.sync_enum_values(
        enum_schema="codemie",
        enum_name=ASSISTANT_TYPE,
        new_values=new_values,
        affected_columns=[
            TableReference(
                table_schema="codemie",
                table_name="assistants",
                column_name="type",
                existing_server_default="'CODEMIE'::assistanttype",
            )
        ],
        enum_values_to_rename=[],
    )


def downgrade() -> None:
    op.drop_constraint(MARKER_FK, SESSIONS, type_="foreignkey")
    for table in (TURN_ENDS, PROJECTS, COUNTERS, OUTBOX, LEASES, POSITIONS, EVENTS, BINDINGS, SNAPSHOTS, SESSIONS):
        op.drop_table(table)

    op.execute(f"UPDATE codemie.assistants SET type='CODEMIE' WHERE type='{CODEMINION_TYPE}'")
    labels = op.get_bind().execute(sa.text(ASSISTANT_TYPE_LABELS_SQL)).scalars().all()
    _sync_assistant_types([label for label in labels if label != CODEMINION_TYPE])
    for table in reversed(CODEMINION_COLUMN_TABLES):
        op.drop_column(table, "codeminion")
    op.drop_column("conversations", "history_tombstones")
