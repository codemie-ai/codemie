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

"""Real graph/checkpointer regressions with isolated memory or disposable PostgreSQL.

Without TEST_LOCAL_PG_URL, model persistence is an isolated in-memory test double.
With it, the existing fixture validates the marked local database and unique schema.
HTTP tests require PostgreSQL. Cross-process memory tests copy a snapshot and do
not prove durable storage across a restart. Graph and saver are always real.
"""

import json
import multiprocessing
import os
import re
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from threading import Event, RLock
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.runnables import RunnableLambda
from langgraph.graph import END, StateGraph
from langgraph.types import Send
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm.exc import StaleDataError
from sqlalchemy.schema import CreateTable

from codemie.clients.postgres import PostgresClient
from codemie.core.exceptions import InterruptedException
from codemie.core.workflow_models import (
    WorkflowExecution,
    WorkflowExecutionState,
    WorkflowExecutionStateThought,
)
from codemie.core.workflow_models import (
    WorkflowExecutionStatusEnum as Status,
)
from codemie.core.workflow_models.workflow_config import WorkflowConfig, WorkflowMode
from codemie.enterprise.observability.noop_provider import NoOpObservabilityProvider
from codemie.rest_api.models.standard import PostResponse
from codemie.rest_api.routers.workflow_executions import router as workflow_executions_router
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service.workflow_execution.workflow_execution_service import WorkflowExecutionService
from codemie.service.workflow_execution.workflow_update_output_service import WorkflowUpdateOutputService
from codemie.service.workflow_service import WorkflowService
from codemie.workflows.checkpoint_saver import CheckpointSaver
from codemie.workflows.models import AgentMessages
from codemie.workflows.nodes.node_slot import NodeSlot
from codemie.workflows.nodes.sub_workflow_node import SubWorkflowNode
from codemie.workflows.ownership import Ownership
from codemie.workflows.workflow import WorkflowExecutor
from tests.codemie.workflows.test_checkpoint_postgres_concurrency import pg_engine  # noqa: F401


class MemoryWorkflowDB:
    """Detached per-test rows, with serialized checkpoint writes under one lock."""

    def __init__(self):
        self.lock = RLock()
        self.rows = {model: {} for model in (WorkflowExecution, WorkflowExecutionState, WorkflowExecutionStateThought)}
        self.writes = []

    @staticmethod
    def clone(model):
        return type(model)(**model.model_dump())

    def export_snapshot(self):
        with self.lock:
            return {
                model.__name__: [deepcopy(row.model_dump()) for row in rows.values()]
                for model, rows in self.rows.items()
            }

    @classmethod
    def from_snapshot(cls, snapshot):
        memory = cls()
        with memory.lock:
            for model_type in memory.rows:
                for data in deepcopy(snapshot[model_type.__name__]):
                    row = model_type(**data)
                    memory.rows[model_type][row.id] = row
        return memory

    def save(self, model, refresh=False, validate=True):
        if not model.id:
            model.id = str(uuid4())
        if not model.date:
            model.date = datetime.now()
            model.update_date = model.date
        if validate:
            message = model.validate_fields()
            if message:
                raise ValueError(message)
        with self.lock:
            previous = self.rows[type(model)].get(model.id)
            snapshot = self.clone(model)
            if previous is not None and isinstance(model, WorkflowExecution):
                snapshot.checkpoints = self.clone(previous).checkpoints
                model.checkpoints = self.clone(previous).checkpoints
            self.rows[type(model)][model.id] = snapshot
            self.writes.append(("save", type(model), model.id, None))
        return PostResponse(id=str(model.id))

    def update(self, model, refresh=False, validate=True, touch_timestamp=True):
        if touch_timestamp:
            model.update_date = datetime.now()
        if validate:
            message = model.validate_fields()
            if message:
                raise ValueError(message)
        with self.lock:
            previous = self.rows[type(model)].get(model.id)
            if previous is None:
                raise StaleDataError(f"Record {model.id} has been deleted")
            snapshot = self.clone(model)
            snapshot.checkpoints = self.clone(previous).checkpoints
            self.rows[type(model)][model.id] = snapshot
            self.writes.append(("update", type(model), model.id, None))
        return PostResponse(id=model.id)

    def write_checkpoints(self, model):
        with self.lock:
            previous = self.rows[WorkflowExecution].get(model.id)
            if previous is None:
                raise StaleDataError(f"Record {model.id} has been deleted")
            snapshot = self.clone(previous)
            snapshot.checkpoints = self.clone(model).checkpoints
            self.rows[WorkflowExecution][model.id] = snapshot
            data = [item.model_copy(deep=True) for item in (snapshot.checkpoints or [])]
            self.writes.append(("checkpoint", WorkflowExecution, model.id, data))

    def get_by_id(self, model_type, id_):
        with self.lock:
            result = self.rows[model_type].get(id_)
            if result is None:
                raise KeyError(f"No {model_type.__tablename__} found with id {id_}")
            return self.clone(result)

    def get_all_by_fields(self, model_type, fields, order_by=None, order_desc=False):
        with self.lock:
            results = [
                self.clone(row)
                for row in self.rows[model_type].values()
                if all(getattr(row, key.removesuffix(".keyword")) == value for key, value in fields.items())
            ]
        if order_by:
            results.sort(key=lambda row: getattr(row, order_by) or datetime.min, reverse=order_desc)
        return results

    def install(self, monkeypatch):
        def deny_database(cls):
            raise AssertionError("In-memory mode must not access PostgreSQL")

        monkeypatch.setattr(PostgresClient, "get_engine", classmethod(deny_database))
        for model_type in self.rows:
            monkeypatch.setattr(
                model_type,
                "save",
                lambda model, refresh=False, validate=True: self.save(model, refresh=refresh, validate=validate),
            )
            monkeypatch.setattr(model_type, "get_by_id", classmethod(lambda cls, id_: self.get_by_id(cls, id_)))
            monkeypatch.setattr(
                model_type,
                "get_all_by_fields",
                classmethod(
                    lambda cls, fields, order_by=None, order_desc=False: self.get_all_by_fields(
                        cls, fields, order_by, order_desc
                    )
                ),
            )
        monkeypatch.setattr(
            WorkflowExecution,
            "get_by_execution_id",
            classmethod(lambda cls, execution_id: self.get_all_by_fields(cls, {"execution_id": execution_id})),
        )
        monkeypatch.setattr(
            WorkflowExecution,
            "update",
            lambda model, refresh=False, validate=True, touch_timestamp=True: self.update(
                model, refresh, validate, touch_timestamp
            ),
        )
        monkeypatch.setattr(WorkflowExecution, "write_checkpoints", lambda model: self.write_checkpoints(model))
        monkeypatch.setattr(
            WorkflowExecution,
            "update_guarded",
            lambda model, *, expected_generation, refresh=False, validate=True, touch_timestamp=True, **_: self.update(
                model, refresh, validate, touch_timestamp
            ),
        )
        monkeypatch.setattr(
            WorkflowExecution,
            "write_checkpoints_guarded",
            lambda model, *, expected_generation, root_execution_id=None: self.write_checkpoints(model),
        )
        monkeypatch.setattr(
            WorkflowExecutionState,
            "save_guarded",
            lambda model, *, root_execution_id, expected_generation, refresh=False, validate=True: self.save(
                model, refresh=refresh, validate=validate
            ),
        )
        monkeypatch.setattr(
            WorkflowExecutionStateThought,
            "get_by_fields",
            classmethod(lambda cls, fields: next(iter(self.get_all_by_fields(cls, fields)), None)),
        )


@pytest.fixture
def memory_workflow_db(monkeypatch):
    memory = MemoryWorkflowDB()
    memory.install(monkeypatch)
    return memory


@pytest.fixture
def workflow_db(request, monkeypatch):
    if not os.environ.get("TEST_LOCAL_PG_URL"):
        return request.getfixturevalue("memory_workflow_db")
    engine = request.getfixturevalue("pg_engine")
    for model in (WorkflowExecutionState, WorkflowExecutionStateThought):
        model.__table__.create(engine, checkfirst=True)
        monkeypatch.setattr(model, "get_engine", classmethod(lambda cls: engine))
    return engine


@pytest.fixture
def postgres_only(workflow_db):
    if isinstance(workflow_db, MemoryWorkflowDB):
        pytest.skip("requires TEST_LOCAL_PG_URL and a marked disposable PostgreSQL database")


def create_execution(workflow_id="workflow", parent_execution_id=None):
    execution = WorkflowExecution(
        workflow_id=workflow_id,
        execution_id=uuid4().hex,
        parent_execution_id=parent_execution_id,
        overall_status=Status.IN_PROGRESS,
    )
    execution.save()
    return execution.execution_id


def load_execution(execution_id):
    executions = WorkflowExecution.get_by_execution_id(execution_id)
    assert len(executions) == 1
    return executions[0]


def config_for(execution_id):
    return {"configurable": {"thread_id": execution_id}}


def checkpoint_for(execution_id):
    row = load_execution(execution_id)
    assert len(row.checkpoints) == 1
    result = CheckpointSaver().get_tuple(config_for(execution_id))
    assert result is not None
    return result


def test_memory_backend_detaches_rows_and_preserves_checkpoint_write_order(memory_workflow_db):
    execution_id = create_execution()
    stale = load_execution(execution_id)
    saver = CheckpointSaver()
    saver.put(config_for(execution_id), {"ts": "one", "channel_values": {"value": "first"}}, {})
    detached = load_execution(execution_id)
    detached.checkpoints[0].data = "mutated outside the store"
    assert checkpoint_for(execution_id).checkpoint["channel_values"]["value"] == "first"
    stale.overall_status = Status.ABORTED
    stale.save()
    assert checkpoint_for(execution_id).checkpoint["ts"] == "one"
    saver.put(config_for(execution_id), {"ts": "two", "channel_values": {"value": "second"}}, {})
    stale.output = "updated from a stale row"
    stale.update()
    assert checkpoint_for(execution_id).checkpoint["channel_values"]["value"] == "second"
    events = [entry for entry in memory_workflow_db.writes if entry[1] is WorkflowExecution]
    assert [entry[0] for entry in events] == ["save", "checkpoint", "save", "checkpoint", "update"]
    assert [entry[3][0].timestamp for entry in events if entry[0] == "checkpoint"] == ["one", "two"]
    assert load_execution(execution_id).overall_status == Status.ABORTED


def workflow_config(names, *, pause_before=None, workflow_id="workflow"):
    states = []
    for index, name in enumerate(names):
        following = [names[index + 1]] if index + 1 < len(names) else []
        states.append(
            SimpleNamespace(
                id=name,
                interrupt_before=name == pause_before,
                next=SimpleNamespace(leads_to=lambda targets=following: targets, output_key="document"),
                task="",
            )
        )
    return SimpleNamespace(
        id=workflow_id,
        name="test",
        project="demo",
        mode=WorkflowMode.SEQUENTIAL,
        states=states,
        update_date=datetime(2026, 1, 1),
    )


def store_workflow_definition(engine, monkeypatch, names, *, pause_before=None):
    with engine.begin() as connection:
        WorkflowConfig.__table__.c.mode.type.create(connection, checkfirst=True)
        connection.execute(CreateTable(WorkflowConfig.__table__))
    monkeypatch.setattr(WorkflowConfig, "get_engine", classmethod(lambda cls: engine))
    yaml_config = yaml.safe_dump(
        {
            "enable_summarization_node": False,
            "retry_policy": {"max_attempts": 1},
            "states": [
                {
                    "id": name,
                    "custom_node_id": "test_node",
                    "interrupt_before": name == pause_before,
                    "next": {
                        "state_id": names[index + 1] if index + 1 < len(names) else "end",
                        "output_key": "document",
                    },
                }
                for index, name in enumerate(names)
            ],
        }
    )
    timestamp = datetime(2026, 1, 1)
    config = WorkflowConfig(
        id="workflow",
        name="test workflow",
        description="disposable test",
        project="demo",
        yaml_config=yaml_config,
        date=timestamp,
        update_date=timestamp,
    )
    config.save()
    return config


def graph_executor(execution_id, config, nodes, *, resume=False, user_input=None):
    executor = object.__new__(WorkflowExecutor)
    executor._ownership = Ownership.none()
    executor.workflow_config = config
    executor.execution_id = execution_id
    executor.user = User(id="tester")
    executor.resume_execution = resume
    executor.user_input = user_input
    executor.file_names = []
    executor.request_headers = None
    executor._compiled_graph = None
    executor.workflow_execution_config = None
    executor.workflow_execution_service = WorkflowExecutionService(config, execution_id, executor.user)
    executor.init_state_graph = lambda: StateGraph(AgentMessages)

    def initialize_slots(graph, _config):
        slots = {}
        for name in nodes:
            slot = NodeSlot(name)
            graph.add_node(name, slot)
            slots[name] = slot
        return slots

    def add_edges(graph, _config):
        names = list(nodes)
        for source, target in zip(names, names[1:]):
            graph.add_edge(source, target)
        graph.add_edge(names[-1], END)

    def inject(graph):
        for name, node in nodes.items():
            graph._node_slots[name].set_delegate(node)

    executor._initialize_node_slots = initialize_slots
    executor.init_workflow_edges = add_edges
    executor._inject_user_context = inject
    return executor


def run_executor(executor, recovery_enabled):
    with patch("codemie.enterprise.workflow_recovery.is_workflow_recovery_enabled", return_value=recovery_enabled):
        executor._run_workflow_execution(config_for(executor.execution_id), [])


def sequential_nodes(calls, failure=None, observed=None, execution_id=None):
    nodes = {}
    for index in range(1, 6):
        name = f"step_{index}"

        def step(state, number=index, node_name=name):
            calls.append(node_name)
            if observed is not None and number > 1:
                observed.append(checkpoint_for(execution_id).checkpoint["channel_values"])
            if failure is not None and number == 3 and failure["active"]:
                raise RuntimeError("step three failed")
            return {
                "messages": [AIMessage(content=node_name, response_metadata={"success": True})],
                "context_store": {node_name: f"value-{number}"},
            }

        nodes[name] = step
    return nodes


def restart_resume(execution_id, schema, queue):
    """Resume in a fresh interpreter, rechecking the disposable database marker."""
    engine = None
    try:
        url = make_url(os.environ["TEST_LOCAL_PG_URL"])
        if not (
            url.get_backend_name() == "postgresql"
            and url.host in {"127.0.0.1", "localhost", "::1"}
            and url.database == "codemie_checkpoint_disposable"
            and not url.query
            and re.fullmatch(r"checkpoint_test_[0-9a-f]{32}", schema)
        ):
            raise ValueError("unsafe test database or schema")
        engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"}, hide_parameters=True)
        with engine.connect() as connection:
            marker = connection.execute(
                text("SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname = current_database()")
            ).scalar_one()
            if marker != "codemie-checkpoint-tests-disposable":
                raise ValueError("disposable test marker is missing")
            if connection.execute(text("SELECT current_schema()")).scalar_one() != schema:
                raise ValueError("unexpected test schema")
        with (
            patch.object(WorkflowExecution, "get_engine", return_value=engine),
            patch.object(WorkflowExecutionState, "get_engine", return_value=engine),
            patch.object(WorkflowExecutionStateThought, "get_engine", return_value=engine),
        ):
            calls = []
            nodes = sequential_nodes(calls)
            executor = graph_executor(execution_id, workflow_config(list(nodes)), nodes, resume=True)
            run_executor(executor, recovery_enabled=False)
            checkpoint = checkpoint_for(execution_id).checkpoint
            queue.put(
                {"calls": calls, "context": checkpoint["channel_values"]["context_store"], "ts": checkpoint["ts"]}
            )
    except Exception as exc:
        # Do not put connection strings or credentials into test output.
        queue.put({"error_type": type(exc).__name__})
    finally:
        if engine is not None:
            engine.dispose()


def restart_resume_memory(execution_id, snapshot, queue):
    """Resume in a fresh interpreter from a copied, non-durable memory snapshot."""
    try:
        memory = MemoryWorkflowDB.from_snapshot(snapshot)
        with pytest.MonkeyPatch.context() as monkeypatch:
            memory.install(monkeypatch)
            calls = []
            nodes = sequential_nodes(calls)
            executor = graph_executor(execution_id, workflow_config(list(nodes)), nodes, resume=True)
            run_executor(executor, recovery_enabled=False)
            checkpoint = checkpoint_for(execution_id).checkpoint
            contexts = [
                CheckpointSaver()._deserialize(entry[3][-1].data)["channel_values"]["context_store"]
                for entry in memory.writes
                if entry[0] == "checkpoint"
            ]
            queue.put(
                {
                    "storage": "restored-in-memory-snapshot",
                    "calls": calls,
                    "context": checkpoint["channel_values"]["context_store"],
                    "ts": checkpoint["ts"],
                    "checkpoint_contexts": contexts,
                }
            )
    except Exception as exc:
        queue.put({"error_type": type(exc).__name__})


def test_five_steps_keep_latest(workflow_db):
    execution_id = create_execution()
    calls, snapshots = [], []
    nodes = sequential_nodes(calls, observed=snapshots, execution_id=execution_id)
    config = workflow_config(list(nodes))
    executor = graph_executor(execution_id, config, nodes)
    graph = executor._compile_graph(config, checkpoint_enabled=True)
    executor._inject_user_context(graph)
    assert isinstance(graph.checkpointer, CheckpointSaver)
    list(
        graph.stream(
            {"messages": [HumanMessage(content="seed")], "context_store": {}},
            config_for(execution_id),
            durability="sync",
        )
    )
    latest = checkpoint_for(execution_id)
    assert calls == list(nodes)
    for count, snapshot in enumerate(snapshots, start=1):
        assert [m.content for m in snapshot["messages"]] == ["seed"] + [f"step_{i}" for i in range(1, count + 1)]
        assert snapshot["context_store"] == {f"step_{i}": f"value-{i}" for i in range(1, count + 1)}
    values = latest.checkpoint["channel_values"]
    assert [m.content for m in values["messages"]] == ["seed"] + list(nodes)
    assert values["context_store"] == {f"step_{i}": f"value-{i}" for i in range(1, 6)}
    assert latest.metadata["workflow_definition_update_date"] == config.update_date.isoformat()


@pytest.mark.parametrize("resume", [False, True])
def test_production_stream_commits_before_next_step(workflow_db, resume):
    execution_id = create_execution()
    calls = []
    failure = {"active": True}
    nodes = sequential_nodes(calls, failure)
    config = workflow_config(list(nodes))
    if resume:
        initial = graph_executor(execution_id, config, nodes, user_input="seed")
        with pytest.raises(RuntimeError, match="step three failed"):
            run_executor(initial, recovery_enabled=True)
    failure["active"] = False

    persisted_step = "step_3" if resume else "step_1"
    next_step = "step_4" if resume else "step_2"
    next_observed = Event()
    observed_context = []
    original_next = nodes[next_step]

    def observe_next(state):
        observed_context.append(checkpoint_for(execution_id).checkpoint["channel_values"].get("context_store", {}))
        next_observed.set()
        return original_next(state)

    nodes[next_step] = observe_next
    original_put = CheckpointSaver.put
    gated = []

    def delayed_put(saver, graph_config, checkpoint, metadata, *args):
        context = checkpoint.get("channel_values", {}).get("context_store", {})
        if persisted_step in context and next_step not in context and not gated:
            gated.append(True)
            next_observed.wait(0.8)
        return original_put(saver, graph_config, checkpoint, metadata, *args)

    executor = graph_executor(execution_id, config, nodes, resume=resume, user_input=None if resume else "seed")
    with patch.object(CheckpointSaver, "put", delayed_put):
        run_executor(executor, recovery_enabled=not resume)
    assert gated
    assert observed_context[0][persisted_step] == f"value-{3 if resume else 1}"


def test_failure_at_step_three_keeps_second_checkpoint(workflow_db):
    execution_id = create_execution()
    calls = []
    failure = {"active": True}
    nodes = sequential_nodes(calls, failure)
    config = workflow_config(list(nodes))
    executor = graph_executor(execution_id, config, nodes, user_input="seed")
    with pytest.raises(RuntimeError, match="step three failed"):
        run_executor(executor, recovery_enabled=True)
    values = checkpoint_for(execution_id).checkpoint["channel_values"]
    assert calls == ["step_1", "step_2", "step_3"]
    assert [m.content for m in values["messages"]] == ["seed", "step_1", "step_2"]
    assert values["context_store"] == {"step_1": "value-1", "step_2": "value-2"}


@pytest.mark.parametrize("failed", [False, True])
def test_parallel_checkpoint_has_all_results_or_no_partial_sibling(workflow_db, failed):
    execution_id = create_execution()
    sibling_returned = Event()
    builder = StateGraph(AgentMessages)
    builder.add_node("root", lambda state: {"messages": [AIMessage(content="root")], "context_store": {"root": "ok"}})

    def branch_a(state):
        return {"messages": [AIMessage(content="branch-a")], "context_store": {"a": "done"}}

    def branch_b(state):
        if failed:
            assert sibling_returned.wait(10), "sibling did not complete before failure"
            raise RuntimeError("branch failure")
        return {"messages": [AIMessage(content="branch-b")], "context_store": {"b": "done"}}

    builder.add_node("a", RunnableLambda(branch_a).with_listeners(on_end=lambda run: sibling_returned.set()))
    builder.add_node("b", branch_b)
    builder.set_entry_point("root")
    builder.add_edge("root", "a")
    builder.add_edge("root", "b")
    builder.add_edge("a", END)
    builder.add_edge("b", END)
    graph = builder.compile(checkpointer=CheckpointSaver())
    if failed:
        with pytest.raises(RuntimeError, match="branch failure"):
            list(
                graph.stream(
                    {"messages": [HumanMessage(content="seed")], "context_store": {}},
                    config_for(execution_id),
                    durability="sync",
                )
            )
    else:
        list(
            graph.stream(
                {"messages": [HumanMessage(content="seed")], "context_store": {}},
                config_for(execution_id),
                durability="sync",
            )
        )
    values = checkpoint_for(execution_id).checkpoint["channel_values"]
    if failed:
        assert sibling_returned.is_set()
        assert values["context_store"] == {"root": "ok"}
        assert [m.content for m in values["messages"]] == ["seed", "root"]
    else:
        assert values["context_store"] == {"root": "ok", "a": "done", "b": "done"}
        assert {m.content for m in values["messages"]} == {"seed", "root", "branch-a", "branch-b"}


@pytest.mark.parametrize("failed", [False, True])
def test_map_fanout_checkpoint_and_failed_item_retry(workflow_db, failed):
    execution_id = create_execution()
    calls = []
    sibling_returned = Event()
    failure = {"active": failed}
    builder = StateGraph(AgentMessages)
    builder.add_node("root", lambda state: {"context_store": {"root": "complete"}})

    def worker(state):
        item = state["user_input"]
        calls.append(item)
        if item == "b" and failure["active"]:
            assert sibling_returned.wait(10), "the successful map item did not finish"
            raise RuntimeError("map item failed")
        return {"context_store": {item: "done"}}

    def on_worker_end(run):
        if run.outputs.get("context_store", {}).get("a") == "done":
            sibling_returned.set()

    builder.add_node("worker", RunnableLambda(worker).with_listeners(on_end=on_worker_end))
    builder.set_entry_point("root")
    builder.add_conditional_edges(
        "root",
        lambda state: [Send("worker", {**state, "user_input": item}) for item in ("a", "b")],
        ["worker"],
    )
    builder.add_edge("worker", END)
    graph = builder.compile(checkpointer=CheckpointSaver())
    if failed:
        with pytest.raises(RuntimeError, match="map item failed"):
            list(graph.stream({"messages": [], "context_store": {}}, config_for(execution_id), durability="sync"))
        assert sibling_returned.is_set()
        assert checkpoint_for(execution_id).checkpoint["channel_values"]["context_store"] == {"root": "complete"}
        failure["active"] = False
        list(graph.stream(None, config_for(execution_id), durability="sync"))
        assert calls.count("a") == 1, "the finished map item does not repeat"
        assert calls.count("b") == 2
    else:
        list(graph.stream({"messages": [], "context_store": {}}, config_for(execution_id), durability="sync"))
        assert calls.count("a") == calls.count("b") == 1
    assert checkpoint_for(execution_id).checkpoint["channel_values"]["context_store"] == {
        "root": "complete",
        "a": "done",
        "b": "done",
    }


@pytest.mark.parametrize("stop", ["after_second", "failed_third"])
def test_manual_resume_from_second_checkpoint_with_flag_off(workflow_db, stop):
    execution_id = create_execution()
    calls = []
    failure = {"active": stop == "failed_third"}
    nodes = sequential_nodes(calls, failure)
    config = workflow_config(list(nodes))
    initial = graph_executor(execution_id, config, nodes, user_input="seed")
    if stop == "after_second":
        builder = StateGraph(AgentMessages)
        for name, node in nodes.items():
            builder.add_node(name, node)
        builder.set_entry_point("step_1")
        for left, right in zip(nodes, list(nodes)[1:]):
            builder.add_edge(left, right)
        builder.add_edge("step_5", END)
        graph = builder.compile(checkpointer=CheckpointSaver(config.update_date), interrupt_after=["step_2"])
        list(
            graph.stream(
                {"messages": [HumanMessage(content="seed")], "context_store": {}},
                config_for(execution_id),
                durability="sync",
            )
        )
    else:
        with pytest.raises(RuntimeError, match="step three failed"):
            run_executor(initial, recovery_enabled=True)
        row = load_execution(execution_id)
        row.overall_status = Status.FAILED
        row.update()
    before = checkpoint_for(execution_id)
    assert before.checkpoint["channel_values"]["context_store"] == {"step_1": "value-1", "step_2": "value-2"}
    assert calls[:2] == ["step_1", "step_2"]
    before_timestamp = before.checkpoint["ts"]
    writes = []
    memory_start = len(workflow_db.writes) if isinstance(workflow_db, MemoryWorkflowDB) else None
    if not isinstance(workflow_db, MemoryWorkflowDB):

        @event.listens_for(workflow_db, "before_cursor_execute")
        def capture_checkpoint_write(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().upper().startswith("UPDATE WORKFLOW_EXECUTIONS") and "checkpoints" in parameters:
                value = parameters["checkpoints"]
                data = json.loads(value) if isinstance(value, str) else value
                writes.append(CheckpointSaver()._deserialize(data[-1]["data"]))

    failure["active"] = False
    resumed = graph_executor(execution_id, config, nodes, resume=True)
    run_executor(resumed, recovery_enabled=False)
    if isinstance(workflow_db, MemoryWorkflowDB):
        writes.extend(
            CheckpointSaver()._deserialize(entry[3][-1].data)
            for entry in workflow_db.writes[memory_start:]
            if entry[0] == "checkpoint" and entry[2] == load_execution(execution_id).id
        )
    final = checkpoint_for(execution_id)
    assert calls.count("step_1") == calls.count("step_2") == 1
    assert calls.count("step_3") == (2 if stop == "failed_third" else 1)
    assert calls[-3:] == ["step_3", "step_4", "step_5"]
    assert final.checkpoint["ts"] != before_timestamp
    assert any(
        item["channel_values"].get("context_store") == {f"step_{i}": f"value-{i}" for i in range(1, 4)}
        for item in writes
    )
    assert final.checkpoint["channel_values"]["context_store"] == {f"step_{i}": f"value-{i}" for i in range(1, 6)}
    assert load_execution(execution_id).overall_status == Status.IN_PROGRESS


def test_fresh_process_resumes_second_checkpoint_with_flag_off(workflow_db, monkeypatch):
    execution_id = create_execution()
    calls = []
    nodes = sequential_nodes(calls)
    builder = StateGraph(AgentMessages)
    for name, node in nodes.items():
        builder.add_node(name, node)
    builder.set_entry_point("step_1")
    for left, right in zip(nodes, list(nodes)[1:]):
        builder.add_edge(left, right)
    builder.add_edge("step_5", END)
    graph = builder.compile(checkpointer=CheckpointSaver(), interrupt_after=["step_2"])
    list(
        graph.stream(
            {"messages": [HumanMessage(content="seed")], "context_store": {}},
            config_for(execution_id),
            durability="sync",
        )
    )
    before = checkpoint_for(execution_id).checkpoint["ts"]
    assert calls == ["step_1", "step_2"]
    memory_mode = isinstance(workflow_db, MemoryWorkflowDB)
    if memory_mode:
        export_snapshot = getattr(workflow_db, "export_snapshot", None)
        assert callable(export_snapshot), "memory backend must export a detached snapshot for a new process"
        source = export_snapshot()
        mutated_snapshot = export_snapshot()
        mutated_snapshot["WorkflowExecution"][0]["checkpoints"][0]["data"] = "corrupted snapshot"
        assert checkpoint_for(execution_id).checkpoint["ts"] == before
    else:
        with workflow_db.connect() as connection:
            source = connection.execute(text("SELECT current_schema()")).scalar_one()

    context = multiprocessing.get_context("spawn")
    queue = context.Queue()
    # pytest's importlib mode can leave an unrelated installed ``tests`` package
    # ahead of this repository in the spawned interpreter's import path.
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3]))
    target = restart_resume_memory if memory_mode else restart_resume
    process = context.Process(target=target, args=(execution_id, source, queue))
    process.start()
    process.join(60)
    if process.is_alive():
        process.terminate()
        process.join()
        pytest.fail("fresh interpreter did not complete within 60 seconds")
    assert process.exitcode == 0
    result = queue.get(timeout=5)
    assert "error_type" not in result, result
    assert result["calls"] == ["step_3", "step_4", "step_5"]
    assert result["context"] == {f"step_{i}": f"value-{i}" for i in range(1, 6)}
    assert result["ts"] != before
    if memory_mode:
        assert result["storage"] == "restored-in-memory-snapshot"
        assert checkpoint_for(execution_id).checkpoint["ts"] == before
        assert checkpoint_for(execution_id).checkpoint["channel_values"]["context_store"] == {
            "step_1": "value-1",
            "step_2": "value-2",
        }
        contexts = result["checkpoint_contexts"]
        indices = [contexts.index({f"step_{i}": f"value-{i}" for i in range(1, step + 1)}) for step in range(3, 6)]
        assert indices == sorted(indices)
    else:
        assert checkpoint_for(execution_id).checkpoint["ts"] == result["ts"]


@pytest.mark.usefixtures("postgres_only")
def test_http_manual_resume_after_second_step_uses_real_checkpoint_when_flag_off(workflow_db):
    execution_id = create_execution()
    calls = []
    nodes = sequential_nodes(calls)
    config = workflow_config(list(nodes))
    builder = StateGraph(AgentMessages)
    for name, node in nodes.items():
        builder.add_node(name, node)
    builder.set_entry_point("step_1")
    for left, right in zip(nodes, list(nodes)[1:]):
        builder.add_edge(left, right)
    builder.add_edge("step_5", END)
    graph = builder.compile(checkpointer=CheckpointSaver(config.update_date), interrupt_after=["step_2"])
    list(
        graph.stream(
            {"messages": [HumanMessage(content="seed")], "context_store": {}},
            config_for(execution_id),
            durability="sync",
        )
    )
    before = checkpoint_for(execution_id).checkpoint["ts"]
    app = FastAPI()
    app.include_router(workflow_executions_router)
    app.dependency_overrides[authenticate] = lambda: User(id="tester")

    def create_executor(**kwargs):
        assert kwargs["execution_id"] == execution_id
        assert kwargs["resume_execution"] is True
        executor = graph_executor(execution_id, config, nodes, resume=True, user_input=kwargs["user_input"])

        def stream():
            executor._run_workflow_execution(config_for(execution_id), [])
            executor.workflow_execution_service.finish()

        executor.stream = stream
        return executor

    with (
        patch.object(WorkflowService, "get_workflow", return_value=config),
        patch("codemie.rest_api.routers.workflow_executions.Ability") as ability,
        patch.object(WorkflowExecutor, "create_executor", side_effect=create_executor),
        patch("codemie.enterprise.workflow_recovery.is_workflow_recovery_enabled", return_value=False),
        patch(
            "codemie.service.workflow_execution.workflow_execution_service.WorkflowMonitoringService.send_workflow_execution_metric"
        ),
    ):
        ability.return_value.can.return_value = True
        response = TestClient(app).put(f"/v1/workflows/workflow/executions/{execution_id}/resume")
    assert response.status_code == 200
    assert response.json()["message"] == "Workflow execution has been resumed"
    assert calls == list(nodes)
    latest = checkpoint_for(execution_id)
    assert latest.checkpoint["ts"] != before
    assert latest.checkpoint["channel_values"]["context_store"] == {f"step_{i}": f"value-{i}" for i in range(1, 6)}
    assert load_execution(execution_id).overall_status == Status.SUCCEEDED


@pytest.mark.usefixtures("postgres_only")
@pytest.mark.parametrize("stop", ["after_second", "failed_third"])
def test_http_manual_resume_runs_real_executor_and_saver_with_database(workflow_db, monkeypatch, stop):
    """Only custom-node behavior and external telemetry/credentials are substituted."""
    names = [f"step_{i}" for i in range(1, 6)]
    config = store_workflow_definition(workflow_db, monkeypatch, names)
    execution_id = create_execution()
    calls = []
    failure = {"active": stop == "failed_third"}
    nodes = sequential_nodes(calls, failure)
    user = User(id="tester", project_names=["demo"])
    app = FastAPI()
    app.include_router(workflow_executions_router)
    app.dependency_overrides[authenticate] = lambda: user

    with (
        patch.object(WorkflowExecutor, "init_custom_node", side_effect=lambda state: nodes[state.id]),
        patch("codemie.service.llm_service.utils.set_llm_context"),
        patch("codemie.workflows.workflow.get_observability_provider", return_value=NoOpObservabilityProvider()),
        patch(
            "codemie.service.workflow_execution.workflow_execution_service.WorkflowMonitoringService.send_workflow_execution_metric"
        ),
        patch("codemie.enterprise.workflow_recovery.is_workflow_recovery_enabled", return_value=False),
    ):
        initial = WorkflowExecutor.create_executor(config, "seed", user, execution_id=execution_id)
        graph = initial._init_workflow(checkpoint_enabled=True)
        assert isinstance(graph.checkpointer, CheckpointSaver)
        if stop == "after_second":
            list(
                graph.stream(
                    {"messages": [HumanMessage(content="seed")], "context_store": {}},
                    config_for(execution_id),
                    interrupt_after=["step_2"],
                    durability="sync",
                )
            )
        else:
            with pytest.raises(RuntimeError, match="step three failed"):
                list(
                    graph.stream(
                        {"messages": [HumanMessage(content="seed")], "context_store": {}},
                        config_for(execution_id),
                        durability="sync",
                    )
                )
            initial.workflow_execution_service.fail("RuntimeError", "step three failed")
            assert load_execution(execution_id).overall_status == Status.FAILED
        before = checkpoint_for(execution_id).checkpoint["ts"]
        assert calls[:2] == ["step_1", "step_2"]
        assert checkpoint_for(execution_id).checkpoint["channel_values"]["context_store"] == {
            "step_1": "value-1",
            "step_2": "value-2",
        }
        failure["active"] = False
        response = TestClient(app).put(f"/v1/workflows/workflow/executions/{execution_id}/resume")

    assert response.status_code == 200
    assert response.json()["message"] == "Workflow execution has been resumed"
    assert calls.count("step_1") == calls.count("step_2") == 1
    assert calls.count("step_3") == (2 if stop == "failed_third" else 1)
    assert calls[-3:] == ["step_3", "step_4", "step_5"]
    latest = checkpoint_for(execution_id)
    assert latest.checkpoint["ts"] != before
    assert latest.checkpoint["channel_values"]["context_store"] == {f"step_{i}": f"value-{i}" for i in range(1, 6)}
    assert load_execution(execution_id).overall_status == Status.SUCCEEDED


@pytest.mark.usefixtures("postgres_only")
@pytest.mark.parametrize("recovery_enabled", [False, True])
def test_http_pause_edit_resume_uses_real_executor_and_database(workflow_db, monkeypatch, recovery_enabled):
    """Exercise production routes, executor and saver; deterministic nodes replace LLM calls."""
    config = store_workflow_definition(workflow_db, monkeypatch, ["step_1", "step_2"], pause_before="step_2")
    execution_id = create_execution()
    calls = []
    state_ids = []

    def step_1(state):
        calls.append("step_1")
        state_record = WorkflowExecutionState(
            execution_id=execution_id, name="step_1", state_id="step_1", status=Status.IN_PROGRESS, output="draft"
        )
        state_record.save()
        state_ids.append(state_record.id)
        WorkflowExecutionStateThought(
            execution_state_id=state_record.id, author_name="agent", author_type="agent", content="draft"
        ).save()
        return {
            "messages": [AIMessage(content=[{"type": "text", "text": "draft"}], response_metadata={"success": True})],
            "context_store": {"document": "draft"},
        }

    def step_2(state):
        calls.append("step_2")
        assert state["context_store"]["document"] == "edited"
        return {
            "messages": [AIMessage(content="finished", response_metadata={"success": True})],
            "context_store": {"result": "done"},
        }

    nodes = {"step_1": step_1, "step_2": step_2}
    user = User(id="tester", project_names=["demo"])
    app = FastAPI()
    app.include_router(workflow_executions_router)
    app.dependency_overrides[authenticate] = lambda: user
    with (
        patch.object(WorkflowExecutor, "init_custom_node", side_effect=lambda state: nodes[state.id]),
        patch("codemie.service.llm_service.utils.set_llm_context"),
        patch("codemie.workflows.workflow.get_observability_provider", return_value=NoOpObservabilityProvider()),
        patch(
            "codemie.service.workflow_execution.workflow_execution_service.WorkflowMonitoringService.send_workflow_execution_metric"
        ),
        patch("codemie.enterprise.workflow_recovery.is_workflow_recovery_enabled", return_value=recovery_enabled),
    ):
        initial = WorkflowExecutor.create_executor(config, "seed", user, execution_id=execution_id)
        initial.stream()
        assert load_execution(execution_id).overall_status == Status.INTERRUPTED
        assert calls == ["step_1"]
        state_id = state_ids[0]
        assert WorkflowExecutionState.get_by_id(state_id).status == Status.INTERRUPTED
        client = TestClient(app)
        edited = client.put(
            f"/v1/workflows/workflow/executions/{execution_id}/output",
            json={"state_id": state_id, "output": "edited"},
        )
        assert edited.status_code == 200
        saved = checkpoint_for(execution_id).checkpoint["channel_values"]
        assert saved["messages"][-1].content[0]["text"] == "edited"
        assert saved["context_store"]["document"] == "edited"
        assert WorkflowExecutionState.get_by_id(state_id).output == "edited"
        assert WorkflowExecutionStateThought.get_by_fields(
            {"execution_state_id": state_id, "parent_id": None}
        ).content == ("edited")
        resumed = client.put(f"/v1/workflows/workflow/executions/{execution_id}/resume")
    assert resumed.status_code == 200
    assert resumed.json()["message"] == "Workflow execution has been resumed"
    assert calls == ["step_1", "step_2"]
    assert load_execution(execution_id).overall_status == Status.SUCCEEDED
    assert WorkflowExecutionState.get_by_id(state_id).status == Status.SUCCEEDED
    assert checkpoint_for(execution_id).checkpoint["channel_values"]["context_store"]["result"] == "done"


def test_noop_put_writes_preserves_database_checkpoint(workflow_db):
    execution_id = create_execution()
    saver = CheckpointSaver()
    saver.put(config_for(execution_id), {"ts": "one", "channel_values": {"value": "full"}}, {})
    before = load_execution(execution_id).checkpoints[0].model_dump()
    statements = []
    memory_start = len(workflow_db.writes) if isinstance(workflow_db, MemoryWorkflowDB) else None
    if not isinstance(workflow_db, MemoryWorkflowDB):

        @event.listens_for(workflow_db, "before_cursor_execute")
        def capture(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

    assert saver.put_writes(config_for(execution_id), [("value", "partial")], "task-id") is None
    assert statements == []
    if isinstance(workflow_db, MemoryWorkflowDB):
        assert len(workflow_db.writes) == memory_start
    assert load_execution(execution_id).checkpoints[0].model_dump() == before


def test_large_checkpoint_round_trips_unmodified(workflow_db):
    execution_id = create_execution()
    payload = "x" * (1024 * 1024 + 137)
    builder = StateGraph(AgentMessages)
    builder.add_node("large", lambda state: {"context_store": {"large": payload}})
    builder.set_entry_point("large")
    builder.add_edge("large", END)
    graph = builder.compile(checkpointer=CheckpointSaver())
    graph.invoke({"messages": [], "context_store": {}}, config_for(execution_id), durability="sync")
    stored = load_execution(execution_id).checkpoints
    assert len(stored) == 1
    assert len(stored[0].data.encode("utf-8")) > 1024 * 1024
    assert checkpoint_for(execution_id).checkpoint["channel_values"]["context_store"]["large"] == payload


def test_parent_and_child_graph_write_to_their_own_execution(workflow_db):
    parent_id = create_execution(workflow_id="parent-workflow")
    child_id = create_execution(workflow_id="child-workflow", parent_execution_id=parent_id)
    builder = StateGraph(AgentMessages)
    builder.add_node("step", lambda state: {"context_store": {"value": state["user_input"]}})
    builder.set_entry_point("step")
    builder.add_edge("step", END)
    graph = builder.compile(checkpointer=CheckpointSaver())
    graph.invoke(
        {"messages": [], "context_store": {}, "user_input": "parent"}, config_for(parent_id), durability="sync"
    )
    parent_before = load_execution(parent_id).checkpoints[0].model_dump()
    graph.invoke({"messages": [], "context_store": {}, "user_input": "child"}, config_for(child_id), durability="sync")
    assert load_execution(child_id).parent_execution_id == parent_id
    assert checkpoint_for(child_id).checkpoint["channel_values"]["context_store"]["value"] == "child"
    assert checkpoint_for(parent_id).checkpoint["channel_values"]["context_store"]["value"] == "parent"
    assert load_execution(parent_id).checkpoints[0].model_dump() == parent_before


def test_subworkflow_node_writes_real_child_checkpoint_without_changing_parent(workflow_db):
    parent_id = create_execution(workflow_id="parent-workflow")
    child_id = create_execution(workflow_id="child-workflow", parent_execution_id=parent_id)
    parent = load_execution(parent_id)
    child = load_execution(child_id)
    parent_saver = CheckpointSaver()
    parent_saver.put(config_for(parent_id), {"ts": "parent", "channel_values": {"value": "untouched"}}, {})
    parent_before = load_execution(parent_id).checkpoints[0].model_dump()
    child_config = workflow_config(["child_step"], workflow_id="child-workflow")
    child_config.max_nesting_level = None
    calls = []
    nodes = {"child_step": lambda state: calls.append("child_step") or {"context_store": {"child_result": "saved"}}}
    executor = graph_executor(child_id, child_config, nodes, user_input="child input")
    graph = executor._compile_graph(child_config, checkpoint_enabled=True)
    executor._compiled_graph = graph
    executor.stream = lambda: executor._run_workflow_execution(config_for(child_id), [])
    user = User(id="tester")
    node = SubWorkflowNode(
        callbacks=[],
        workflow_execution_service=SimpleNamespace(user=user, ownership=Ownership.none()),
        thought_queue=None,
        workflow_state=SimpleNamespace(workflow_id="child-workflow"),
        node_name="child",
        execution_id=parent_id,
    )
    with (
        patch.object(WorkflowService, "get_workflow", return_value=child_config),
        patch.object(WorkflowService, "create_workflow_execution", return_value=child),
        patch.object(WorkflowExecutor, "create_executor", return_value=executor) as factory,
        patch("codemie.workflows.nodes.sub_workflow_node.workflow_pool.acquire", return_value=graph),
        patch("codemie.enterprise.workflow_recovery.is_workflow_recovery_enabled", return_value=True),
    ):
        # _create_child returns (child_execution, child_executor) since EPMCDME-16507.
        returned, _child_executor = node._create_child(parent, {"user_input": "child input"}, user)
    assert returned.execution_id == child_id
    assert factory.call_args.kwargs["execution_id"] == child_id
    assert calls == ["child_step"]
    assert checkpoint_for(child_id).checkpoint["channel_values"]["context_store"]["child_result"] == "saved"
    assert load_execution(parent_id).checkpoints[0].model_dump() == parent_before
    assert load_execution(parent_id).active_sub_execution_id == child_id


def test_flag_off_without_pause_writes_no_checkpoint(workflow_db):
    execution_id = create_execution()
    calls = []
    nodes = sequential_nodes(calls)
    config = workflow_config(list(nodes))
    executor = graph_executor(execution_id, config, nodes, user_input="seed")
    statements = []
    memory_start = len(workflow_db.writes) if isinstance(workflow_db, MemoryWorkflowDB) else None
    if not isinstance(workflow_db, MemoryWorkflowDB):

        @event.listens_for(workflow_db, "before_cursor_execute")
        def capture(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().upper().startswith("UPDATE WORKFLOW_EXECUTIONS"):
                statements.append(statement)

    run_executor(executor, recovery_enabled=False)
    assert calls == list(nodes)
    assert not load_execution(execution_id).checkpoints
    assert not statements
    if isinstance(workflow_db, MemoryWorkflowDB):
        assert not [entry for entry in workflow_db.writes[memory_start:] if entry[1] is WorkflowExecution]


@pytest.mark.parametrize("recovery_enabled", [False, True])
def test_interrupt_edit_and_manual_resume(workflow_db, recovery_enabled):
    execution_id = create_execution()
    calls = []

    def step_1(state):
        calls.append("step_1")
        return {
            "messages": [AIMessage(content=[{"type": "text", "text": "draft"}])],
            "context_store": {"document": "draft"},
        }

    def step_2(state):
        calls.append("step_2")
        assert state["context_store"]["document"] == "edited"
        return {"messages": [AIMessage(content="finished")], "context_store": {"result": "done"}}

    nodes = {"step_1": step_1, "step_2": step_2}
    config = workflow_config(list(nodes), pause_before="step_2")
    state = WorkflowExecutionState(
        execution_id=execution_id, name="step_1", state_id="step_1", status=Status.IN_PROGRESS, output="draft"
    )
    state.save()
    thought = WorkflowExecutionStateThought(
        execution_state_id=state.id, author_name="agent", author_type="agent", content="draft"
    )
    thought.save()
    executor = graph_executor(execution_id, config, nodes, user_input="seed")
    with pytest.raises(InterruptedException) as interruption:
        run_executor(executor, recovery_enabled=recovery_enabled)
    executor._handle_interrupt(
        str(interruption.value.message), interruption.value.interrupted_state, [], interruption.value.checkpoint_state
    )
    assert load_execution(execution_id).overall_status == Status.INTERRUPTED
    assert WorkflowExecutionState.get_by_id(state.id).status == Status.INTERRUPTED
    with patch.object(WorkflowService, "get_workflow", return_value=config):
        WorkflowUpdateOutputService.run(
            workflow_id="workflow", execution_id=execution_id, state_id=state.id, new_output="edited"
        )
    checkpoint = checkpoint_for(execution_id).checkpoint["channel_values"]
    assert checkpoint["messages"][-1].content[0]["text"] == "edited"
    assert checkpoint["context_store"]["document"] == "edited"
    assert WorkflowExecutionState.get_by_id(state.id).output == "edited"
    assert WorkflowExecutionStateThought.get_by_id(thought.id).content == "edited"
    resumed = graph_executor(execution_id, config, nodes, resume=True)
    run_executor(resumed, recovery_enabled=recovery_enabled)
    assert calls == ["step_1", "step_2"]
    assert checkpoint_for(execution_id).checkpoint["channel_values"]["context_store"]["result"] == "done"
    assert load_execution(execution_id).overall_status == Status.IN_PROGRESS
    assert WorkflowExecutionState.get_by_id(state.id).status == Status.SUCCEEDED
