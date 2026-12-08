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

"""Statements on the tool confirmation pause tables of a conversation.

``conversation_checkpoints`` holds the latest LangGraph checkpoint per (conversation, namespace) with the writes of its
checkpoint id. Each write is one ``INSERT ... ON CONFLICT DO UPDATE`` whose SET expression merges the writes inside
the database, so concurrent connections never lose each other's writes and Python holds no read-modify-write.

The calls a new-form pause waits on are rows of ``conversation_decisions`` (``ConversationDecisionRepository``) whose
group is the pause's ``group_id``; writing, consuming and ending a pause write them in the same transaction. Whether a
row is new-form is decided in one place, ``new_form_group``: a row the previous release wrote, or overwrote, is legacy,
read from its ``items`` and never tied to a decision group. Every write that
changes the pause's decision state (a pause written or replaced, the pause consumed or ended) marks
``conversation:<id>`` (``service/feed_wake.py``) so the conversation feed wakes after commit.

Sessions come from ``get_session``: inside a ``transactional_session`` the statements join the caller's transaction,
otherwise each call commits its own.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import cast, collate, delete, exists, func, literal, literal_column, or_, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError

from codemie.clients.postgres import get_session
from codemie.configs.logger import logger
from codemie.repository.conversation_decision_repository import (
    PAUSE_GROUP_KEY,
    ConversationDecisionRepository,
    mark_changed,
    orphan_sql,
)
from codemie.rest_api.models.conversation_decision import ConversationDecision, DecisionState, utcnow
from codemie.rest_api.models.conversation_pause import ConversationCheckpointRow, ConversationPendingToolCallRow
from codemie.service.feed_wake import conversation_key, mark

_TABLE = ConversationCheckpointRow.__table__
_PENDING_TABLE = ConversationPendingToolCallRow.__table__
_PENDING_COLUMNS = (
    "group_id",
    "root_assistant_id",
    "history_index",
    "original_user_message",
    "items",
    "thoughts",
    "payload",
)
_DECISIONS = ConversationDecisionRepository()
# Who ended the unused decisions of a conversation: a newer pause of the same conversation, or a new message.
_REPLACED_BY = "pause-replaced"
_CANCELLED_BY = "pause-cancelled"
_CHECKPOINT_KEY = ["conversation_id", "checkpoint_ns"]

_C = _TABLE.c
_P = _PENDING_TABLE.c
_PENDING_COLUMNS_LIST = [_P[name] for name in _PENDING_COLUMNS]


def _bytewise(value):
    """Compare ids bytewise (COLLATE "C"), as LangGraph checkpoint ids sort."""
    return collate(value, "C")


_OLD_WRITES = func.coalesce(_C.writes, cast(literal("{}"), JSONB))
_OLD_WRITE_ENTRIES = func.jsonb_each(_OLD_WRITES).table_valued("key", "value").alias("w")
# put: keep the stored writes of the new checkpoint id or newer; an older id's writes are dropped.
_WRITES_OF_THIS_ID_OR_NEWER = func.coalesce(
    select(func.jsonb_object_agg(_OLD_WRITE_ENTRIES.c.key, _OLD_WRITE_ENTRIES.c.value))
    .where(
        _bytewise(_OLD_WRITE_ENTRIES.c.value.op("->>")("checkpoint_id"))
        >= _bytewise(literal_column("excluded.checkpoint_id"))
    )
    .correlate(_TABLE)
    .scalar_subquery(),
    cast(literal("{}"), JSONB),
)


def new_form_group(row: Mapping[str, Any]) -> str | None:
    """The row's ``group_id`` when the row is a new-form pause (``payload["pause_group"]`` equals it), else None.

    The previous release writes ``items`` and ``payload`` without setting ``group_id``, so a row it wrote, or overwrote
    after a new pod wrote it, carries no matching marker: it is legacy, and a stale ``group_id`` on it means nothing.
    Its SQL form is ``conversation_decision_repository.new_form_sql`` (the orphan rule ``orphan_sql`` builds on it).
    TO-DO-DROP-ITEMS: removed with ``items``.
    """
    group_id = row.get("group_id")
    payload = row.get("payload")
    if group_id and isinstance(payload, dict) and payload.get(PAUSE_GROUP_KEY) == str(group_id):
        return str(group_id)
    return None


@dataclass(frozen=True)
class PauseRead:
    """A pending row as a dict of its columns, with the decision rows of its group (oldest first).

    ``group`` is ``new_form_group`` of the row: None for a legacy row, which has no decision rows.
    """

    row: dict[str, Any]
    decisions: list[ConversationDecision] = field(default_factory=list)
    group: str | None = None
    #: What ``consume`` stamped on the group rows it used (None: a read, or a pause without a group).
    consumed_at: datetime | None = None


def _read(session, pause: dict[str, Any]) -> PauseRead:
    group = new_form_group(pause)
    return PauseRead(pause, _DECISIONS.group(group, db=session) if group else [], group)


def _end_orphans(session, conversation_id: str, decided_by: str) -> int:
    """End every orphaned assistant decision of the conversation (``orphan_sql``: unused, and outside the group of the
    conversation's current new-form pause), as ``ConversationDecisionRepository.cancel_group`` ends a group (a decided
    row keeps who decided it). Returns how many it ended.

    The group to keep is read from the pause row inside this statement, in ``session``'s transaction: a caller that
    writes the pause writes it first, and a pause another transaction commits before this statement keeps its rows.
    Rows are locked in id order, so two cleanups of one conversation take them in the same order.

    This is the one cleanup of decisions a pause left behind, its own or an orphan a pod of the previous release left
    when it deleted or overwrote a new-form row without touching its group.
    TO-DO-DROP-ITEMS: with ``items`` gone no pod leaves orphans, and this goes back to cancelling one group.
    """
    statement = (
        select(ConversationDecision)
        .where(ConversationDecision.conversation_id == conversation_id, orphan_sql())
        .order_by(ConversationDecision.id)
        .with_for_update()
    )
    rows = list(session.scalars(statement).all())
    if not rows:
        return 0
    now = utcnow()
    for row in rows:
        row.state = DecisionState.CANCELLED
        row.decided_by = row.decided_by or decided_by
        row.decided_at = row.decided_at or now
        session.add(row)
    session.flush()
    mark_changed(session, rows)
    return len(rows)


def _pending_of(conversation_id: str):
    return select(*_PENDING_COLUMNS_LIST).where(_P.conversation_id == conversation_id)


def _delete_pending_returning(conversation_id: str):
    return delete(_PENDING_TABLE).where(_P.conversation_id == conversation_id).returning(*_PENDING_COLUMNS_LIST)


def _delete_checkpoints(conversation_id: str):
    return delete(_TABLE).where(_C.conversation_id == conversation_id)


class ConversationPauseRepository:
    """Reads and writes the pause tables. Stateless; every method opens or joins a session."""

    def put_checkpoint(self, conversation_id: str, ns: str, entry: dict[str, Any]) -> None:
        """Replace the checkpoint of one namespace; its stored writes of this id or newer stay.

        ``entry`` carries ``checkpoint_id``, ``checkpoint`` and ``metadata`` (JSON values).
        """
        statement = pg_insert(_TABLE).values(
            conversation_id=conversation_id,
            checkpoint_ns=ns,
            checkpoint_id=entry["checkpoint_id"],
            checkpoint=entry["checkpoint"],
            metadata=entry["metadata"],
            writes={},
        )
        excluded = statement.excluded
        statement = statement.on_conflict_do_update(
            index_elements=_CHECKPOINT_KEY,
            set_={
                "checkpoint_id": excluded.checkpoint_id,
                "checkpoint": excluded.checkpoint,
                "metadata": excluded["metadata"],
                "writes": _WRITES_OF_THIS_ID_OR_NEWER,
            },
        )
        self._execute(statement, conversation_id)

    def put_writes(
        self,
        conversation_id: str,
        ns: str,
        checkpoint_id: str,
        regular: dict[str, Any],
        special: dict[str, Any],
    ) -> None:
        """Merge the writes of one checkpoint into the namespace row, creating a writes-only row when none exists.

        A regular key already stored is kept, a special key replaces it. Writes for a checkpoint id older than the
        stored one are ignored.
        """
        regular_writes = literal(regular, JSONB)
        special_writes = literal(special, JSONB)
        statement = pg_insert(_TABLE).values(
            conversation_id=conversation_id, checkpoint_ns=ns, writes=regular_writes.concat(special_writes)
        )
        statement = statement.on_conflict_do_update(
            index_elements=_CHECKPOINT_KEY,
            set_={"writes": regular_writes.concat(_OLD_WRITES).concat(special_writes)},
            where=or_(_C.checkpoint_id.is_(None), _bytewise(literal(checkpoint_id)) >= _bytewise(_C.checkpoint_id)),
        )
        self._execute(statement, conversation_id)

    def get_checkpoint(self, conversation_id: str, ns: str) -> dict[str, Any] | None:
        """The namespace row as ``{"checkpoint_id", "checkpoint", "metadata", "writes"}``, or None when absent.

        One select filtered by the conversation and the namespace. A writes-only row has no ``checkpoint`` key: it is
        not a checkpoint.
        """
        statement = select(_C.checkpoint_id, _C.checkpoint, _C.metadata, _C.writes).where(
            _C.conversation_id == conversation_id, _C.checkpoint_ns == ns
        )
        with get_session() as session:
            row = session.execute(statement).first()
        if row is None:
            return None
        checkpoint_id, checkpoint, metadata, writes = row
        entry = {"checkpoint_id": checkpoint_id, "writes": writes or {}}
        if checkpoint is not None:
            entry.update(checkpoint=checkpoint, metadata=metadata)
        return entry

    def delete_checkpoints(self, conversation_id: str) -> int:
        """Delete every checkpoint row of the conversation; returns how many went."""
        return self._execute(_delete_checkpoints(conversation_id), conversation_id)

    # --- pending row ---------------------------------------------------------------------------------------

    def write_pause(
        self, conversation_id: str, record: dict[str, Any], decisions: Sequence[ConversationDecision] = ()
    ) -> None:
        """Store the pause of a conversation and its decision rows in one transaction, replacing any pause.

        ``record`` carries ``group_id``, ``root_assistant_id``, ``history_index``, ``original_user_message``,
        ``items``, ``thoughts`` and ``payload`` (JSON values); ``decisions`` are the rows of the new group, which only a
        new-form record (``new_form_group``) may have. The row is written first; then, before the decision rows are
        inserted, every unused assistant decision of the conversation outside the new group is cancelled: a replaced
        pause's and any orphan.

        Raises:
            ValueError: the conversation row does not exist, or ``decisions`` come with a record that is not new-form
        """
        group = new_form_group(record)
        if decisions and (group is None or any(decision.group_id != group for decision in decisions)):
            raise ValueError("Decision rows belong to a new-form pause of their own group.")
        values = {"conversation_id": conversation_id, **{column: record.get(column) for column in _PENDING_COLUMNS}}
        statement = pg_insert(_PENDING_TABLE).values(**values)
        statement = statement.on_conflict_do_update(
            index_elements=["conversation_id"], set_={column: values[column] for column in _PENDING_COLUMNS}
        )
        try:
            with get_session() as session:
                session.execute(
                    select(_P.conversation_id).where(_P.conversation_id == conversation_id).with_for_update()
                )
                session.execute(statement)
                _end_orphans(session, conversation_id, _REPLACED_BY)  # the row just written is the pause to keep
                if decisions:
                    _DECISIONS.request(decisions, db=session)
                mark(session, conversation_key(conversation_id))
                session.commit()
        except IntegrityError as error:  # the foreign key: the conversation row must exist
            raise ValueError(f"Conversation not found: {conversation_id}") from error

    def promote_legacy(
        self,
        conversation_id: str,
        build: Callable[[dict[str, Any]], tuple[dict[str, Any], Sequence[ConversationDecision]] | None],
    ) -> bool:
        """Turn a legacy pause into a new-form one in one transaction; True when it did.

        The pause row is locked ``FOR UPDATE`` and its form is checked again (``new_form_group``), so of two concurrent
        calls exactly one writes: the other finds the group and does nothing. ``build`` gets the locked row and returns
        the new-form row with the decision rows of its group, or None when the row cannot be promoted (nothing is
        written). The write is ``write_pause``'s: the row is replaced, then unused assistant decisions outside the
        new group are cancelled (a stale group of an overwritten pause included) and the decision rows are inserted.
        TO-DO-DROP-ITEMS: goes with ``items``.
        """
        with get_session() as session:
            row = session.execute(_pending_of(conversation_id).with_for_update()).mappings().first()
            if row is None or new_form_group(row) is not None or not row.get("items"):
                return False
            built = build(dict(row))
            if built is None:
                return False
            pause, decisions = built
            group = new_form_group(pause)
            if group is None or any(decision.group_id != group for decision in decisions):
                raise ValueError("Decision rows belong to a new-form pause of their own group.")
            session.execute(
                update(_PENDING_TABLE)
                .where(_P.conversation_id == conversation_id)
                .values(**{column: pause.get(column) for column in _PENDING_COLUMNS})
            )
            _end_orphans(session, conversation_id, _REPLACED_BY)  # the row just written is the pause to keep
            _DECISIONS.request(list(decisions), db=session)
            mark(session, conversation_key(conversation_id))
            session.commit()
            return True

    def end_orphans(self, conversation_id: str) -> int:
        """Cancel the conversation's orphaned assistant decisions (``_end_orphans``) in one transaction; how many.

        The owner's open read calls it when it saw orphans; with none left it writes nothing and wakes no feed.
        """
        with get_session() as session:
            ended = _end_orphans(session, conversation_id, _CANCELLED_BY)
            session.commit()
            return ended

    def get_pending(self, conversation_id: str) -> PauseRead | None:
        """The pending row as a dict of its columns with the rows of its group, or None when the conversation has
        none."""
        with get_session() as session:
            row = session.execute(_pending_of(conversation_id)).mappings().first()
            if row is None:
                return None
            return _read(session, dict(row))

    # --- consume and take -------------------------------------------------------------------------------------

    def consume(
        self, conversation_id: str, validate: Callable[[PauseRead], dict[str, str] | None], consumed_by: str
    ) -> PauseRead | None:
        """Take the pause for a resume in one transaction.

        It runs ``SELECT ... FOR UPDATE``, ``validate``, ``DELETE ... RETURNING`` and settles the group of a new-form
        pause (a legacy one has none, and stale rows under its ``group_id`` stay as they are): ``validate``
        gets the row with its group and raises to refuse it (the refusal rolls back and leaves the row as it was), or
        returns the state (``approved``/``denied``) of each still-pending call by its ``subject_key``, for a resume
        whose body carries the decisions. Every row of the group is then marked used by ``consumed_by``. Returns the
        deleted row with its group as written, or None when there is none (of two concurrent calls exactly one gets
        it). The checkpoint rows stay: the resumed run reads them. The read carries the timestamp ``consumed_by`` used
        for the group, which ``restore`` needs to tell these rows from ones used earlier.
        """
        with get_session() as session:
            row = session.execute(_pending_of(conversation_id).with_for_update()).mappings().first()
            if row is None:
                return None
            read = _read(session, dict(row))
            settle = validate(read)
            deleted = session.execute(_delete_pending_returning(conversation_id)).mappings().first()
            if deleted is None:
                session.commit()
                return None
            group: list[ConversationDecision] = []
            consumed_at = utcnow() if read.group else None
            if read.group:
                group = ConversationDecisionRepository.consume_group(
                    session, read.group, consumed_by, settle or {}, decided_by=consumed_by, now=consumed_at
                )
            mark(session, conversation_key(conversation_id))
            session.commit()
            for decision in group:
                session.refresh(decision)
            return PauseRead(dict(deleted), group, read.group, consumed_at)

    def restore(self, conversation_id: str, taken: PauseRead, consumed_by: str) -> bool:
        """Put back a pause ``consume`` took, when the resume it served failed before it began; True when it did.

        One transaction under a lock on the checkpoint rows (the resumed run reads them, so they have to be there
        still). The row is inserted from ``taken`` with ``ON CONFLICT DO NOTHING``: a row already there is a newer pause
        and nothing is written. Only then are the group rows ``consume`` used reopened (``release_group``), so a row
        used before the consume, or by anyone else, stays used.
        """
        with get_session() as session:
            kept = session.execute(
                select(_C.checkpoint_ns).where(_C.conversation_id == conversation_id).with_for_update()
            )
            if kept.first() is None:
                logger.warning(f"Pause of conversation {conversation_id} not restored: its checkpoint rows are gone")
                session.rollback()
                return False
            values = {
                "conversation_id": conversation_id,
                **{column: taken.row.get(column) for column in _PENDING_COLUMNS},
            }
            written = session.execute(
                pg_insert(_PENDING_TABLE)
                .values(**values)
                .on_conflict_do_nothing(index_elements=["conversation_id"])
                .returning(_P.conversation_id)
            ).first()
            if written is None:
                session.rollback()
                return False
            if taken.group and taken.consumed_at is not None:
                ConversationDecisionRepository.release_group(session, taken.decisions, consumed_by, taken.consumed_at)
            mark(session, conversation_key(conversation_id))
            session.commit()
            return True

    def take_pause(self, conversation_id: str) -> dict[str, Any] | None:
        """End a pause that will never resume: ``DELETE ... RETURNING`` its row; on a row its checkpoint rows go too.

        Row or not, every unused assistant decision of the conversation is cancelled: the pause's own group and any
        orphan a pod of the previous release left. Without a row leftover checkpoint rows stay for the run-start and
        run-end deletes. Returns the deleted row, or None.
        """
        with get_session() as session:
            row = session.execute(_delete_pending_returning(conversation_id)).mappings().first()
            if row is not None:
                session.execute(_delete_checkpoints(conversation_id))
                mark(session, conversation_key(conversation_id))
            _end_orphans(session, conversation_id, _CANCELLED_BY)
            session.commit()
            return dict(row) if row is not None else None

    def delete_checkpoints_if_no_pending(self, conversation_id: str) -> int:
        """Delete the checkpoint rows only when the conversation has no pending row, so a newer pause keeps them."""
        no_pending = ~exists().where(_P.conversation_id == conversation_id)
        return self._execute(_delete_checkpoints(conversation_id).where(no_pending), conversation_id)

    @staticmethod
    def _execute(statement, conversation_id: str) -> int:
        try:
            with get_session() as session:
                result = session.execute(statement)
                session.commit()
                return result.rowcount
        except IntegrityError as error:  # the foreign key: the conversation row must exist
            raise ValueError(f"Conversation not found: {conversation_id}") from error
