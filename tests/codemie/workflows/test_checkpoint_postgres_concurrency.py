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

"""Opt-in races against a marked, disposable loopback PostgreSQL database.

The database must be named codemie_checkpoint_disposable and have the database
comment codemie-checkpoint-tests-disposable. Tests create only a unique schema.
"""

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm.exc import StaleDataError
from sqlmodel import Session

from codemie.core.workflow_models import WorkflowExecution, WorkflowExecutionCheckpoint, WorkflowExecutionStatusEnum
from codemie.service.workflow_execution.workflow_execution_service import WorkflowExecutionService
from codemie.workflows.checkpoint_saver import CheckpointSaver


@pytest.fixture
def pg_engine(monkeypatch):
    raw_url = os.environ.get("TEST_LOCAL_PG_URL")
    if not raw_url:
        pytest.skip("TEST_LOCAL_PG_URL is unset; disposable PostgreSQL test not run")
    try:
        url = make_url(raw_url)
        safe = (
            url.get_backend_name() == "postgresql"
            and url.host in {"127.0.0.1", "localhost", "::1"}
            and url.database == "codemie_checkpoint_disposable"
            and not url.query
        )
    except Exception:
        safe = False
    if not safe:
        pytest.fail("TEST_LOCAL_PG_URL must name the dedicated disposable loopback database", pytrace=False)
    schema = "checkpoint_test_" + uuid4().hex
    admin = create_engine(url, hide_parameters=True)
    created = False
    try:
        with admin.begin() as connection:
            marker = connection.execute(
                text("SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname = current_database()")
            ).scalar_one()
            if marker != "codemie-checkpoint-tests-disposable":
                pytest.fail("TEST_LOCAL_PG_URL database lacks the disposable-test marker", pytrace=False)
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        created = True
        engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"}, hide_parameters=True)
        try:
            WorkflowExecution.__table__.create(engine)
            monkeypatch.setattr(WorkflowExecution, "get_engine", classmethod(lambda cls: engine))
            yield engine
        finally:
            engine.dispose()
    finally:
        if created:
            with admin.begin() as connection:
                connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


def make_execution():
    execution = WorkflowExecution(
        workflow_id="workflow",
        execution_id=uuid4().hex,
        overall_status=WorkflowExecutionStatusEnum.IN_PROGRESS,
        checkpoints=[WorkflowExecutionCheckpoint(timestamp="old", data="old", metadata="old")],
    )
    execution.save()
    return execution


def capture_execution_updates(engine):
    updates = []

    @event.listens_for(engine, "before_cursor_execute")
    def capture(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("UPDATE WORKFLOW_EXECUTIONS"):
            updates.append(statement)

    return updates


def assert_checkpoint_only_update(updates):
    assert len(updates) == 1
    set_clause = updates[0].split(" SET ", 1)[1].split(" WHERE ", 1)[0]
    assert set_clause.split("=", 1)[0].strip() == "checkpoints"
    assert "," not in set_clause


def test_put_updates_only_checkpoints(pg_engine):
    execution = make_execution()
    updates = capture_execution_updates(pg_engine)
    CheckpointSaver().put({"configurable": {"thread_id": execution.execution_id}}, {"ts": "new"}, {})
    assert_checkpoint_only_update(updates)


def test_output_edit_updates_only_checkpoints(pg_engine):
    execution = make_execution()
    saver = CheckpointSaver()
    config = {"configurable": {"thread_id": execution.execution_id}}
    saver.put(config, {"ts": "new", "channel_values": {"messages": [AIMessage(content=[{"text": "old"}])]}}, {})
    updates = capture_execution_updates(pg_engine)
    saver.update_last_checkpoint(execution.execution_id, "edited")
    assert_checkpoint_only_update(updates)
    assert saver.get_tuple(config).checkpoint["channel_values"]["messages"][-1].content[0]["text"] == "edited"


def test_update_deleted_execution_still_raises(pg_engine):
    execution = make_execution()
    with Session(pg_engine) as session:
        session.delete(session.get(WorkflowExecution, execution.id))
        session.commit()
    with pytest.raises(StaleDataError):
        execution.update()
    with pytest.raises(StaleDataError):
        execution.write_checkpoints()


@pytest.mark.parametrize("writer", ["save", "update"])
@pytest.mark.parametrize("first_commit", ["abort", "put"])
def test_abort_and_checkpoint_survive_both_commit_orders(pg_engine, writer, first_commit):
    execution = make_execution()
    saver = CheckpointSaver()
    old = threading.Barrier(2, timeout=10)
    first_done = threading.Event()
    original_find = saver._find_workflow_execution

    def checkpoint_read(execution_id):
        result = original_find(execution_id)
        assert result.checkpoints[0].timestamp == "old"
        old.wait()
        if first_commit == "abort":
            assert first_done.wait(10)
        return result

    saver._find_workflow_execution = checkpoint_read

    def put():
        saver.put({"configurable": {"thread_id": execution.execution_id}}, {"ts": "new"}, {})
        if first_commit == "put":
            first_done.set()

    def abort():
        stale = WorkflowExecution.get_by_execution_id(execution.execution_id)[0]
        assert stale.checkpoints[0].timestamp == "old"
        old.wait()
        if first_commit == "put":
            assert first_done.wait(10)
        stale.overall_status = WorkflowExecutionStatusEnum.ABORTED
        stale.output = "abort output"
        # An ordinary writer must exclude checkpoints even if locally reassigned.
        stale.checkpoints = [WorkflowExecutionCheckpoint(timestamp="stale", data="stale", metadata="stale")]
        getattr(stale, writer)()
        if first_commit == "abort":
            first_done.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(put), pool.submit(abort)]
        for future in futures:
            future.result(timeout=20)

    actual = WorkflowExecution.get_by_execution_id(execution.execution_id)[0]
    assert actual.overall_status == WorkflowExecutionStatusEnum.ABORTED
    assert actual.output == "abort output"
    assert [item.timestamp for item in actual.checkpoints] == ["new"]
    service = WorkflowExecutionService.__new__(WorkflowExecutionService)
    service.workflow_execution_id = execution.execution_id
    service._refresh_workflow_execution()
    assert service._is_aborted("next executor check")
