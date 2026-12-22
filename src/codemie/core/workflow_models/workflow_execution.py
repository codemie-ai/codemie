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

from datetime import datetime
from uuid import uuid4
from enum import Enum
from typing import Any, ClassVar, List, Literal, Optional

from codemie.core.ability import Ability, Action, Owned
from codemie.configs.logger import logger
from codemie.core.exceptions import OwnershipLostError
from codemie.core.models import FileNamesCountValidatorMixin, RunAttributesValidatorMixin, TokensUsage, UserEntity
from codemie.core.run_attributes import RUN_ATTRIBUTES_RESPONSE_DESC, WORKFLOW_RUN_ATTRIBUTES_REQUEST_DESC
from codemie.core.unicode_utils import replace_lone_surrogates
from codemie.rest_api.models.base import BaseModelWithSQLSupport, CommonBaseModel, PydanticListType, PydanticType
from codemie.rest_api.models.conversation import GeneratedMessage
from codemie.rest_api.models.standard import PostResponse
from codemie.rest_api.security.user import User
from codemie.clients.postgres import get_session
from pydantic import BaseModel, Field, field_validator, model_serializer
from sqlalchemy import Integer, and_, inspect, or_, update as sql_update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.orm.exc import StaleDataError
from sqlmodel import Column
from sqlmodel import Field as SQLField
from sqlmodel import Index, Session, select, text

# Columns that ordinary full-row writes never touch: each has its own dedicated writer.
_DEDICATED_COLUMNS = frozenset({"checkpoints", "recovery_generation"})


class WorkflowExecutionStatusEnum(str, Enum):
    IN_PROGRESS = "In Progress"
    NOT_STARTED = "Not Started"
    INTERRUPTED = "Interrupted"
    FAILED = "Failed"
    SUCCEEDED = "Succeeded"
    ABORTED = "Aborted"
    AUTHENTICATION_REQUIRED = "AUTHENTICATION_REQUIRED"
    RECOVERING = "RECOVERING"
    NEEDS_TRIAGE = "NEEDS_TRIAGE"


ACTIVE_STATUSES: frozenset[WorkflowExecutionStatusEnum] = frozenset(
    {WorkflowExecutionStatusEnum.IN_PROGRESS, WorkflowExecutionStatusEnum.RECOVERING}
)
TERMINAL_STATUSES: frozenset[WorkflowExecutionStatusEnum] = frozenset(
    {
        WorkflowExecutionStatusEnum.SUCCEEDED,
        WorkflowExecutionStatusEnum.FAILED,
        WorkflowExecutionStatusEnum.ABORTED,
        WorkflowExecutionStatusEnum.INTERRUPTED,
    }
)


class WorkflowExecutionCheckpoint(BaseModel):
    timestamp: str
    data: str
    metadata: str
    # Writes of the graph tasks that finished in the step this checkpoint starts: a resume does not re-run them.
    # Each item: {"task_id", "idx", "channel", "value"} with `value` serialized like `data`. Rows saved before
    # this field existed have neither, and read as no writes.
    checkpoint_id: str | None = None
    writes: list[dict[str, Any]] = Field(default_factory=list)


class WorkflowExecutionStateThought(BaseModelWithSQLSupport, table=True):
    """Holds output of codemie.core.workflow execution state. Can be either root-level or nested"""

    __tablename__ = "workflow_execution_state_thoughts"

    execution_state_id: str = SQLField(index=True)
    parent_id: Optional[str] = SQLField(default=None, index=True)
    author_name: str
    author_type: str
    content: str
    input_text: Optional[str] = None

    @classmethod
    def get_root(
        cls, state_ids: List[str], include_children_field=False
    ) -> List['WorkflowExecutionStateThoughtShort|WorkflowExecutionStateThoughtWithChildren']:
        """Returns thought without the parent id (root-level)"""
        response_class = (
            WorkflowExecutionStateThoughtWithChildren if include_children_field else WorkflowExecutionStateThoughtShort
        )

        with Session(cls.get_engine()) as session:
            query = (
                select(cls)
                .where(
                    cls.execution_state_id.in_(state_ids),
                    cls.parent_id.is_(None),  # Root level thoughts have no parent
                )
                .order_by(cls.date.asc())
            )

            results = session.exec(query).all()
        return [response_class(**result.model_dump()) for result in results]

    @classmethod
    def get_all(cls, ids: List[str]) -> List['WorkflowExecutionStateThoughtWithChildren']:
        """Returns all thoughts by state ids"""
        with Session(cls.get_engine()) as session:
            query = select(cls).where(cls.id.in_(ids)).order_by(cls.date.asc())

            results = session.exec(query).all()
        return [WorkflowExecutionStateThoughtWithChildren(**result.model_dump()) for result in results]

    @classmethod
    def get_all_by_parent_ids(
        cls,
        parent_ids: List[str],
    ) -> List['WorkflowExecutionStateThoughtWithChildren']:
        """Returns all thoughts by parent ids"""
        with Session(cls.get_engine()) as session:
            query = select(cls).where(cls.parent_id.in_(parent_ids)).order_by(cls.date.asc())

            results = session.exec(query).all()
        return [WorkflowExecutionStateThoughtWithChildren(**result.model_dump()) for result in results]


class BaseWorkflowExecutionState(CommonBaseModel):
    execution_id: str = SQLField(index=True)
    name: str
    state_id: Optional[str] = None
    task: Optional[str] = ""
    status: WorkflowExecutionStatusEnum = WorkflowExecutionStatusEnum.NOT_STARTED
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    preceding_state_ids: Optional[list[str]] = SQLField(
        default=None,
        sa_column=Column(JSONB, nullable=True),
    )
    iteration_number: Optional[int] = None
    history_index: Optional[int] = None
    truncated: bool = False


class WorkflowExecutionState(BaseModelWithSQLSupport, BaseWorkflowExecutionState, table=True):
    __tablename__ = "workflow_execution_states"
    output: Optional[str] = None

    @classmethod
    def latest_in_progress_step_names(cls, execution_ids: list[str]) -> dict[str, str]:
        """Return, per execution id, the name of its IN_PROGRESS step with the latest ``started_at``.

        One query. Steps with a null ``started_at`` rank last. Executions without an IN_PROGRESS step are absent.
        """
        if not execution_ids:
            return {}
        query = (
            select(cls.execution_id, cls.name)
            .where(cls.execution_id.in_(execution_ids), cls.status == WorkflowExecutionStatusEnum.IN_PROGRESS)
            .distinct(cls.execution_id)
            .order_by(cls.execution_id, cls.started_at.desc().nulls_last())
        )
        with get_session(cls.get_engine()) as session:
            return {row[0]: row[1] for row in session.exec(query).all()}

    def save_guarded(
        self,
        *,
        root_execution_id: str | None,
        expected_generation: int | None,
        refresh: bool = False,
        validate: bool = True,
    ) -> PostResponse:
        """Like ``save``, refused with ``OwnershipLostError`` when the root execution holds another generation.

        The root row is read and share-locked in the same transaction as the state write, so a takeover
        cannot change the generation between the check and the write. The check applies only while
        workflow recovery is enabled and the caller knows its root row.
        """
        from codemie.enterprise.workflow_recovery import is_workflow_recovery_enabled

        if root_execution_id is None or not is_workflow_recovery_enabled():
            return self.save(refresh=refresh, validate=validate)
        if not self.id:
            self.id = str(uuid4())
        if not self.date:
            self.date = datetime.now()
            self.update_date = self.date
        if validate:
            validation_message = self.validate_fields()
            if validation_message:
                raise ValueError(validation_message)
        with get_session(self.get_engine()) as session:
            WorkflowExecution.lock_generation_for_step(session, root_execution_id, expected_generation)
            session.add(self)
            session.commit()
            session.refresh(self)
        return PostResponse(id=str(self.id))


class WorkflowExecutionTransition(BaseModelWithSQLSupport, table=True):
    """Captures intermediate workflow state transitions between nodes.

    Records the transition from one workflow node to another, including:
    - from_state: The node that just completed execution
    - to_state: The next node to be executed
    - workflow_context: Full LangGraph state snapshot at transition point (JSONB)
    - date: Timestamp inherited from base model (automatically set on save)

    This provides observability and debugging capabilities by allowing replay
    of the exact data flow between workflow nodes.
    """

    __tablename__ = "workflow_execution_transitions"

    execution_id: str = SQLField(index=True)
    from_state_id: Optional[str] = SQLField(default=None, index=True)
    to_state_id: Optional[str] = SQLField(default=None, index=True)
    workflow_context: dict[str, Any] = SQLField(
        default_factory=dict,
        sa_column=Column(JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    )


class WorkflowExecution(BaseModelWithSQLSupport, Owned, table=True):
    __tablename__ = "workflow_executions"

    workflow_id: str = SQLField(index=True)
    execution_id: str = SQLField(index=True)
    overall_status: WorkflowExecutionStatusEnum = WorkflowExecutionStatusEnum.NOT_STARTED
    output: Optional[str] = None
    name: Optional[str] = None
    prompt: Optional[str] = None
    file_names: list[str] = SQLField(
        default_factory=list, sa_column=Column(JSONB, nullable=True, server_default=text("'[]'::jsonb"))
    )
    attributes: dict[str, str] | None = SQLField(
        default=None, sa_column=Column(JSONB, nullable=True), description=RUN_ATTRIBUTES_RESPONSE_DESC
    )
    created_by: Optional[UserEntity] = SQLField(default=None, sa_column=Column(PydanticType(UserEntity)))
    updated_by: Optional[UserEntity] = SQLField(default=None, sa_column=Column(PydanticType(UserEntity)))
    checkpoints: Optional[List[WorkflowExecutionCheckpoint]] = SQLField(
        default_factory=list, sa_column=Column(PydanticListType(WorkflowExecutionCheckpoint))
    )
    tokens_usage: Optional[TokensUsage] = SQLField(default=None, sa_column=Column(PydanticType(TokensUsage)))
    project: Optional[str] = SQLField(default=None)
    date: Optional[datetime] = None
    update_date: Optional[datetime] = None
    history: Optional[List[GeneratedMessage]] = SQLField(
        default_factory=list, sa_column=Column(PydanticListType(GeneratedMessage))
    )
    conversation_id: Optional[str] = SQLField(default=None, index=True)
    parent_execution_id: Optional[str] = SQLField(default=None, index=True)
    active_sub_execution_id: Optional[str] = SQLField(default=None, index=True)
    recovery_generation: int | None = SQLField(default=None, nullable=True)
    config_hash: str | None = SQLField(default=None)
    # Raised only by SQL expression in WorkflowExecutionStateFinding.add_finding; update() must not rewrite it
    findings_total: int = SQLField(default=0, sa_column=Column(Integer, nullable=False, server_default=text("0")))
    _MERGE_EXCLUDED_COLUMNS: ClassVar[tuple[str, ...]] = ("findings_total",)
    # Custom PostgreSQL indexes
    __table_args__ = (Index('ix_workflow_executions_created_by_user_id', text("(created_by->>'user_id')")),)

    def save(self, refresh: bool = False, validate: bool = True) -> PostResponse:
        # Inserts retain their dedicated column values; ordinary writes of existing
        # executions must never include a stale or deliberately reassigned one.
        if not inspect(self).transient:
            for column in _DEDICATED_COLUMNS:
                set_committed_value(self, column, getattr(self, column))
        return super().save(refresh=refresh, validate=validate)

    def update(self, refresh: bool = False, validate: bool = True, touch_timestamp: bool = True) -> PostResponse:  # noqa: ARG002 - same signature as update_guarded
        self._execute_write(self._update_values(validate, touch_timestamp), guarded=False)
        return PostResponse(id=self.id)

    def write_checkpoints(self) -> None:
        """Persist only checkpoints, without changing unrelated execution fields."""
        self._execute_write({"checkpoints": self.checkpoints}, guarded=False)

    def write_tokens_usage(self) -> None:
        """Persist only tokens_usage: no update_date, and no status or generation a recovery writer owns."""
        self._execute_write({"tokens_usage": self.tokens_usage}, guarded=False)

    def update_guarded(  # noqa: PLR0913 - keyword-only guard arguments of the shared writer
        self,
        *,
        expected_generation: int | None,
        root_execution_id: str | None = None,
        clear_generation: bool = False,
        refresh: bool = False,  # noqa: ARG002 - same signature as update
        validate: bool = True,
        touch_timestamp: bool = True,
    ) -> PostResponse:
        """Like ``update``, refused with ``OwnershipLostError`` when the row holds another recovery generation.

        ``expected_generation`` comes from the caller, never from ``self.recovery_generation``.
        ``root_execution_id`` names the root row a child execution is owned through; see ``_execute_write``.
        ``clear_generation`` also sets the column to null, which leaves the row unmanaged.
        """
        values = self._update_values(validate, touch_timestamp)
        if clear_generation:
            values["recovery_generation"] = None
        self._execute_write(
            values, guarded=True, expected_generation=expected_generation, root_execution_id=root_execution_id
        )
        return PostResponse(id=self.id)

    def write_checkpoints_guarded(
        self, *, expected_generation: int | None, root_execution_id: str | None = None
    ) -> None:
        """Like ``write_checkpoints``, refused with ``OwnershipLostError`` for a stale recovery generation."""
        self._execute_write(
            {"checkpoints": self.checkpoints},
            guarded=True,
            expected_generation=expected_generation,
            root_execution_id=root_execution_id,
        )

    def _update_values(self, validate: bool, touch_timestamp: bool) -> dict[str, Any]:
        if touch_timestamp:
            self.update_date = datetime.now()
        if validate:
            validation_message = self.validate_fields()
            if validation_message:
                raise ValueError(validation_message)
        # _MERGE_EXCLUDED_COLUMNS (main): columns raised by a targeted UPDATE elsewhere (findings_total); the
        # full write must keep the persisted value, as the base update() merge does.
        excluded = {"id"} | _DEDICATED_COLUMNS | set(self._MERGE_EXCLUDED_COLUMNS)
        return {
            column.key: getattr(self, column.key) for column in self.__table__.columns if column.key not in excluded
        }

    def _execute_write(
        self,
        values: dict[str, Any],
        *,
        guarded: bool,
        expected_generation: int | None = None,
        root_execution_id: str | None = None,
    ) -> None:
        """Run the single UPDATE behind every execution write.

        A guarded write adds the generation condition only when workflow recovery is enabled. A null
        row stays writable for every writer, so rows written before recovery keep today's behaviour.
        A child row keeps a null generation, so when ``root_execution_id`` names another row, that root row is
        share-locked and compared first, in the same transaction: root before child, as in ``save_guarded``.
        """
        model = type(self)
        statement = sql_update(model).where(model.id == self.id).values(**values)
        check_root = False
        if guarded:
            from codemie.enterprise.workflow_recovery import is_workflow_recovery_enabled

            if is_workflow_recovery_enabled():
                column = model.recovery_generation
                statement = statement.where(or_(column.is_(None), column == expected_generation))
                check_root = root_execution_id is not None and root_execution_id != self.execution_id
        with get_session(self.get_engine()) as session:
            if check_root:
                model.lock_generation_for_step(session, root_execution_id, expected_generation)
            result = session.execute(statement)
            if result.rowcount == 0:
                if guarded:
                    self._raise_refused_or_deleted(session, self.id, expected_generation)
                raise StaleDataError(f"Record {self.id} has been deleted")
            session.commit()

    @classmethod
    def set_recovery_generation(cls, id: str, expected_previous: int | None, generation: int | None) -> None:
        """Compare-and-set the recovery generation; both values come from the caller.

        The recovery flag does not apply. Only the generation column is written, and only
        when the row still holds ``expected_previous`` (null matches null only).
        """
        column = cls.recovery_generation
        statement = (
            sql_update(cls)
            .where(cls.id == id, column.is_not_distinct_from(expected_previous))
            .values(recovery_generation=generation)
        )
        with get_session(cls.get_engine()) as session:
            result = session.execute(statement)
            if result.rowcount == 0:
                cls._raise_refused_or_deleted(session, id, expected_previous)
            session.commit()

    @classmethod
    def mark_recovering(cls, execution_id: str, generation: int) -> bool:
        """Mark a lost execution RECOVERING and bump its generation, in one conditional UPDATE.

        Matches by ``execution_id`` (not the primary key). Only managed rows (non-null generation) qualify:
        IN_PROGRESS below ``generation``, or RECOVERING at or below it (a repeat of the same mark).
        Writes the status and generation columns only. The recovery flag does not apply.
        Returns True when at least one row changed.
        """
        column = cls.recovery_generation
        status = cls.overall_status
        statement = (
            sql_update(cls)
            .where(
                cls.execution_id == execution_id,
                column.is_not(None),
                or_(
                    and_(status == WorkflowExecutionStatusEnum.IN_PROGRESS, column < generation),
                    and_(status == WorkflowExecutionStatusEnum.RECOVERING, column <= generation),
                ),
            )
            .values(overall_status=WorkflowExecutionStatusEnum.RECOVERING, recovery_generation=generation)
        )
        with get_session(cls.get_engine()) as session:
            result = session.execute(statement)
            session.commit()
        if result.rowcount > 1:
            logger.warning(f"mark_recovering matched {result.rowcount} rows for execution_id={execution_id}")
        return result.rowcount >= 1

    @classmethod
    def mark_in_progress_from_recovering(cls, execution_id: str, generation: int) -> bool:
        """Move a RECOVERING execution to IN_PROGRESS when it still holds ``generation``, in one conditional UPDATE."""
        return cls._switch_status_at_generation(
            execution_id,
            generation,
            expected=WorkflowExecutionStatusEnum.RECOVERING,
            target=WorkflowExecutionStatusEnum.IN_PROGRESS,
        )

    @classmethod
    def revert_in_progress_to_recovering(cls, execution_id: str, generation: int) -> bool:
        """Mirror of ``mark_in_progress_from_recovering``: IN_PROGRESS at ``generation`` back to RECOVERING."""
        return cls._switch_status_at_generation(
            execution_id,
            generation,
            expected=WorkflowExecutionStatusEnum.IN_PROGRESS,
            target=WorkflowExecutionStatusEnum.RECOVERING,
        )

    @classmethod
    def _switch_status_at_generation(
        cls,
        execution_id: str,
        generation: int,
        expected: WorkflowExecutionStatusEnum,
        target: WorkflowExecutionStatusEnum,
    ) -> bool:
        """Write only status and update date, only when the row holds ``expected`` at ``generation``.

        Matches by ``execution_id`` (not the primary key). Never writes the generation.
        The recovery flag does not apply. Returns True when at least one row changed.
        """
        statement = (
            sql_update(cls)
            .where(
                cls.execution_id == execution_id,
                cls.overall_status == expected,
                cls.recovery_generation == generation,
            )
            .values(overall_status=target, update_date=datetime.now())
        )
        with get_session(cls.get_engine()) as session:
            result = session.execute(statement)
            session.commit()
        if result.rowcount > 1:
            logger.warning(
                f"status switch {expected.name}->{target.name} matched {result.rowcount} rows "
                f"for execution_id={execution_id}"
            )
        return result.rowcount >= 1

    @classmethod
    def lock_generation_for_step(
        cls, session: Session, root_execution_id: str, expected_generation: int | None
    ) -> None:
        """Share-lock the root row and refuse with ``OwnershipLostError`` unless it still holds ``expected_generation``.

        FOR SHARE, not FOR UPDATE: parallel nodes of one run do not queue behind each other, while a
        takeover's UPDATE of the generation still waits for them. A null row is writable for every writer.
        The lock lasts until the caller's transaction ends, so the caller writes in the same session.
        """
        statement = (
            select(cls.recovery_generation).where(cls.execution_id == root_execution_id).with_for_update(read=True)
        )
        row = session.execute(statement).first()
        if row is None:
            return  # the root row is gone: the write itself reports a deletion where it matters
        current = row[0]
        if current is not None and current != expected_generation:
            raise OwnershipLostError(root_execution_id, expected_generation)

    @classmethod
    def _raise_refused_or_deleted(cls, session: Session, execution_id: str, expected: int | None) -> None:
        """After a refused UPDATE: a present row lost ownership, a missing row was deleted."""
        if session.execute(select(cls.id).where(cls.id == execution_id)).first() is not None:
            raise OwnershipLostError(execution_id, expected)
        raise StaleDataError(f"Record {execution_id} has been deleted")

    @classmethod
    def get_by_workflow_id(cls, workflow_id: str, user: Optional[User] = None):
        entries = cls.get_all_by_fields({"workflow_id": workflow_id})
        if user:
            return [entry for entry in entries if Ability(user).can(Action.READ, entry)]

        return entries

    @classmethod
    def get_by_execution_id(cls, execution_id: str):
        return cls.get_all_by_fields({"execution_id": execution_id})

    @classmethod
    def list_managed_roots(
        cls, status: WorkflowExecutionStatusEnum
    ) -> list[tuple[str, WorkflowExecutionStatusEnum, int]]:
        """Return ``(execution_id, overall_status, recovery_generation)`` of recovery-managed root executions.

        A managed root has no parent and a non-null recovery generation. Selects only these columns; no limit.
        """
        query = select(cls.execution_id, cls.overall_status, cls.recovery_generation).where(
            cls.parent_execution_id.is_(None),
            cls.recovery_generation.is_not(None),
            cls.overall_status == status,
        )
        with get_session(cls.get_engine()) as session:
            return [(row[0], row[1], row[2]) for row in session.exec(query).all()]

    @classmethod
    def get_active_by_conversation_id(cls, conversation_id: str) -> list["WorkflowExecution"]:
        """Return the executions of a conversation that are IN_PROGRESS or RECOVERING."""
        if not conversation_id:
            return []
        query = select(cls).where(
            cls.conversation_id == conversation_id,
            cls.overall_status.in_(ACTIVE_STATUSES),
        )
        with get_session(cls.get_engine()) as session:
            return list(session.exec(query).all())

    @classmethod
    def _delete_executions_cascade(cls, session: Session, execution_ids: list[str]) -> None:
        """Delete child records for the given execution_ids in dependency order.

        Removes grandchild thoughts, then child transitions, then child states.
        The parent execution rows are intentionally NOT deleted here — each calling
        method handles the parent delete differently (ORM vs bulk SQL).

        Deletion order: thoughts (grandchild) → transitions (child) → states (child).
        """
        from sqlalchemy import delete as sql_delete
        from codemie.core.workflow_models.workflow_execution_findings import WorkflowExecutionStateFinding

        if not execution_ids:
            return

        # A running workflow may still be writing findings. add_finding holds FOR KEY SHARE on the execution row,
        # so this lock waits for an in-flight finding to commit, and a finding started after it sees no execution.
        session.exec(select(cls.id).where(cls.execution_id.in_(execution_ids)).order_by(cls.id).with_for_update()).all()

        # Findings are keyed by execution_id and have no children
        session.exec(
            sql_delete(WorkflowExecutionStateFinding).where(
                WorkflowExecutionStateFinding.execution_id.in_(execution_ids)
            )
        )

        # Gather state IDs needed to cascade to thoughts (which key off execution_state_id)
        state_ids = session.exec(
            select(WorkflowExecutionState.id).where(WorkflowExecutionState.execution_id.in_(execution_ids))
        ).all()

        # Delete thoughts first (grandchild → child → parent order)
        if state_ids:
            session.exec(
                sql_delete(WorkflowExecutionStateThought).where(
                    WorkflowExecutionStateThought.execution_state_id.in_(state_ids)
                )
            )

        # Delete transitions
        session.exec(
            sql_delete(WorkflowExecutionTransition).where(WorkflowExecutionTransition.execution_id.in_(execution_ids))
        )

        # Delete states
        session.exec(sql_delete(WorkflowExecutionState).where(WorkflowExecutionState.execution_id.in_(execution_ids)))

    @classmethod
    def delete(cls, execution_config_id: str):
        with Session(cls.get_engine()) as session:
            execution = session.get(cls, execution_config_id)
            if execution:
                cls._delete_executions_cascade(session, [execution.execution_id])
                # Delete parent execution by primary key
                session.delete(execution)
                session.commit()
                return {"status": "deleted"}
            return {"status": "not found"}

    @classmethod
    def delete_by_conversation_ids(cls, session: Session, conversation_ids: list[str]) -> None:
        """Delete executions (and children: thoughts → transitions → states → executions)
        linked to the given conversation_ids, within the caller's session.

        Must be called *before* the parent Conversation rows are deleted so that all
        deletes commit atomically.  The caller owns the session and the commit boundary.

        Deletion order mirrors WorkflowExecution.delete():
          thoughts (grandchild) → transitions (child) → states (child) → executions (parent).
        """
        from sqlalchemy import delete as sql_delete

        # Gather the business execution_ids for all executions linked to these conversations
        execution_ids = session.exec(select(cls.execution_id).where(cls.conversation_id.in_(conversation_ids))).all()
        if not execution_ids:
            return

        cls._delete_executions_cascade(session, execution_ids)

        # Delete the parent execution rows — scoped to the PKs collected above for
        # consistency with the child deletes (transitions/states also scope by
        # execution_id, not conversation_id).  Note: under READ COMMITTED with no
        # DB-level FK, scoping by PK trades over-delete (old approach: a row inserted
        # AFTER the SELECT with the same conversation_id would be caught) for an
        # orphan race (the inserted row is now missed).  Neither is strictly safer;
        # this form is more consistent with the sibling child-delete pattern.
        session.exec(sql_delete(cls).where(cls.execution_id.in_(execution_ids)))

    def is_active(self) -> bool:
        """True while the execution has not started yet, is running, or is being recovered after a pod loss."""
        return self.overall_status in ACTIVE_STATUSES or self.overall_status == WorkflowExecutionStatusEnum.NOT_STARTED

    def is_owned_by(self, user: User):
        return self.created_by.user_id == user.id

    def is_managed_by(self, user: User):
        return self.project in user.admin_project_names

    def is_shared_with(self, user: User):
        return self.project in user.project_names


class UpdateWorkflowExecutionOutputRequest(BaseModel):
    output: str = Field(min_length=1)
    state_id: str


class WorkflowExecutionOutputChangeRequest(BaseModel):
    original_output: str
    request: str


class FindingResponse(BaseModel):
    """A runtime contract finding as shown on the execution GET."""

    id: str | None = None
    execution_state_id: str
    state_id: str
    iteration_key: str
    check: str
    field: str
    expected: str | None = None
    actual: str | None = None
    mode: str
    message: str
    provenance: dict[str, Any] | None = None
    date: datetime | None = None


class WorkflowExecutionResponse(BaseModel):
    id: Optional[str] = None
    prompt: Optional[str] = None
    file_name: Optional[str] = None
    file_names: list[str] = []
    attributes: dict[str, str] | None = Field(default=None, description=RUN_ATTRIBUTES_RESPONSE_DESC)
    workflow_id: str
    execution_id: str
    conversation_id: Optional[str] = None
    overall_status: WorkflowExecutionStatusEnum = WorkflowExecutionStatusEnum.NOT_STARTED
    output: Optional[str] = None
    tokens_usage: Optional[TokensUsage] = None
    created_by: Optional[UserEntity] = None
    updated_by: Optional[UserEntity] = None
    date: Optional[datetime] = None
    update_date: Optional[datetime] = None
    findings: list[FindingResponse] | None = None
    findings_total: int | None = None
    dropped_count: int | None = None

    @field_validator('file_names', mode='before')
    @classmethod
    def coerce_file_names(cls, v: Any) -> list[str]:
        return v or []

    @model_serializer(mode="wrap")
    def _omit_unset_runtime_fields(self, handler):
        # Runtime fields exist only while runtime checks are on; a None value means the key is left out
        data = handler(self)
        for key in ("findings", "findings_total", "dropped_count"):
            if data.get(key) is None:
                data.pop(key, None)
        return data


class CreateWorkflowExecutionRequest(FileNamesCountValidatorMixin, RunAttributesValidatorMixin, BaseModel):
    user_input: Optional[str] = ""
    file_name: Optional[str] = None
    file_names: Optional[list[str]] = None
    propagate_headers: bool = False
    stream: bool = False
    stream_format: Optional[Literal["sse", "ndjson"]] = None
    conversation_id: Optional[str] = None  # Continue existing conversation or create new one
    session_id: Optional[str] = Field(
        default=None,
        description="Session identifier for Langfuse tracing. If not provided, execution_id will be used.",
    )
    disable_cache: Optional[bool] = Field(
        default=False,
        description="Disable prompt caching for this workflow execution (applies to workflow agent LLMs only)",
    )
    tags: Optional[list[str]] = Field(
        default=None,
        description="Tags to attach to the Langfuse workflow execution trace.",
    )
    delete_on_completion: bool = Field(
        default=False,
        description="If true, automatically delete the workflow execution after completion (success or failure). "
        "If Langfuse traces are enabled, deletion occurs after traces are submitted.",
    )
    attributes: dict[str, str] | None = Field(default=None, description=WORKFLOW_RUN_ATTRIBUTES_REQUEST_DESC)

    @field_validator('user_input')
    @classmethod
    def sanitize_user_input(cls, v: Optional[str]) -> Optional[str]:
        return v if v is None else replace_lone_surrogates(v)


class ResumeWorkflowExecutionRequest(FileNamesCountValidatorMixin, BaseModel):
    user_input: str | None = None
    file_names: list[str] | None = None

    @field_validator('user_input')
    @classmethod
    def sanitize_user_input(cls, v: str | None) -> str | None:
        return v if v is None else replace_lone_surrogates(v)


class WorkflowExecutionStateThoughtShort(BaseModel):
    id: str
    execution_state_id: str
    parent_id: Optional[str] = None
    author_name: str
    author_type: str
    date: datetime


class WorkflowExecutionStateThoughtWithChildren(BaseModel):
    id: str
    execution_state_id: str
    parent_id: Optional[str] = None
    author_name: str
    author_type: str
    input_text: Optional[str] = None
    content: str
    date: datetime
    children: Optional[List['WorkflowExecutionStateThoughtWithChildren']] = None


class WorkflowExecutionStateResponse(BaseWorkflowExecutionState):
    thoughts: List[WorkflowExecutionStateThoughtShort] = []


class WorkflowExecutionStateOutput(BaseModel):
    output: Optional[str] = None
    truncated: bool = False


class WorkflowExecutionStateWithThougths(BaseWorkflowExecutionState):
    output: Optional[str] = None
    thoughts: List[WorkflowExecutionStateThoughtShort] = []


class WorkflowExecutionTransitionResponse(BaseModel):
    """Response model for workflow execution transition records.

    Represents a single node-to-node transition with full context snapshot.
    """

    id: str
    execution_id: str
    from_state_id: Optional[str] = None
    to_state_id: Optional[str] = None
    workflow_context: dict[str, Any]
    date: datetime


class WorkflowConversationListItem(BaseModel):
    """Workflow conversation list item for chat history display"""

    conversation_id: str
    workflow_id: str
    workflow_name: str
    execution_count: int  # Number of executions in this conversation
    last_user_input: str | None = None
    last_execution_id: str | None = None
    last_execution_status: WorkflowExecutionStatusEnum | None = None
    date: datetime  # Date of first execution
    update_date: datetime | None = None  # Date of last execution
