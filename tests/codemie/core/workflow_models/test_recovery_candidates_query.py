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

"""Narrow read queries the workflow-recovery detector calls.

The PostgreSQL tests use the opt-in pg_engine fixture and skip without TEST_LOCAL_PG_URL.
"""

from datetime import datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.schema import CreateTable
from sqlmodel import Session

from codemie.core.workflow_models import WorkflowExecution, WorkflowExecutionState, WorkflowExecutionStatusEnum
from tests.codemie.workflows.test_checkpoint_postgres_concurrency import pg_engine  # noqa: F401

MODULE = "codemie.core.workflow_models.workflow_execution"
IN_PROGRESS = WorkflowExecutionStatusEnum.IN_PROGRESS
RECOVERING = WorkflowExecutionStatusEnum.RECOVERING


@pytest.fixture
def pg_with_states(pg_engine, monkeypatch):  # noqa: F811
    """pg_engine creates only the executions table; add the states table and route the model to the same engine."""
    # CreateTable alone: the status enum type already exists from the executions table
    with pg_engine.begin() as connection:
        connection.execute(CreateTable(WorkflowExecutionState.__table__))
    monkeypatch.setattr(WorkflowExecutionState, "get_engine", classmethod(lambda cls: pg_engine))
    return pg_engine


def make_execution(status=IN_PROGRESS, generation=None, parent_execution_id=None):
    execution = WorkflowExecution(
        workflow_id="workflow",
        execution_id=uuid4().hex,
        overall_status=status,
        parent_execution_id=parent_execution_id,
    )
    execution.save()
    if generation is not None:
        with WorkflowExecution.get_engine().begin() as connection:
            connection.execute(
                text("UPDATE workflow_executions SET recovery_generation = :value WHERE id = :id"),
                {"value": generation, "id": execution.id},
            )
    return execution


def make_step(execution_id, name, status=IN_PROGRESS, started_at=None):
    step = WorkflowExecutionState(
        id=str(uuid4()), date=datetime.now(), execution_id=execution_id, name=name, status=status, started_at=started_at
    )
    with Session(WorkflowExecutionState.get_engine()) as session:
        session.add(step)
        session.commit()


def test_list_managed_roots_returns_managed_in_progress_roots(pg_engine):  # noqa: F811
    root = make_execution(generation=3)
    rows = WorkflowExecution.list_managed_roots(IN_PROGRESS)
    assert (root.execution_id, IN_PROGRESS, 3) in rows


def test_list_managed_roots_excludes_children_unmanaged_and_other_statuses(pg_engine):  # noqa: F811
    root = make_execution(generation=1)
    child = make_execution(generation=1, parent_execution_id=root.execution_id)
    unmanaged = make_execution(generation=None)
    completed = make_execution(status=WorkflowExecutionStatusEnum.SUCCEEDED, generation=1)
    recovering = make_execution(status=RECOVERING, generation=2)

    ids = {row[0] for row in WorkflowExecution.list_managed_roots(IN_PROGRESS)}

    assert root.execution_id in ids
    assert not {child.execution_id, unmanaged.execution_id, completed.execution_id, recovering.execution_id} & ids


def test_list_managed_roots_recovering_returns_only_recovering_managed_roots(pg_engine):  # noqa: F811
    in_progress = make_execution(generation=1)
    recovering = make_execution(status=RECOVERING, generation=4)
    recovering_unmanaged = make_execution(status=RECOVERING, generation=None)

    rows = WorkflowExecution.list_managed_roots(RECOVERING)
    ids = {row[0] for row in rows}

    assert (recovering.execution_id, RECOVERING, 4) in rows
    assert not {in_progress.execution_id, recovering_unmanaged.execution_id} & ids
    assert all(row[1] == RECOVERING for row in rows)


def test_list_managed_roots_has_no_limit(pg_engine):  # noqa: F811
    created = {make_execution(generation=0).execution_id for _ in range(150)}
    ids = {row[0] for row in WorkflowExecution.list_managed_roots(IN_PROGRESS)}
    assert created <= ids


def test_latest_in_progress_step_names_picks_latest_started_at(pg_with_states):
    execution = make_execution()
    base = datetime(2026, 1, 1, 12, 0, 0)
    make_step(execution.execution_id, "early", started_at=base)
    make_step(execution.execution_id, "late", started_at=base + timedelta(minutes=5))
    make_step(execution.execution_id, "middle", started_at=base + timedelta(minutes=1))
    make_step(
        execution.execution_id,
        "finished-latest",
        status=WorkflowExecutionStatusEnum.SUCCEEDED,
        started_at=base + timedelta(hours=1),
    )

    assert WorkflowExecutionState.latest_in_progress_step_names([execution.execution_id]) == {
        execution.execution_id: "late"
    }


def test_latest_in_progress_step_names_omits_execution_without_in_progress_step(pg_with_states):
    with_step = make_execution()
    without_step = make_execution()
    only_done = make_execution()
    make_step(with_step.execution_id, "running", started_at=datetime(2026, 1, 1))
    make_step(
        only_done.execution_id, "done", status=WorkflowExecutionStatusEnum.SUCCEEDED, started_at=datetime(2026, 1, 1)
    )

    result = WorkflowExecutionState.latest_in_progress_step_names(
        [with_step.execution_id, without_step.execution_id, only_done.execution_id]
    )

    assert result == {with_step.execution_id: "running"}


def test_latest_in_progress_step_names_ranks_null_started_at_last(pg_with_states):
    execution = make_execution()
    make_step(execution.execution_id, "unknown-start", started_at=None)
    make_step(execution.execution_id, "known-start", started_at=datetime(2026, 1, 1))

    assert WorkflowExecutionState.latest_in_progress_step_names([execution.execution_id]) == {
        execution.execution_id: "known-start"
    }


def test_latest_in_progress_step_names_empty_ids_returns_empty_without_query():
    with patch(f"{MODULE}.get_session") as get_session:
        assert WorkflowExecutionState.latest_in_progress_step_names([]) == {}
    get_session.assert_not_called()


def test_get_active_by_conversation_id_returns_in_progress_and_recovering_not_aborted(pg_engine):  # noqa: F811
    conversation_id = f"conv-{uuid4().hex}"
    other_conversation = make_execution(status=RECOVERING)
    in_progress = make_execution(status=IN_PROGRESS)
    recovering = make_execution(status=RECOVERING)
    aborted = make_execution(status=WorkflowExecutionStatusEnum.ABORTED)
    for row in (in_progress, recovering, aborted):
        with WorkflowExecution.get_engine().begin() as connection:
            connection.execute(
                text("UPDATE workflow_executions SET conversation_id = :c WHERE id = :id"),
                {"c": conversation_id, "id": row.id},
            )

    ids = {row.execution_id for row in WorkflowExecution.get_active_by_conversation_id(conversation_id)}

    assert ids == {in_progress.execution_id, recovering.execution_id}
    assert other_conversation.execution_id not in ids
