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

"""Recovery generation column and the write guard on workflow executions.

The PostgreSQL tests use the opt-in pg_engine fixture and skip without TEST_LOCAL_PG_URL.
"""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import event, inspect, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import make_transient_to_detached
from sqlalchemy.orm.exc import StaleDataError
from sqlmodel import Session

from codemie.core.exceptions import OwnershipLostError
from codemie.core.workflow_models import WorkflowExecution, WorkflowExecutionCheckpoint, WorkflowExecutionStatusEnum
from codemie.core.workflow_models.workflow_models import WorkflowRetryPolicy
from tests.codemie.workflows.test_checkpoint_postgres_concurrency import pg_engine  # noqa: F401

MODULE = "codemie.core.workflow_models.workflow_execution"


def make_execution():
    execution = WorkflowExecution(
        workflow_id="workflow",
        execution_id=uuid4().hex,
        overall_status=WorkflowExecutionStatusEnum.IN_PROGRESS,
        checkpoints=[WorkflowExecutionCheckpoint(timestamp="old", data="old", metadata="old")],
    )
    execution.save()
    return execution


def set_generation_raw(engine, execution_id, value):
    with engine.begin() as connection:
        connection.execute(
            text("UPDATE workflow_executions SET recovery_generation = :value WHERE id = :id"),
            {"value": value, "id": execution_id},
        )


def read_row(engine, execution_id):
    with engine.connect() as connection:
        return (
            connection.execute(
                text("SELECT recovery_generation, overall_status, output FROM workflow_executions WHERE id = :id"),
                {"id": execution_id},
            )
            .mappings()
            .one()
        )


def stale_copy(execution):
    with Session(WorkflowExecution.get_engine()) as session:
        copy = session.get(WorkflowExecution, execution.id)
        session.expunge(copy)
    return copy


def compiled_set_columns(statement):
    compiled = statement.compile(dialect=postgresql.dialect())
    set_clause = str(compiled).split(" SET ", 1)[1].split(" WHERE ", 1)[0]
    return {part.split("=", 1)[0].strip() for part in set_clause.split(", ")}


@contextmanager
def captured_statements(rowcount=1, row_exists=True):
    """Capture statements without PostgreSQL; an UPDATE reports ``rowcount``, a SELECT finds the row or not."""
    statements = []
    session = MagicMock()

    def execute(statement):
        statements.append(statement)
        if statement.is_select:
            return MagicMock(first=MagicMock(return_value=("row",) if row_exists else None))
        return MagicMock(rowcount=rowcount)

    session.execute.side_effect = execute

    @contextmanager
    def fake_session(_engine):
        yield session

    with (
        patch(f"{MODULE}.get_session", fake_session),
        patch.object(WorkflowExecution, "get_engine", classmethod(lambda cls: None)),
    ):
        yield statements


# --- Task 1: column and dedicated columns -------------------------------------------------------


def test_update_set_excludes_dedicated_columns():
    execution = WorkflowExecution(id="exec-1", workflow_id="workflow", execution_id="e", recovery_generation=3)
    with captured_statements() as statements:
        execution.update(validate=False)
    assert len(statements) == 1
    columns = compiled_set_columns(statements[0])
    assert "recovery_generation" not in columns
    assert "checkpoints" not in columns
    assert "id" not in columns
    assert "overall_status" in columns


def test_insert_writes_null_generation(pg_engine):  # noqa: F811
    execution = make_execution()
    assert read_row(pg_engine, execution.id)["recovery_generation"] is None


def test_update_does_not_write_recovery_generation(pg_engine):  # noqa: F811
    execution = make_execution()
    set_generation_raw(pg_engine, execution.id, 7)
    copy = stale_copy(execution)
    copy.recovery_generation = 99
    copy.output = "changed"
    copy.update()
    row = read_row(pg_engine, execution.id)
    assert row["recovery_generation"] == 7
    assert row["output"] == "changed"


def test_save_existing_does_not_write_recovery_generation(pg_engine):  # noqa: F811
    execution = make_execution()
    set_generation_raw(pg_engine, execution.id, 7)
    copy = stale_copy(execution)
    copy.recovery_generation = 99
    copy.output = "changed"
    copy.save()
    row = read_row(pg_engine, execution.id)
    assert row["recovery_generation"] == 7
    assert row["output"] == "changed"


# --- Task 2: guarded writes ---------------------------------------------------------------------

FLAG = "codemie.enterprise.workflow_recovery.is_workflow_recovery_enabled"


@pytest.fixture
def flag_on():
    with patch(FLAG, return_value=True):
        yield


@pytest.fixture
def flag_off():
    with patch(FLAG, return_value=False):
        yield


def managed_execution(engine, generation):
    execution = make_execution()
    set_generation_raw(engine, execution.id, generation)
    return stale_copy(execution)


def capture_updates(engine):
    updates = []

    @event.listens_for(engine, "before_cursor_execute")
    def capture(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("UPDATE WORKFLOW_EXECUTIONS"):
            updates.append(statement)

    return updates


def set_columns(statement):
    set_clause = statement.split(" SET ", 1)[1].split(" WHERE ", 1)[0]
    return {part.split("=", 1)[0].strip() for part in set_clause.split(", ")}


def where_clause(statement):
    return statement.split(" WHERE ", 1)[1]


def test_current_generation_accepted(pg_engine, flag_on):  # noqa: F811
    copy = managed_execution(pg_engine, 5)
    copy.output = "new"
    copy.update_guarded(expected_generation=5)
    row = read_row(pg_engine, copy.id)
    assert row["output"] == "new"
    assert row["recovery_generation"] == 5


def test_stale_generation_rejected(pg_engine, flag_on):  # noqa: F811
    copy = managed_execution(pg_engine, 5)
    copy.output = "stale"
    copy.overall_status = WorkflowExecutionStatusEnum.FAILED
    with pytest.raises(OwnershipLostError) as raised:
        copy.update_guarded(expected_generation=4)
    assert not isinstance(raised.value, StaleDataError)
    row = read_row(pg_engine, copy.id)
    assert row["output"] is None
    assert row["overall_status"] == WorkflowExecutionStatusEnum.IN_PROGRESS.name
    assert row["recovery_generation"] == 5


def test_deleted_row_raises_stale_data_error(pg_engine, flag_on):  # noqa: F811
    copy = managed_execution(pg_engine, 5)
    with pg_engine.begin() as connection:
        connection.execute(text("DELETE FROM workflow_executions WHERE id = :id"), {"id": copy.id})
    with pytest.raises(StaleDataError):
        copy.update_guarded(expected_generation=5)
    with pytest.raises(StaleDataError):
        copy.write_checkpoints_guarded(expected_generation=5)


def test_copy_equal_to_row_with_n_minus_1_rejected(pg_engine, flag_on):  # noqa: F811
    copy = managed_execution(pg_engine, 5)
    assert copy.recovery_generation == 5
    copy.output = "stale"
    with pytest.raises(OwnershipLostError):
        copy.update_guarded(expected_generation=4)
    row = read_row(pg_engine, copy.id)
    assert row["output"] is None
    assert row["recovery_generation"] == 5


def test_none_expected_rejected_on_managed_row(pg_engine, flag_on):  # noqa: F811
    copy = managed_execution(pg_engine, 5)
    copy.output = "stale"
    with pytest.raises(OwnershipLostError):
        copy.update_guarded(expected_generation=None)
    assert read_row(pg_engine, copy.id)["output"] is None


def test_null_row_accepted_flag_on(pg_engine, flag_on):  # noqa: F811
    copy = stale_copy(make_execution())
    copy.output = "new"
    copy.update_guarded(expected_generation=3)
    copy.output = "newer"
    copy.update_guarded(expected_generation=None)
    row = read_row(pg_engine, copy.id)
    assert row["output"] == "newer"
    assert row["recovery_generation"] is None


@pytest.mark.parametrize("flag", [True, False], ids=["flag_on", "flag_off"])
def test_clear_with_status_unmanages(pg_engine, flag):  # noqa: F811
    copy = managed_execution(pg_engine, 5)
    with patch(FLAG, return_value=flag):
        copy.overall_status = WorkflowExecutionStatusEnum.SUCCEEDED
        copy.update_guarded(expected_generation=5, clear_generation=True)
        row = read_row(pg_engine, copy.id)
        assert row["recovery_generation"] is None
        assert row["overall_status"] == WorkflowExecutionStatusEnum.SUCCEEDED.name
    with patch(FLAG, return_value=True):
        copy.output = "later"
        copy.update_guarded(expected_generation=42)
    assert read_row(pg_engine, copy.id)["output"] == "later"


def test_flag_off_where_has_no_generation_condition(pg_engine, flag_off):  # noqa: F811
    copy = managed_execution(pg_engine, 5)
    updates = capture_updates(pg_engine)
    copy.update()
    copy.update_guarded(expected_generation=4)
    copy.update_guarded(expected_generation=4, clear_generation=True)
    assert len(updates) == 3
    plain, guarded, cleared = updates
    assert "recovery_generation" not in where_clause(guarded)
    assert where_clause(guarded) == where_clause(plain)
    assert set_columns(guarded) == set_columns(plain)
    assert set_columns(cleared) == set_columns(plain) | {"recovery_generation"}
    assert read_row(pg_engine, copy.id)["recovery_generation"] is None


def test_flag_on_where_has_generation_condition(pg_engine, flag_on):  # noqa: F811
    copy = managed_execution(pg_engine, 5)
    updates = capture_updates(pg_engine)
    copy.update_guarded(expected_generation=5)
    assert "recovery_generation" in where_clause(updates[0])
    assert "recovery_generation" not in set_columns(updates[0])


def test_checkpoints_guarded_stale_rejected(pg_engine, flag_on):  # noqa: F811
    copy = managed_execution(pg_engine, 5)
    copy.checkpoints = [WorkflowExecutionCheckpoint(timestamp="new", data="new", metadata="new")]
    with pytest.raises(OwnershipLostError):
        copy.write_checkpoints_guarded(expected_generation=4)
    with Session(pg_engine) as session:
        assert session.get(WorkflowExecution, copy.id).checkpoints[0].data == "old"
    copy.write_checkpoints_guarded(expected_generation=5)
    with Session(pg_engine) as session:
        assert session.get(WorkflowExecution, copy.id).checkpoints[0].data == "new"


def test_retry_policy_skips_ownership_lost():
    assert WorkflowRetryPolicy.custom_retry_on(OwnershipLostError("x", 1)) is False


def test_ownership_lost_is_not_stale_data_error():
    assert not issubclass(OwnershipLostError, StaleDataError)
    assert OwnershipLostError.RETRYABLE is False


def test_race_two_sessions(pg_engine, flag_on):  # noqa: F811
    copy = managed_execution(pg_engine, 1)
    copy.output = "stale"
    barrier = threading.Barrier(2)
    with pg_engine.connect() as connection_b:
        transaction_b = connection_b.begin()
        connection_b.execute(
            text("UPDATE workflow_executions SET recovery_generation = 2 WHERE id = :id"), {"id": copy.id}
        )

        def writer_a():
            barrier.wait()
            copy.update_guarded(expected_generation=1)

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(writer_a)
            barrier.wait()
            time.sleep(0.5)
            assert not future.done(), "writer A must block on B's row lock"
            transaction_b.commit()
            with pytest.raises(OwnershipLostError):
                future.result(timeout=10)
    row = read_row(pg_engine, copy.id)
    assert row["output"] is None
    assert row["recovery_generation"] == 2


# --- Task 3: set_recovery_generation compare-and-set ------------------------------------------


def test_set_from_null(pg_engine):  # noqa: F811
    execution = make_execution()
    WorkflowExecution.set_recovery_generation(execution.id, None, 1)
    assert read_row(pg_engine, execution.id)["recovery_generation"] == 1


def test_set_then_new_accepted_old_rejected(pg_engine, flag_on):  # noqa: F811
    copy = managed_execution(pg_engine, 3)
    WorkflowExecution.set_recovery_generation(copy.id, 3, 4)
    copy.output = "new owner"
    copy.update_guarded(expected_generation=4)
    copy.output = "old owner"
    with pytest.raises(OwnershipLostError):
        copy.update_guarded(expected_generation=3)
    row = read_row(pg_engine, copy.id)
    assert row["output"] == "new owner"
    assert row["recovery_generation"] == 4


def test_set_stale_previous_rejected(pg_engine):  # noqa: F811
    copy = managed_execution(pg_engine, 5)
    with pytest.raises(OwnershipLostError):
        WorkflowExecution.set_recovery_generation(copy.id, 4, 5)
    assert read_row(pg_engine, copy.id)["recovery_generation"] == 5


def test_set_on_cleared_row_rejected(pg_engine):  # noqa: F811
    copy = managed_execution(pg_engine, 3)
    set_generation_raw(pg_engine, copy.id, None)
    with pytest.raises(OwnershipLostError):
        WorkflowExecution.set_recovery_generation(copy.id, 3, 4)
    assert read_row(pg_engine, copy.id)["recovery_generation"] is None


def test_set_deleted_row_raises_stale_data_error(pg_engine):  # noqa: F811
    copy = managed_execution(pg_engine, 3)
    with pg_engine.begin() as connection:
        connection.execute(text("DELETE FROM workflow_executions WHERE id = :id"), {"id": copy.id})
    with pytest.raises(StaleDataError) as raised:
        WorkflowExecution.set_recovery_generation(copy.id, 3, 4)
    assert not isinstance(raised.value, OwnershipLostError)


def test_set_writes_only_generation(pg_engine):  # noqa: F811
    execution = make_execution()
    updates = capture_updates(pg_engine)
    WorkflowExecution.set_recovery_generation(execution.id, None, 1)
    assert len(updates) == 1
    assert set_columns(updates[0]) == {"recovery_generation"}


# --- Guard statements without PostgreSQL --------------------------------------------------------


def compiled_where(statement):
    return str(statement.whereclause.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def detached_execution(generation=5):
    execution = WorkflowExecution(id="exec-1", workflow_id="workflow", execution_id="e", recovery_generation=generation)
    make_transient_to_detached(execution)
    return execution


def test_guarded_where_flag_on_without_pg(flag_on):
    execution = detached_execution()
    with captured_statements() as statements:
        execution.update_guarded(expected_generation=5)
        execution.write_checkpoints_guarded(expected_generation=5)
    expected = (
        "workflow_executions.id = 'exec-1' AND (workflow_executions.recovery_generation IS NULL"
        " OR workflow_executions.recovery_generation = 5)"
    )
    assert [compiled_where(statement) for statement in statements] == [expected, expected]
    assert "recovery_generation" not in compiled_set_columns(statements[0])
    assert compiled_set_columns(statements[1]) == {"checkpoints"}


def test_guarded_where_flag_off_without_pg(flag_off):
    execution = detached_execution()
    with captured_statements() as statements:
        execution.update_guarded(expected_generation=5)
        execution.update_guarded(expected_generation=5, clear_generation=True)
    assert [compiled_where(statement) for statement in statements] == ["workflow_executions.id = 'exec-1'"] * 2
    assert "recovery_generation" not in compiled_set_columns(statements[0])
    assert "recovery_generation" in compiled_set_columns(statements[1])


@pytest.mark.parametrize("write", ["update_guarded", "write_checkpoints_guarded"])
def test_accepted_write_raises_nothing_and_skips_existence_check_without_pg(flag_on, write):
    execution = detached_execution()
    with captured_statements(rowcount=1, row_exists=True) as statements:
        getattr(execution, write)(expected_generation=4)
    assert len(statements) == 1
    assert not statements[0].is_select


@pytest.mark.parametrize("write", ["update_guarded", "write_checkpoints_guarded"])
def test_refused_present_row_raises_ownership_lost_without_pg(flag_on, write):
    execution = detached_execution()
    with captured_statements(rowcount=0, row_exists=True) as statements:
        with pytest.raises(OwnershipLostError) as raised:
            getattr(execution, write)(expected_generation=4)
    assert not isinstance(raised.value, StaleDataError)
    assert raised.value.expected_generation == 4
    assert statements[1].is_select


@pytest.mark.parametrize("write", ["update_guarded", "write_checkpoints_guarded"])
def test_refused_missing_row_raises_stale_data_without_pg(flag_on, write):
    execution = detached_execution()
    with captured_statements(rowcount=0, row_exists=False):
        with pytest.raises(StaleDataError) as raised:
            getattr(execution, write)(expected_generation=4)
    assert not isinstance(raised.value, OwnershipLostError)


def test_unguarded_missing_row_raises_stale_data_without_select():
    execution = detached_execution()
    with captured_statements(rowcount=0, row_exists=True) as statements:
        with pytest.raises(StaleDataError):
            execution.update(validate=False)
    assert len(statements) == 1


@pytest.mark.parametrize(
    ("previous", "expected_where"),
    [
        (
            None,
            "workflow_executions.id = 'exec-1' AND workflow_executions.recovery_generation IS NOT DISTINCT FROM NULL",
        ),
        (3, "workflow_executions.id = 'exec-1' AND workflow_executions.recovery_generation IS NOT DISTINCT FROM 3"),
    ],
)
def test_set_recovery_generation_statement_without_pg(previous, expected_where):
    with captured_statements() as statements:
        WorkflowExecution.set_recovery_generation("exec-1", previous, 4)
    assert len(statements) == 1
    assert compiled_where(statements[0]) == expected_where
    assert compiled_set_columns(statements[0]) == {"recovery_generation"}


@pytest.mark.parametrize(("row_exists", "error"), [(True, OwnershipLostError), (False, StaleDataError)])
def test_set_recovery_generation_refused_without_pg(row_exists, error):
    with captured_statements(rowcount=0, row_exists=row_exists):
        with pytest.raises(error) as raised:
            WorkflowExecution.set_recovery_generation("exec-1", 3, 4)
    assert type(raised.value) is error


def test_save_existing_pins_recovery_generation_without_pg():
    execution = detached_execution(generation=5)
    execution.recovery_generation = 99
    assert inspect(execution).attrs.recovery_generation.history.has_changes()
    seen = {}

    def fake_save(self, refresh=False, validate=True):
        seen["changed"] = inspect(self).attrs.recovery_generation.history.has_changes()

    with patch("codemie.rest_api.models.base.BaseModelWithSQLSupport.save", fake_save):
        execution.save()
    assert seen == {"changed": False}


def test_save_new_keeps_recovery_generation_without_pg():
    execution = WorkflowExecution(workflow_id="workflow", execution_id="e", recovery_generation=2)
    seen = {}

    def fake_save(self, refresh=False, validate=True):
        seen["value"] = self.recovery_generation
        seen["transient"] = inspect(self).transient

    with patch("codemie.rest_api.models.base.BaseModelWithSQLSupport.save", fake_save):
        execution.save()
    assert seen == {"value": 2, "transient": True}


# --- EPMCDME-16779: step rows are written under the root row's generation ---------------------------


def state_count(engine, execution_id):
    with engine.connect() as connection:
        return connection.execute(
            text("SELECT count(*) FROM workflow_execution_states WHERE execution_id = :id"), {"id": execution_id}
        ).scalar_one()


def make_state(execution_id):
    from codemie.core.workflow_models import WorkflowExecutionState

    return WorkflowExecutionState(execution_id=execution_id, name="step", state_id="step", task="t")


@pytest.fixture
def state_table(pg_engine, monkeypatch):  # noqa: F811
    from codemie.core.workflow_models import WorkflowExecutionState

    WorkflowExecutionState.__table__.create(pg_engine, checkfirst=True)
    monkeypatch.setattr(WorkflowExecutionState, "get_engine", classmethod(lambda cls: pg_engine))
    return pg_engine


def test_step_row_with_stale_generation_is_refused_and_not_inserted(state_table, flag_on):
    execution = make_execution()
    set_generation_raw(state_table, execution.id, 2)
    with pytest.raises(OwnershipLostError):
        make_state(execution.execution_id).save_guarded(root_execution_id=execution.execution_id, expected_generation=1)
    assert state_count(state_table, execution.execution_id) == 0


@pytest.mark.parametrize("generation", [2, None])
def test_step_row_saves_for_current_or_null_generation(state_table, flag_on, generation):
    execution = make_execution()
    set_generation_raw(state_table, execution.id, generation)
    make_state(execution.execution_id).save_guarded(root_execution_id=execution.execution_id, expected_generation=2)
    assert state_count(state_table, execution.execution_id) == 1


def test_step_row_saves_with_flag_off_whatever_the_generation(state_table, flag_off):
    execution = make_execution()
    set_generation_raw(state_table, execution.id, 9)
    make_state(execution.execution_id).save_guarded(root_execution_id=execution.execution_id, expected_generation=1)
    assert state_count(state_table, execution.execution_id) == 1


def test_child_step_row_is_checked_against_the_root_row(state_table, flag_on):
    root = make_execution()
    set_generation_raw(state_table, root.id, 2)
    child_id = uuid4().hex
    make_state(child_id).save_guarded(root_execution_id=root.execution_id, expected_generation=2)
    assert state_count(state_table, child_id) == 1
    with pytest.raises(OwnershipLostError):
        make_state(child_id).save_guarded(root_execution_id=root.execution_id, expected_generation=1)
    assert state_count(state_table, child_id) == 1


def test_takeover_waits_for_an_inflight_step_write_and_the_step_row_stays(state_table, flag_on):
    execution = make_execution()
    set_generation_raw(state_table, execution.id, 1)
    state = make_state(execution.execution_id)
    inside = threading.Event()
    release = threading.Event()
    original = WorkflowExecution.lock_generation_for_step.__func__

    def slow_lock(cls, session, root_id, expected):
        original(cls, session, root_id, expected)
        inside.set()
        release.wait(5)

    with patch.object(WorkflowExecution, "lock_generation_for_step", classmethod(slow_lock)):
        with ThreadPoolExecutor(2) as pool:
            writer = pool.submit(state.save_guarded, root_execution_id=execution.execution_id, expected_generation=1)
            assert inside.wait(5)
            takeover = pool.submit(WorkflowExecution.set_recovery_generation, execution.id, 1, 2)
            time.sleep(0.3)
            assert not takeover.done()  # the share lock holds the takeover back until the step row commits
            release.set()
            writer.result(5)
            takeover.result(5)
    assert state_count(state_table, execution.execution_id) == 1
    assert read_row(state_table, execution.id)["recovery_generation"] == 2


# --- Review 963e160d: a child row and its checkpoints are written under the root row's generation ---


def make_child(root):
    child = WorkflowExecution(
        workflow_id="workflow",
        execution_id=uuid4().hex,
        parent_execution_id=root.execution_id,
        overall_status=WorkflowExecutionStatusEnum.IN_PROGRESS,
        checkpoints=[WorkflowExecutionCheckpoint(timestamp="old", data="old", metadata="old")],
    )
    child.save()
    return stale_copy(child)


def read_checkpoints(engine, execution_id):
    with engine.connect() as connection:
        return connection.execute(
            text("SELECT checkpoints FROM workflow_executions WHERE id = :id"), {"id": execution_id}
        ).scalar_one()


CHILD_WRITES = {
    "update_guarded": lambda child: setattr(child, "output", "stale"),
    "write_checkpoints_guarded": lambda child: setattr(
        child, "checkpoints", [WorkflowExecutionCheckpoint(timestamp="new", data="new", metadata="new")]
    ),
}


@pytest.mark.parametrize("write", list(CHILD_WRITES))
def test_child_write_is_refused_when_the_root_holds_another_generation(pg_engine, flag_on, write):  # noqa: F811
    root = make_execution()
    set_generation_raw(pg_engine, root.id, 2)
    child = make_child(root)
    assert read_row(pg_engine, child.id)["recovery_generation"] is None
    CHILD_WRITES[write](child)
    with pytest.raises(OwnershipLostError) as raised:
        getattr(child, write)(expected_generation=1, root_execution_id=root.execution_id)
    assert raised.value.execution_id == root.execution_id
    assert read_row(pg_engine, child.id)["output"] is None
    assert read_checkpoints(pg_engine, child.id)[0]["timestamp"] == "old"


@pytest.mark.parametrize("write", list(CHILD_WRITES))
@pytest.mark.parametrize("root_generation", [2, None])
def test_child_write_is_accepted_for_the_held_or_null_root_generation(
    pg_engine,  # noqa: F811
    flag_on,
    write,
    root_generation,
):
    root = make_execution()
    set_generation_raw(pg_engine, root.id, root_generation)
    child = make_child(root)
    CHILD_WRITES[write](child)
    getattr(child, write)(expected_generation=2, root_execution_id=root.execution_id)
    if write == "update_guarded":
        assert read_row(pg_engine, child.id)["output"] == "stale"
    else:
        assert read_checkpoints(pg_engine, child.id)[0]["timestamp"] == "new"


@pytest.mark.parametrize("write", list(CHILD_WRITES))
def test_child_write_locks_the_root_before_the_update_without_pg(flag_on, write):
    execution = detached_execution()
    calls = []
    with (
        captured_statements() as statements,
        patch.object(
            WorkflowExecution,
            "lock_generation_for_step",
            side_effect=lambda session, root_id, expected: calls.append((root_id, expected, len(statements))),
        ),
    ):
        getattr(execution, write)(expected_generation=4, root_execution_id="root")
    assert calls == [("root", 4, 0)]  # the root is checked in the same session before the child UPDATE
    assert len(statements) == 1 and not statements[0].is_select


@pytest.mark.parametrize("root_execution_id", [None, "e"])
def test_root_write_does_not_lock_a_second_row_without_pg(flag_on, root_execution_id):
    execution = detached_execution()
    with (
        captured_statements(),
        patch.object(WorkflowExecution, "lock_generation_for_step") as lock,
    ):
        execution.update_guarded(expected_generation=5, root_execution_id=root_execution_id)
        execution.write_checkpoints_guarded(expected_generation=5, root_execution_id=root_execution_id)
    lock.assert_not_called()


def test_child_write_does_not_lock_the_root_with_flag_off_without_pg(flag_off):
    execution = detached_execution()
    with (
        captured_statements(),
        patch.object(WorkflowExecution, "lock_generation_for_step") as lock,
    ):
        execution.update_guarded(expected_generation=5, root_execution_id="root")
        execution.write_checkpoints_guarded(expected_generation=5, root_execution_id="root")
    lock.assert_not_called()


# --- Task 4: column-scoped mark writer ----------------------------------------------------------

IN_PROGRESS = WorkflowExecutionStatusEnum.IN_PROGRESS
RECOVERING = WorkflowExecutionStatusEnum.RECOVERING


def seeded_execution(engine, status, generation):
    execution = make_execution()
    with engine.begin() as connection:
        connection.execute(
            text("UPDATE workflow_executions SET overall_status = :status, recovery_generation = :g WHERE id = :id"),
            {"status": status.name, "g": generation, "id": execution.id},
        )
    return execution


def status_and_generation(engine, execution_id):
    row = read_row(engine, execution_id)
    return row["overall_status"], row["recovery_generation"]


def test_mark_recovering_takes_over_and_refuses_the_old_owner(pg_engine, flag_on):  # noqa: F811
    execution = seeded_execution(pg_engine, IN_PROGRESS, 1)
    old_owner = stale_copy(execution)
    assert WorkflowExecution.mark_recovering(execution.execution_id, 2) is True
    assert status_and_generation(pg_engine, execution.id) == (RECOVERING.name, 2)
    with pytest.raises(OwnershipLostError):
        old_owner.update_guarded(expected_generation=1)


def test_mark_recovering_repeats_for_the_same_generation(pg_engine, flag_off):  # noqa: F811
    execution = seeded_execution(pg_engine, RECOVERING, 2)
    assert WorkflowExecution.mark_recovering(execution.execution_id, 2) is True
    assert status_and_generation(pg_engine, execution.id) == (RECOVERING.name, 2)


@pytest.mark.parametrize(
    "status, generation, target",
    [
        (IN_PROGRESS, 2, 2),
        (WorkflowExecutionStatusEnum.ABORTED, 1, 2),
        (RECOVERING, 3, 2),
        (IN_PROGRESS, None, 2),
    ],
)
def test_mark_recovering_refuses_and_leaves_the_row(pg_engine, flag_off, status, generation, target):  # noqa: F811
    execution = seeded_execution(pg_engine, status, generation)
    assert WorkflowExecution.mark_recovering(execution.execution_id, target) is False
    assert status_and_generation(pg_engine, execution.id) == (status.name, generation)


def test_mark_recovering_returns_false_for_a_missing_id(pg_engine, flag_off):  # noqa: F811
    assert WorkflowExecution.mark_recovering(uuid4().hex, 2) is False


def test_mark_recovering_warns_when_several_rows_share_the_execution_id(pg_engine, flag_off):  # noqa: F811
    first = seeded_execution(pg_engine, IN_PROGRESS, 1)
    second = seeded_execution(pg_engine, IN_PROGRESS, 1)
    with pg_engine.begin() as connection:
        connection.execute(
            text("UPDATE workflow_executions SET execution_id = :e WHERE id = :id"),
            {"e": first.execution_id, "id": second.id},
        )
    with patch(f"{MODULE}.logger") as logger:
        assert WorkflowExecution.mark_recovering(first.execution_id, 2) is True
    assert status_and_generation(pg_engine, first.id) == (RECOVERING.name, 2)
    assert status_and_generation(pg_engine, second.id) == (RECOVERING.name, 2)
    logger.warning.assert_called_once()
    assert first.execution_id in str(logger.warning.call_args)


def test_mark_recovering_writes_only_status_and_generation(pg_engine, flag_off):  # noqa: F811
    execution = seeded_execution(pg_engine, IN_PROGRESS, 1)
    updates = capture_updates(pg_engine)
    WorkflowExecution.mark_recovering(execution.execution_id, 2)
    assert set_columns(updates[0]) == {"overall_status", "recovery_generation"}


@pytest.mark.parametrize(
    "status, generation, expected",
    [
        (RECOVERING, 3, True),
        (WorkflowExecutionStatusEnum.SUCCEEDED, 3, False),
        (WorkflowExecutionStatusEnum.FAILED, 3, False),
        (WorkflowExecutionStatusEnum.ABORTED, 3, False),
        (WorkflowExecutionStatusEnum.NEEDS_TRIAGE, 3, False),
        (IN_PROGRESS, 3, False),
        (RECOVERING, 4, False),
    ],
)
def test_mark_in_progress_from_recovering_applies_only_to_recovering_at_generation(
    pg_engine,  # noqa: F811
    flag_off,
    status,
    generation,
    expected,  # noqa: F811
):
    execution = seeded_execution(pg_engine, status, generation)
    assert WorkflowExecution.mark_in_progress_from_recovering(execution.execution_id, 3) is expected
    after = IN_PROGRESS if expected else status
    assert status_and_generation(pg_engine, execution.id) == (after.name, generation)


def test_revert_in_progress_to_recovering_keeps_aborted(pg_engine, flag_off):  # noqa: F811
    running = seeded_execution(pg_engine, IN_PROGRESS, 3)
    aborted = seeded_execution(pg_engine, WorkflowExecutionStatusEnum.ABORTED, 3)
    assert WorkflowExecution.revert_in_progress_to_recovering(running.execution_id, 3) is True
    assert status_and_generation(pg_engine, running.id) == (RECOVERING.name, 3)
    assert WorkflowExecution.revert_in_progress_to_recovering(aborted.execution_id, 3) is False
    assert status_and_generation(pg_engine, aborted.id) == (WorkflowExecutionStatusEnum.ABORTED.name, 3)


def test_write_tokens_usage_keeps_a_concurrent_recovery_takeover(pg_engine, flag_off):  # noqa: F811
    from codemie.core.models import TokensUsage

    execution = seeded_execution(pg_engine, IN_PROGRESS, 1)
    stale = stale_copy(execution)
    assert WorkflowExecution.mark_recovering(execution.execution_id, 2) is True
    with pg_engine.connect() as connection:
        update_date_before = connection.execute(
            text("SELECT update_date FROM workflow_executions WHERE id = :id"), {"id": execution.id}
        ).scalar_one()

    usage = TokensUsage(input_tokens=7, output_tokens=3, money_spent=0.5)
    stale.tokens_usage = usage
    stale.write_tokens_usage()

    assert status_and_generation(pg_engine, execution.id) == (RECOVERING.name, 2)
    with pg_engine.connect() as connection:
        row = (
            connection.execute(
                text("SELECT tokens_usage, update_date FROM workflow_executions WHERE id = :id"),
                {"id": execution.id},
            )
            .mappings()
            .one()
        )
    assert row["update_date"] == update_date_before
    assert TokensUsage.model_validate(row["tokens_usage"]) == usage
    assert row["tokens_usage"]["money_spent"] == 0.5
    reloaded = stale_copy(execution)
    assert reloaded.tokens_usage == usage
