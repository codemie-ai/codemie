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

"""Runtime contract findings storage. Runs against a real PostgreSQL in a throwaway schema (skipped if unreachable)."""

from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from uuid import uuid4
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy import delete as sql_delete
from sqlalchemy.engine import URL
from sqlmodel import Session, func, select

from codemie.clients.postgres import PostgresClient
from codemie.configs import config
from codemie.core.workflow_models.workflow_execution import (
    WorkflowExecution,
    WorkflowExecutionResponse,
    WorkflowExecutionState,
    WorkflowExecutionStateThought,
    WorkflowExecutionTransition,
)
from codemie.core.workflow_models.workflow_execution_findings import WorkflowExecutionStateFinding
from codemie.workflows.exceptions import MAX_FINDINGS_PER_EXECUTION

EXECUTION_ID = "exec-1"


@pytest.fixture
def engine(monkeypatch):
    url = URL.create(
        "postgresql",
        username=config.POSTGRES_USER,
        password=config.POSTGRES_PASSWORD,
        host=config.POSTGRES_HOST,
        port=config.POSTGRES_PORT,
        database=config.POSTGRES_DB,
    )
    schema = f"t_findings_{uuid4().hex[:10]}"
    admin = create_engine(url)
    try:
        with admin.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"PostgreSQL not reachable: {exc}")
    eng = create_engine(url, connect_args={"options": f"-c search_path={schema}"}, pool_size=25)
    tables = [
        WorkflowExecution.__table__,
        WorkflowExecutionState.__table__,
        WorkflowExecutionStateThought.__table__,
        WorkflowExecutionTransition.__table__,
        WorkflowExecutionStateFinding.__table__,
    ]
    WorkflowExecution.metadata.create_all(eng, tables=tables)
    monkeypatch.setattr(PostgresClient, "get_engine", classmethod(lambda cls: eng))
    yield eng
    eng.dispose()
    with admin.begin() as conn:
        conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    admin.dispose()


@pytest.fixture
def execution(engine):
    ex = WorkflowExecution(workflow_id="wf", execution_id=EXECUTION_ID)
    ex.save()
    return ex


def _add(check="input", field="a", state="n1", iteration_key="|0|0", exec_state="s1", execution_id=EXECUTION_ID):
    return WorkflowExecutionStateFinding.add_finding(
        execution_id=execution_id,
        execution_state_id=exec_state,
        state_id=state,
        iteration_key=iteration_key,
        check=check,
        field=field,
        expected="string",
        actual="int",
        mode="enforce",
        message="bad",
        provenance={"k": "v"},
    )


def _total(engine, execution_id=EXECUTION_ID):
    with Session(engine) as s:
        return s.exec(
            select(WorkflowExecution.findings_total).where(WorkflowExecution.execution_id == execution_id)
        ).one()


def _rows(engine, execution_id=EXECUTION_ID):
    with Session(engine) as s:
        return s.exec(
            select(func.count())
            .select_from(WorkflowExecutionStateFinding)
            .where(WorkflowExecutionStateFinding.execution_id == execution_id)
        ).one()


def _state_ids(engine, execution_id=EXECUTION_ID):
    with Session(engine) as s:
        return list(
            s.exec(
                select(WorkflowExecutionStateFinding.execution_state_id).where(
                    WorkflowExecutionStateFinding.execution_id == execution_id
                )
            ).all()
        )


def test_same_identity_under_two_execution_state_ids_is_one_row(engine, execution):
    assert _add(exec_state="attempt-1") == "stored"
    assert _add(exec_state="attempt-2") == "duplicate"

    assert _rows(engine) == 1
    assert _total(engine) == 1
    assert _state_ids(engine) == ["attempt-2"]


def test_duplicate_overwrites_the_payload_with_the_latest_attempt_without_postgres():
    """A resume after a config edit can re-raise the same finding with another mode, actual or provenance; the
    duplicate path rewrites the row with the latest attempt and leaves findings_total alone."""
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.sql.dml import Update

    session = MagicMock()
    session.__enter__.return_value = session
    # Lock finds the execution, the capped INSERT returns no row, the identity lookup finds the stored one.
    session.exec.return_value.first.side_effect = ["parent-row", None, "finding-row"]

    with (
        patch.object(WorkflowExecutionStateFinding, "get_engine", return_value=MagicMock()),
        patch("codemie.core.workflow_models.workflow_execution_findings.Session", return_value=session),
    ):
        outcome = WorkflowExecutionStateFinding.add_finding(
            execution_id=EXECUTION_ID,
            execution_state_id="attempt-2",
            state_id="n1",
            iteration_key="|0|0",
            check="output",
            field="a",
            expected="object",
            actual="missing",
            mode="strict",
            message="new",
            provenance=None,
        )

    assert outcome == "duplicate"
    updates = [c.args[0] for c in session.exec.call_args_list if isinstance(c.args[0], Update)]
    assert [u.table.name for u in updates] == ["workflow_execution_state_findings"]
    params = updates[0].compile(dialect=postgresql.dialect()).params
    assert "finding-row" in params.values()
    assert {k: params[k] for k in ("execution_state_id", "expected", "actual", "mode", "message", "provenance")} == {
        "execution_state_id": "attempt-2",
        "expected": "object",
        "actual": "missing",
        "mode": "strict",
        "message": "new",
        "provenance": None,
    }
    assert params["update_date"] is not None
    session.commit.assert_called_once()


def test_load_with_total_returns_the_total_and_rows_of_one_execution(engine, execution):
    _add(field="a")
    _add(field="b")
    other = WorkflowExecution(workflow_id="wf", execution_id="exec-2")
    other.save()
    _add(field="a", execution_id="exec-2")

    total, rows = WorkflowExecutionStateFinding.load_with_total(EXECUTION_ID)

    assert total == 2
    assert sorted(row.field for row in rows) == ["a", "b"]
    assert WorkflowExecutionStateFinding.load_with_total("no-such-execution") == (0, [])


def test_totals_and_counts_pairs_each_total_with_its_saved_rows(engine, execution):
    for index in range(MAX_FINDINGS_PER_EXECUTION + 2):
        _add(field=f"f{index}")
    empty = WorkflowExecution(workflow_id="wf", execution_id="exec-empty")
    empty.save()

    assert WorkflowExecutionStateFinding.totals_and_counts([EXECUTION_ID, "exec-empty", "missing"]) == {
        EXECUTION_ID: (MAX_FINDINGS_PER_EXECUTION + 2, MAX_FINDINGS_PER_EXECUTION),
        "exec-empty": (0, 0),
    }
    assert WorkflowExecutionStateFinding.totals_and_counts([]) == {}


def test_load_with_total_reads_one_snapshot(engine, execution):
    """A finding committed between the two reads is either in both the total and the rows, or in neither."""
    original = WorkflowExecutionStateFinding.load_with_total.__func__
    real_exec = Session.exec
    calls = []

    def exec_then_commit_a_finding(self, statement, *args, **kwargs):
        result = real_exec(self, statement, *args, **kwargs)
        if not calls:
            calls.append(statement)
            with ThreadPoolExecutor(max_workers=1) as pool:
                assert pool.submit(_add, field="late").result(timeout=30) == "stored"
        return result

    with patch.object(Session, "exec", exec_then_commit_a_finding):
        total, rows = original(WorkflowExecutionStateFinding, EXECUTION_ID)

    assert (total, len(rows)) == (0, 0)
    assert WorkflowExecutionStateFinding.load_with_total(EXECUTION_ID)[0] == 1


def test_provenance_none_is_sql_null(engine, execution):
    WorkflowExecutionStateFinding.add_finding(
        execution_id=EXECUTION_ID,
        execution_state_id="s1",
        state_id="n1",
        iteration_key="|0|0",
        check="output",
        field="a",
        expected="string",
        actual="int",
        mode="warn",
        message="bad",
        provenance=None,
    )
    with Session(engine) as s:
        assert s.exec(text("SELECT provenance IS NULL FROM workflow_execution_state_findings")).one()[0] is True


def test_different_iteration_key_is_second_row(engine, execution):
    _add(iteration_key="prev-a|0|0")
    _add(iteration_key="prev-b|0|0")
    _add(iteration_key="prev-a|0|1")

    assert _rows(engine) == 3
    assert _total(engine) == 3


def test_101st_distinct_finding_not_stored_but_counted(engine, execution):
    for i in range(MAX_FINDINGS_PER_EXECUTION):
        assert _add(field=f"f{i}") == "stored"
    assert _add(field="over") == "dropped"

    assert _rows(engine) == MAX_FINDINGS_PER_EXECUTION
    assert _total(engine) == MAX_FINDINGS_PER_EXECUTION + 1


def test_retry_of_stored_finding_after_cap_is_still_duplicate(engine, execution):
    for i in range(MAX_FINDINGS_PER_EXECUTION):
        _add(field=f"f{i}")
    assert _add(field="f0", exec_state="retry") == "duplicate"

    assert _total(engine) == MAX_FINDINGS_PER_EXECUTION
    with Session(engine) as s:
        state_id = s.exec(
            select(WorkflowExecutionStateFinding.execution_state_id).where(WorkflowExecutionStateFinding.field == "f0")
        ).one()
    assert state_id == "retry"


def test_parallel_adds_increment_atomically(engine, execution):
    n = 20
    with ThreadPoolExecutor(max_workers=n) as pool:
        results = list(pool.map(lambda i: _add(field=f"p{i}"), range(n)))

    assert results == ["stored"] * n
    assert _total(engine) == n
    assert _rows(engine) == n


def test_parallel_retries_of_same_finding_count_once(engine, execution):
    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(lambda i: _add(exec_state=f"s{i}"), range(10)))

    assert results.count("stored") == 1
    assert _rows(engine) == 1
    assert _total(engine) == 1


def test_delete_execution_removes_findings(engine, execution):
    WorkflowExecution(workflow_id="wf", execution_id="other").save()
    _add()
    _add(execution_id="other", field="z")

    WorkflowExecution.delete(execution.id)

    assert _rows(engine) == 0
    assert _rows(engine, "other") == 1


def test_finding_for_a_missing_execution_is_not_stored(engine):
    assert _add() == "no_execution"

    assert _rows(engine) == 0


def test_finding_written_while_the_execution_is_being_deleted_is_not_left_behind(engine, execution):
    with Session(engine) as deleting, ThreadPoolExecutor(max_workers=1) as pool:
        WorkflowExecution._delete_executions_cascade(deleting, [EXECUTION_ID])
        writer = pool.submit(_add)
        with pytest.raises(FuturesTimeout):
            writer.result(timeout=0.5)  # the writer waits for the delete to finish

        deleting.exec(sql_delete(WorkflowExecution).where(WorkflowExecution.execution_id == EXECUTION_ID))
        deleting.commit()

        assert writer.result(timeout=10) == "no_execution"
    assert _rows(engine) == 0


def test_delete_started_while_a_finding_is_written_removes_it(engine, execution):
    with Session(engine) as writing, ThreadPoolExecutor(max_workers=1) as pool:
        writing.exec(
            select(WorkflowExecution.id)
            .where(WorkflowExecution.execution_id == EXECUTION_ID)
            .with_for_update(key_share=True)
        ).one()
        writing.exec(
            WorkflowExecutionStateFinding.build_insert(
                execution_id=EXECUTION_ID,
                execution_state_id="s1",
                state_id="n1",
                iteration_key="|0|0",
                check="input",
                field="a",
                expected="string",
                actual="int",
                mode="warn",
                message="bad",
                provenance=None,
            )
        )
        deleter = pool.submit(WorkflowExecution.delete, execution.id)
        with pytest.raises(FuturesTimeout):
            deleter.result(timeout=0.5)  # the delete waits for the finding to commit

        writing.commit()

        assert deleter.result(timeout=10) == {"status": "deleted"}
    assert _rows(engine) == 0


def test_update_does_not_overwrite_findings_total_with_stale_value(engine, execution):
    stale = WorkflowExecution.get_by_id(execution.id)
    _add()

    stale.output = "done"
    stale.update()

    assert _total(engine) == 1


def test_config_hash_not_in_response_model():
    assert "config_hash" not in WorkflowExecutionResponse.model_fields


def test_insert_statement_compiles_with_cap_predicate_and_conflict_target_without_postgres():
    from sqlalchemy.dialects import postgresql

    statement = WorkflowExecutionStateFinding.build_insert(
        execution_id=EXECUTION_ID,
        execution_state_id="es-1",
        state_id="s1",
        iteration_key="|0|0",
        check="input",
        field="x",
        expected="string",
        actual="missing",
        mode="warn",
        message="m",
        provenance=None,
    )
    sql = str(statement.compile(dialect=postgresql.dialect()))

    assert "ON CONFLICT ON CONSTRAINT uq_wf_state_finding_identity DO NOTHING" in sql
    assert "RETURNING workflow_execution_state_findings.id" in sql
    assert "count(*)" in sql and "workflow_execution_state_findings.execution_id" in sql
    cap = statement.compile(dialect=postgresql.dialect()).params
    assert MAX_FINDINGS_PER_EXECUTION in cap.values()
