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

import importlib.util
from pathlib import Path

import pytest

from codemie.core.models import UserEntity
from codemie.core.workflow_models import WorkflowExecution, WorkflowExecutionState
from codemie.core.workflow_models.workflow_config import WorkflowConfig
from codemie.rest_api.security.user import User
from sqlalchemy.schema import CreateTable
from tests.codemie.workflows.test_checkpoint_postgres_concurrency import pg_engine  # noqa: F401


SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "measure_workflow_checkpoints.py"


def measurement_module():
    assert SCRIPT.is_file(), "repeatable checkpoint measurement instrumentation is missing"
    spec = importlib.util.spec_from_file_location("checkpoint_measurement", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_measurement_reports_all_fields_and_na_without_checkpoint():
    report = measurement_module().summarize_run(
        workflow_id="small-off",
        enabled=False,
        steps=2,
        state_bytes=[500, 1000],
        checkpoint_bytes=[],
        put_durations_ms=[],
        statement_counts={"total": 12, "state_inserts": 2, "state_updates": 2},
        runtime_ms=10.0,
        retained_bytes=None,
    )
    assert report["workflow_id"] == "small-off"
    assert report["enabled"] is False
    assert report["steps"] == 2
    assert report["state_bytes"] == [500, 1000]
    assert report["max_state_bytes"] == 1000
    assert report["checkpoint_final_bytes"] is None
    assert report["checkpoint_max_bytes"] is None
    assert report["checkpoint_first_bytes"] is None
    assert report["checkpoint_growth_bytes"] is None
    assert report["put_mean_ms"] is None
    assert report["put_max_ms"] is None
    assert report["put_count"] == 0
    assert report["db_statements_total"] == 12
    assert report["db_statements_per_step"] == 6
    assert report["state_inserts"] == report["state_updates"] == 2
    assert report["runtime_ms"] == 10.0
    assert report["retained_checkpoint_bytes"] is None


def test_measurement_summarizes_observed_values():
    report = measurement_module().summarize_run(
        workflow_id="large-on",
        enabled=True,
        steps=2,
        state_bytes=[1024, 2_000_000],
        checkpoint_bytes=[300, 500, 400],
        put_durations_ms=[1.0, 2.0, 3.0],
        statement_counts={"total": 18, "state_inserts": 2, "state_updates": 2},
        runtime_ms=50.0,
        retained_bytes=380,
    )
    assert report["checkpoint_final_bytes"] == 400
    assert report["checkpoint_max_bytes"] == 500
    assert report["checkpoint_first_bytes"] == 300
    assert report["checkpoint_growth_bytes"] == 100
    assert report["put_mean_ms"] == 2.0
    assert report["put_max_ms"] == 3.0
    assert report["put_count"] == 3
    assert report["db_statements_per_step"] == 9
    assert report["retained_checkpoint_bytes"] == 380


def test_measurement_report_includes_actual_payload_size_and_na():
    module = measurement_module()
    sample = module.summarize_run(
        workflow_id="small-off",
        enabled=False,
        steps=1,
        state_bytes=[1024],
        checkpoint_bytes=[],
        put_durations_ms=[],
        statement_counts={"total": 6, "state_inserts": 1, "state_updates": 1},
        runtime_ms=10.0,
        retained_bytes=None,
    )
    sample.update(workload="small", run=1, payload_bytes=768, db_step_statements={"step_1": 5})
    sample.update(db_overhead_statements=1, checkpoint_logical_jsonb_bytes=None)
    report = module.render_report(
        environment={"host": "test"},
        samples=[sample],
        reads=[],
        seed=1,
        steps=1,
        repetitions=1,
        read_repetitions=1,
    )
    assert "Payload bytes" in report
    assert "| 768 |" in report
    assert "N/A / N/A" in report
    assert "does not invoke WorkflowExecutor.create_executor" in report


@pytest.mark.parametrize("enabled", [False, True])
def test_measurement_uses_real_graph_and_step_writes(request, monkeypatch, enabled):
    engine = request.getfixturevalue("pg_engine")
    module = measurement_module()
    run = getattr(module, "measure_workflow_run", None)
    assert callable(run), "real workflow measurement path is missing"
    WorkflowExecutionState.__table__.create(engine, checkfirst=True)
    monkeypatch.setattr(WorkflowExecutionState, "get_engine", classmethod(lambda cls: engine))
    result, execution_id = run(engine, "measurement-test", enabled, "x" * 4096, steps=2)
    assert execution_id
    assert len(result["state_bytes"]) == 2
    assert result["state_inserts"] == result["state_updates"] == 2
    assert result["db_statements_total"] >= 4
    assert result["db_statements_per_step"] == result["db_statements_total"] / 2
    assert set(result["db_step_statements"]) == {"step_1", "step_2"}
    assert all(value >= 2 for value in result["db_step_statements"].values())
    assert (
        sum(result["db_step_statements"].values()) + result["db_overhead_statements"] == result["db_statements_total"]
    )
    assert result["runtime_ms"] > 0
    if enabled:
        assert result["put_count"] > 0
        assert result["checkpoint_final_bytes"] > 0
        assert result["checkpoint_max_bytes"] >= result["checkpoint_final_bytes"]
        assert result["put_mean_ms"] > 0
        assert result["retained_checkpoint_bytes"] > 0
    else:
        assert result["put_count"] == 0
        assert result["checkpoint_final_bytes"] is None
        assert result["put_mean_ms"] is None
        assert result["retained_checkpoint_bytes"] is None


def test_measurement_captures_real_list_and_detail_reads(request, monkeypatch):
    engine = request.getfixturevalue("pg_engine")
    module = measurement_module()
    measure = getattr(module, "measure_endpoint_reads", None)
    assert callable(measure), "real list/detail measurement path is missing"
    with engine.begin() as connection:
        WorkflowConfig.__table__.c.mode.type.create(connection, checkfirst=True)
        connection.execute(CreateTable(WorkflowConfig.__table__))
    monkeypatch.setattr(WorkflowConfig, "get_engine", classmethod(lambda cls: engine))
    user = User(id="tester", project_names=["demo"])
    WorkflowConfig(
        id="workflow",
        name="Test",
        description="Test",
        project="demo",
        yaml_config="enable_summarization_node: false\nstates: []\n",
        created_by=UserEntity(user_id="tester", name="Tester", username="tester"),
    ).save()
    WorkflowExecution(
        workflow_id="workflow",
        execution_id="execution",
        project="demo",
        created_by=UserEntity(user_id="tester", name="Tester", username="tester"),
    ).save()
    result = measure(engine, "workflow", "execution", user, repetitions=2)
    for name in ("list", "detail"):
        assert result[name]["http_bytes"] > 0
        assert result[name]["http_mean_ms"] > 0
        assert result[name]["db_execute_mean_ms"] > 0
        assert result[name]["db_row_json_bytes"] > 0
        assert result[name]["db_select_copy_binary_bytes"] > 0
        assert result[name]["db_statement_count"] >= 1


@pytest.mark.parametrize(
    "url",
    [
        None,
        "",
        "postgresql://remote.invalid/codemie_checkpoint_disposable",
        "postgresql://127.0.0.1/production",
        "postgresql://127.0.0.1/codemie_checkpoint_disposable?host=remote",
    ],
)
def test_measurement_rejects_unsafe_database_before_connecting(url):
    with pytest.raises(ValueError, match="disposable"):
        measurement_module().validate_disposable_url(url)
