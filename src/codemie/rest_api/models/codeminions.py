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

"""CodeMinions session tables: the session with its state machine and snapshot marker, its actor bindings and its
continuity snapshots.

Timestamps are naive UTC, like the rest of the schema. The session and snapshot tables reference each other
(the marker points at the ``taking`` row, the row at its session); the marker's foreign key is created after both
tables (``use_alter``) so ``create_all`` and the migration can build them.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from codemie.rest_api.models.conversation_decision import DecisionState
from codemie.service.codeminions.event_kinds import AGENT_STATE

SESSIONS_TABLE = "codeminions_sessions"
BINDINGS_TABLE = "codeminions_bindings"
SNAPSHOTS_TABLE = "codeminions_session_snapshots"
SESSION_EVENTS_TABLE = "codeminions_session_events"
CHANNEL_POSITIONS_TABLE = "codeminions_channel_positions"
OWNER_LEASES_TABLE = "codeminions_owner_leases"
OUTBOX_TABLE = "codeminions_outbox"
EVENT_COUNTERS_TABLE = "codeminions_event_counters"
PROJECTS_TABLE = "codeminions_projects"
TURN_ENDS_TABLE = "codeminions_turn_ends"
BULK_OPERATIONS_TABLE = "codeminions_bulk_operations"
BULK_OPERATION_ITEMS_TABLE = "codeminions_bulk_operation_items"
BACKGROUND_TASKS_TABLE = "codeminions_background_tasks"

ON_DELETE_SET_NULL = "SET NULL"
SESSION_ID_FOREIGN_KEY = f"{SESSIONS_TABLE}.id"
BULK_OPERATION_ID_FOREIGN_KEY = f"{BULK_OPERATIONS_TABLE}.id"
BULK_OPERATION_ITEM_UNIQUE_NAME = "uq_codeminions_bulk_operation_items_operation_session"
SNAPSHOT_MARKER_FOREIGN_KEY_NAME = "fk_codeminions_sessions_snapshot_in_progress"
PHASE_INVARIANT_CHECK_NAME = "ck_codeminions_sessions_phase_invariant"
STEP_INVARIANT_CHECK_NAME = "ck_codeminions_sessions_step_invariant"
TRANSCRIPT_POSITION_CHECK_NAME = "ck_codeminions_snapshots_transcript_position"
TRANSCRIPT_POSITION_SQL = "(transcript_generation IS NULL) = (transcript_seq IS NULL)"
SINGLE_TAKING_INDEX_NAME = "uq_codeminions_session_snapshots_one_taking"
SESSION_EVENT_UNIQUE_NAME = "uq_codeminions_session_events_session_origin_generation_seq"
SESSION_EVENT_ORDINAL_UNIQUE_NAME = "uq_codeminions_session_events_session_ordinal"
SESSION_EVENT_ORIGIN_CHECK_NAME = "ck_codeminions_session_events_origin_generation"
OUTBOX_UNIQUE_NAME = "uq_codeminions_outbox_session_message"

BINDING_KIND_SESSION = "session"
CONFIGURATION_VERSION_S0 = 1

# The phase is ``setup`` only in ``starting`` or on the stop/fail path from it; only starting -> work changes it.
PHASE_INVARIANT_SQL = (
    "(phase = 'work' OR state IN ('starting', 'stopping', 'stopped', 'failed')) "
    "AND (phase = 'setup' OR state <> 'starting')"
)
# The single-row part of the lifecycle step invariant: the four step fields are all set or all null; a marker only
# under a ``session.checkpoint`` step (never under the ``session.stop`` step, never without a step); no step in
# ``stopped``/``failed``. The cross-table part (marker iff a ``taking`` row) is held by the guarded writes.
STEP_INVARIANT_SQL = (
    "(step_kind IS NULL) = (step_message_id IS NULL) "
    "AND (step_kind IS NULL) = (step_since IS NULL) "
    "AND (step_kind IS NULL) = (snapshot_step IS NULL) "
    "AND (snapshot_in_progress IS NULL OR (step_kind IS NOT NULL AND step_kind = 'session.checkpoint')) "
    "AND (step_kind IS NULL OR state NOT IN ('stopped', 'failed'))"
)
TAKING_ROW_SQL = "state = 'taking'"
SESSION_EVENT_TURN_KINDS_INDEX_NAME = "ix_codeminions_session_events_turn_kinds"
SESSION_EVENT_TURN_KINDS_SQL = "kind IN ('agent.turn_end', 'session.stopped', 'setup.done', 'background.turn.ended')"
# A superset of the rows the turn pairing reads (``codeminions_turn_boundaries.OPENER_RULE_KINDS``).
SESSION_EVENT_OPENER_KINDS_INDEX_NAME = "ix_codeminions_session_events_opener_kinds"
SESSION_EVENT_OPENER_KINDS_SQL = (
    "kind IN ('user.message', 'user.answer', 'approval.decided', 'agent.turn_end', 'session.stopped', "
    "'message.refused', 'session.status', 'background.turn.started', 'background.turn.ended')"
)
SESSION_EVENT_TOOL_CALL_INDEX_NAME = "ix_codeminions_events_tool_call_id"
SESSION_EVENT_TOOL_CALL_SQL = "kind = 'agent.update' AND payload->'update'->>'sessionUpdate' = 'tool_call'"
# The newest ``agent.state`` row of a session is read by the level-triggered state feed.
SESSION_EVENT_AGENT_STATE_INDEX_NAME = "ix_codeminions_session_events_agent_state"
SESSION_EVENT_AGENT_STATE_SQL = f"kind = '{AGENT_STATE}'"
SESSION_EVENT_ACTIVITY_KINDS_INDEX_NAME = "ix_codeminions_session_events_activity_kinds"
SESSION_EVENT_ACTIVITY_KINDS_SQL = (
    "kind IN ('user.message', 'user.answer', 'agent.turn_end', 'agent.question', "
    "'approval.requested', 'approval.decided', "
    "'background.task.started', 'background.task.event', 'background.task.ended', "
    "'background.turn.started', 'background.turn.ended')"
)
SESSION_EVENT_BACKGROUND_DELIVERY_INDEX_NAME = "uq_codeminions_events_background_delivery"
SESSION_EVENT_BACKGROUND_DELIVERY_SQL = "kind = 'background.turn.started'"
SESSION_EVENT_BACKGROUND_TASK_EVENT_INDEX_NAME = "ix_codeminions_events_background_task_event"
SESSION_EVENT_BACKGROUND_TASK_EVENT_SQL = "kind = 'background.task.event'"
BACKGROUND_TASKS_ACTIVE_INDEX_NAME = "ix_codeminions_background_tasks_active"
BACKGROUND_TASKS_ACTIVE_SQL = "status = 'running' OR pending_delivery_id IS NOT NULL"
BACKGROUND_TASKS_SESSION_STATUS_INDEX_NAME = "ix_codeminions_background_tasks_session_status"
# Host events number their own generations from 1; gateway events have one gap-free stream at generation 0.
EVENT_ORIGIN_SQL = "(origin = 'host' AND generation >= 1) OR (origin = 'gateway' AND generation = 0)"
# A session's settings by phase; stored with both keys, as empty lists when none were given.
EMPTY_SETTING_IDS_SQL = """'{"setup": [], "work": []}'"""
# A session's public host group ids by phase, snapshotted at start; the same empty shape.
EMPTY_PUBLIC_HOSTS_SQL = EMPTY_SETTING_IDS_SQL


def utcnow() -> datetime:
    """Naive UTC now, the timestamp form these tables store."""
    return datetime.now(UTC).replace(tzinfo=None)


def _new_id() -> str:
    return str(uuid4())


def _empty_setting_ids() -> dict[str, list[str]]:
    return {"setup": [], "work": []}


def _empty_public_hosts() -> dict[str, list[str]]:
    return {"setup": [], "work": []}


class SessionState(StrEnum):
    STARTING = "starting"
    WORK = "work"
    SUSPENDING = "suspending"
    SUSPENDED = "suspended"
    RESUMING = "resuming"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"


class BackgroundTaskStatus(StrEnum):
    """Lifecycle status of one row in ``codeminions_background_tasks``."""

    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    STOPPED = "stopped"
    UNKNOWN = "unknown"


# Shared lower-layer session state sets (reused by repositories and services without layering inversion).
TERMINAL_SESSION_STATES: frozenset[SessionState] = frozenset({SessionState.STOPPED, SessionState.FAILED})
INACTIVE_BACKGROUND_STATES: frozenset[SessionState] = frozenset(
    {SessionState.SUSPENDED, SessionState.STOPPED, SessionState.FAILED}
)
HOSTLESS_SESSION_STATES: frozenset[SessionState] = frozenset(
    {SessionState.SUSPENDED, SessionState.RESUMING, SessionState.STOPPED, SessionState.FAILED}
)


class SessionPhase(StrEnum):
    SETUP = "setup"
    WORK = "work"


class SnapshotReason(StrEnum):
    PHASE_SWITCH = "phase_switch"
    SUSPEND = "suspend"
    STOP = "stop"


class SnapshotRowState(StrEnum):
    TAKING = "taking"
    PENDING = "pending"
    READY = "ready"
    FAILED = "failed"
    UNCERTAIN = "uncertain"
    DELETE_FAILED = "delete_failed"
    DELETED = "deleted"


class SnapshotStep(StrEnum):
    """Step of the snapshot in progress: ``host`` awaits the host's reply, ``backend`` runs the port calls."""

    HOST = "host"
    BACKEND = "backend"


# An approval is a ``conversation_decisions`` row (``models/conversation_decision.py``); its states are the decisions'.
ApprovalState = DecisionState


class EventOrigin(StrEnum):
    """Whose seq numbering an event row is in (the contract's ``ORIGINS``), not who wrote the row."""

    HOST = "host"
    GATEWAY = "gateway"


class ApprovalKind(StrEnum):
    GIT_PUSH = "git_push"
    HTTP_WRITE = "http_write"
    HTTP_READ = "http_read"


class OutboxState(StrEnum):
    """Delivery state of one message to the host: ``pending`` until the router accepts or the host answers."""

    PENDING = "pending"
    ACCEPTED = "accepted"
    COVERED = "covered"
    LOST = "lost"
    REFUSED = "refused"


class BulkOperationStatus(StrEnum):
    """Lifecycle status of an admin bulk operation: previewed -> executing (single-winner claim) -> executed."""

    PREVIEWED = "previewed"
    EXECUTING = "executing"
    EXECUTED = "executed"


class BulkItemOutcome(StrEnum):
    """Per-session outcome recorded on a bulk operation item."""

    COMPLETED = "completed"
    PENDING = "pending"
    SKIPPED = "skipped"
    FAILED = "failed"


class CodeMinionsSession(SQLModel, table=True):
    """One CodeMinions session; every transition is a guarded update checked against ``version``."""

    __tablename__ = SESSIONS_TABLE
    __table_args__ = (
        CheckConstraint(PHASE_INVARIANT_SQL, name=PHASE_INVARIANT_CHECK_NAME),
        CheckConstraint(STEP_INVARIANT_SQL, name=STEP_INVARIANT_CHECK_NAME),
    )

    id: str = Field(default_factory=_new_id, primary_key=True)
    user_id: str = Field(index=True)
    task: str
    configuration: dict[str, Any] = Field(
        default_factory=dict, sa_column=Column("configuration", JSONB, nullable=False)
    )
    configuration_version: int = Field(default=CONFIGURATION_VERSION_S0)
    template: str | None = Field(default=None)
    state: str = Field(default=SessionState.STARTING, index=True)
    phase: str = Field(default=SessionPhase.SETUP)
    version: int = Field(default=1)
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
    state_since: datetime = Field(default_factory=utcnow)
    stop_reason: str | None = Field(default=None)
    # Why the session failed (a short code), and when a lost session was recovered and from which snapshot.
    failure_reason: str | None = Field(default=None, sa_column=Column("failure_reason", String(64), nullable=True))
    recovery_snapshot_time: datetime | None = Field(default=None)
    recovered_at: datetime | None = Field(default=None)
    # Since when the session has been in the resuming state; the resume deadline counts from it.
    resuming_since: datetime | None = Field(default=None)
    snapshot_in_progress: str | None = Field(
        default=None,
        sa_column=Column(
            "snapshot_in_progress",
            String,
            ForeignKey(
                f"{SNAPSHOTS_TABLE}.id",
                name=SNAPSHOT_MARKER_FOREIGN_KEY_NAME,
                use_alter=True,
                ondelete=ON_DELETE_SET_NULL,
            ),
            nullable=True,
        ),
    )
    snapshot_step: str | None = Field(default=None)
    step_since: datetime | None = Field(default=None)
    step_kind: str | None = Field(default=None)
    step_message_id: str | None = Field(default=None)
    continue_until: datetime | None = Field(default=None)
    project: str | None = Field(default=None, sa_column=Column("project", Text, nullable=True))
    setting_ids: dict[str, Any] = Field(
        default_factory=_empty_setting_ids,
        sa_column=Column("setting_ids", JSONB, nullable=False, server_default=text(EMPTY_SETTING_IDS_SQL)),
    )
    public_hosts: dict[str, Any] = Field(
        default_factory=_empty_public_hosts,
        sa_column=Column("public_hosts", JSONB, nullable=False, server_default=text(EMPTY_PUBLIC_HOSTS_SQL)),
    )
    tool_call_policy: str = Field(default="approve_for_me", sa_column_kwargs={"server_default": "approve_for_me"})
    assistant_id: str | None = Field(default=None, index=True)
    conversation_id: str | None = Field(default=None, index=True, unique=True)
    model: str | None = Field(default=None)
    revoked: bool = Field(default=False, sa_column_kwargs={"server_default": false()})
    revoked_at: datetime | None = Field(
        default=None, sa_column=Column("revoked_at", DateTime(timezone=True), nullable=True)
    )
    # The ``stop_reason`` of a Stop asked for while a step was live; the stop runs with it once no step is live, and
    # every move into stopping, stopped or failed clears it (``SessionService.stop`` with ``after_step``).
    stop_requested_reason: str | None = Field(
        default=None, sa_column=Column("stop_requested_reason", Text, nullable=True)
    )
    # When a Stop was first asked for while a step was live; the grace for a compute-limit stop counts from it.
    stop_requested_at: datetime | None = Field(
        default=None, sa_column=Column("stop_requested_at", DateTime(timezone=True), nullable=True)
    )
    # The random id of the turn in progress; every LLM call of a turn carries it as its codemie_request_id.
    current_turn_id: str | None = Field(default_factory=_new_id)
    # The chat's Clear (``service/codeminions_chat/clear_participant.py``). ``reset_epoch`` counts the Clears and names
    # the agent message of the session; ``reset_seq`` is the newest event ordinal at the last Clear (the feed starts
    # after it).
    reset_epoch: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    reset_seq: int | None = Field(default=None)
    # What the host still owes after a Clear (``channel/pending_reset.py``): None, ``reset`` (a ``session.reset`` and
    # the ``session.agent`` after it) or ``start`` (the reset is confirmed; the next message starts the agent session).
    # The rows of the current epoch in the outbox say how far it went. Delivery reads this column only.
    reset_owed: str | None = Field(default=None, sa_column=Column("reset_owed", Text, nullable=True))
    # Up to when this session's compute time has been added to the usage counters; null until it first holds a slot.
    usage_cursor: datetime | None = Field(
        default=None, sa_column=Column("usage_cursor", DateTime(timezone=True), nullable=True)
    )
    # The session size; the quota policy maps it to its compute coefficient and concurrency weight.
    size: str = Field(sa_column=Column("size", Text, nullable=False, server_default="standard"))
    # Which quota scope triggered a compute-limit stop (for example ``project`` or ``member``).
    limit_scope: str | None = Field(default=None, sa_column=Column("limit_scope", Text, nullable=True))


class CodeMinionsBinding(SQLModel, table=True):
    """Binds a sandbox actor to its session; the channel resolves the session from here, not from messages."""

    __tablename__ = BINDINGS_TABLE

    id: str = Field(default_factory=_new_id, primary_key=True)
    session_id: str = Field(foreign_key=SESSION_ID_FOREIGN_KEY, ondelete="CASCADE", index=True)
    actor_name: str = Field(unique=True)
    actor_uid: str | None = Field(default=None, index=True)
    kind: str = Field(default=BINDING_KIND_SESSION)
    created_at: datetime = Field(default_factory=utcnow)
    ended_at: datetime | None = Field(default=None)
    token_enc: str | None = Field(default=None)
    bound_session_id: str | None = Field(default=None)
    claimed_at: datetime | None = Field(default=None)
    hello_due: bool = Field(default=False, sa_column_kwargs={"server_default": false()})
    source_snapshot_id: str | None = Field(default=None)
    contract_version: int | None = Field(default=None)
    supports_files: bool = Field(default=False, sa_column_kwargs={"server_default": false()})
    # The host process's start id from its last hello, and the one the chat workspace was last mirrored under: a
    # difference means the host restarted since the mirror, so the next turn reconciles with the sandbox (18557).
    start_id: str | None = Field(default=None)
    mirrored_start_id: str | None = Field(default=None)


class CodeMinionsSessionSnapshot(SQLModel, table=True):
    """One continuity snapshot of a session; at most one row per session is ``taking``."""

    __tablename__ = SNAPSHOTS_TABLE
    __table_args__ = (
        CheckConstraint(TRANSCRIPT_POSITION_SQL, name=TRANSCRIPT_POSITION_CHECK_NAME),
        Index(
            SINGLE_TAKING_INDEX_NAME,
            "session_id",
            unique=True,
            postgresql_where=text(TAKING_ROW_SQL),
            sqlite_where=text(TAKING_ROW_SQL),
        ),
    )

    id: str = Field(default_factory=_new_id, primary_key=True)
    session_id: str = Field(foreign_key=SESSION_ID_FOREIGN_KEY, ondelete="CASCADE", index=True)
    tag_name: str = Field(unique=True)
    uid: str | None = Field(default=None)
    template_name: str | None = Field(default=None)
    reason: str
    state: str = Field(default=SnapshotRowState.TAKING)
    taken_at: datetime = Field(default_factory=utcnow)
    retain_until: datetime | None = Field(default=None)
    claimed_token_enc: str | None = Field(default=None)
    checkpoint_generation: int | None = Field(default=None)
    checkpoint_seq: int | None = Field(default=None, sa_column=Column("checkpoint_seq", BigInteger, nullable=True))
    transcript_generation: int | None = Field(default=None)
    transcript_seq: int | None = Field(default=None, sa_column=Column("transcript_seq", BigInteger, nullable=True))
    contract_version: int | None = Field(default=None)

    def holds_transcript_position(self) -> bool:
        """True when the row records where its session transcript ends (the CHECK keeps the pair all-or-none).
        Kept for fork (A.6)."""
        return self.transcript_generation is not None


class CodeMinionsSessionEvent(SQLModel, table=True):
    """One event of a session, keyed by its position (origin, generation, seq) and ordered by ``ordinal``.

    ``origin`` names whose seq numbering the row is in, not who wrote it: ``host`` rows carry the host's
    (generation, seq), including the ``event.rejected`` rows ingest writes in their place (source ``gateway``);
    ``gateway`` rows are the backend's own events at generation 0. ``ordinal`` is taken from the session's
    ``codeminions_event_counters`` row in the inserting transaction: it increases per session and may have gaps.
    """

    __tablename__ = SESSION_EVENTS_TABLE
    __table_args__ = (
        UniqueConstraint("session_id", "origin", "generation", "seq", name=SESSION_EVENT_UNIQUE_NAME),
        UniqueConstraint("session_id", "ordinal", name=SESSION_EVENT_ORDINAL_UNIQUE_NAME),
        CheckConstraint(EVENT_ORIGIN_SQL, name=SESSION_EVENT_ORIGIN_CHECK_NAME),
        Index(
            SESSION_EVENT_TURN_KINDS_INDEX_NAME,
            "session_id",
            "ordinal",
            postgresql_where=text(SESSION_EVENT_TURN_KINDS_SQL),
            sqlite_where=text(SESSION_EVENT_TURN_KINDS_SQL),
        ),
        Index(
            SESSION_EVENT_TOOL_CALL_INDEX_NAME,
            "session_id",
            text("(payload->'update'->>'toolCallId')"),
            postgresql_where=text(SESSION_EVENT_TOOL_CALL_SQL),
            sqlite_where=text(SESSION_EVENT_TOOL_CALL_SQL),
        ),
        Index(
            SESSION_EVENT_ACTIVITY_KINDS_INDEX_NAME,
            "session_id",
            "ordinal",
            postgresql_where=text(SESSION_EVENT_ACTIVITY_KINDS_SQL),
            sqlite_where=text(SESSION_EVENT_ACTIVITY_KINDS_SQL),
        ),
        Index(
            SESSION_EVENT_OPENER_KINDS_INDEX_NAME,
            "session_id",
            "ordinal",
            postgresql_where=text(SESSION_EVENT_OPENER_KINDS_SQL),
            sqlite_where=text(SESSION_EVENT_OPENER_KINDS_SQL),
        ),
        Index(
            SESSION_EVENT_AGENT_STATE_INDEX_NAME,
            "session_id",
            "ordinal",
            postgresql_where=text(SESSION_EVENT_AGENT_STATE_SQL),
            sqlite_where=text(SESSION_EVENT_AGENT_STATE_SQL),
        ),
        Index(
            SESSION_EVENT_BACKGROUND_DELIVERY_INDEX_NAME,
            "session_id",
            text("(payload->>'delivery_id')"),
            unique=True,
            postgresql_where=text(SESSION_EVENT_BACKGROUND_DELIVERY_SQL),
            sqlite_where=text(SESSION_EVENT_BACKGROUND_DELIVERY_SQL),
        ),
        Index(
            SESSION_EVENT_BACKGROUND_TASK_EVENT_INDEX_NAME,
            "session_id",
            "generation",
            text("(payload->>'event_id')"),
            postgresql_where=text(SESSION_EVENT_BACKGROUND_TASK_EVENT_SQL),
            sqlite_where=text(SESSION_EVENT_BACKGROUND_TASK_EVENT_SQL),
        ),
    )

    id: str = Field(default_factory=_new_id, primary_key=True)
    session_id: str = Field(foreign_key=SESSION_ID_FOREIGN_KEY, ondelete="CASCADE")
    origin: str = Field(sa_column=Column("origin", Text, nullable=False))
    generation: int
    seq: int = Field(sa_column=Column("seq", BigInteger, nullable=False))
    ordinal: int = Field(sa_column=Column("ordinal", BigInteger, nullable=False))
    time: str = Field(sa_column=Column("time", Text, nullable=False))
    kind: str
    source: str
    payload: dict[str, Any] = Field(default_factory=dict, sa_column=Column("payload", JSONB, nullable=False))
    stored_at: datetime = Field(default_factory=utcnow)
    # The turn the event belongs to; null for events written before turn ids existed.
    turn_id: str | None = Field(default=None)


class CodeMinionsEventCounter(SQLModel, table=True):
    """The next event ordinal and the next gateway seq of one session; allocation upserts and locks this row."""

    __tablename__ = EVENT_COUNTERS_TABLE

    session_id: str = Field(foreign_key=SESSION_ID_FOREIGN_KEY, ondelete="CASCADE", primary_key=True)
    next_ordinal: int = Field(default=1, sa_column=Column("next_ordinal", BigInteger, nullable=False))
    next_gateway_seq: int = Field(default=1, sa_column=Column("next_gateway_seq", BigInteger, nullable=False))


class CodeMinionsChannelPosition(SQLModel, table=True):
    """The stored and acknowledged position of the channel stream of one session."""

    __tablename__ = CHANNEL_POSITIONS_TABLE

    session_id: str = Field(foreign_key=SESSION_ID_FOREIGN_KEY, ondelete="CASCADE", primary_key=True)
    generation: int
    stream: str
    stored_seq: int = Field(sa_column=Column("stored_seq", BigInteger, nullable=False))
    acked_seq: int = Field(sa_column=Column("acked_seq", BigInteger, nullable=False))
    # The channel position a retired stream stopped at; both null while the stream has not been retired.
    retired_generation: int | None = Field(default=None, sa_column=Column("retired_generation", Integer, nullable=True))
    retired_seq: int | None = Field(default=None, sa_column=Column("retired_seq", BigInteger, nullable=True))
    # Naive UTC timestamp when the host first reported overflow (>256 active tasks or pending deliveries);
    # cleared when overflow drops to 0 or the session leaves active work. Bounded by the idle backstop.
    background_overflow_at: datetime | None = Field(default=None)
    updated_at: datetime = Field(default_factory=utcnow)


class CodeMinionsBackgroundTask(SQLModel, table=True):
    """Live state of one host background task (command, subagent, monitor, or future kind) in a generation.

    Maintained in O(1) per event during ingest so idle checks and status views use narrow indexed queries instead of
    scanning raw session events.
    """

    __tablename__ = BACKGROUND_TASKS_TABLE
    __table_args__ = (
        Index(BACKGROUND_TASKS_SESSION_STATUS_INDEX_NAME, "session_id", "status"),
        Index(
            BACKGROUND_TASKS_ACTIVE_INDEX_NAME,
            "session_id",
            "generation",
            postgresql_where=text(BACKGROUND_TASKS_ACTIVE_SQL),
            sqlite_where=text(BACKGROUND_TASKS_ACTIVE_SQL),
        ),
    )

    session_id: str = Field(foreign_key=SESSION_ID_FOREIGN_KEY, ondelete="CASCADE", primary_key=True)
    generation: int = Field(primary_key=True)
    task_id: str = Field(sa_column=Column("task_id", String(128), primary_key=True))
    task_kind: str = Field(
        default="unknown", sa_column=Column("task_kind", String(128), nullable=False, server_default="unknown")
    )
    status: str = Field(
        default=BackgroundTaskStatus.RUNNING,
        sa_column=Column("status", String(32), nullable=False, server_default=BackgroundTaskStatus.RUNNING),
    )
    pending_delivery_id: str | None = Field(
        default=None, sa_column=Column("pending_delivery_id", String(128), nullable=True)
    )
    started_at: datetime = Field(default_factory=utcnow)
    ended_at: datetime | None = Field(default=None)
    updated_at: datetime = Field(default_factory=utcnow)


class CodeMinionsOwnerLease(SQLModel, table=True):
    """The lease that makes one process the owner of a session's channel poll; expiry uses the database clock.

    ``epoch`` is the fencing token: 1 on the first insert, one more on every takeover (a release only expires the row,
    so the next owner takes it over), unchanged by a renew. A write the poller makes as owner commits only while the
    row still carries its owner id and epoch."""

    __tablename__ = OWNER_LEASES_TABLE

    session_id: str = Field(foreign_key=SESSION_ID_FOREIGN_KEY, ondelete="CASCADE", primary_key=True)
    owner_id: str
    expires_at: datetime
    epoch: int = Field(default=1, sa_column=Column("epoch", BigInteger, nullable=False, server_default="1"))


class CodeMinionsOutboxMessage(SQLModel, table=True):
    """One message to the host; ``ordinal`` is the delivery order, (session, message id) the idempotency key."""

    __tablename__ = OUTBOX_TABLE
    __table_args__ = (UniqueConstraint("session_id", "message_id", name=OUTBOX_UNIQUE_NAME),)

    ordinal: int | None = Field(
        default=None,
        sa_column=Column("ordinal", BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True),
    )
    session_id: str = Field(foreign_key=SESSION_ID_FOREIGN_KEY, ondelete="CASCADE", index=True)
    message_id: str
    kind: str
    payload: dict[str, Any] = Field(default_factory=dict, sa_column=Column("payload", JSONB, nullable=False))
    state: str = Field(default=OutboxState.PENDING)
    snapshot_id: str | None = Field(default=None, foreign_key=f"{SNAPSHOTS_TABLE}.id", ondelete=ON_DELETE_SET_NULL)
    covered_generation: int | None = Field(default=None)
    covered_seq: int | None = Field(default=None, sa_column=Column("covered_seq", BigInteger, nullable=True))
    attempts: int = Field(default=0)
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class CodeMinionsProject(SQLModel, table=True):
    """Whether CodeMinions is enabled for one project; a project without a row is not enabled."""

    __tablename__ = PROJECTS_TABLE

    project: str = Field(primary_key=True)
    enabled: bool = Field(default=False, sa_column_kwargs={"server_default": false()})
    updated_by: str
    updated_at: datetime = Field(default_factory=utcnow)


class CodeMinionsTurnEnd(SQLModel, table=True):
    """The done marker of one finished turn's turn-end step (metrics, cost settlement, file names): written once every
    part has succeeded, so a turn with no row is re-run by the reconciler."""

    __tablename__ = TURN_ENDS_TABLE

    session_id: str = Field(foreign_key=SESSION_ID_FOREIGN_KEY, ondelete="CASCADE", primary_key=True)
    turn_index: int = Field(primary_key=True)
    done_at: datetime = Field(default_factory=utcnow)


class CodeMinionsBulkOperation(SQLModel, table=True):
    """One admin bulk action (stop or revoke) previewed and optionally executed against a set of sessions."""

    __tablename__ = BULK_OPERATIONS_TABLE

    id: str = Field(default_factory=_new_id, primary_key=True)
    actor_user_id: str = Field(index=True)
    action: str
    scope: str
    status: str = Field(default=BulkOperationStatus.PREVIEWED)
    eligible_count: int = Field(default=0)
    ineligible_count: int = Field(default=0)
    reason: str | None = Field(default=None)
    created_at: datetime = Field(default_factory=utcnow)
    executed_at: datetime | None = Field(default=None)
    expires_at: datetime | None = Field(default=None, index=True)
    lease_expires_at: datetime | None = Field(default=None)


class CodeMinionsBulkOperationItem(SQLModel, table=True):
    """Per-session eligibility snapshot and execution outcome belonging to one bulk operation."""

    __tablename__ = BULK_OPERATION_ITEMS_TABLE
    __table_args__ = (UniqueConstraint("operation_id", "session_id", name=BULK_OPERATION_ITEM_UNIQUE_NAME),)

    id: str = Field(default_factory=_new_id, primary_key=True)
    operation_id: str = Field(foreign_key=BULK_OPERATION_ID_FOREIGN_KEY, ondelete="CASCADE", index=True)
    session_id: str = Field(index=True)
    eligible: bool = Field(default=False)
    outcome: str | None = Field(default=None)
    reason: str | None = Field(default=None)
    shutdown_confirmed: bool = Field(default=False, sa_column_kwargs={"server_default": false()})
    retryable: bool = Field(default=False, sa_column_kwargs={"server_default": false()})
    status_snapshot: str | None = Field(default=None)
    revoked_snapshot: bool | None = Field(default=None)
    updated_at: datetime = Field(default_factory=utcnow)
