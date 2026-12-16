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

"""Repeatable local workflow-checkpoint measurements; never connects to a default database."""

# Measurement script, not service code: SQLAlchemy event hooks have a fixed signature (unused arguments), the
# measurement steps are long on purpose, and it runs fixed local commands and seeded random data.
# ruff: noqa: ARG001, ARG002, ARG005, PLR0913, PLR0915, PLR2004, S311, S603, S607

from __future__ import annotations

from pathlib import Path
from statistics import mean
from typing import TYPE_CHECKING, Any

from sqlalchemy.engine import URL, make_url

if TYPE_CHECKING:
    from langchain_core.runnables import RunnableConfig
    from langgraph.checkpoint.base import Checkpoint, CheckpointMetadata
    from sqlalchemy.engine import Engine

    from codemie.rest_api.security.user import User


def validate_disposable_url(raw_url: str | None) -> URL:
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
        raise ValueError("A marked disposable loopback PostgreSQL database is required")
    return url


def summarize_run(
    *,
    workflow_id: str,
    enabled: bool,
    steps: int,
    state_bytes: list[int],
    checkpoint_bytes: list[int],
    put_durations_ms: list[float],
    statement_counts: dict[str, int],
    runtime_ms: float,
    retained_bytes: int | None,
) -> dict[str, Any]:
    if steps <= 0 or len(checkpoint_bytes) != len(put_durations_ms):
        raise ValueError("Invalid measurement observations")
    return {
        "workflow_id": workflow_id,
        "enabled": enabled,
        "steps": steps,
        "state_bytes": list(state_bytes),
        "max_state_bytes": max(state_bytes) if state_bytes else None,
        "checkpoint_first_bytes": checkpoint_bytes[0] if checkpoint_bytes else None,
        "checkpoint_final_bytes": checkpoint_bytes[-1] if checkpoint_bytes else None,
        "checkpoint_max_bytes": max(checkpoint_bytes) if checkpoint_bytes else None,
        "checkpoint_growth_bytes": checkpoint_bytes[-1] - checkpoint_bytes[0] if checkpoint_bytes else None,
        "put_mean_ms": mean(put_durations_ms) if put_durations_ms else None,
        "put_max_ms": max(put_durations_ms) if put_durations_ms else None,
        "put_count": len(put_durations_ms),
        "db_statements_total": statement_counts["total"],
        "db_statements_per_step": statement_counts["total"] / steps,
        "state_inserts": statement_counts["state_inserts"],
        "state_updates": statement_counts["state_updates"],
        "runtime_ms": runtime_ms,
        "retained_checkpoint_bytes": retained_bytes if checkpoint_bytes else None,
    }


class SqlMeter:
    """Count observed DBAPI statements and checkpoint JSON parameters."""

    def __init__(self) -> None:
        from threading import RLock, local

        self.lock = RLock()
        self.local = local()
        self.counts = {"total": 0, "state_inserts": 0, "state_updates": 0, "checkpoint_updates": 0}
        self.by_step = {}
        self.checkpoint_bytes = []
        self.put_durations_ms = []

    def before_execute(
        self, conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
    ) -> None:
        sql = statement.lstrip().upper()
        with self.lock:
            self.counts["total"] += 1
            step = getattr(self.local, "step", None)
            if step is not None:
                self.by_step[step] = self.by_step.get(step, 0) + 1
            if sql.startswith("INSERT INTO WORKFLOW_EXECUTION_STATES"):
                self.counts["state_inserts"] += 1
            if sql.startswith("UPDATE WORKFLOW_EXECUTION_STATES"):
                self.counts["state_updates"] += 1
            if sql.startswith("UPDATE WORKFLOW_EXECUTIONS") and "checkpoints" in parameters:
                value = parameters["checkpoints"]
                if not isinstance(value, str):
                    raise TypeError("Expected a serialized checkpoint JSON parameter")
                self.counts["checkpoint_updates"] += 1
                self.checkpoint_bytes.append(len(value.encode("utf-8")))

    def record_put(self, duration_ms: float) -> None:
        with self.lock:
            self.put_durations_ms.append(duration_ms)


def measure_workflow_run(
    engine: Engine, workflow_id: str, enabled: bool, payload: str, *, steps: int = 5
) -> tuple[dict[str, Any], str]:
    """Measure actual sequential graph execution against the marked disposable database.

    The feature component is set only in this process. A saver subclass times the
    actual superclass put, including serialization, DB read/update and commit.
    """
    from contextlib import ExitStack
    from datetime import datetime
    from time import perf_counter
    from types import SimpleNamespace
    from unittest.mock import patch
    from uuid import uuid4

    from langchain_core.messages import AIMessage
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
    from langgraph.graph import END, StateGraph
    from sqlalchemy import event, text

    from codemie.configs import component_resolution
    from codemie.configs.customer_config import Component, ComponentSetting, customer_config
    from codemie.core.models import UserEntity
    from codemie.core.workflow_models import WorkflowExecution, WorkflowExecutionState, WorkflowExecutionStatusEnum
    from codemie.enterprise import workflow_recovery
    from codemie.enterprise.loader import has_enterprise
    from codemie.rest_api.security.user import User
    from codemie.service.monitoring.workflow_monitoring_service import WorkflowMonitoringService
    from codemie.service.workflow_execution.workflow_execution_service import WorkflowExecutionService
    from codemie.workflows.checkpoint_saver import CheckpointSaver
    from codemie.workflows.models import AgentMessages
    from codemie.workflows.ownership import Ownership
    from codemie.workflows.workflow import WorkflowExecutor

    validate_disposable_url(engine.url.render_as_string(hide_password=True))
    with engine.connect() as connection:
        marker = connection.execute(
            text("SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname = current_database()")
        ).scalar_one()
        schema = connection.execute(text("SELECT current_schema()")).scalar_one()
    if marker != "codemie-checkpoint-tests-disposable" or not schema.startswith(("checkpoint_test_", "measurement_")):
        raise ValueError("A marked disposable database and isolated schema are required")
    if not has_enterprise():
        raise ValueError("Enterprise package is required to measure the real edition-plus-feature seam")
    if steps < 1:
        raise ValueError("At least one step is required")

    class TimedSaver(CheckpointSaver):
        def put(
            self, config: RunnableConfig, checkpoint: Checkpoint, metadata: CheckpointMetadata, *args: Any
        ) -> RunnableConfig:
            started = perf_counter()
            previous = getattr(meter.local, "step", None)
            graph_step = metadata.get("step")
            meter.local.step = graph_step if isinstance(graph_step, int) and 1 <= graph_step <= steps else None
            try:
                result = super().put(config, checkpoint, metadata, *args)
            finally:
                meter.local.step = previous
            meter.record_put((perf_counter() - started) * 1000)
            return result

    meter = SqlMeter()
    state_sizes = []
    user = User(id="measurement", name="Measurement", username="measurement", project_names=["demo"])
    timestamp = datetime(2026, 1, 1)
    config = SimpleNamespace(
        id=workflow_id,
        name=workflow_id,
        project="demo",
        mode="Sequential",
        update_date=timestamp,
        states=[SimpleNamespace(id=f"step_{i}", interrupt_before=False) for i in range(1, steps + 1)],
    )
    original_components = customer_config.components
    original_snapshot = component_resolution.current_snapshot()
    try:
        customer_config.components = [c for c in original_components if c.id != "features:workflowRecovery"] + [
            Component(id="features:workflowRecovery", settings=ComponentSetting(enabled=enabled))
        ]
        component_resolution.publish_snapshot(
            {key: value for key, value in original_snapshot.items() if key != "features:workflowRecovery"}
        )
        if workflow_recovery.is_workflow_recovery_enabled() is not enabled:
            raise RuntimeError("Feature seam did not resolve to the requested setting")
        with ExitStack() as stack:
            stack.enter_context(patch.object(WorkflowExecution, "get_engine", return_value=engine))
            stack.enter_context(patch.object(WorkflowExecutionState, "get_engine", return_value=engine))
            stack.enter_context(patch.object(WorkflowMonitoringService, "send_workflow_execution_metric"))
            execution_id = uuid4().hex
            execution = WorkflowExecution(
                workflow_id=workflow_id,
                execution_id=execution_id,
                project="demo",
                overall_status=WorkflowExecutionStatusEnum.IN_PROGRESS,
                created_by=UserEntity(user_id=user.id, name=user.name, username=user.username),
            )
            execution.save()
            event.listen(engine, "before_cursor_execute", meter.before_execute)
            try:
                started = perf_counter()
                service = WorkflowExecutionService(config, execution_id, user)
                builder = StateGraph(AgentMessages)
                for index in range(1, steps + 1):
                    name = f"step_{index}"

                    def node(state, step=index):
                        previous = getattr(meter.local, "step", None)
                        meter.local.step = step
                        try:
                            state_id = service.start_state(workflow_state_id=f"step_{step}", task="measurement")
                            service.finish_state(
                                state_id, output=f"step-{step}", status=WorkflowExecutionStatusEnum.SUCCEEDED
                            )
                        finally:
                            meter.local.step = previous
                        values = {"current_step": step, f"step_{step}": "done"}
                        if step == 1:
                            values["payload"] = payload
                        return {
                            "messages": [AIMessage(content=f"step-{step}", response_metadata={"success": True})],
                            "context_store": values,
                        }

                    builder.add_node(name, node)
                builder.set_entry_point("step_1")
                for index in range(1, steps):
                    builder.add_edge(f"step_{index}", f"step_{index + 1}")
                builder.add_edge(f"step_{steps}", END)
                graph = builder.compile(checkpointer=TimedSaver(timestamp) if enabled else None)
                executor = object.__new__(WorkflowExecutor)
                executor._ownership = Ownership.none()
                executor.workflow_config = config
                executor.execution_id = execution_id
                executor.user = user
                executor.resume_execution = False
                executor.user_input = "measurement input"
                executor.file_names = []
                executor.request_headers = None
                executor.workflow_execution_config = None
                executor.workflow_execution_service = service
                executor._compiled_graph = graph
                executor._inject_user_context = lambda compiled: None
                serializer = JsonPlusSerializer()

                def process(compiled, inputs, graph_config, chunks):
                    stream_options = {"durability": "sync"} if executor._sync_checkpoint_durability else {}
                    for values in compiled.stream(inputs, config=graph_config, stream_mode="values", **stream_options):
                        if values.get("context_store", {}).get("current_step"):
                            _, encoded = serializer.dumps_typed(values)
                            state_sizes.append(len(encoded))

                executor._process_workflow_chunks = process
                executor._run_workflow_execution({"configurable": {"thread_id": execution_id}}, [])
                service.finish()
                runtime_ms = (perf_counter() - started) * 1000
            finally:
                event.remove(engine, "before_cursor_execute", meter.before_execute)
            if (
                len(state_sizes) != steps
                or meter.counts["state_inserts"] != steps
                or meter.counts["state_updates"] != steps
            ):
                raise RuntimeError("Did not observe one state insert and update per completed step")
            with engine.connect() as connection:
                storage, logical = connection.execute(
                    text(
                        "SELECT pg_column_size(checkpoints), octet_length(checkpoints::text) "
                        "FROM workflow_executions WHERE execution_id = :execution_id"
                    ),
                    {"execution_id": execution_id},
                ).one()
            if enabled and (not meter.checkpoint_bytes or len(meter.put_durations_ms) != len(meter.checkpoint_bytes)):
                raise RuntimeError("Checkpoint writes and completed saver calls did not match")
            if not enabled and (meter.checkpoint_bytes or meter.put_durations_ms):
                raise RuntimeError("Flag-off run unexpectedly wrote checkpoints")
            result = summarize_run(
                workflow_id=workflow_id,
                enabled=enabled,
                steps=steps,
                state_bytes=state_sizes,
                checkpoint_bytes=meter.checkpoint_bytes,
                put_durations_ms=meter.put_durations_ms,
                statement_counts=meter.counts,
                runtime_ms=runtime_ms,
                retained_bytes=storage,
            )
            result["checkpoint_logical_jsonb_bytes"] = logical if enabled else None
            result["checkpoint_updates"] = meter.counts["checkpoint_updates"]
            result["db_step_statements"] = {f"step_{step}": meter.by_step.get(step, 0) for step in range(1, steps + 1)}
            result["db_overhead_statements"] = meter.counts["total"] - sum(result["db_step_statements"].values())
            return result, execution_id
    finally:
        customer_config.components = original_components
        component_resolution.publish_snapshot(original_snapshot)


def measure_endpoint_reads(
    engine: Engine, workflow_id: str, execution_id: str, user: User, *, repetitions: int = 5
) -> dict[str, dict[str, Any]]:
    """Measure actual HTTP handlers and their DB-API execution timings.

    Binary COPY bytes come from rerunning the actual execution-row SELECT; they
    are not ordinary SELECT protocol wire bytes. HTTP bytes are the actual body.
    """
    from contextlib import ExitStack
    from time import perf_counter
    from unittest.mock import patch

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy import event, text

    from codemie.core.workflow_models import WorkflowExecution
    from codemie.core.workflow_models.workflow_config import WorkflowConfig
    from codemie.rest_api.routers.workflow_executions import router
    from codemie.rest_api.security.authentication import authenticate

    validate_disposable_url(engine.url.render_as_string(hide_password=True))
    with engine.connect() as connection:
        marker = connection.execute(
            text("SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname = current_database()")
        ).scalar_one()
        schema = connection.execute(text("SELECT current_schema()")).scalar_one()
    if marker != "codemie-checkpoint-tests-disposable" or not schema.startswith(("checkpoint_test_", "measurement_")):
        raise ValueError("A marked disposable database and isolated schema are required")
    if repetitions < 1:
        raise ValueError("At least one request is required")

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[authenticate] = lambda: user
    all_queries = []

    def before_execute(conn, cursor, statement, parameters, context, executemany):
        context._checkpoint_measurement_start = perf_counter()

    def after_execute(conn, cursor, statement, parameters, context, executemany):
        all_queries.append((statement, (perf_counter() - context._checkpoint_measurement_start) * 1000, parameters))

    results = {}
    paths = {
        "list": f"/v1/workflows/{workflow_id}/executions?per_page=1",
        "detail": f"/v1/workflows/{workflow_id}/executions/{execution_id}",
    }
    with ExitStack() as stack:
        stack.enter_context(patch.object(WorkflowExecution, "get_engine", return_value=engine))
        stack.enter_context(patch.object(WorkflowConfig, "get_engine", return_value=engine))
        client = stack.enter_context(TestClient(app))
        event.listen(engine, "before_cursor_execute", before_execute)
        event.listen(engine, "after_cursor_execute", after_execute)
        try:
            for label, path in paths.items():
                elapsed, db_times, counts, response_bytes = [], [], [], []
                response_execution_id = None
                includes_checkpoint_column = False
                for _ in range(repetitions):
                    all_queries.clear()
                    start = perf_counter()
                    response = client.get(path)
                    elapsed.append((perf_counter() - start) * 1000)
                    if response.status_code != 200:
                        raise RuntimeError(f"{label} endpoint returned HTTP {response.status_code}")
                    data = response.json()
                    item = data["data"][0] if label == "list" else data
                    if "checkpoints" in item or "workflow_definition_update_date" in response.text:
                        raise RuntimeError(f"{label} response exposed checkpoint data")
                    response_execution_id = item["execution_id"]
                    response_bytes.append(len(response.content))
                    db_times.append(sum(duration for _, duration, _ in all_queries))
                    counts.append(len(all_queries))
                    includes_checkpoint_column |= any(
                        "WORKFLOW_EXECUTIONS.CHECKPOINTS" in statement.upper() for statement, _, _ in all_queries
                    )
                    execution_queries = [
                        (statement, parameters)
                        for statement, _, parameters in all_queries
                        if statement.lstrip().upper().startswith("SELECT")
                        and "FROM WORKFLOW_EXECUTIONS" in statement.upper()
                        and "COUNT(" not in statement.upper()
                    ]
                    if len(execution_queries) != 1:
                        raise RuntimeError(f"{label} did not issue exactly one execution-row query")
                    execution_query, execution_parameters = execution_queries[0]
                with engine.connect() as connection:
                    row_bytes = connection.execute(
                        text(
                            "SELECT octet_length(row_to_json(e)::text) FROM workflow_executions e "
                            "WHERE execution_id = :execution_id"
                        ),
                        {"execution_id": response_execution_id},
                    ).scalar_one()

                class ByteCounter:
                    def __init__(self) -> None:
                        self.count = 0

                    def write(self, data: bytes) -> None:
                        self.count += len(data)

                sink = ByteCounter()
                raw = engine.raw_connection()
                try:
                    with raw.cursor() as cursor:
                        sql = cursor.mogrify(execution_query, execution_parameters).decode("utf-8")
                        cursor.copy_expert(f"COPY ({sql}) TO STDOUT WITH (FORMAT BINARY)", sink)
                finally:
                    raw.close()
                results[label] = {
                    "http_bytes": response_bytes[-1],
                    "http_mean_ms": mean(elapsed),
                    "http_max_ms": max(elapsed),
                    "db_execute_mean_ms": mean(db_times),
                    "db_execute_max_ms": max(db_times),
                    "db_statement_count": mean(counts),
                    "db_row_json_bytes": row_bytes,
                    "db_select_copy_binary_bytes": sink.count,
                    "db_query_selects_checkpoints": includes_checkpoint_column,
                    "repetitions": repetitions,
                }
        finally:
            event.remove(engine, "before_cursor_execute", before_execute)
            event.remove(engine, "after_cursor_execute", after_execute)
    return results


def _system_info(engine):
    import os
    import platform
    import subprocess
    from importlib.metadata import version

    from sqlalchemy import text

    def sysctl(name):
        try:
            result = subprocess.run(["sysctl", "-n", name], capture_output=True, text=True, check=True)
            return result.stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            return "unavailable"

    try:
        docker_info = subprocess.run(
            [
                "docker",
                "info",
                "--format",
                "os={{.OperatingSystem}}, arch={{.Architecture}}, cpus={{.NCPU}}, ram_bytes={{.MemTotal}}",
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        docker_info = "unavailable"

    with engine.connect() as connection:
        postgres = connection.execute(text("SELECT version()")).scalar_one()
    return {
        "host": platform.platform(),
        "cpu": sysctl("machdep.cpu.brand_string") if platform.system() == "Darwin" else platform.processor(),
        "logical_cpus": os.cpu_count(),
        "ram_bytes": sysctl("hw.memsize") if platform.system() == "Darwin" else "unavailable",
        "python": platform.python_version(),
        "langgraph": version("langgraph"),
        "sqlalchemy": version("sqlalchemy"),
        "postgres": postgres,
        "local_docker_engine": docker_info,
    }


def _format_number(value, digits=3):
    if value is None:
        return "N/A"
    return f"{value:.{digits}f}" if isinstance(value, float) else str(value)


def render_report(
    *,
    environment: dict[str, Any],
    samples: list[dict[str, Any]],
    reads: list[dict[str, Any]],
    seed: int,
    steps: int,
    repetitions: int,
    read_repetitions: int,
) -> str:
    """Render only observed sample values; no budget or extrapolated benchmark claim."""
    from datetime import UTC, datetime

    lines = [
        "# Workflow checkpoint measurements — local disposable run",
        "",
        f"Generated UTC: {datetime.now(UTC).isoformat()}",
        "",
        "## Environment",
        "",
    ]
    lines.extend(f"- {key}: {value}" for key, value in environment.items())
    lines.extend(
        [
            "- DB: dedicated marked loopback PostgreSQL; unique ephemeral schema, no production data.",
            (
                "- Tables: SQLModel table DDL in disposable schema; workflow indexes are not created. "
                "Not a production schema benchmark."
            ),
            "- Workload: deterministic synthetic payloads; no LLM, tool, external service or user data.",
            (
                "- Flag-on and flag-off IDs are separate for read isolation; "
                "their graph, input and node logic are identical."
            ),
            (
                f"- Seed: {seed}; steps per run: {steps}; repetitions per size/flag: {repetitions}; "
                f"read repetitions: {read_repetitions}."
            ),
            (
                "- The real enterprise edition + in-process customer feature component resolves on/off; "
                "no bridge integration is added."
            ),
            (
                "- The real WorkflowExecutor execution boundary, WorkflowExecutionService state insert/update, "
                "LangGraph and CheckpointSaver superclass execute against PostgreSQL."
            ),
            (
                "- The benchmark builds a synthetic StateGraph directly and does not invoke "
                "WorkflowExecutor.create_executor or its normal agent/tool node construction."
            ),
            (
                "- Per-test DB-engine routing and external monitoring are isolated; saver timing subclasses and "
                "calls the real superclass put without replacing its result."
            ),
            (
                "- Runtime includes service initialization, synthetic graph construction, execution boundary and "
                "finish; excludes execution-record setup, product executor construction, "
                "LLM/tool calls and HTTP probes."
            ),
            (
                "- Stream uses synchronous durability for recovery-enabled runs and LangGraph's default otherwise. "
                "Result values are serialized again solely to record actual state bytes; instrumentation adds overhead."
            ),
            (
                "- State bytes are serializer output bytes per completed step. Checkpoint bytes are UTF-8 bytes of "
                "actual JSONB bind parameters; first/final/max/growth use that same measure."
            ),
            (
                "- Put time covers successful real saver put including serialization, read, update and commit. "
                "Initial/input checkpoint puts are included, not just node completions."
            ),
            (
                "- SQL count covers statements through the measured engine from executor initialization to finish; "
                "per-step counts include state writes and tagged checkpoint puts. Remaining SQL is overhead."
            ),
            (
                "- Retained bytes are pg_column_size(checkpoints), and logical JSONB bytes are "
                "octet_length(checkpoints::text). They exclude row/index/WAL/backup overhead "
                "and need not equal wire bytes."
            ),
            (
                "- HTTP latency is in-process TestClient end-to-end; DB latency sums DBAPI execute intervals "
                "for actual endpoint statements, not ORM/result-processing time."
            ),
            (
                "- DB COPY bytes are the actual binary COPY output of the endpoint's execution-row SELECT, including "
                "COPY framing; this is not ordinary SELECT wire size. DB row JSON bytes are a separate row_to_json "
                "proxy; response bytes are actual HTTP bodies."
            ),
            "",
            "## Individual workflow runs",
            "",
            (
                "| Workload | Flag | Run | Steps | Payload bytes | State bytes each step | "
                "Final/max checkpoint parameter bytes | "
                "First→final growth | Put n / mean / max ms | SQL total / per-step mean | SQL per step | "
                "State INSERT/UPDATE | Retained / logical JSONB bytes | Runtime ms |"
            ),
            "|---|---:|---:|---:|---:|---|---|---:|---|---|---|---|---|---:|",
        ]
    )
    for item in samples:
        lines.append(
            f"| {item['workload']} ({item['workflow_id']}) | {'on' if item['enabled'] else 'off'} | {item['run']} | "
            f"{item['steps']} | {item['payload_bytes']} | {', '.join(map(str, item['state_bytes']))} | "
            f"{_format_number(item['checkpoint_final_bytes'])} / {_format_number(item['checkpoint_max_bytes'])} | "
            f"{_format_number(item['checkpoint_growth_bytes'])} | {item['put_count']} / "
            f"{_format_number(item['put_mean_ms'])} / {_format_number(item['put_max_ms'])} | "
            f"{item['db_statements_total']} / {_format_number(item['db_statements_per_step'])} | "
            f"{', '.join(str(value) for value in item['db_step_statements'].values())} "
            f"(overhead {item['db_overhead_statements']}) | {item['state_inserts']} / {item['state_updates']} | "
            f"{_format_number(item['retained_checkpoint_bytes'])} / "
            f"{_format_number(item['checkpoint_logical_jsonb_bytes'])} | {_format_number(item['runtime_ms'])} |"
        )
    lines.extend(
        [
            "",
            "## Actual list/detail reads, one execution returned per list",
            "",
            (
                "| Workload | Flag | Endpoint | HTTP bytes | HTTP mean/max ms | DB execute mean/max ms | "
                "DB statements/request | SELECT binary COPY bytes | Logical selected row JSON bytes | "
                "Query selects checkpoint column |"
            ),
            "|---|---:|---|---:|---|---|---:|---:|---:|---|",
        ]
    )
    for entry in reads:
        for endpoint in ("list", "detail"):
            result = entry[endpoint]
            lines.append(
                f"| {entry['workload']} | {'on' if entry['enabled'] else 'off'} | {endpoint} | "
                f"{result['http_bytes']} | {_format_number(result['http_mean_ms'])} / "
                f"{_format_number(result['http_max_ms'])} | {_format_number(result['db_execute_mean_ms'])} / "
                f"{_format_number(result['db_execute_max_ms'])} | {_format_number(result['db_statement_count'])} | "
                f"{result['db_select_copy_binary_bytes']} | {result['db_row_json_bytes']} | "
                f"{result['db_query_selects_checkpoints']} |"
            )
    lines.extend(
        [
            "",
            "## Operational follow-up",
            "",
            (
                "- Checkpoint data is unbounded and latest-only. Before production enablement, measure representative "
                "workloads, PostgreSQL/TOAST/WAL and backup capacity, and the deferred single-owner guard."
            ),
            (
                "- List/detail omit checkpoint payloads from JSON. If their SQL still selects checkpoint columns, "
                "evaluate a response projection and production DB/network profiling separately; this run does not "
                "mandate cleanup."
            ),
            (
                "- Timings are local samples, not a threshold, production prediction or statistical guarantee; "
                "feature activation remains gated on the separate recovery guard."
            ),
            "",
            "## Reproduction",
            "",
            (
                "1. Start a fresh loopback-only PostgreSQL container with database `codemie_checkpoint_disposable`; "
                "never use a shared or production database."
            ),
            (
                "2. Set its database comment to `codemie-checkpoint-tests-disposable`; set `TEST_LOCAL_PG_URL` "
                "privately to that database. The script rejects other targets or missing markers."
            ),
            "3. Install the project environment including the enterprise package. In this repository run:",
            "   ```bash",
            '   password="$(openssl rand -hex 16)"',
            (
                '   docker run -d --rm --name checkpoint-measurement -e "POSTGRES_PASSWORD=$password" '
                "-e POSTGRES_DB=codemie_checkpoint_disposable -p 127.0.0.1::5432 postgres:16-alpine"
            ),
            "   unset password",
            (
                "   docker exec checkpoint-measurement psql -U postgres -d codemie_checkpoint_disposable -c "
                "\"COMMENT ON DATABASE codemie_checkpoint_disposable IS 'codemie-checkpoint-tests-disposable'\""
            ),
            '   PGPASSWORD="$(docker exec checkpoint-measurement printenv POSTGRES_PASSWORD)"',
            '   PGPORT="$(docker port checkpoint-measurement 5432/tcp)"',
            '   PGPORT="${PGPORT##*:}"',
            (
                '   export TEST_LOCAL_PG_URL="postgresql://postgres:${PGPASSWORD}'
                '@127.0.0.1:${PGPORT}/codemie_checkpoint_disposable"'
            ),
            "   unset PGPASSWORD PGPORT",
            (
                "   ENV=local poetry run python scripts/measure_workflow_checkpoints.py --output "
                "docs/superpowers/tasks/2026-11-10-epmcdme-16756/checkpoint-measurements.local.md "
                "--repetitions 3 --read-repetitions 5 --steps 5 --seed 16756"
            ),
            "   unset TEST_LOCAL_PG_URL",
            "   docker stop checkpoint-measurement",
            "   ```",
            (
                "4. The script creates a unique schema, writes the local report only after successful measurements, "
                "then drops its schema. Stop and remove the disposable container."
            ),
            "",
        ]
    )
    return "\n".join(lines)


def run_measurements(
    raw_url: str | None,
    *,
    output: str | Path,
    repetitions: int = 3,
    read_repetitions: int = 5,
    steps: int = 5,
    seed: int = 16756,
) -> None:
    """Execute the paired benchmark in a newly created marked-database schema."""
    import base64
    import random
    from contextlib import ExitStack
    from pathlib import Path
    from unittest.mock import patch
    from uuid import uuid4

    from sqlalchemy import create_engine, text
    from sqlalchemy.schema import CreateTable

    from codemie.core.models import UserEntity
    from codemie.core.workflow_models import WorkflowExecution, WorkflowExecutionState
    from codemie.core.workflow_models.workflow_config import WorkflowConfig
    from codemie.rest_api.security.user import User

    if repetitions < 1 or read_repetitions < 1 or steps < 1:
        raise ValueError("Repetitions and steps must be positive")
    url = validate_disposable_url(raw_url)
    admin = create_engine(url, hide_parameters=True)
    engine = None
    schema = "measurement_" + uuid4().hex
    created = False
    try:
        with admin.begin() as connection:
            marker = connection.execute(
                text("SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname = current_database()")
            ).scalar_one()
            if marker != "codemie-checkpoint-tests-disposable":
                raise ValueError("Database lacks the disposable test marker")
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        created = True
        engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"}, hide_parameters=True)
        WorkflowExecution.__table__.create(engine, checkfirst=True)
        WorkflowExecutionState.__table__.create(engine, checkfirst=True)
        with engine.begin() as connection:
            WorkflowConfig.__table__.c.mode.type.create(connection, checkfirst=True)
            connection.execute(CreateTable(WorkflowConfig.__table__))
        user = User(id="measurement", name="Measurement", username="measurement", project_names=["demo"])
        random_bytes = random.Random(seed)
        payloads = {
            "small": base64.b64encode(random_bytes.randbytes(768)).decode("ascii"),
            "large": base64.b64encode(random_bytes.randbytes(825_000)).decode("ascii"),
        }
        samples, reads, execution_ids = [], [], {}
        with ExitStack() as stack:
            stack.enter_context(patch.object(WorkflowExecution, "get_engine", return_value=engine))
            stack.enter_context(patch.object(WorkflowExecutionState, "get_engine", return_value=engine))
            stack.enter_context(patch.object(WorkflowConfig, "get_engine", return_value=engine))
            for workload in payloads:
                for enabled in (False, True):
                    workflow_id = f"task6-{workload}-{'on' if enabled else 'off'}"
                    WorkflowConfig(
                        id=workflow_id,
                        name=f"task6-{workload}",
                        description="isolated synthetic measurement",
                        project="demo",
                        yaml_config="enable_summarization_node: false\nstates: []\n",
                        created_by=UserEntity(user_id=user.id, name=user.name, username=user.username),
                    ).save()
            for workload, payload in payloads.items():
                for run in range(1, repetitions + 1):
                    for enabled in (False, True):
                        workflow_id = f"task6-{workload}-{'on' if enabled else 'off'}"
                        observed, execution_id = measure_workflow_run(
                            engine, workflow_id, enabled, payload, steps=steps
                        )
                        observed.update(workload=workload, run=run, payload_bytes=len(payload.encode("utf-8")))
                        samples.append(observed)
                        execution_ids[(workload, enabled)] = execution_id
            for workload in payloads:
                for enabled in (False, True):
                    workflow_id = f"task6-{workload}-{'on' if enabled else 'off'}"
                    read = measure_endpoint_reads(
                        engine, workflow_id, execution_ids[(workload, enabled)], user, repetitions=read_repetitions
                    )
                    reads.append({"workload": workload, "enabled": enabled, **read})
            environment = _system_info(engine)
        report = render_report(
            environment=environment,
            samples=samples,
            reads=reads,
            seed=seed,
            steps=steps,
            repetitions=repetitions,
            read_repetitions=read_repetitions,
        )
        Path(output).write_text(report, encoding="utf-8")
    finally:
        if engine is not None:
            engine.dispose()
        if created:
            with admin.begin() as connection:
                connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


def main() -> None:
    import argparse
    import os

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, help="Local Markdown output path")
    parser.add_argument("--repetitions", type=int, default=3)
    parser.add_argument("--read-repetitions", type=int, default=5)
    parser.add_argument("--steps", type=int, default=5)
    parser.add_argument("--seed", type=int, default=16756)
    arguments = parser.parse_args()
    run_measurements(
        os.environ.get("TEST_LOCAL_PG_URL"),
        output=arguments.output,
        repetitions=arguments.repetitions,
        read_repetitions=arguments.read_repetitions,
        steps=arguments.steps,
        seed=arguments.seed,
    )


if __name__ == "__main__":
    main()
