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

"""Checkpoint data must stay out of the existing list and detail contracts."""

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.schema import CreateTable

from codemie.core.models import UserEntity
from codemie.core.workflow_models import WorkflowExecution, WorkflowExecutionCheckpoint, WorkflowExecutionResponse
from codemie.core.workflow_models.workflow_config import WorkflowConfig
from codemie.rest_api.routers.workflow_executions import router
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from tests.codemie.workflows.test_checkpoint_postgres_concurrency import pg_engine  # noqa: F401


PAYLOAD = "checkpoint-payload-must-not-leak"
METADATA = "checkpoint-metadata-must-not-leak"


def execution():
    return WorkflowExecution(
        workflow_id="workflow",
        execution_id="execution",
        project="demo",
        created_by=UserEntity(user_id="tester", name="Tester", username="tester"),
        checkpoints=[WorkflowExecutionCheckpoint(timestamp="1", data=PAYLOAD, metadata=METADATA)],
    )


def test_response_model_excludes_checkpoint_payload():
    response = WorkflowExecutionResponse(**execution().model_dump()).model_dump()
    assert "checkpoints" not in response
    assert PAYLOAD not in str(response)
    assert METADATA not in str(response)


def test_list_and_detail_exclude_checkpoint_payload(request, monkeypatch):
    engine = request.getfixturevalue("pg_engine")
    with engine.begin() as connection:
        WorkflowConfig.__table__.c.mode.type.create(connection, checkfirst=True)
        connection.execute(CreateTable(WorkflowConfig.__table__))
    monkeypatch.setattr(WorkflowConfig, "get_engine", classmethod(lambda cls: engine))
    workflow = WorkflowConfig(
        id="workflow",
        name="Test",
        description="Test",
        project="demo",
        yaml_config="enable_summarization_node: false\nstates: []\n",
        created_by=UserEntity(user_id="tester", name="Tester", username="tester"),
    )
    workflow.save()
    execution().save()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[authenticate] = lambda: User(id="tester", project_names=["demo"])
    client = TestClient(app)
    list_response = client.get("/v1/workflows/workflow/executions")
    detail_response = client.get("/v1/workflows/workflow/executions/execution")
    assert list_response.status_code == detail_response.status_code == 200
    entries = list_response.json()["data"]
    assert len(entries) == 1
    assert list_response.json()["pagination"] == {"page": 0, "per_page": 10, "total": 1, "pages": 1}
    detail = detail_response.json()
    assert set(entries[0]) == set(detail) == set(WorkflowExecutionResponse.model_fields)
    assert entries[0]["workflow_id"] == detail["workflow_id"] == "workflow"
    assert entries[0]["execution_id"] == detail["execution_id"] == "execution"
    for result in (list_response, detail_response):
        assert PAYLOAD not in result.text
        assert METADATA not in result.text
        assert "checkpoints" not in result.text
        assert "workflow_definition_update_date" not in result.text
