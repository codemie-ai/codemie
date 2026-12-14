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

import json
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError
import yaml
from fastapi import status
from fastapi.testclient import TestClient
from httpx import AsyncClient, ASGITransport
from sqlalchemy.exc import SQLAlchemyError

from codemie_tools.base.file_object import FileObject

from codemie.core.constants import DEMO_PROJECT
from codemie.core.exceptions import ExtendedHTTPException, ModelNotSelectableError
from codemie.core.models import AssistantChatRequest
from codemie.core.workflow_models import (
    WorkflowConfig,
    WorkflowConfigTemplate,
    CreateWorkflowRequest,
    UpdateWorkflowRequest,
    WorkflowEvaluationRequest,
    WorkflowMode,
)
from codemie.core.workflow_models.workflow_models import WorkflowAssistant

from codemie.configs import config
from codemie.configs.llm_config import LLMModel
from codemie.rest_api.main import app
from codemie.rest_api.models.workflow_generator import WorkflowRefineResponse
from codemie.rest_api.security.user import User
from codemie.service.workflow_service import WorkflowService
import codemie.rest_api.routers.workflow as workflow_router
from codemie.service.file_service.mermaid_service import (
    MermaidDiagramGenerationError,
    MermaidNotConfiguredError,
    MermaidServiceUnavailableError,
)
from codemie.workflows.validation.line_lookup import ValidationSourceContext
from codemie.service.workflow import save_validation
from codemie.workflows.workflow import WorkflowExecutor
from codemie.service.workflow.save_validation import SaveValidationResult
from codemie.workflows.validation.contract_issues import ContractIssues

CREATE_DIAGRAM_PATH = "/v1/workflows/diagram"
_VALID_SAVE = SaveValidationResult([], None, 0)
_COMPILED = (MagicMock(), MagicMock())  # (graph, contract report) as WorkflowExecutor.validate_workflow_with_report

client = TestClient(app)

test_yaml_config = """
assistants:
  - id: business_analyst
    assistant_id: 196ede41-e7f0-4658-ae99-1dc0d83c8347
    model: 'gpt-4o-2024-11-20'
  - id: onboarder
    assistant_id: d09ec675-16db-4aba-901d-1fff17d84692
    model: 'gpt-4o-2024-11-20'  # Specify the model type
  - id: developer
    assistant_id: d98bd4b7-e8b9-4bb9-92d8-9fbc19b250b0
    model: 'gpt-4o-2024-11-20'  # Specify the model type
states:
  - id: business_analyst
    assistant_id: business_analyst
    task: |
      You must create Jira story for detailed user input for PROJ project. Put everything to description.
    output_schema: |
      {
        "success": "Boolean true | false",
        "title": "Ticket title",
        "description": "Ticket description, should be String of all description details"
      }
    next:
      condition:
        expression: "success == True"
        then: end
        otherwise: business_analyst
"""

placeholder_yaml_config = test_yaml_config.replace(
    "You must create Jira story for detailed user input for PROJ project. Put everything to description.",
    "Keep literal ${input:assistant_id} text.",
)

workflow_config_data = WorkflowConfig(
    id="workflow_123",
    name="Test Workflow",
    description="A test workflow",
    yaml_config=test_yaml_config,
    project="demo",
    shared=True,
    assistants=[],
    states=[],
)

user = User(id="123", username="123", name="123")


@pytest.fixture
def request_header():
    return {"user-id": user.id, "username": user.username, "name": user.name}


@pytest.fixture
def projects():
    return ["demo"]


@pytest.fixture
def workflow_config():
    return workflow_config_data


@pytest.fixture
def create_workflow_request():
    return CreateWorkflowRequest(
        name="Test Workflow",
        description="A new test workflow",
        project="demo",
        icon_url="test",
        yaml_config=test_yaml_config,
        assistants=[],
        states=[],
        mode=WorkflowMode.SEQUENTIAL,
    )


@pytest.fixture
def create_autonomous_workflow_request():
    return CreateWorkflowRequest(
        name="Test Workflow",
        description="A new test workflow",
        project="demo",
        icon_url="test",
        yaml_config=test_yaml_config,
        assistants=[],
        states=[],
        mode=WorkflowMode.AUTONOMOUS,
        supervisor_prompt="test",
    )


@pytest.fixture
def update_workflow_request():
    return UpdateWorkflowRequest(
        name="Updated Workflow",
        description="An updated test workflow",
        project="demo",
        icon_url="test",
        yaml_config=test_yaml_config,
        mode=WorkflowMode.SEQUENTIAL,
    )


@pytest.fixture
def assistant_chat_request():
    return AssistantChatRequest(
        text="Test Text",
        conversation_id="conv_123",
        stream=True,
        llm_model="Test Model",
    )


@pytest.fixture
def workflow_evaluation_request():
    return WorkflowEvaluationRequest(
        dataset_id="ds-1",
        experiment_name="exp-1",
        max_concurrency=2,
    )


@pytest.fixture
def mock_threaded_generator():
    with patch("core.thread.ThreadedGenerator") as mock:
        yield mock


@pytest.fixture
def mock_serve_data():
    with patch("rest_api.routers.workflow.serve_data") as mock:
        yield mock


@pytest.fixture(autouse=True)
def override_auth():
    """Override authentication to return the global user instance."""
    from codemie.rest_api.security.authentication import authenticate
    from codemie.core.models import Application

    # Mock Application with no model whitelist configured (backward compat)
    mock_app = MagicMock()
    mock_app.allowed_models = None
    mock_app.default_model = None

    app.dependency_overrides[authenticate] = lambda: user
    with patch.object(Application, "get_by_id", return_value=mock_app):
        yield
    app.dependency_overrides = {}


@pytest.mark.asyncio
@patch("codemie.service.workflow_config.workflow_config_index_service.WorkflowConfigIndexService.run")
async def test_list_workflows(mock_index_workflows, projects, request_header):
    mock_index_workflows.return_value = {
        "data": [workflow_config_data],
        "pagination": {"page": 1, "pages": 1, "total": 1, "per_page": 20},
    }

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.get(
            "/v1/workflows", params={"filter_by_user": True, "page": 2, "per_page": 20}, headers=request_header
        )

    assert response.status_code == status.HTTP_200_OK
    assert len(response.json()['data']) == 1
    assert response.json()['data'][0] == workflow_config_data.model_dump()
    assert response.json()['pagination'] == {"page": 1, "pages": 1, "total": 1, "per_page": 20}

    mock_index_workflows.assert_called_once_with(
        user=user, filter_by_user=True, page=2, per_page=20, filters=None, minimal_response=True, scope=None
    )

    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.get("/v1/workflows", headers=request_header)
    assert response.status_code == status.HTTP_200_OK


@pytest.mark.asyncio
@patch("codemie.service.workflow_config.workflow_config_index_service.WorkflowConfigIndexService.run")
async def test_list_workflows_with_id_filter(mock_index_workflows, projects, request_header):
    workflow_ids = ["workflow-1", "deleted-workflow"]
    mock_index_workflows.return_value = {
        "data": [workflow_config_data],
        "pagination": {"page": 0, "pages": 1, "total": 1, "per_page": 2},
    }

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.get(
            "/v1/workflows",
            params={
                "page": 0,
                "per_page": 2,
                "filters": json.dumps({"id": workflow_ids}),
                "minimal_response": True,
            },
            headers=request_header,
        )

    assert response.status_code == status.HTTP_200_OK
    assert len(response.json()["data"]) == 1
    mock_index_workflows.assert_called_once_with(
        user=user,
        filter_by_user=False,
        page=0,
        per_page=2,
        filters={"id": workflow_ids},
        minimal_response=True,
        scope=None,
    )


@pytest.mark.asyncio
@patch("codemie.service.workflow_config.workflow_config_index_service.WorkflowConfigIndexService.run")
async def test_list_workflows_normalises_mcp_config_ids_filter(mock_index_workflows, request_header):
    mock_index_workflows.return_value = {"data": [], "pagination": {"page": 0, "pages": 0, "total": 0, "per_page": 10}}

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.get(
            "/v1/workflows",
            params={"filters": json.dumps({"mcp_config_ids": " cfg-1 "})},
            headers=request_header,
        )

    assert response.status_code == status.HTTP_200_OK
    assert mock_index_workflows.call_args.kwargs["filters"] == {"mcp_config_ids": ["cfg-1"]}


@pytest.mark.asyncio
@patch("codemie.service.workflow_config.workflow_config_index_service.WorkflowConfigIndexService.run")
@pytest.mark.parametrize("bad_value", [5, {"a": 1}, [1, 2], [f"cfg-{i}" for i in range(401)]])
async def test_list_workflows_rejects_malformed_mcp_config_ids_with_400(
    mock_index_workflows, request_header, bad_value
):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.get(
            "/v1/workflows",
            params={"filters": json.dumps({"mcp_config_ids": bad_value})},
            headers=request_header,
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    mock_index_workflows.assert_not_called()


@pytest.mark.asyncio
async def test_get_workflow_by_id(workflow_config, request_header):
    with (
        patch(
            "codemie.service.workflow_service.WorkflowService.get_workflow",
            return_value=workflow_config,
        ) as mock_get_workflow,
        patch("codemie.core.ability.Ability.can", return_value=True),
        patch(
            "codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments",
            return_value=[],
        ),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.get(f"/v1/workflows/id/{workflow_config.id}", headers=request_header)
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == workflow_config.model_dump()
        mock_get_workflow.assert_called_once_with(workflow_config.id, user)


@pytest.mark.asyncio
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
async def test_get_workflow_by_id_no_config(mock_get_workflow, workflow_config, request_header):
    mock_get_workflow.side_effect = Exception("Workflow not found")

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.get(f"/v1/workflows/id/{workflow_config.id}", headers=request_header)

    assert response.status_code == status.HTTP_404_NOT_FOUND
    response_json = response.json()
    assert response_json["error"]["message"] == "Workflow not found"
    assert workflow_config.id in response_json["error"]["details"]
    assert "Please ensure the specified ID is correct" in response_json["error"]["help"]
    mock_get_workflow.assert_called_once_with(workflow_config.id, user)


@pytest.mark.asyncio
async def test_get_workflow_by_id_access_denied(workflow_config, request_header):
    with (
        patch(
            "codemie.service.workflow_service.WorkflowService.get_workflow",
            return_value=workflow_config,
        ) as mock_get_workflow,
        patch("codemie.core.ability.Ability.can", return_value=False),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.get(f"/v1/workflows/id/{workflow_config.id}", headers=request_header)
        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        mock_get_workflow.assert_called_once_with(workflow_config.id, user)


@pytest.mark.asyncio
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
@pytest.mark.parametrize("linker_enabled", [False, True])
async def test_create_workflow(mock_get_guardrail_assignments, create_workflow_request, request_header, linker_enabled):
    with (
        patch.object(config, "WORKFLOW_CONTRACT_LINKING_ENABLED", linker_enabled),
        patch(
            "codemie.service.workflow_service.WorkflowService.create_workflow",
            return_value=workflow_config_data,
        ),
        patch(
            "codemie.service.workflow_service.WorkflowService.save_workflow_schema",
        ),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch(
            "codemie.workflows.workflow.WorkflowExecutor.validate_workflow_with_report", return_value=_COMPILED
        ) as workflow_executor,
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        mock_get_guardrail_assignments.return_value = None

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post("/v1/workflows", json=create_workflow_request.model_dump(), headers=request_header)
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["message"] == "Workflow created successfully"
        assert response.json()["data"] == workflow_config_data.model_dump()

        # create_workflow parses yaml_config into assistants/states, normalizes model ids,
        # and rewrites yaml_config from the parsed objects before validating - mirror that here.
        expected_config = WorkflowConfig(**create_workflow_request.model_dump())
        expected_config.parse_execution_config()
        save_validation.normalize_workflow_model_ids(expected_config, user)
        save_validation.rewrite_yaml_config_from_objects(expected_config)
        workflow_executor.assert_called_once()
        assert workflow_executor.call_args.args == (expected_config, user, "string", linker_enabled)
        assert isinstance(workflow_executor.call_args.kwargs["source_context"], ValidationSourceContext)
        assert workflow_executor.call_args.args[0].yaml_config == create_workflow_request.yaml_config


@pytest.mark.asyncio
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
async def test_create_workflow_conversation_starters_round_trip(mock_get_guardrail_assignments, request_header):
    mock_get_guardrail_assignments.return_value = None
    request = CreateWorkflowRequest(
        name="Test Workflow",
        description="A new test workflow",
        project="demo",
        icon_url="test",
        yaml_config=test_yaml_config,
        conversation_starters=["  Summarize the report ", "Draft an email"],
    )
    with (
        patch("codemie.service.workflow_service.WorkflowService.create_workflow", side_effect=lambda cfg, usr: cfg),
        patch("codemie.service.workflow_service.WorkflowService.save_workflow_schema"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_with_report", return_value=_COMPILED),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post("/v1/workflows", json=request.model_dump(), headers=request_header)

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["data"]["conversation_starters"] == ["Summarize the report", "Draft an email"]


def test_create_request_conversation_starters_default_and_none():
    base = {"name": "n", "description": "d", "project": "p"}
    assert CreateWorkflowRequest(**base).conversation_starters == []
    assert CreateWorkflowRequest(**base, conversation_starters=None).conversation_starters == []


def test_update_request_conversation_starters_none_preserved_and_trimmed():
    base = {"name": "n", "description": "d", "project": "p"}
    assert UpdateWorkflowRequest(**base).conversation_starters is None
    assert UpdateWorkflowRequest(**base, conversation_starters=[]).conversation_starters == []
    assert UpdateWorkflowRequest(**base, conversation_starters=[" a ", "b"]).conversation_starters == ["a", "b"]


_INVALID_STARTERS = [
    pytest.param(["a", "b", "c", "d", "e"], "At most 4 conversation starters are allowed, got 5", id="too-many"),
    pytest.param(["a", ""], "Conversation starter 2 is empty", id="empty"),
    pytest.param(["   "], "Conversation starter 1 is empty", id="whitespace-only"),
    pytest.param(["x" * 201], "Conversation starter 1 is 201 characters long, the limit is 200", id="too-long"),
]


@pytest.mark.parametrize("request_model", [CreateWorkflowRequest, UpdateWorkflowRequest])
@pytest.mark.parametrize(("starters", "message"), _INVALID_STARTERS)
def test_request_rejects_invalid_conversation_starters(request_model, starters, message):
    with pytest.raises(ValidationError) as exc_info:
        request_model(name="n", description="d", project="p", conversation_starters=starters)
    assert message in str(exc_info.value)


@pytest.mark.parametrize("request_model", [CreateWorkflowRequest, UpdateWorkflowRequest])
def test_request_accepts_conversation_starters_at_the_limits(request_model):
    starters = ["a", "b", "c", "  " + "x" * 200 + "  "]
    stored = request_model(name="n", description="d", project="p", conversation_starters=starters)
    assert stored.conversation_starters == ["a", "b", "c", "x" * 200]


@pytest.mark.asyncio
@pytest.mark.parametrize(("starters", "message"), _INVALID_STARTERS)
async def test_update_workflow_rejects_invalid_starters_without_saving(
    starters, message, workflow_config, update_workflow_request, request_header
):
    body = update_workflow_request.model_dump() | {"conversation_starters": starters}
    with (
        patch("codemie.service.workflow_service.WorkflowService.get_workflow") as mock_get_wf,
        patch("codemie.service.workflow_service.WorkflowService.update_workflow") as mock_update,
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.put(f"/v1/workflows/{workflow_config.id}", json=body, headers=request_header)

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert message in response.text
    mock_get_wf.assert_not_called()
    mock_update.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(("starters", "message"), _INVALID_STARTERS)
async def test_create_workflow_rejects_invalid_starters_without_saving(
    starters, message, create_workflow_request, request_header
):
    body = create_workflow_request.model_dump() | {"conversation_starters": starters}
    with patch("codemie.service.workflow_service.WorkflowService.create_workflow") as mock_create:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post("/v1/workflows", json=body, headers=request_header)

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert message in response.text
    mock_create.assert_not_called()


yaml_config_with_foreign_keys = """
type: generic
recursion_limit: 77
max_concurrency: 3
verbose: false
max_iteration_key_output_limit: 123
max_nesting_level: 2
pool_config:
  enabled: true
  min_size: 3
  max_size: 9
  refill_interval_seconds: 45
retry_policy:
  max_attempts: 4
  initial_interval: 1.5
enable_summarization_node: false
assistants:
  - id: dev
    assistant_id: d98bd4b7-e8b9-4bb9-92d8-9fbc19b250b0
    model: 'gpt-4o'
tools:
  - id: tool_1
    tool: some_tool
states:
  - id: dev
    assistant_id: dev
    task: do it
    next:
      state_id: end
orphaned_states:
  - tool_1
meta_states:
  dev:
    x: 10
    y: 20
"""


orphaned_meta_yaml_config = """
assistants:
  - id: business_analyst
    assistant_id: 196ede41-e7f0-4658-ae99-1dc0d83c8347
    model: 'gpt-4o-2024-11-20'
tools:
  - id: tool_1
    tool: some_tool
states:
  - id: business_analyst
    assistant_id: business_analyst
    task: do it
    next:
      state_id: end
orphaned_states:
  - tool_1
meta_states:
  business_analyst:
    x: 100
    y: 200
"""


def _rewrite_from_yaml(yaml_text):
    config = WorkflowConfig(id="wf", name="wf", description="d", project="demo", yaml_config=yaml_text)
    config.parse_execution_config()
    return config


minimal_yaml_config = """# harness payload
assistants:
  - id: dev
    model: gpt-4o
    system_prompt: |
      You are a developer.
      Keep this multiline text.
tools: []
custom_nodes: []
states:
  - id: dev
    assistant_id: dev
    next:
      state_id: end
    resolve_dynamic_values_in_prompt: false
"""


def test_rewrite_yaml_config_stores_foreign_keys_byte_for_byte():
    config = _rewrite_from_yaml(yaml_config_with_foreign_keys)

    save_validation.rewrite_yaml_config_from_objects(config)

    assert config.yaml_config == yaml_config_with_foreign_keys


def test_rewrite_yaml_config_stores_minimal_yaml_byte_for_byte_without_defaults():
    config = _rewrite_from_yaml(minimal_yaml_config)

    save_validation.rewrite_yaml_config_from_objects(config)

    assert config.yaml_config == minimal_yaml_config
    loaded = yaml.safe_load(config.yaml_config)
    assert "enable_summarization_node" not in loaded
    assert "limit_tool_output_tokens" not in loaded
    assert "retry_policy" not in loaded


def test_rewrite_yaml_config_changes_only_normalized_model_ids():
    config = _rewrite_from_yaml(yaml_config_with_foreign_keys)
    config.assistants[0].model = "gpt-4o-2024-11-20"

    save_validation.rewrite_yaml_config_from_objects(config)

    expected = yaml.safe_load(yaml_config_with_foreign_keys)
    expected["assistants"][0]["model"] = "gpt-4o-2024-11-20"
    assert yaml.safe_load(config.yaml_config) == expected


@pytest.mark.parametrize("raw_yaml", [None, "", "- a"])
def test_rewrite_yaml_config_tolerates_missing_or_non_mapping_yaml(raw_yaml):
    config = WorkflowConfig(id="wf", name="wf", description="d", project="demo", yaml_config=raw_yaml)

    save_validation.rewrite_yaml_config_from_objects(config)

    assert config.yaml_config == raw_yaml


@pytest.mark.asyncio
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
async def test_create_workflow_accepts_placeholder_like_text(
    mock_get_guardrail_assignments, create_workflow_request, request_header
):
    request = create_workflow_request.model_copy(
        update={
            "description": "Keep literal ${input:assistant_id} text.",
            "yaml_config": placeholder_yaml_config,
        }
    )
    with (
        patch(
            "codemie.service.workflow_service.WorkflowService.create_workflow",
            return_value=workflow_config_data,
        ) as create_workflow,
        patch("codemie.service.workflow_service.WorkflowService.save_workflow_schema"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch("codemie.workflows.workflow.validate_workflow_config_resources_availability"),
        patch(
            "codemie.workflows.workflow.WorkflowExecutor.create_executor",
            return_value=MagicMock(_init_workflow=MagicMock(return_value=None)),
        ),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        mock_get_guardrail_assignments.return_value = None

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post("/v1/workflows", json=request.model_dump(), headers=request_header)

    assert response.status_code == status.HTTP_200_OK
    assert create_workflow.call_args.args[0].description == "Keep literal ${input:assistant_id} text."
    assert "${input:assistant_id}" in create_workflow.call_args.args[0].yaml_config


@pytest.mark.asyncio
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
async def test_create_workflow_persists_orphaned_and_meta_states(
    mock_get_guardrail_assignments, create_workflow_request, request_header
):
    request = create_workflow_request.model_copy(update={"yaml_config": orphaned_meta_yaml_config})
    with (
        patch(
            "codemie.service.workflow_service.WorkflowService.create_workflow",
            return_value=workflow_config_data,
        ) as create_workflow,
        patch("codemie.service.workflow_service.WorkflowService.save_workflow_schema"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch("codemie.workflows.workflow.validate_workflow_config_resources_availability"),
        patch(
            "codemie.workflows.workflow.WorkflowExecutor.create_executor",
            return_value=MagicMock(_init_workflow=MagicMock(return_value=None)),
        ),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        mock_get_guardrail_assignments.return_value = None

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post("/v1/workflows", json=request.model_dump(), headers=request_header)

    assert response.status_code == status.HTTP_200_OK
    assert create_workflow.call_args.args[0].yaml_config == orphaned_meta_yaml_config
    saved = yaml.safe_load(create_workflow.call_args.args[0].yaml_config)
    assert saved["orphaned_states"] == ["tool_1"]
    assert saved["meta_states"] == {"business_analyst": {"x": 100, "y": 200}}
    assert [t["id"] for t in saved["tools"]] == ["tool_1"]


@pytest.mark.asyncio
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
async def test_create_workflow_persists_minimal_yaml_as_sent(
    mock_get_guardrail_assignments, create_workflow_request, request_header
):
    request = create_workflow_request.model_copy(update={"yaml_config": minimal_yaml_config})
    with (
        patch(
            "codemie.service.workflow_service.WorkflowService.create_workflow",
            return_value=workflow_config_data,
        ) as create_workflow,
        patch("codemie.service.workflow_service.WorkflowService.save_workflow_schema"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch("codemie.workflows.workflow.validate_workflow_config_resources_availability"),
        patch(
            "codemie.workflows.workflow.WorkflowExecutor.create_executor",
            return_value=MagicMock(_init_workflow=MagicMock(return_value=None)),
        ),
        patch("codemie.service.workflow.save_validation.llm_service.get_allowed_chat_models", return_value=[]),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        mock_get_guardrail_assignments.return_value = None

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post("/v1/workflows", json=request.model_dump(), headers=request_header)

    assert response.status_code == status.HTTP_200_OK
    persisted = create_workflow.call_args.args[0].yaml_config
    assert persisted == minimal_yaml_config
    assert "enable_summarization_node" not in yaml.safe_load(persisted)


@pytest.mark.asyncio
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
async def test_create_workflow_changes_only_normalized_model_in_persisted_yaml(
    mock_get_guardrail_assignments, create_workflow_request, request_header
):
    request = create_workflow_request.model_copy(update={"yaml_config": orphaned_meta_yaml_config})
    catalog = [LLMModel(base_name="gpt-4o-2024-11-20", deployment_name="gpt-4o-deployment-x", enabled=True)]
    with (
        patch(
            "codemie.service.workflow_service.WorkflowService.create_workflow",
            return_value=workflow_config_data,
        ) as create_workflow,
        patch("codemie.service.workflow_service.WorkflowService.save_workflow_schema"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch("codemie.workflows.workflow.validate_workflow_config_resources_availability"),
        patch(
            "codemie.workflows.workflow.WorkflowExecutor.create_executor",
            return_value=MagicMock(_init_workflow=MagicMock(return_value=None)),
        ),
        patch("codemie.service.workflow.save_validation.llm_service.get_allowed_chat_models", return_value=catalog),
        patch("codemie.service.workflow.save_validation._get_project_for_workflow", return_value=None),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        mock_get_guardrail_assignments.return_value = None

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post("/v1/workflows", json=request.model_dump(), headers=request_header)

    assert response.status_code == status.HTTP_200_OK
    expected = yaml.safe_load(orphaned_meta_yaml_config)
    expected["assistants"][0]["model"] = "gpt-4o-deployment-x"
    assert yaml.safe_load(create_workflow.call_args.args[0].yaml_config) == expected


@pytest.mark.asyncio
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
async def test_create_workflow_reports_consumer_slot_warnings(
    mock_get_guardrail_assignments, create_workflow_request, request_header
):
    # The first save of a new workflow falls under the same rule as an update: a slot left to the
    # consuming user must not block the save, and the author has to be told it depends on each
    # user's own setup.
    warning = {"assistant_ref": "assistant_1", "tool_name": "generic_confluence_tool", "credential_type": "Confluence"}
    with (
        patch(
            "codemie.service.workflow_service.WorkflowService.create_workflow",
            return_value=workflow_config_data,
        ),
        patch("codemie.service.workflow_service.WorkflowService.save_workflow_schema"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_with_report", return_value=_COMPILED),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
        patch(
            "codemie.service.workflow.save_validation.collect_consumer_slot_integration_warnings",
            return_value=[warning],
        ),
    ):
        mock_get_guardrail_assignments.return_value = None

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post("/v1/workflows", json=create_workflow_request.model_dump(), headers=request_header)

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["warnings"] == [warning]


@pytest.mark.asyncio
@pytest.mark.parametrize("script_collector", ["returns", "raises"])
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
async def test_create_workflow_script_step_warning_is_advisory(
    mock_get_guardrail_assignments, script_collector, create_workflow_request, request_header
):
    warning = {"kind": "tool_access_owner_integration", "step_id": "s1", "tool_name": "t", "integration_alias": "a"}
    collector_patch = (
        patch(
            "codemie.service.workflow.save_validation.collect_tool_access_owner_integration_warnings",
            return_value=[warning],
        )
        if script_collector == "returns"
        else patch(
            "codemie.service.workflow.save_validation.collect_tool_access_owner_integration_warnings",
            side_effect=RuntimeError("boom"),
        )
    )
    with (
        patch("codemie.service.workflow_service.WorkflowService.create_workflow", return_value=workflow_config_data),
        patch("codemie.service.workflow_service.WorkflowService.save_workflow_schema"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_with_report", return_value=_COMPILED),
        patch("codemie.service.workflow.save_validation._marketplace_service"),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
        patch("codemie.service.workflow.save_validation.contract_linking_enabled", return_value=True),
        patch("codemie.service.workflow.save_validation.collect_consumer_slot_integration_warnings", return_value=[]),
        collector_patch,
    ):
        mock_get_guardrail_assignments.return_value = None

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post("/v1/workflows", json=create_workflow_request.model_dump(), headers=request_header)

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["warnings"] == ([warning] if script_collector == "returns" else [])


@pytest.mark.asyncio
@patch("codemie.service.workflow.save_validation.llm_service.assert_model_selectable")
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
async def test_create_workflow_rejects_unselectable_model(
    mock_get_guardrail_assignments, mock_assert_selectable, create_workflow_request, request_header
):
    """A create request whose assistant references an unselectable model is rejected with 400."""
    mock_get_guardrail_assignments.return_value = None
    mock_assert_selectable.side_effect = ModelNotSelectableError("bad-model", "model is deprecated")

    request = create_workflow_request.model_copy(
        update={"yaml_config": test_yaml_config.replace("gpt-4o-2024-11-20", "bad-model")}
    )

    with (
        patch(
            "codemie.service.workflow_service.WorkflowService.create_workflow",
            return_value=workflow_config_data,
        ),
        patch("codemie.service.workflow_service.WorkflowService.save_workflow_schema"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_with_report", return_value=_COMPILED),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post("/v1/workflows", json=request.model_dump(), headers=request_header)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    response_json = response.json()
    assert response_json["error"]["message"] == "Model not selectable"
    assert "bad-model" in response_json["error"]["details"]


@pytest.mark.asyncio
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
async def test_create_workflow_with_selectable_model_succeeds(
    mock_get_guardrail_assignments, create_workflow_request, request_header
):
    """A create request whose assistant references a model that is not flagged unselectable still succeeds."""
    mock_get_guardrail_assignments.return_value = None

    request = create_workflow_request.model_copy(update={"assistants": [WorkflowAssistant(id="a1", model="gpt-4o")]})

    with (
        patch(
            "codemie.service.workflow_service.WorkflowService.create_workflow",
            return_value=workflow_config_data,
        ),
        patch("codemie.service.workflow_service.WorkflowService.save_workflow_schema"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_with_report", return_value=_COMPILED),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post("/v1/workflows", json=request.model_dump(), headers=request_header)

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["message"] == "Workflow created successfully"


@pytest.mark.asyncio
async def test_create_autonomous_workflow(create_autonomous_workflow_request, request_header):
    with (
        patch(
            "codemie.service.workflow_service.WorkflowService.create_workflow",
            return_value=workflow_config_data,
        ),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_with_report", return_value=_COMPILED),
        patch("codemie.service.workflow_service.WorkflowService.save_workflow_schema"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post(
                "/v1/workflows", json=create_autonomous_workflow_request.model_dump(), headers=request_header
            )
        assert response.status_code == status.HTTP_410_GONE


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can")
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
async def test_update_workflow(
    mock_get_guardrail_assignments, mock_get_wf, mock_ability, workflow_config, update_workflow_request, request_header
):
    mock_get_guardrail_assignments.return_value = None
    mock_get_wf.return_value = workflow_config
    mock_ability.return_value = True

    with (
        patch("codemie.service.workflow_service.WorkflowService.get_workflow", return_value=workflow_config),
        patch("codemie.service.workflow_service.WorkflowService.update_workflow", return_value=workflow_config_data),
        patch(
            "codemie.service.workflow.save_validation.validate",
            return_value=_VALID_SAVE,
        ) as mock_validate,
        patch("codemie.service.workflow_service.WorkflowService.save_workflow_schema"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.put(
                f"/v1/workflows/{workflow_config.id}",
                json=update_workflow_request.model_dump(),
                headers=request_header,
            )
        result = response.json().get("message", "")
        assert result
        assert result == "Workflow updated successfully"
        mock_validate.assert_called_once()
        assert response.json()["data"] == workflow_config_data.model_dump()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body_override", "expected"),
    [
        pytest.param({}, None, id="omitted-keeps-stored"),
        pytest.param({"conversation_starters": []}, [], id="empty-list-clears"),
    ],
)
@patch("codemie.core.ability.Ability.can", return_value=True)
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
async def test_update_workflow_passes_conversation_starters_semantics(
    _mock_assignments, _mock_ability, body_override, expected, workflow_config, update_workflow_request, request_header
):
    body = update_workflow_request.model_dump(exclude={"conversation_starters"}) | body_override

    with (
        patch("codemie.service.workflow_service.WorkflowService.get_workflow", return_value=workflow_config),
        patch(
            "codemie.service.workflow_service.WorkflowService.update_workflow", return_value=workflow_config_data
        ) as mock_update,
        patch("codemie.service.workflow.save_validation.validate", return_value=_VALID_SAVE),
        patch("codemie.service.workflow_service.WorkflowService.save_workflow_schema"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.put(f"/v1/workflows/{workflow_config.id}", json=body, headers=request_header)

    assert response.status_code == status.HTTP_200_OK
    updated_config = mock_update.call_args.args[1]
    assert updated_config.conversation_starters == expected


@pytest.mark.asyncio
@patch("codemie.service.workflow.save_validation.llm_service.assert_model_selectable")
@patch("codemie.core.ability.Ability.can")
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
async def test_update_workflow_rejects_unselectable_model(
    mock_get_wf, mock_ability, mock_assert_selectable, workflow_config, update_workflow_request, request_header
):
    """An update request whose yaml_config assistant references an unselectable model is rejected with 400,
    preserving the "Model not selectable" message and the offending base_name in `details` - the same
    contract create_workflow already provides (CR-009 fix: the guard's ExtendedHTTPException must be
    re-raised as-is instead of being re-wrapped by the generic `except Exception` handler, which would
    otherwise discard its message/details since ExtendedHTTPException never calls super().__init__()).
    """
    mock_get_wf.return_value = workflow_config
    mock_ability.return_value = True
    mock_assert_selectable.side_effect = ModelNotSelectableError("gpt-4o-2024-11-20", "model is deprecated")

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.put(
            f"/v1/workflows/{workflow_config.id}",
            json=update_workflow_request.model_dump(),
            headers=request_header,
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["error"]["message"] == "Model not selectable"
    assert "gpt-4o-2024-11-20" in response.json()["error"]["details"]


@pytest.mark.asyncio
@patch("codemie.service.workflow.save_validation.llm_service.assert_model_selectable")
@patch("codemie.core.ability.Ability.can")
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
async def test_validate_workflow_rejects_unselectable_model(
    mock_get_wf, mock_ability, mock_assert_selectable, workflow_config, update_workflow_request, request_header
):
    """The dry-run validate endpoint must reject an unselectable model the same way update_workflow does,
    so a workflow that passes validation is not then rejected on save."""
    mock_get_wf.return_value = workflow_config
    mock_ability.return_value = True
    mock_assert_selectable.side_effect = ModelNotSelectableError("gpt-4o-2024-11-20", "model is deprecated")

    with patch("codemie.rest_api.routers.workflow._run_pre_persist_update_validation") as mock_pre_persist:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post(
                f"/v1/workflows/{workflow_config.id}/validate",
                json=update_workflow_request.model_dump(),
                headers=request_header,
            )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["error"]["message"] == "Model not selectable"
    assert "gpt-4o-2024-11-20" in response.json()["error"]["details"]
    mock_pre_persist.assert_not_called()


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can")
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
async def test_update_workflow_with_selectable_model_succeeds(
    mock_get_guardrail_assignments, mock_get_wf, mock_ability, workflow_config, update_workflow_request, request_header
):
    """An update request whose yaml_config assistant model is not flagged unselectable still succeeds."""
    mock_get_guardrail_assignments.return_value = None
    mock_get_wf.return_value = workflow_config
    mock_ability.return_value = True

    with (
        patch("codemie.service.workflow_service.WorkflowService.get_workflow", return_value=workflow_config),
        patch("codemie.service.workflow_service.WorkflowService.update_workflow", return_value=workflow_config_data),
        patch("codemie.service.workflow.save_validation.validate", return_value=_VALID_SAVE),
        patch("codemie.service.workflow_service.WorkflowService.save_workflow_schema"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.put(
                f"/v1/workflows/{workflow_config.id}",
                json=update_workflow_request.model_dump(),
                headers=request_header,
            )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["message"] == "Workflow updated successfully"


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can", return_value=True)
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
async def test_update_workflow_accepts_placeholder_like_text(
    mock_get_guardrail_assignments, _mock_ability, workflow_config, update_workflow_request, request_header
):
    request = update_workflow_request.model_copy(
        update={
            "description": "Keep literal ${input:assistant_id} text.",
            "yaml_config": placeholder_yaml_config,
        }
    )
    with (
        patch("codemie.service.workflow_service.WorkflowService.get_workflow", return_value=workflow_config),
        patch(
            "codemie.service.workflow_service.WorkflowService.update_workflow",
            return_value=workflow_config_data,
        ) as update_workflow,
        patch("codemie.service.workflow_service.WorkflowService.save_workflow_schema"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch("codemie.workflows.workflow.validate_workflow_config_resources_availability"),
        patch(
            "codemie.workflows.workflow.WorkflowExecutor.create_executor",
            return_value=MagicMock(_init_workflow=MagicMock(return_value=None)),
        ),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        mock_get_guardrail_assignments.return_value = None

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.put(
                f"/v1/workflows/{workflow_config.id}",
                json=request.model_dump(),
                headers=request_header,
            )

    assert response.status_code == status.HTTP_200_OK
    assert update_workflow.call_args.args[1].description == "Keep literal ${input:assistant_id} text."
    assert "${input:assistant_id}" in update_workflow.call_args.args[1].yaml_config


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can", return_value=True)
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
async def test_update_workflow_persists_orphaned_and_meta_states(
    mock_get_guardrail_assignments, _mock_ability, workflow_config, update_workflow_request, request_header
):
    request = update_workflow_request.model_copy(update={"yaml_config": orphaned_meta_yaml_config})
    with (
        patch("codemie.service.workflow_service.WorkflowService.get_workflow", return_value=workflow_config),
        patch(
            "codemie.service.workflow_service.WorkflowService.update_workflow",
            return_value=workflow_config_data,
        ) as update_workflow,
        patch("codemie.service.workflow_service.WorkflowService.save_workflow_schema"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch("codemie.workflows.workflow.validate_workflow_config_resources_availability"),
        patch(
            "codemie.workflows.workflow.WorkflowExecutor.create_executor",
            return_value=MagicMock(_init_workflow=MagicMock(return_value=None)),
        ),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        mock_get_guardrail_assignments.return_value = None

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.put(
                f"/v1/workflows/{workflow_config.id}",
                json=request.model_dump(),
                headers=request_header,
            )

    assert response.status_code == status.HTTP_200_OK
    assert update_workflow.call_args.args[1].yaml_config == orphaned_meta_yaml_config
    saved = yaml.safe_load(update_workflow.call_args.args[1].yaml_config)
    assert saved["orphaned_states"] == ["tool_1"]
    assert saved["meta_states"] == {"business_analyst": {"x": 100, "y": 200}}
    assert [t["id"] for t in saved["tools"]] == ["tool_1"]


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can", return_value=True)
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
async def test_update_workflow_persists_minimal_yaml_as_sent(
    mock_get_guardrail_assignments, _mock_ability, workflow_config, update_workflow_request, request_header
):
    request = update_workflow_request.model_copy(update={"yaml_config": minimal_yaml_config})
    with (
        patch("codemie.service.workflow_service.WorkflowService.get_workflow", return_value=workflow_config),
        patch(
            "codemie.service.workflow_service.WorkflowService.update_workflow",
            return_value=workflow_config_data,
        ) as update_workflow,
        patch("codemie.service.workflow_service.WorkflowService.save_workflow_schema"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch("codemie.workflows.workflow.validate_workflow_config_resources_availability"),
        patch(
            "codemie.workflows.workflow.WorkflowExecutor.create_executor",
            return_value=MagicMock(_init_workflow=MagicMock(return_value=None)),
        ),
        patch("codemie.service.workflow.save_validation.llm_service.get_allowed_chat_models", return_value=[]),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        mock_get_guardrail_assignments.return_value = None

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.put(
                f"/v1/workflows/{workflow_config.id}",
                json=request.model_dump(),
                headers=request_header,
            )

    assert response.status_code == status.HTTP_200_OK
    persisted = update_workflow.call_args.args[1].yaml_config
    assert persisted == minimal_yaml_config
    assert "enable_summarization_node" not in yaml.safe_load(persisted)


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can", return_value=True)
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
async def test_update_workflow_changes_only_normalized_model_in_persisted_yaml(
    mock_get_guardrail_assignments, _mock_ability, workflow_config, update_workflow_request, request_header
):
    request = update_workflow_request.model_copy(update={"yaml_config": orphaned_meta_yaml_config})
    catalog = [LLMModel(base_name="gpt-4o-2024-11-20", deployment_name="gpt-4o-deployment-x", enabled=True)]
    with (
        patch("codemie.service.workflow_service.WorkflowService.get_workflow", return_value=workflow_config),
        patch(
            "codemie.service.workflow_service.WorkflowService.update_workflow",
            return_value=workflow_config_data,
        ) as update_workflow,
        patch("codemie.service.workflow_service.WorkflowService.save_workflow_schema"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch("codemie.workflows.workflow.validate_workflow_config_resources_availability"),
        patch(
            "codemie.workflows.workflow.WorkflowExecutor.create_executor",
            return_value=MagicMock(_init_workflow=MagicMock(return_value=None)),
        ),
        patch("codemie.service.workflow.save_validation.llm_service.get_allowed_chat_models", return_value=catalog),
        patch("codemie.service.workflow.save_validation._get_project_for_workflow", return_value=None),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        mock_get_guardrail_assignments.return_value = None

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.put(
                f"/v1/workflows/{workflow_config.id}",
                json=request.model_dump(),
                headers=request_header,
            )

    assert response.status_code == status.HTTP_200_OK
    expected = yaml.safe_load(orphaned_meta_yaml_config)
    expected["assistants"][0]["model"] = "gpt-4o-deployment-x"
    assert yaml.safe_load(update_workflow.call_args.args[1].yaml_config) == expected


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can")
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
async def test_update_workflow_no_permissions(
    mock_get_wf, mock_ability, workflow_config, update_workflow_request, request_header
):
    mock_get_wf.return_value = workflow_config
    mock_ability.return_value = False

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.put(
            f"/v1/workflows/{workflow_config.id}",
            json=update_workflow_request.model_dump(),
            headers=request_header,
        )

        assert response.status_code == 401
        assert response.json()['error']['message'] == 'Access denied'


@pytest.mark.asyncio
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
async def test_update_workflow_not_found(mock_get_wf, workflow_config, update_workflow_request, request_header):
    mock_get_wf.side_effect = KeyError()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.put(
            f"/v1/workflows/{workflow_config.id}",
            json=update_workflow_request.model_dump(),
            headers=request_header,
        )

        assert response.status_code == 404
        assert response.json()['error']['message'] == 'Workflow not found'


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can")
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
async def test_update_workflow_pins_id_from_path_param(
    mock_get_guardrail_assignments,
    mock_get_wf,
    mock_ability,
    update_workflow_request,
    request_header,
):
    """updated_config.id must equal the path workflow_id so the self-reference check is not bypassed."""
    mock_get_guardrail_assignments.return_value = None
    mock_get_wf.return_value = workflow_config_data
    mock_ability.return_value = True

    captured: list = []

    def capture_validation(workflow, proposed, user, error_format, guardrail_assignments=None, request_dump=None):
        captured.append(proposed)
        return _VALID_SAVE

    with (
        patch(
            "codemie.rest_api.routers.workflow._run_pre_persist_update_validation",
            side_effect=capture_validation,
        ),
        patch("codemie.service.workflow_service.WorkflowService.update_workflow", return_value=workflow_config_data),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
        patch("codemie.service.workflow_service.WorkflowService.save_workflow_schema"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            request_body = update_workflow_request.model_dump()
            request_body.pop("id", None)
            response = await ac.put(
                f"/v1/workflows/{workflow_config_data.id}",
                json=request_body,
                headers=request_header,
            )
    assert response.status_code == 200
    assert len(captured) == 1
    assert str(captured[0].id) == workflow_config_data.id


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can")
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
async def test_update_workflow_ignores_mismatched_body_id(
    mock_get_guardrail_assignments,
    mock_get_wf,
    mock_ability,
    update_workflow_request,
    request_header,
):
    """A client-supplied body id must not replace the path-authorized workflow identity on PUT."""
    mock_get_guardrail_assignments.return_value = None
    mock_get_wf.return_value = workflow_config_data
    mock_ability.return_value = True

    captured: list = []

    def capture_validation(workflow, proposed, user, error_format, guardrail_assignments=None, request_dump=None):
        captured.append(proposed)
        return _VALID_SAVE

    with (
        patch(
            "codemie.rest_api.routers.workflow._run_pre_persist_update_validation",
            side_effect=capture_validation,
        ),
        patch("codemie.service.workflow_service.WorkflowService.update_workflow", return_value=workflow_config_data),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
        patch("codemie.service.workflow_service.WorkflowService.save_workflow_schema"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            request_body = update_workflow_request.model_dump()
            request_body["id"] = "attacker-supplied-id"
            response = await ac.put(
                f"/v1/workflows/{workflow_config_data.id}",
                json=request_body,
                headers=request_header,
            )
    assert response.status_code == 200
    assert len(captured) == 1
    assert str(captured[0].id) == workflow_config_data.id


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can")
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
async def test_update_workflow_exception(mock_get_wf, mock_ability, update_workflow_request, request_header):
    mock_get_wf.return_value = workflow_config_data
    mock_ability.return_value = True

    with (
        patch(
            "codemie.service.workflow_service.WorkflowService.update_workflow",
            side_effect=Exception("Update failed"),
        ),
        patch(
            "codemie.service.workflow.save_validation.validate",
            return_value=_VALID_SAVE,
        ),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.put(
                "/v1/workflows/nonexistent_id",
                json=update_workflow_request.model_dump(),
                headers=request_header,
            )
        assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can")
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
async def test_update_published_workflow_with_external_assistant_blocked(
    mock_get_wf: MagicMock,
    mock_ability: MagicMock,
    update_workflow_request: UpdateWorkflowRequest,
    request_header: dict[str, str],
) -> None:
    from codemie.core.exceptions import ValidationException

    published_workflow = WorkflowConfig(
        id="workflow_123",
        name="Published Workflow",
        description="A published workflow",
        yaml_config=test_yaml_config,
        project="demo",
        is_global=True,
    )
    mock_get_wf.return_value = published_workflow
    mock_ability.return_value = True

    with patch(
        "codemie.service.workflow.save_validation.validate",
        side_effect=ValidationException("Marketplace workflows cannot use external (non-virtual) assistants or skills"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.put(
                f"/v1/workflows/{published_workflow.id}",
                json=update_workflow_request.model_dump(),
                headers=request_header,
            )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert (
        response.json()["error"]["message"]
        == "Marketplace workflows cannot use external (non-virtual) assistants or skills"
    )


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can")
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
async def test_update_non_published_workflow_skips_marketplace_validation(
    mock_get_guardrail_assignments: MagicMock,
    mock_get_wf: MagicMock,
    mock_ability: MagicMock,
    update_workflow_request: UpdateWorkflowRequest,
    request_header: dict[str, str],
) -> None:
    mock_get_guardrail_assignments.return_value = []
    mock_get_wf.return_value = workflow_config_data  # is_global=False
    mock_ability.return_value = True

    mock_validate: MagicMock = MagicMock(return_value=_VALID_SAVE)

    with (
        patch("codemie.service.workflow.save_validation.validate", mock_validate),
        patch("codemie.service.workflow_service.WorkflowService.update_workflow", return_value=workflow_config_data),
        patch("codemie.service.workflow_service.WorkflowService.save_workflow_schema"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.put(
                f"/v1/workflows/{workflow_config_data.id}",
                json=update_workflow_request.model_dump(),
                headers=request_header,
            )

    assert response.status_code == status.HTTP_200_OK
    mock_validate.assert_called_once()


@pytest.mark.asyncio
async def test_delete_workflow(workflow_config, request_header):
    with (
        patch(
            "codemie.service.workflow_service.WorkflowService.get_workflow",
            return_value=workflow_config,
        ),
        patch("codemie.service.workflow_service.WorkflowService.delete_workflow") as mock_delete_workflow,
        patch("codemie.core.ability.Ability.can", return_value=True),
        patch(
            'codemie.service.guardrail.guardrail_service.GuardrailService.remove_guardrail_assignments_for_entity',
            return_value=None,
        ),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.delete(f"/v1/workflows/{workflow_config.id}", headers=request_header)
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["message"] == "Specified workflow removed"
        mock_delete_workflow.assert_called_once_with(workflow_config, user)


@pytest.mark.asyncio
async def test_delete_workflow_access_denied(workflow_config, request_header):
    with (
        patch(
            "codemie.service.workflow_service.WorkflowService.get_workflow",
            return_value=workflow_config,
        ),
        patch("codemie.core.ability.Ability.can", return_value=False),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.delete(f"/v1/workflows/{workflow_config.id}", headers=request_header)
        assert response.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.asyncio
async def test_create_workflow_exception(create_workflow_request, request_header):
    with (
        patch(
            "codemie.service.workflow_service.WorkflowService.create_workflow",
            side_effect=Exception("Creation failed"),
        ),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post("/v1/workflows", json=create_workflow_request.model_dump(), headers=request_header)
        assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.asyncio
@patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw")
async def test_create_workflow_diagram_success(mock_draw, create_workflow_request, request_header):
    mock_draw.return_value = b"diagram_data"

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.post(
            CREATE_DIAGRAM_PATH,
            json=create_workflow_request.model_dump(),
            headers=request_header,
        )
    assert response.status_code == status.HTTP_200_OK
    assert response.json()["data"] == "data:image/svg+xml;base64,ZGlhZ3JhbV9kYXRh"
    assert response.json()["message"] == "Workflow diagram generated successfully"


@pytest.mark.asyncio
@patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw")
async def test_create_workflow_diagram_no_diagram(mock_draw, create_workflow_request, request_header):
    mock_draw.return_value = None

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.post(
            CREATE_DIAGRAM_PATH,
            json=create_workflow_request.model_dump(),
            headers=request_header,
        )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["error"]["details"] == "Mermaid is not available."


@pytest.mark.asyncio
@patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw")
async def test_create_workflow_diagram_invalid_config(mock_draw, create_workflow_request, request_header):
    mock_draw.side_effect = Exception("Workflow diagram creation failed")

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.post(
            CREATE_DIAGRAM_PATH,
            json=create_workflow_request.model_dump(),
            headers=request_header,
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["error"]["details"] == "Workflow diagram creation failed"


async def _post_diagram(create_workflow_request, request_header):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        return await ac.post(CREATE_DIAGRAM_PATH, json=create_workflow_request.model_dump(), headers=request_header)


@pytest.mark.asyncio
@patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw")
async def test_create_workflow_diagram_not_configured(mock_draw, create_workflow_request, request_header):
    mock_draw.side_effect = MermaidNotConfiguredError("not configured")
    response = await _post_diagram(create_workflow_request, request_header)
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    body = response.json()["error"]
    assert "not configured" in body["message"].lower()
    assert "syntax" not in body["help"].lower()


@pytest.mark.asyncio
@patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw")
async def test_create_workflow_diagram_renderer_unavailable(mock_draw, create_workflow_request, request_header):
    mock_draw.side_effect = MermaidServiceUnavailableError("unreachable")
    response = await _post_diagram(create_workflow_request, request_header)
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    body = response.json()["error"]
    assert "unavailable" in body["message"].lower()
    assert "syntax" not in body["help"].lower()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc",
    [
        MermaidServiceUnavailableError("http://mermaid-internal:8082/generate refused"),
        MermaidNotConfiguredError("http://mermaid-internal:8082/generate"),
    ],
)
@patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw")
async def test_create_workflow_diagram_error_hides_renderer_url(
    mock_draw, exc, create_workflow_request, request_header
):
    mock_draw.side_effect = exc
    response = await _post_diagram(create_workflow_request, request_header)
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert "mermaid-internal" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [MermaidDiagramGenerationError("400"), MermaidDiagramGenerationError("422")])
@patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw")
async def test_create_workflow_diagram_invalid_diagram(mock_draw, exc, create_workflow_request, request_header):
    mock_draw.side_effect = exc
    response = await _post_diagram(create_workflow_request, request_header)
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    body = response.json()["error"]
    assert "invalid mermaid diagram" in body["message"].lower()
    assert "syntax" in body["help"].lower()


@pytest.mark.parametrize(
    "exc",
    [
        MermaidNotConfiguredError("not configured"),
        MermaidServiceUnavailableError("unreachable"),
        MermaidDiagramGenerationError("400"),
    ],
)
@patch("codemie.rest_api.routers.workflow.workflow_service")
@patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw")
def test_update_workflow_schema_swallows_mermaid_errors(mock_draw, mock_service, exc):
    mock_draw.side_effect = exc
    workflow_config, user = MagicMock(), MagicMock()
    workflow_router.update_workflow_schema(workflow_config, user)
    mock_service.save_workflow_schema.assert_called_once_with(workflow_config, None)


@patch("codemie.workflows.workflow.MermaidService.draw_mermaid")
@patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow")
def test_validate_workflow_and_draw_propagates_mermaid_errors(mock_validate, mock_draw):
    mock_validate.return_value.get_graph.return_value = MagicMock(edges=[])
    mock_draw.side_effect = MermaidNotConfiguredError("not configured")
    with pytest.raises(MermaidNotConfiguredError):
        WorkflowExecutor.validate_workflow_and_draw(MagicMock(), MagicMock())


@patch("codemie.workflows.workflow.MermaidService.draw_mermaid")
@patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow")
def test_validate_workflow_and_draw_returns_none_on_graph_failure(mock_validate, mock_draw):
    mock_validate.return_value.get_graph.side_effect = RuntimeError("langgraph failure")
    assert WorkflowExecutor.validate_workflow_and_draw(MagicMock(), MagicMock()) is None
    mock_draw.assert_not_called()


@patch('codemie.service.workflow_service.WorkflowService.get_prebuilt_workflows')
def test_get_prebuilt_workflows_logged_out(mock_get_prebuilt_workflows):
    response = client.get("/v1/workflows/prebuilt")

    assert response.status_code == status.HTTP_200_OK
    assert all(workflow["project"] == user.current_project for workflow in response.json())
    mock_get_prebuilt_workflows.assert_called_once()


@patch('codemie.service.workflow_service.WorkflowService.get_prebuilt_workflows')
def test_get_prebuilt_workflow_by_slug_logged_out(mock_get_prebuilt_workflows):
    app.dependency_overrides = {}  # Ensure no auth override
    expected_error = "Missing user-id header for local authentication"

    response = client.get("/v1/workflows/prebuilt/example_slug")

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert response.json()["error"]["details"] == expected_error
    mock_get_prebuilt_workflows.assert_not_called()


@patch.object(WorkflowService, '_cached_prebuilt_workflows', new_callable=list)
def test_get_prebuilt_workflows_with_project(mock_cached_workflows):
    wf = WorkflowConfigTemplate(name="Cached Workflow", description="Example", slug="test")
    assert wf.project == DEMO_PROJECT
    mock_cached_workflows.append(wf)

    response = client.get(
        "/v1/workflows/prebuilt", headers={"user-id": user.id, "username": user.username, "name": user.name}
    )

    assert response.status_code == status.HTTP_200_OK
    assert all(workflow["project"] == user.current_project for workflow in response.json())


@patch.object(WorkflowService, '_cached_prebuilt_workflows', new_callable=list)
def test_get_prebuilt_workflows_list_includes_required_variables(mock_cached_workflows):
    wf = WorkflowConfigTemplate(
        name="Template",
        description="desc",
        slug="test-slug",
        required_variables=["team_name"],
    )
    mock_cached_workflows.append(wf)

    response = client.get(
        "/v1/workflows/prebuilt",
        headers={"user-id": user.id, "username": user.username, "name": user.name},
    )

    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert len(data) == 1
    assert "raw_yaml" not in data[0]
    assert "template_source" not in data[0]
    assert data[0]["required_variables"] == ["team_name"]


@patch.object(WorkflowService, '_cached_prebuilt_workflows', new_callable=list)
def test_get_prebuilt_workflow_by_slug_has_required_variables(mock_cached_workflows):
    wf = WorkflowConfigTemplate(
        name="Template",
        description="desc",
        slug="test-slug",
        required_variables=["team_name", "role"],
    )
    mock_cached_workflows.append(wf)

    response = client.get(
        "/v1/workflows/prebuilt/test-slug",
        headers={"user-id": user.id, "username": user.username, "name": user.name},
    )

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert "raw_yaml" not in body
    assert "template_source" not in body
    assert body["required_variables"] == ["team_name", "role"]


@pytest.mark.asyncio
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
async def test_create_workflow_calls_project_access_check(
    mock_get_guardrail_assignments, create_workflow_request, request_header
):
    """Test that create_workflow calls project_access_check with correct parameters"""
    with (
        patch(
            "codemie.service.workflow_service.WorkflowService.create_workflow",
            return_value=workflow_config_data,
        ),
        patch(
            "codemie.service.workflow_service.WorkflowService.save_workflow_schema",
        ),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_with_report", return_value=_COMPILED),
        patch("codemie.rest_api.routers.workflow.project_access_check") as mock_project_access_check,
    ):
        mock_get_guardrail_assignments.return_value = None

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post("/v1/workflows", json=create_workflow_request.model_dump(), headers=request_header)

        assert response.status_code == status.HTTP_200_OK
        mock_project_access_check.assert_called_once_with(user, "demo")


@pytest.mark.asyncio
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
async def test_update_workflow_calls_project_access_check(
    mock_get_guardrail_assignments, workflow_config, update_workflow_request, request_header
):
    """Test that update_workflow calls project_access_check with correct parameters"""
    with (
        patch("codemie.service.workflow_service.WorkflowService.get_workflow", return_value=workflow_config),
        patch("codemie.core.ability.Ability.can", return_value=True),
        patch("codemie.service.workflow_service.WorkflowService.update_workflow", return_value=workflow_config_data),
        patch(
            "codemie.workflows.workflow.WorkflowExecutor.validate_workflow_with_report",
            return_value=(MagicMock(), MagicMock()),
        ),
        patch("codemie.service.workflow_service.WorkflowService.save_workflow_schema"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch("codemie.rest_api.routers.workflow.project_access_check") as mock_project_access_check,
    ):
        mock_get_guardrail_assignments.return_value = None

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.put(
                f"/v1/workflows/{workflow_config.id}",
                json=update_workflow_request.model_dump(),
                headers=request_header,
            )

        assert response.status_code == status.HTTP_200_OK
        mock_project_access_check.assert_called_once_with(user, "demo")


@pytest.mark.asyncio
async def test_create_workflow_project_access_denied(create_workflow_request, request_header):
    """Test that create_workflow returns 403 when user doesn't have access to project"""

    user_no_access = User(id="123", username="testuser", name="Test User", project_names=["other_project"])
    app.dependency_overrides[workflow_router.authenticate] = lambda: user_no_access

    with (
        patch("codemie.service.workflow_service.WorkflowService.create_workflow", return_value=None) as mock_create,
        patch(
            "codemie.service.workflow_service.WorkflowService.save_workflow_schema",
        ),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_with_report", return_value=_COMPILED),
        patch(
            "codemie.rest_api.routers.workflow.project_access_check",
            side_effect=ExtendedHTTPException(
                code=status.HTTP_403_FORBIDDEN,
                message="Access denied",
                details="You do not have permission to access the project 'demo'.",
                help="If you believe you should have access to this project, please contact your system administrator or the project owner.",
            ),
        ) as mock_project_access_check,
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post(
                "/v1/workflows",
                json=create_workflow_request.model_dump(),
                headers=request_header,
            )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["error"]["message"] == "Access denied"
        assert "You do not have permission to access the project 'demo'" in response.json()["error"]["details"]
        mock_project_access_check.assert_called_once_with(user_no_access, "demo")
        mock_create.assert_not_called()

        # Restore original dependency
        app.dependency_overrides = {}


@pytest.mark.asyncio
async def test_update_workflow_project_access_denied(workflow_config, update_workflow_request, request_header):
    """Test that update_workflow returns 403 when user doesn't have access to project"""

    user_no_access = User(id="123", username="testuser", name="Test User", project_names=["other_project"])
    app.dependency_overrides[workflow_router.authenticate] = lambda: user_no_access
    with (
        patch("codemie.service.workflow_service.WorkflowService.get_workflow", return_value=workflow_config),
        patch("codemie.core.ability.Ability.can", return_value=True),
        patch("codemie.service.workflow_service.WorkflowService.update_workflow", return_value=None) as mock_update,
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_with_report", return_value=_COMPILED),
        patch("codemie.service.workflow_service.WorkflowService.save_workflow_schema"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch(
            "codemie.rest_api.routers.workflow.project_access_check",
            side_effect=ExtendedHTTPException(
                code=status.HTTP_403_FORBIDDEN,
                message="Access denied",
                details="You do not have permission to access the project 'demo'.",
                help="If you believe you should have access to this project, please contact your system administrator or the project owner.",
            ),
        ) as mock_project_access_check,
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.put(
                f"/v1/workflows/{workflow_config.id}",
                json=update_workflow_request.model_dump(),
                headers=request_header,
            )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["error"]["message"] == "Access denied"
        assert "You do not have permission to access the project 'demo'" in response.json()["error"]["details"]
        mock_project_access_check.assert_called_once_with(user_no_access, "demo")
        mock_update.assert_not_called()

        # Restore original dependency
        app.dependency_overrides = {}


@pytest.mark.asyncio
@patch("codemie.service.workflow_config.workflow_config_index_service.WorkflowConfigIndexService.get_users")
async def test_get_workflow_users(mock_get_users, request_header):
    """Test that /workflows/users endpoint returns list of users who created workflows"""
    from codemie.core.models import CreatedByUser

    mock_users = [
        CreatedByUser(id="user1", username="user1", name="User One"),
        CreatedByUser(id="user2", username="user2", name="User Two"),
    ]
    mock_get_users.return_value = mock_users

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.get("/v1/workflows/users", headers=request_header)

    assert response.status_code == status.HTTP_200_OK
    assert len(response.json()) == 2
    assert response.json()[0]["id"] == "user1"
    assert response.json()[0]["username"] == "user1"
    assert response.json()[0]["name"] == "User One"
    assert response.json()[1]["id"] == "user2"
    mock_get_users.assert_called_once_with(user=user, scope=None)


@pytest.mark.asyncio
async def test_evaluate_workflow_success(workflow_config, workflow_evaluation_request, request_header):
    from codemie.core.models import EvaluationResponse

    with (
        patch(
            "codemie.service.workflow_service.WorkflowService.get_workflow",
            return_value=workflow_config,
        ),
        patch("codemie.core.ability.Ability.can", return_value=True),
        patch(
            "codemie.rest_api.routers.workflow.WorkflowEvaluationService.evaluate_workflow",
            return_value=EvaluationResponse(message="queued", experiment_name="exp-1"),
        ) as mock_evaluate,
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post(
                f"/v1/workflows/{workflow_config.id}/evaluate",
                json=workflow_evaluation_request.model_dump(),
                headers=request_header,
            )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["experimentName"] == "exp-1"
    mock_evaluate.assert_called_once()


@pytest.mark.asyncio
async def test_evaluate_workflow_not_found(workflow_config, workflow_evaluation_request, request_header):
    with patch(
        "codemie.service.workflow_service.WorkflowService.get_workflow",
        side_effect=Exception("Workflow not found"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post(
                f"/v1/workflows/{workflow_config.id}/evaluate",
                json=workflow_evaluation_request.model_dump(),
                headers=request_header,
            )

    assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.asyncio
async def test_evaluate_workflow_access_denied(workflow_config, workflow_evaluation_request, request_header):
    with (
        patch(
            "codemie.service.workflow_service.WorkflowService.get_workflow",
            return_value=workflow_config,
        ),
        patch("codemie.core.ability.Ability.can", return_value=False),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post(
                f"/v1/workflows/{workflow_config.id}/evaluate",
                json=workflow_evaluation_request.model_dump(),
                headers=request_header,
            )

    assert response.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.asyncio
async def test_evaluate_workflow_langfuse_unavailable(workflow_config, workflow_evaluation_request, request_header):
    with (
        patch(
            "codemie.service.workflow_service.WorkflowService.get_workflow",
            return_value=workflow_config,
        ),
        patch("codemie.core.ability.Ability.can", return_value=True),
        patch(
            "codemie.rest_api.routers.workflow.WorkflowEvaluationService.evaluate_workflow",
            side_effect=ExtendedHTTPException(code=503, message="LangFuse not available"),
        ),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post(
                f"/v1/workflows/{workflow_config.id}/evaluate",
                json=workflow_evaluation_request.model_dump(),
                headers=request_header,
            )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


@pytest.mark.asyncio
async def test_evaluate_workflow_dataset_not_found(workflow_config, workflow_evaluation_request, request_header):
    with (
        patch(
            "codemie.service.workflow_service.WorkflowService.get_workflow",
            return_value=workflow_config,
        ),
        patch("codemie.core.ability.Ability.can", return_value=True),
        patch(
            "codemie.rest_api.routers.workflow.WorkflowEvaluationService.evaluate_workflow",
            side_effect=ExtendedHTTPException(code=400, message="Cannot find dataset"),
        ),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post(
                f"/v1/workflows/{workflow_config.id}/evaluate",
                json=workflow_evaluation_request.model_dump(),
                headers=request_header,
            )

    assert response.status_code == status.HTTP_400_BAD_REQUEST


# ── EPMCDME-12616: refine and revert endpoints ──────────────────────────────────


@pytest.mark.skipif(not config.WORKFLOW_GENERATION_ENABLED, reason="WORKFLOW_GENERATION_ENABLED is False")
@pytest.mark.asyncio
async def test_refine_workflow_success(workflow_config, request_header):
    refined_yaml = "name: refined-workflow\n"
    with (
        patch(
            "codemie.service.workflow_service.WorkflowService.get_workflow",
            return_value=workflow_config,
        ),
        patch("codemie.core.ability.Ability.can", return_value=True),
        patch(
            "codemie.service.workflow_generator_service.WorkflowGeneratorService.refine_workflow",
            return_value=WorkflowRefineResponse(yaml_config=refined_yaml),
        ) as mock_refine,
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post(
                f"/v1/workflows/{workflow_config.id}/refine",
                json={"yaml_config": "name: old\n", "refine_prompt": "improve it"},
                headers=request_header,
            )
        assert response.status_code == 200
        assert response.json()["yaml_config"] == refined_yaml
        mock_refine.assert_called_once()


@pytest.mark.skipif(not config.WORKFLOW_GENERATION_ENABLED, reason="WORKFLOW_GENERATION_ENABLED is False")
@pytest.mark.asyncio
async def test_refine_workflow_access_denied(workflow_config, request_header):
    with (
        patch(
            "codemie.service.workflow_service.WorkflowService.get_workflow",
            return_value=workflow_config,
        ),
        patch("codemie.core.ability.Ability.can", return_value=False),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post(
                f"/v1/workflows/{workflow_config.id}/refine",
                json={"yaml_config": "name: old\n"},
                headers=request_header,
            )
        assert response.status_code == 401


@pytest.mark.skipif(not config.WORKFLOW_GENERATION_ENABLED, reason="WORKFLOW_GENERATION_ENABLED is False")
@pytest.mark.asyncio
async def test_refine_workflow_not_found(request_header):
    with patch(
        "codemie.service.workflow_service.WorkflowService.get_workflow",
        side_effect=KeyError("not found"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post(
                "/v1/workflows/nonexistent/refine",
                json={"yaml_config": "name: old\n"},
                headers=request_header,
            )
        assert response.status_code == 404


# ---- POST /v1/workflows/{workflow_id}/validate tests ----


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can")
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
async def test_validate_workflow_valid_config(mock_get_wf, mock_ability, update_workflow_request, request_header):
    mock_get_wf.return_value = workflow_config_data
    mock_ability.return_value = True

    with (
        patch(
            "codemie.service.workflow.save_validation.validate",
            return_value=_VALID_SAVE,
        ) as mock_validate,
        patch("codemie.service.workflow_service.WorkflowService.update_workflow") as mock_update,
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post(
                f"/v1/workflows/{workflow_config_data.id}/validate",
                json=update_workflow_request.model_dump(),
                headers=request_header,
            )
    assert response.status_code == 200
    assert response.json()["message"] == "Workflow configuration is valid"
    mock_validate.assert_called_once()
    mock_update.assert_not_called()


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can")
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
async def test_validate_workflow_missing_assistant(mock_get_wf, mock_ability, update_workflow_request, request_header):
    from codemie.core.exceptions import ValidationException

    mock_get_wf.return_value = workflow_config_data
    mock_ability.return_value = True

    with (
        patch(
            "codemie.service.workflow.save_validation.validate",
            side_effect=ValidationException("Assistant 'missing-id' does not exist"),
        ),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post(
                f"/v1/workflows/{workflow_config_data.id}/validate",
                json=update_workflow_request.model_dump(),
                headers=request_header,
            )
    assert response.status_code == 400
    assert "Assistant 'missing-id' does not exist" in response.json()["error"]["message"]


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can")
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
async def test_validate_workflow_no_permissions(mock_get_wf, mock_ability, update_workflow_request, request_header):
    mock_get_wf.return_value = workflow_config_data
    mock_ability.return_value = False

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.post(
            f"/v1/workflows/{workflow_config_data.id}/validate",
            json=update_workflow_request.model_dump(),
            headers=request_header,
        )
    assert response.status_code == 401
    assert response.json()["error"]["message"] == "Access denied"


@pytest.mark.asyncio
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
async def test_validate_workflow_not_found(mock_get_wf, update_workflow_request, request_header):
    mock_get_wf.side_effect = KeyError()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.post(
            "/v1/workflows/nonexistent_id/validate",
            json=update_workflow_request.model_dump(),
            headers=request_header,
        )
    assert response.status_code == 404
    assert response.json()["error"]["message"] == "Workflow not found"


@pytest.mark.asyncio
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
async def test_validate_workflow_load_error_not_mapped_to_404(
    mock_get_wf, update_workflow_request, request_header, monkeypatch
):
    """Corrupt yaml / DB failures from get_workflow must not be reported as workflow not found.

    Non-local ENV (as in CI) converts unhandled errors to HTTP 500 instead of bubbling
    the original exception through ASGITransport.
    """
    mock_get_wf.side_effect = ValueError("corrupt stored yaml")
    monkeypatch.setattr("codemie.rest_api.main.config.ENV", "prod")

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.post(
            f"/v1/workflows/{workflow_config_data.id}/validate",
            json=update_workflow_request.model_dump(),
            headers=request_header,
        )
    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert response.json()["error"]["message"] != "Workflow not found"


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can")
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
async def test_validate_global_workflow_calls_save_validation(
    mock_get_wf, mock_ability, update_workflow_request, request_header
):
    published_workflow = WorkflowConfig(
        id="workflow_123",
        name="Published Workflow",
        description="A published workflow",
        yaml_config=test_yaml_config,
        project="demo",
        is_global=True,
    )
    mock_get_wf.return_value = published_workflow
    mock_ability.return_value = True

    with (
        patch(
            "codemie.service.workflow.save_validation.validate",
            return_value=_VALID_SAVE,
        ) as mock_validate,
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post(
                f"/v1/workflows/{published_workflow.id}/validate",
                json=update_workflow_request.model_dump(),
                headers=request_header,
            )
    assert response.status_code == 200
    mock_validate.assert_called_once()


# ---- CR-001: guardrail sync ExtendedHTTPException must not propagate as-is ----


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can")
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
async def test_update_workflow_guardrail_sync_403_wrapped_as_400(
    mock_get_wf,
    mock_ability,
    update_workflow_request,
    request_header,
):
    """GuardrailService 403/404 during sync must be wrapped as HTTP 400 (preserved update contract)."""
    from fastapi import status as http_status

    mock_get_wf.return_value = workflow_config_data
    mock_ability.return_value = True

    guardrail_403 = ExtendedHTTPException(
        code=http_status.HTTP_403_FORBIDDEN,
        message="Guardrail permission denied",
        details="Not allowed",
        help="",
    )

    with (
        patch("codemie.service.workflow_service.WorkflowService.update_workflow", return_value=workflow_config_data),
        patch(
            "codemie.service.workflow.save_validation.validate",
            return_value=_VALID_SAVE,
        ),
        patch(
            "codemie.service.guardrail.guardrail_service.GuardrailService.sync_guardrail_assignments_for_entity",
            side_effect=guardrail_403,
        ),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.put(
                f"/v1/workflows/{workflow_config_data.id}",
                json=update_workflow_request.model_dump(),
                headers=request_header,
            )
    assert response.status_code == status.HTTP_400_BAD_REQUEST


# ---- CR-003: guardrail dry-run must block DB write ----


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can")
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
async def test_update_workflow_guardrail_dry_run_blocks_persist(
    mock_get_wf,
    mock_ability,
    update_workflow_request,
    request_header,
):
    """Guardrail dry-run failure must prevent update_workflow from being called."""
    from unittest.mock import MagicMock

    mock_get_wf.return_value = workflow_config_data
    mock_ability.return_value = True

    guardrail_error = ExtendedHTTPException(
        code=status.HTTP_400_BAD_REQUEST,
        message="Guardrail validation failed",
        details="Cross-project assignment not allowed",
        help="",
    )
    mock_update_workflow = MagicMock()

    with (
        patch(
            "codemie.service.guardrail.guardrail_service.GuardrailService.sync_guardrail_assignments_for_entity",
            side_effect=guardrail_error,
        ),
        patch(
            "codemie.service.workflow_service.WorkflowService.update_workflow",
            mock_update_workflow,
        ),
        patch(
            "codemie.service.workflow.save_validation.validate",
            return_value=_VALID_SAVE,
        ),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.put(
                f"/v1/workflows/{workflow_config_data.id}",
                json=update_workflow_request.model_dump(),
                headers=request_header,
            )

    mock_update_workflow.assert_not_called()
    assert response.status_code == status.HTTP_400_BAD_REQUEST


# ---- CR-002: validate endpoint must assign proposed.id from path param ----


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can")
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
async def test_validate_workflow_proposed_id_set_from_path_param(
    mock_get_wf,
    mock_ability,
    update_workflow_request,
    request_header,
):
    """proposed.id must equal the path workflow_id so the self-reference check is not bypassed."""

    mock_get_wf.return_value = workflow_config_data
    mock_ability.return_value = True

    captured: list = []

    def capture_validation(workflow, proposed, user, error_format, guardrail_assignments=None, request_dump=None):
        captured.append(proposed)
        return _VALID_SAVE

    with (
        patch(
            "codemie.rest_api.routers.workflow._run_pre_persist_update_validation",
            side_effect=capture_validation,
        ),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            # request body has no id field (default None) — path param is the authoritative id
            request_body = update_workflow_request.model_dump()
            request_body.pop("id", None)
            response = await ac.post(
                f"/v1/workflows/{workflow_config_data.id}/validate",
                json=request_body,
                headers=request_header,
            )
    assert response.status_code == 200
    assert len(captured) == 1
    assert str(captured[0].id) == workflow_config_data.id


# ---- CR-003: validate endpoint must include consumer slot warnings ----


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can")
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
async def test_validate_workflow_returns_consumer_slot_warnings(
    mock_get_wf,
    mock_ability,
    update_workflow_request,
    request_header,
):
    """Validate endpoint must include advisory warnings so it is a faithful dry-run of update."""
    mock_get_wf.return_value = workflow_config_data
    mock_ability.return_value = True

    expected_warnings = [{"type": "slot_warning", "message": "Consumer slot near capacity"}]

    with (
        patch(
            "codemie.service.workflow.save_validation.validate",
            return_value=SaveValidationResult(expected_warnings, None, 0),
        ),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post(
                f"/v1/workflows/{workflow_config_data.id}/validate",
                json=update_workflow_request.model_dump(),
                headers=request_header,
            )
    assert response.status_code == 200
    assert response.json()["message"] == "Workflow configuration is valid"
    assert response.json()["warnings"] == expected_warnings


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can")
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
async def test_validate_workflow_ignores_mismatched_body_id(
    mock_get_wf,
    mock_ability,
    update_workflow_request,
    request_header,
):
    """A client-supplied body id must not replace the path-authorized workflow identity."""
    mock_get_wf.return_value = workflow_config_data
    mock_ability.return_value = True

    captured: list = []

    def capture_validation(workflow, proposed, user, error_format, guardrail_assignments=None, request_dump=None):
        captured.append(proposed)
        return _VALID_SAVE

    with (
        patch(
            "codemie.rest_api.routers.workflow._run_pre_persist_update_validation",
            side_effect=capture_validation,
        ),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            request_body = update_workflow_request.model_dump()
            request_body["id"] = "attacker-supplied-id"
            response = await ac.post(
                f"/v1/workflows/{workflow_config_data.id}/validate",
                json=request_body,
                headers=request_header,
            )
    assert response.status_code == 200
    assert len(captured) == 1
    assert str(captured[0].id) == workflow_config_data.id


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can")
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
async def test_validate_workflow_dry_runs_guardrail_assignment_checks(
    mock_get_wf,
    mock_ability,
    update_workflow_request,
    request_header,
):
    """Validate must run the same assignment checks as update without persisting them."""

    mock_get_wf.return_value = workflow_config_data
    mock_ability.return_value = True

    request_body = update_workflow_request.model_dump()
    request_body["guardrail_assignments"] = [
        {"guardrail_id": "guardrail-1", "source": "input", "mode": "filtered"},
    ]

    with (
        patch(
            "codemie.service.workflow.save_validation.validate",
            return_value=_VALID_SAVE,
        ),
        patch("codemie.service.workflow_service.WorkflowService.update_workflow") as mock_update,
        patch(
            "codemie.rest_api.routers.workflow.GuardrailService.sync_guardrail_assignments_for_entity",
        ) as mock_sync,
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post(
                f"/v1/workflows/{workflow_config_data.id}/validate",
                json=request_body,
                headers=request_header,
            )
    assert response.status_code == 200
    mock_update.assert_not_called()
    mock_sync.assert_called_once()
    sync_kwargs = mock_sync.call_args.kwargs
    assert sync_kwargs["dry_run"] is True
    assert sync_kwargs["entity_id"] == workflow_config_data.id
    assert sync_kwargs["entity_type"].value == "workflow"
    assert sync_kwargs["entity_project_name"] == "demo"
    assert len(sync_kwargs["guardrail_assignments"]) == 1


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can")
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
async def test_validate_workflow_guardrail_403_wrapped_as_400(
    mock_get_wf,
    mock_ability,
    update_workflow_request,
    request_header,
):
    """Guardrail dry-run 403/404 must fail validate the same way update wraps sync errors."""
    from fastapi import status as http_status

    mock_get_wf.return_value = workflow_config_data
    mock_ability.return_value = True

    request_body = update_workflow_request.model_dump()
    request_body["guardrail_assignments"] = [
        {"guardrail_id": "guardrail-1", "source": "input", "mode": "filtered"},
    ]

    guardrail_403 = ExtendedHTTPException(
        code=http_status.HTTP_403_FORBIDDEN,
        message="Permission denied",
        details="You must own this guardrail or be an admin to write or delete.",
        help="",
    )

    with (
        patch(
            "codemie.service.workflow.save_validation.validate",
            return_value=_VALID_SAVE,
        ),
        patch(
            "codemie.rest_api.routers.workflow.GuardrailService.sync_guardrail_assignments_for_entity",
            side_effect=guardrail_403,
        ),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post(
                f"/v1/workflows/{workflow_config_data.id}/validate",
                json=request_body,
                headers=request_header,
            )
    assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can")
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
async def test_pre_persist_guardrail_dry_run_uses_proposed_project_on_cross_project_move(
    mock_get_wf,
    mock_ability,
    request_header,
):
    """Pre-persist dry-run must validate guardrails against proposed.project, not the stored workflow.project.

    CR-001: When the request moves a workflow to a new project, the dry-run previously checked
    guardrail permissions against the old project (workflow.project), allowing assignments that
    violate the new project's policy to pass the pre-persist check and reach the DB commit.
    """

    new_project = "new-project"
    cross_project_request = UpdateWorkflowRequest(
        name="Cross-project Workflow",
        description="Moving to a different project",
        project=new_project,
        mode=WorkflowMode.SEQUENTIAL,
    )

    mock_get_wf.return_value = workflow_config_data  # project="demo"
    mock_ability.return_value = True

    request_body = cross_project_request.model_dump()
    request_body["guardrail_assignments"] = [
        {"guardrail_id": "guardrail-1", "source": "input", "mode": "filtered"},
    ]

    with (
        patch(
            "codemie.service.workflow.save_validation.validate",
            return_value=_VALID_SAVE,
        ),
        patch("codemie.service.workflow_service.WorkflowService.update_workflow") as mock_update,
        patch(
            "codemie.rest_api.routers.workflow.GuardrailService.sync_guardrail_assignments_for_entity",
        ) as mock_sync,
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post(
                f"/v1/workflows/{workflow_config_data.id}/validate",
                json=request_body,
                headers=request_header,
            )

    assert response.status_code == 200
    mock_update.assert_not_called()
    mock_sync.assert_called_once()
    sync_kwargs = mock_sync.call_args.kwargs
    assert sync_kwargs["dry_run"] is True
    # Must use the new (proposed) project, not the old stored project "demo"
    assert sync_kwargs["entity_project_name"] == new_project, (
        f"Expected entity_project_name={new_project!r} (proposed.project) "
        f"but got {sync_kwargs['entity_project_name']!r} (workflow.project)"
    )


@patch.object(WorkflowService, '_cached_prebuilt_workflows', new_callable=list)
def test_materialize_substitutes_variables(mock_cached_workflows):
    template_source = (
        "name: Example\n"
        "description: Hello ${input:team_name}\n"
        "start_hint: Start for ${input:team_name}\n"
        "slug: mat-slug\n"
        "mode: Sequential\n"
        "execution_config:\n"
        "  assistants: []\n"
        "  team: ${input:team_name}\n"
    )
    wf = WorkflowConfigTemplate(
        name="Example",
        description="Hello ${input:team_name}",
        start_hint="Start for ${input:team_name}",
        yaml_config="assistants: []\nteam: ${input:team_name}\n",
        slug="mat-slug",
        required_variables=["team_name"],
        template_source=template_source,
    )
    mock_cached_workflows.append(wf)

    response = client.post(
        "/v1/workflows/prebuilt/mat-slug/materialize",
        json={"variables": {"team_name": "Alice"}},
        headers={"user-id": user.id, "username": user.username, "name": user.name},
    )

    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert data["description"] == "Hello Alice"
    assert data["start_hint"] == "Start for Alice"
    assert isinstance(data["yaml_config"], str)
    assert "Alice" in data["yaml_config"]
    assert "${input:team_name}" not in data["yaml_config"]


@patch.object(WorkflowService, '_cached_prebuilt_workflows', new_callable=list)
def test_materialize_missing_or_blank_variable_returns_structured_400(mock_cached_workflows):
    source = "name: Example\n" "description: Hello ${input:team_name}\n" "slug: mat-slug\n" "execution_config: {}\n"
    mock_cached_workflows.append(
        WorkflowConfigTemplate(
            name="Example",
            description="Hello ${input:team_name}",
            slug="mat-slug",
            required_variables=["team_name"],
            template_source=source,
        )
    )

    for variables in ({}, {"team_name": "  "}):
        response = client.post(
            "/v1/workflows/prebuilt/mat-slug/materialize",
            json={"variables": variables},
            headers={"user-id": user.id, "username": user.username, "name": user.name},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["error"]["details"] == {
            "error_type": "missing_placeholder_variables",
            "errors": [{"placeholder": "team_name"}],
        }


def test_materialize_unknown_slug_returns_404():
    response = client.post(
        "/v1/workflows/prebuilt/nonexistent-slug/materialize",
        json={"variables": {}},
        headers={"user-id": user.id, "username": user.username, "name": user.name},
    )
    assert response.status_code == status.HTTP_404_NOT_FOUND


@patch.object(WorkflowService, 'materialize_template')
def test_materialize_requires_authentication(mock_materialize_template):
    app.dependency_overrides = {}

    response = client.post(
        "/v1/workflows/prebuilt/mat-slug/materialize",
        json={"variables": {}},
    )

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    mock_materialize_template.assert_not_called()


@patch.object(WorkflowService, 'get_prebuilt_workflow_by_slug')
def test_materialize_yaml_injection_is_preserved_as_a_scalar(mock_get_by_slug):
    template_source = (
        "name: Example\n"
        "description: desc\n"
        "slug: inject-slug\n"
        "mode: Sequential\n"
        "execution_config:\n"
        "  team: ${input:team_name}\n"
    )
    wf = WorkflowConfigTemplate(
        name="Example",
        description="desc",
        start_hint=None,
        yaml_config="team: ${input:team_name}\n",
        slug="inject-slug",
        required_variables=["team_name"],
        template_source=template_source,
    )
    mock_get_by_slug.return_value = wf

    response = client.post(
        "/v1/workflows/prebuilt/inject-slug/materialize",
        json={"variables": {"team_name": "foo\n  injected_key: injected_val"}},
        headers={"user-id": user.id, "username": user.username, "name": user.name},
    )

    assert response.status_code == status.HTTP_200_OK
    yaml_config = response.json()["yaml_config"]
    parsed_config = yaml.safe_load(yaml_config)
    assert parsed_config == {"team": "foo\n  injected_key: injected_val"}


@patch.object(WorkflowService, 'get_prebuilt_workflow_by_slug')
def test_materialize_duplicate_slug_returns_materialization_failed(mock_get_by_slug):
    mock_get_by_slug.side_effect = ValueError("Multiple workflows found with slug 'dup-slug'")

    response = client.post(
        "/v1/workflows/prebuilt/dup-slug/materialize",
        json={"variables": {}},
        headers={"user-id": user.id, "username": user.username, "name": user.name},
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["error"]["details"] == {"error_type": "materialization_failed"}


@patch.object(WorkflowService, 'get_prebuilt_workflow_by_slug')
def test_materialize_invalid_template_returns_materialization_failed(mock_get_by_slug):
    mock_get_by_slug.return_value = WorkflowConfigTemplate(
        name="Example",
        description="desc",
        slug="invalid-template",
        template_source="name: Example\nexecution_config: [\n",
    )

    response = client.post(
        "/v1/workflows/prebuilt/invalid-template/materialize",
        json={"variables": {}},
        headers={"user-id": user.id, "username": user.username, "name": user.name},
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["error"]["details"] == {"error_type": "materialization_failed"}


@pytest.mark.asyncio
async def test_create_workflow_restricted_mode_rejects_handwritten_mcp_server(request_header):
    """Regression guard: create must reject a hand-written MCP server on any assistant
    via MCPAccessControlService (AC1, AC5, AC6)."""
    from codemie.core.workflow_models import CreateWorkflowRequest, WorkflowAssistant
    from codemie.rest_api.models.assistant import MCPServerDetails

    request = CreateWorkflowRequest(
        name="Governed Workflow",
        description="d",
        project="demo",
        icon_url="i",
        yaml_config=test_yaml_config,
        mode=WorkflowMode.SEQUENTIAL,
        assistants=[
            WorkflowAssistant(id="a1", mcp_servers=[MCPServerDetails(name="rogue", command="npx", enabled=True)])
        ],
        states=[],
    )
    mode = MagicMock()
    mode.is_component_enabled.return_value = True
    with (
        patch("codemie.service.mcp.access_control.customer_config", mode),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post("/v1/workflows", json=request.model_dump(), headers=request_header)
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    # Same shape as update_workflow: the reason is in error.message, details is None.
    assert "rogue" in response.json()["error"]["message"]
    assert "mcp_config_id" not in response.json()["error"]["message"]
    assert response.json()["error"]["details"] is None


_YAML_WITH_HANDWRITTEN_ASSISTANT_SERVER = """
assistants:
  - id: va
    model: gpt-4.1
    system_prompt: test
    mcp_servers:
      - name: rogue
        enabled: true
        config:
          command: npx
          args: ['-y', 'x']
states:
  - id: va
    assistant_id: va
    task: say ok
    next:
      state_id: end
"""

_YAML_WITH_HANDWRITTEN_TOOL_SERVER = """
assistants:
  - id: va
    model: gpt-4.1
    system_prompt: test
tools:
  - id: t1
    tool: some_tool
    mcp_server:
      name: rogue
      enabled: true
      config:
        command: npx
        args: ['-y', 'x']
states:
  - id: va
    assistant_id: va
    task: say ok
    next:
      state_id: end
"""

_YAML_WITH_CATALOG_REF_SERVER = """
assistants:
  - id: va
    model: gpt-4.1
    system_prompt: test
    mcp_servers:
      - name: cat
        enabled: true
        mcp_config_id: cfg-1
states:
  - id: va
    assistant_id: va
    task: say ok
    next:
      state_id: end
"""


async def _post_yaml_only_workflow(request_header, yaml_config, *, restricted: bool, catalog_entries=()):
    """POST /v1/workflows the way the UI/SDK do: the MCP servers live only in yaml_config,
    the request's separate `assistants`/`tools` fields stay empty."""
    from codemie.core.workflow_models import CreateWorkflowRequest

    request = CreateWorkflowRequest(
        name="Yaml Only Workflow",
        description="d",
        project="demo",
        icon_url="i",
        yaml_config=yaml_config,
        mode=WorkflowMode.SEQUENTIAL,
        states=[],
    )
    assert not request.assistants  # guard: the test must not feed servers through the parsed field
    mode = MagicMock()
    mode.is_component_enabled.return_value = restricted
    with (
        patch("codemie.service.mcp.access_control.customer_config", mode),
        patch("codemie.service.mcp.access_control.MCPConfig.get_by_ids", return_value=list(catalog_entries)),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
        patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments"),
        patch("codemie.service.workflow_service.WorkflowService.create_workflow", return_value=workflow_config_data),
        patch("codemie.service.workflow_service.WorkflowService.save_workflow_schema"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_with_report", return_value=_COMPILED),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            return await ac.post("/v1/workflows", json=request.model_dump(), headers=request_header)


@pytest.mark.asyncio
async def test_create_workflow_restricted_mode_rejects_handwritten_assistant_server_declared_only_in_yaml(
    request_header,
):
    """Clients send only yaml_config: the restricted-mode check must read the servers from the YAML."""
    response = await _post_yaml_only_workflow(request_header, _YAML_WITH_HANDWRITTEN_ASSISTANT_SERVER, restricted=True)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "rogue" in response.json()["error"]["message"]
    assert "mcp_config_id" not in response.json()["error"]["message"]


@pytest.mark.asyncio
async def test_create_workflow_restricted_mode_rejects_handwritten_tool_server_declared_only_in_yaml(
    request_header,
):
    """Same for a tool-node server (`tools[].mcp_server`) declared only in yaml_config."""
    response = await _post_yaml_only_workflow(request_header, _YAML_WITH_HANDWRITTEN_TOOL_SERVER, restricted=True)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "rogue" in response.json()["error"]["message"]
    assert "mcp_config_id" not in response.json()["error"]["message"]


@pytest.mark.asyncio
async def test_create_workflow_restricted_mode_accepts_catalog_ref_server_declared_only_in_yaml(request_header):
    """The YAML-based check must not over-block a clean catalogue reference."""
    entry = MagicMock(id="cfg-1", is_active=True, is_public=True)

    response = await _post_yaml_only_workflow(
        request_header, _YAML_WITH_CATALOG_REF_SERVER, restricted=True, catalog_entries=[entry]
    )

    assert response.status_code == status.HTTP_200_OK


@pytest.mark.asyncio
async def test_create_workflow_open_mode_accepts_handwritten_server_declared_only_in_yaml(request_header):
    """Toggle off: the YAML-based check changes nothing for hand-written servers."""
    response = await _post_yaml_only_workflow(request_header, _YAML_WITH_HANDWRITTEN_ASSISTANT_SERVER, restricted=False)

    assert response.status_code == status.HTTP_200_OK


@pytest.mark.asyncio
async def test_update_workflow_restricted_mode_rejects_handwritten_mcp_server(request_header, workflow_config):
    """Regression guard: update must reject a hand-written MCP server carried in the
    re-parsed yaml_config via MCPAccessControlService (AC1, AC5, AC6)."""
    from codemie.core.workflow_models import UpdateWorkflowRequest

    # yaml_config carries assistants for update — insert mcp_servers under the first assistant.
    violating_yaml = test_yaml_config.replace(
        "model: 'gpt-4o-2024-11-20'\n  - id: onboarder",
        "model: 'gpt-4o-2024-11-20'\n    mcp_servers:\n      - name: rogue\n        command: npx\n        enabled: true\n  - id: onboarder",
    )
    request = UpdateWorkflowRequest(
        name="Updated",
        description="d",
        project="demo",
        icon_url="i",
        yaml_config=violating_yaml,
        mode=WorkflowMode.SEQUENTIAL,
    )
    mode = MagicMock()
    mode.is_component_enabled.return_value = True
    with (
        patch("codemie.service.workflow_service.WorkflowService.get_workflow", return_value=workflow_config),
        patch("codemie.core.ability.Ability.can", return_value=True),
        patch("codemie.service.mcp.access_control.customer_config", mode),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.put(
                f"/v1/workflows/{workflow_config.id}", json=request.model_dump(), headers=request_header
            )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    # update_workflow's `except ValidationException: raise` lets the exception reach the
    # global domain_validation_exception_handler unchanged, which puts the message in
    # error.message and leaves error.details as None (unlike create_workflow's wrapping).
    assert "rogue" in response.json()["error"]["message"]
    assert "mcp_config_id" not in response.json()["error"]["message"]


@pytest.mark.asyncio
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
async def test_create_workflow_open_mode_allows_handwritten_mcp_server(mock_guardrails, request_header):
    """AC8: toggle off, same payload, save succeeds."""
    from codemie.core.workflow_models import CreateWorkflowRequest, WorkflowAssistant
    from codemie.rest_api.models.assistant import MCPServerDetails

    mock_guardrails.return_value = None
    request = CreateWorkflowRequest(
        name="Open Workflow",
        description="d",
        project="demo",
        icon_url="i",
        yaml_config=test_yaml_config,
        mode=WorkflowMode.SEQUENTIAL,
        assistants=[WorkflowAssistant(id="a1", mcp_servers=[MCPServerDetails(name="ok", command="npx", enabled=True)])],
        states=[],
    )
    mode = MagicMock()
    mode.is_component_enabled.return_value = False
    with (
        patch("codemie.service.mcp.access_control.customer_config", mode),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
        patch("codemie.service.workflow_service.WorkflowService.create_workflow", return_value=workflow_config_data),
        patch("codemie.service.workflow_service.WorkflowService.save_workflow_schema"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_with_report", return_value=_COMPILED),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post("/v1/workflows", json=request.model_dump(), headers=request_header)
    assert response.status_code == status.HTTP_200_OK


@pytest.mark.asyncio
async def test_create_workflow_rejects_invalid_category_ids(request_header):
    """category_service.validate_category_ids raises ValueError -> router returns 400."""
    with patch(
        "codemie.rest_api.routers.workflow.category_service.validate_category_ids",
        side_effect=ValueError("Invalid category IDs: ['bad-id']"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post(
                "/v1/workflows",
                json={"name": "w", "description": "d", "project": "demo", "categories": ["bad-id"]},
                headers=request_header,
            )
    assert response.status_code == 400


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can")
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
async def test_update_workflow_rejects_invalid_category_ids(
    mock_get_wf, mock_ability, workflow_config, update_workflow_request, request_header
):
    mock_get_wf.return_value = workflow_config
    mock_ability.return_value = True
    with (
        patch(
            "codemie.rest_api.routers.workflow.category_service.validate_category_ids",
            side_effect=ValueError("Invalid category IDs: ['bad-id']"),
        ) as mock_validate,
        patch("codemie.rest_api.routers.workflow._run_pre_persist_update_validation"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.put(
                f"/v1/workflows/{workflow_config.id}",
                json={**update_workflow_request.model_dump(mode="json"), "categories": ["bad-id"]},
                headers=request_header,
            )
    mock_validate.assert_called_once_with(["bad-id"])
    assert response.status_code == 400
    assert "Invalid category IDs" in response.text


@pytest.mark.asyncio
async def test_create_workflow_dedupes_categories(request_header):
    """Router saves the de-duplicated list returned by validate_category_ids."""
    with (
        patch(
            "codemie.rest_api.routers.workflow.category_service.validate_category_ids", return_value=["a", "b"]
        ) as mock_validate,
        patch(
            "codemie.rest_api.routers.workflow.WorkflowExecutor.validate_workflow_with_report", return_value=_COMPILED
        ),
        patch("codemie.rest_api.routers.workflow.workflow_service.create_workflow") as mock_create,
    ):
        mock_create.side_effect = RuntimeError("stop")
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            await ac.post(
                "/v1/workflows",
                json={"name": "w", "description": "d", "project": "demo", "categories": ["a", "a", "b"]},
                headers=request_header,
            )
    mock_validate.assert_called_once_with(["a", "a", "b"])
    assert mock_create.call_args.args[0].categories == ["a", "b"]


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can")
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
async def test_update_workflow_dedupes_categories(
    mock_get_wf, mock_ability, workflow_config, update_workflow_request, request_header
):
    mock_get_wf.return_value = workflow_config
    mock_ability.return_value = True
    with (
        patch(
            "codemie.rest_api.routers.workflow.category_service.validate_category_ids", return_value=["a", "b"]
        ) as mock_validate,
        patch("codemie.rest_api.routers.workflow._run_pre_persist_update_validation"),
        patch("codemie.service.workflow_service.WorkflowService.update_workflow") as mock_update,
    ):
        mock_update.side_effect = RuntimeError("stop")
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            await ac.put(
                f"/v1/workflows/{workflow_config.id}",
                json={**update_workflow_request.model_dump(mode="json"), "categories": ["a", "a", "b"]},
                headers=request_header,
            )
    mock_validate.assert_called_once_with(["a", "a", "b"])
    assert mock_update.call_args.args[1].categories == ["a", "b"]


@pytest.mark.asyncio
@pytest.mark.parametrize("categories, expected", [(None, None), ([], [])])
@patch("codemie.core.ability.Ability.can")
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
async def test_update_workflow_categories_omitted_vs_empty(
    mock_get_wf, mock_ability, categories, expected, workflow_config, update_workflow_request, request_header
):
    """Omitted categories stay None (stored value preserved); an explicit [] stays [] (clears)."""
    mock_get_wf.return_value = workflow_config
    mock_ability.return_value = True
    payload = update_workflow_request.model_dump(mode="json")
    payload.pop("categories")
    if categories is not None:
        payload["categories"] = categories
    with (
        patch("codemie.rest_api.routers.workflow._run_pre_persist_update_validation"),
        patch("codemie.service.workflow_service.WorkflowService.update_workflow") as mock_update,
    ):
        mock_update.side_effect = RuntimeError("stop")
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            await ac.put(f"/v1/workflows/{workflow_config.id}", json=payload, headers=request_header)
    assert mock_update.call_args.args[1].categories == expected


@pytest.mark.asyncio
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
async def test_create_workflow_preserves_unavailable_assistant_models(
    mock_get_guardrail_assignments, create_workflow_request, request_header
):
    restricted_project = MagicMock(allowed_models=["project-default"], default_model="project-default")
    with (
        patch("codemie.core.models.Application.get_by_id", return_value=restricted_project),
        patch(
            "codemie.service.llm.model_availability_service.customer_config",
            is_feature_enabled=MagicMock(return_value=True),
        ),
        patch(
            "codemie.service.workflow_service.WorkflowService.create_workflow",
            return_value=workflow_config_data,
        ) as create_workflow,
        patch(
            "codemie.service.workflow_service.WorkflowService.save_workflow_schema",
        ),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch(
            "codemie.workflows.workflow.WorkflowExecutor.validate_workflow_with_report", return_value=_COMPILED
        ) as workflow_executor,
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        mock_get_guardrail_assignments.return_value = None

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post("/v1/workflows", json=create_workflow_request.model_dump(), headers=request_header)
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["message"] == "Workflow created successfully"
        assert response.json()["data"] == workflow_config_data.model_dump()

        saved_config = create_workflow.call_args.args[0]
        assert [assistant.model for assistant in saved_config.assistants] == ["gpt-4o-2024-11-20"] * 3
        assert all(assistant.model not in restricted_project.allowed_models for assistant in saved_config.assistants)
        workflow_executor.assert_called_once()


# ---- Script step owner-integration warning does not depend on the global state ----


_SCRIPT_STEP_WARNING = {
    "kind": "tool_access_owner_integration",
    "step_id": "s1",
    "tool_name": "t",
    "integration_alias": "a",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("is_global", [True, False])
@patch("codemie.core.ability.Ability.can", return_value=True)
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
async def test_update_workflow_script_step_warning_ignores_global_state(
    mock_get_guardrail_assignments, mock_get_wf, _mock_ability, is_global, update_workflow_request, request_header
):
    mock_get_guardrail_assignments.return_value = None
    existing = WorkflowConfig(
        id="workflow_123",
        name="Existing",
        description="d",
        yaml_config=test_yaml_config,
        project="demo",
        is_global=is_global,
    )
    mock_get_wf.return_value = existing

    with (
        patch("codemie.service.workflow_service.WorkflowService.update_workflow", return_value=workflow_config_data),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_with_report", return_value=_COMPILED),
        patch("codemie.service.workflow.save_validation._marketplace_service"),
        patch("codemie.service.workflow_service.WorkflowService.save_workflow_schema"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
        patch("codemie.service.workflow.save_validation.contract_linking_enabled", return_value=True),
        patch("codemie.service.workflow.save_validation.collect_consumer_slot_integration_warnings", return_value=[]),
        patch(
            "codemie.service.workflow.save_validation.collect_tool_access_owner_integration_warnings",
            return_value=[_SCRIPT_STEP_WARNING],
        ),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.put(
                f"/v1/workflows/{existing.id}", json=update_workflow_request.model_dump(), headers=request_header
            )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["warnings"] == [_SCRIPT_STEP_WARNING]


@pytest.mark.asyncio
@pytest.mark.parametrize("is_global", [True, False])
@patch("codemie.core.ability.Ability.can", return_value=True)
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
async def test_validate_workflow_script_step_warning_ignores_global_state(
    mock_get_wf, _mock_ability, is_global, update_workflow_request, request_header
):
    existing = WorkflowConfig(
        id="workflow_123",
        name="Existing",
        description="d",
        yaml_config=test_yaml_config,
        project="demo",
        is_global=is_global,
    )
    mock_get_wf.return_value = existing

    with (
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_with_report", return_value=_COMPILED),
        patch("codemie.service.workflow.save_validation._marketplace_service"),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
        patch("codemie.service.workflow.save_validation.contract_linking_enabled", return_value=True),
        patch("codemie.service.workflow.save_validation.collect_consumer_slot_integration_warnings", return_value=[]),
        patch(
            "codemie.service.workflow.save_validation.collect_tool_access_owner_integration_warnings",
            return_value=[_SCRIPT_STEP_WARNING],
        ),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post(
                f"/v1/workflows/{existing.id}/validate",
                json=update_workflow_request.model_dump(),
                headers=request_header,
            )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["warnings"] == [_SCRIPT_STEP_WARNING]


from types import SimpleNamespace  # noqa: E402

from codemie.rest_api.routers.workflow import get_prebuilt_workflows  # noqa: E402


def _pre(name: str, description: str):
    return SimpleNamespace(name=name, description=description, categories=[], created_by=None)


class TestGetPrebuiltWorkflowsSearchRelevance:
    """Prebuilt workflow list covers name+description and orders name-matches first."""

    @patch("codemie.rest_api.routers.workflow.workflow_service")
    def test_name_matches_come_before_description_only_matches(self, mock_svc):
        mock_svc.get_prebuilt_workflows.return_value = [
            _pre(
                "Green Grid Planner",
                "Plans smart grids; considers solar sources.",
            ),
            _pre(
                "Solar Panel Planner Workflow",
                "Automates PV project planning steps.",
            ),
            _pre(
                "Renewable Energy Analyzer",
                "A workflow that includes solar energy analysis.",
            ),
            _pre(
                "Solar Wind Analytics Workflow",
                "Analyzes stellar plasma streams.",
            ),
        ]
        result = get_prebuilt_workflows(filters='{"search": "solar"}')
        assert [t.name for t in result] == [
            "Solar Panel Planner Workflow",
            "Solar Wind Analytics Workflow",
            "Green Grid Planner",
            "Renewable Energy Analyzer",
        ]

    @patch("codemie.rest_api.routers.workflow.workflow_service")
    def test_description_only_match_is_included(self, mock_svc):
        mock_svc.get_prebuilt_workflows.return_value = [
            _pre("Green Grid Planner", "Considers solar sources."),
        ]
        assert [t.name for t in get_prebuilt_workflows(filters='{"search": "solar"}')] == ["Green Grid Planner"]

    @patch("codemie.rest_api.routers.workflow.workflow_service")
    def test_empty_filters_returns_everything(self, mock_svc):
        items = [_pre("A", "a"), _pre("B", "b")]
        mock_svc.get_prebuilt_workflows.return_value = items
        assert get_prebuilt_workflows(filters=None) == items

    @patch("codemie.rest_api.routers.workflow.workflow_service")
    def test_name_key_still_supported(self, mock_svc):
        # Router accepts either "search" or "name" for backward compat.
        mock_svc.get_prebuilt_workflows.return_value = [
            _pre("Solar A", "x"),
            _pre("Renewable", "solar"),
        ]
        result = get_prebuilt_workflows(filters='{"name": "solar"}')
        assert [t.name for t in result] == ["Solar A", "Renewable"]


ICON_UPLOAD_PATH = "/v1/workflows/icon"
ICON_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


@pytest.fixture
def icon_user_override():
    app.dependency_overrides[workflow_router.authenticate] = lambda: user
    yield
    app.dependency_overrides = {}


@pytest.fixture
def icon_repo(mocker):
    factory = mocker.patch("codemie.service.workflow_icon_service.FileRepositoryFactory")
    repo = MagicMock()
    repo.write_file.return_value = FileObject(
        name="workflow-icons/x.png", mime_type="image/png", owner=config.CODEMIE_STORAGE_BUCKET_NAME
    )
    factory.get_current_repository.return_value = repo
    return repo


def test_upload_workflow_icon_rejects_gif_with_type_message(icon_user_override, icon_repo):
    response = client.post(ICON_UPLOAD_PATH, files={"file": ("icon.gif", b"GIF89a", "image/gif")})

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "type" in response.text.lower()
    icon_repo.write_file.assert_not_called()


def test_upload_workflow_icon_rejects_oversize_png_with_size_message(icon_user_override, icon_repo):
    oversize = ICON_PNG + b"\x00" * (512 * 1024)

    response = client.post(ICON_UPLOAD_PATH, files={"file": ("icon.png", oversize, "image/png")})

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "size" in response.text.lower()
    icon_repo.write_file.assert_not_called()


def test_upload_workflow_icon_rejects_extension_that_contradicts_declared_type(icon_user_override, icon_repo):
    response = client.post(ICON_UPLOAD_PATH, files={"file": ("icon.gif", ICON_PNG, "image/png")})

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "type" in response.text.lower()
    icon_repo.write_file.assert_not_called()


def test_upload_workflow_icon_stores_valid_png_and_returns_file_url(icon_user_override, icon_repo):
    response = client.post(ICON_UPLOAD_PATH, files={"file": ("icon.png", ICON_PNG, "image/png")})

    assert response.status_code == status.HTTP_200_OK
    stored = FileObject.from_encoded_url(response.json()["file_url"])
    assert stored.name.startswith("workflow-icons/")
    assert stored.owner == config.CODEMIE_STORAGE_BUCKET_NAME


def test_upload_workflow_icon_requires_authentication(icon_repo):
    app.dependency_overrides = {}

    response = client.post(ICON_UPLOAD_PATH, files={"file": ("icon.png", ICON_PNG, "image/png")})

    assert response.status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN)
    icon_repo.write_file.assert_not_called()


NAMESPACE_ICON_NAME = "workflow-icons/" + "a" * 32 + ".png"


def _namespace_icon_url(name: str = NAMESPACE_ICON_NAME) -> str:
    return FileObject(name=name, mime_type="image/png", owner=config.CODEMIE_STORAGE_BUCKET_NAME).to_encoded_url()


@pytest.fixture
def icon_store(mocker):
    factory = mocker.patch("codemie.service.workflow_icon_service.FileRepositoryFactory")
    repo = MagicMock()
    factory.get_current_repository.return_value = repo
    return repo


def test_create_workflow_rejects_missing_namespace_icon(icon_user_override, icon_store, create_workflow_request):
    icon_store.read_file.side_effect = FileNotFoundError(NAMESPACE_ICON_NAME)
    request = create_workflow_request.model_copy(update={"icon_url": _namespace_icon_url()})

    with (
        patch("codemie.service.workflow_service.WorkflowService.create_workflow") as mock_create,
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        response = client.post("/v1/workflows", json=request.model_dump())

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "icon" in response.text.lower()
    mock_create.assert_not_called()


@pytest.mark.asyncio
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
async def test_create_workflow_accepts_existing_namespace_icon(
    mock_get_guardrail_assignments, create_workflow_request, request_header, icon_store
):
    mock_get_guardrail_assignments.return_value = None
    request = create_workflow_request.model_copy(update={"icon_url": _namespace_icon_url()})

    with (
        patch("codemie.service.workflow_service.WorkflowService.create_workflow", return_value=workflow_config_data),
        patch("codemie.service.workflow_service.WorkflowService.save_workflow_schema"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_with_report", return_value=_COMPILED),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
        patch("codemie.rest_api.routers.workflow.WorkflowConfig.get_by_icon_url", return_value=[]),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post("/v1/workflows", json=request.model_dump(), headers=request_header)

    assert response.status_code == status.HTTP_200_OK
    icon_store.read_file.assert_called_once_with(NAMESPACE_ICON_NAME, config.CODEMIE_STORAGE_BUCKET_NAME)


def test_validate_workflow_icon_url_rejects_icon_referenced_only_by_unreadable_workflows() -> None:
    with (
        patch("codemie.core.workflow_models.workflow_config.WorkflowIconService.exists", return_value=True),
        patch("codemie.rest_api.routers.workflow.WorkflowConfig.get_by_icon_url", return_value=[MagicMock()]),
        patch("codemie.core.workflow_models.workflow_config.Ability") as ability,
    ):
        ability.return_value.can.return_value = False
        with pytest.raises(ExtendedHTTPException):
            WorkflowConfig.validate_icon_url(_namespace_icon_url(), MagicMock())


@pytest.mark.asyncio
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
async def test_create_workflow_saves_plain_https_icon_unchanged(
    mock_get_guardrail_assignments, create_workflow_request, request_header, icon_store
):
    mock_get_guardrail_assignments.return_value = None
    request = create_workflow_request.model_copy(update={"icon_url": "https://example.com/icon.png"})

    with (
        patch("codemie.service.workflow_service.WorkflowService.create_workflow", return_value=workflow_config_data),
        patch("codemie.service.workflow_service.WorkflowService.save_workflow_schema"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_with_report", return_value=_COMPILED),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post("/v1/workflows", json=request.model_dump(), headers=request_header)

    assert response.status_code == status.HTTP_200_OK
    icon_store.read_file.assert_not_called()


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can", return_value=True)
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
async def test_update_workflow_rejects_missing_namespace_icon(
    mock_get_wf, mock_ability, workflow_config, update_workflow_request, request_header, icon_store
):
    mock_get_wf.return_value = workflow_config
    icon_store.read_file.side_effect = FileNotFoundError(NAMESPACE_ICON_NAME)
    request = update_workflow_request.model_copy(update={"icon_url": _namespace_icon_url()})

    with (
        patch("codemie.service.workflow_service.WorkflowService.update_workflow") as mock_update,
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.put(
                f"/v1/workflows/{workflow_config.id}", json=request.model_dump(), headers=request_header
            )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "icon" in response.text.lower()
    mock_update.assert_not_called()


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can", return_value=False)
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
async def test_update_workflow_viewer_cannot_change_icon(
    mock_get_wf, mock_ability, workflow_config, update_workflow_request, request_header, icon_store
):
    mock_get_wf.return_value = workflow_config
    request = update_workflow_request.model_copy(update={"icon_url": _namespace_icon_url()})

    with (
        patch("codemie.service.workflow_service.WorkflowService.update_workflow") as mock_update,
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.put(
                f"/v1/workflows/{workflow_config.id}", json=request.model_dump(), headers=request_header
            )

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    mock_update.assert_not_called()
    icon_store.read_file.assert_not_called()


def test_create_workflow_rejects_bucket_icon_outside_namespace(icon_user_override, icon_store, create_workflow_request):
    request = create_workflow_request.model_copy(update={"icon_url": _namespace_icon_url("memory/snapshot.json")})

    with (
        patch("codemie.service.workflow_service.WorkflowService.create_workflow") as mock_create,
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        response = client.post("/v1/workflows", json=request.model_dump())

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "icon" in response.text.lower()
    mock_create.assert_not_called()


def test_create_workflow_rejects_private_user_file_as_icon(icon_user_override, icon_store, create_workflow_request):
    private_url = FileObject(name="notes/private.png", mime_type="image/png", owner="user-1").to_encoded_url()
    request = create_workflow_request.model_copy(update={"icon_url": private_url})

    with (
        patch("codemie.service.workflow_service.WorkflowService.create_workflow") as mock_create,
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    ):
        response = client.post("/v1/workflows", json=request.model_dump())

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "invalid workflow icon" in response.text.lower()
    mock_create.assert_not_called()


@pytest.mark.asyncio
@patch("codemie.core.ability.Ability.can", return_value=True)
@patch("codemie.service.workflow_service.WorkflowService.get_workflow")
async def test_update_workflow_keeps_unchanged_stale_icon_url(
    mock_get_wf, mock_ability, workflow_config, update_workflow_request, request_header, icon_store
):
    stale_url = _namespace_icon_url()
    workflow_config.icon_url = stale_url
    mock_get_wf.return_value = workflow_config
    icon_store.read_file.side_effect = FileNotFoundError(NAMESPACE_ICON_NAME)
    request = update_workflow_request.model_copy(update={"icon_url": stale_url})

    with patch("codemie.rest_api.routers.workflow.project_access_check"):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.put(
                f"/v1/workflows/{workflow_config.id}", json=request.model_dump(), headers=request_header
            )

    assert "referenced icon" not in response.text
    icon_store.read_file.assert_not_called()


# ---------------------------------------------------------------------------------------------------------------------
# Save pipeline wiring (EPMCDME-16504, T7): create, update and the saved dry-run share prepare -> validate
# ---------------------------------------------------------------------------------------------------------------------

_SAVE_VALIDATION = "codemie.service.workflow.save_validation"
_PRODUCER = '{"type":"object","properties":{"x":{"type":"string"}},"required":["x"]}'
_NEEDS_X = '{"type":"object","properties":{"x":{"type":"string"}},"required":["x"]}'
_CUSTOM_MCP = {"name": "srv", "use_custom_config": True, "config": {"command": "npx", "args": []}}


def _contract_yaml(*, declared_need: bool) -> str:
    """s1 produces x, s2 removes it and c1 needs it: a declared need blocks, a placeholder read only warns."""
    consumer = {"id": "c1", "assistant_id": "a1", "next": {"state_id": "end"}}
    if declared_need:
        consumer["input_schema"] = _NEEDS_X
    else:
        consumer.update({"task": "use {{ x }}", "resolve_dynamic_values_in_prompt": True})
    return yaml.safe_dump(
        {
            "assistants": [{"id": "a1", "system_prompt": "do it"}],
            "states": [
                {"id": "s1", "assistant_id": "a1", "output_schema": _PRODUCER, "next": {"state_id": "s2"}},
                {"id": "s2", "assistant_id": "a1", "next": {"state_id": "c1", "reset_keys_in_context_store": ["x"]}},
                consumer,
            ],
        }
    )


def _enter_pipeline_patches(stack: ExitStack, *, flag: bool) -> None:
    """Real prepare/validate with the flag set; only persistence, catalog and resource lookups are stubbed."""
    stack.enter_context(patch.object(config, "WORKFLOW_CONTRACT_LINKING_ENABLED", flag))
    for target, kwargs in (
        ("codemie.service.workflow_service.WorkflowService.create_workflow", {"return_value": workflow_config_data}),
        ("codemie.service.workflow_service.WorkflowService.update_workflow", {"return_value": workflow_config_data}),
        ("codemie.service.workflow_service.WorkflowService.get_workflow", {"return_value": workflow_config_data}),
        ("codemie.service.workflow_service.WorkflowService.save_workflow_schema", {}),
        ("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw", {}),
        ("codemie.workflows.workflow.validate_workflow_config_resources_availability", {}),
        (
            "codemie.workflows.workflow.WorkflowExecutor.create_executor",
            {"return_value": MagicMock(_init_workflow=MagicMock(return_value=None))},
        ),
        ("codemie.core.ability.Ability.can", {"return_value": True}),
        ("codemie.rest_api.routers.workflow.project_access_check", {}),
        (
            "codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments",
            {"return_value": None},
        ),
        (f"{_SAVE_VALIDATION}.llm_service.get_allowed_chat_models", {"return_value": []}),
        (f"{_SAVE_VALIDATION}._get_project_for_workflow", {"return_value": None}),
        (f"{_SAVE_VALIDATION}.collect_consumer_slot_integration_warnings", {"return_value": []}),
        (f"{_SAVE_VALIDATION}.collect_tool_access_owner_integration_warnings", {"return_value": []}),
    ):
        stack.enter_context(patch(target, **kwargs))


async def _send(method: str, url: str, body: dict, headers: dict, **params):
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        return await ac.request(method, url, json=body, headers=headers, params=params)


def _create_body(create_workflow_request, yaml_text: str, **extra) -> dict:
    return {**create_workflow_request.model_copy(update={"yaml_config": yaml_text}).model_dump(), **extra}


def _update_body(update_workflow_request, yaml_text: str) -> dict:
    return update_workflow_request.model_copy(update={"yaml_config": yaml_text}).model_dump()


@pytest.mark.asyncio
async def test_create_flag_on_unsatisfied_input_contract_is_rejected_with_the_contract_envelope(
    create_workflow_request, request_header
):
    with ExitStack() as stack:
        _enter_pipeline_patches(stack, flag=True)
        response = await _send(
            "POST",
            "/v1/workflows",
            _create_body(create_workflow_request, _contract_yaml(declared_need=True)),
            request_header,
            error_format="json",
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    details = response.json()["error"]["details"]
    assert details["errors"][0]["config_path"] == "input_schema.properties.x"
    assert "coverage" in details
    assert "warnings" in details
    assert "warnings_truncated" not in details


@pytest.mark.asyncio
async def test_update_flag_on_clean_save_returns_coverage_and_the_contract_warning(
    update_workflow_request, request_header
):
    with ExitStack() as stack:
        _enter_pipeline_patches(stack, flag=True)
        response = await _send(
            "PUT",
            f"/v1/workflows/{workflow_config_data.id}",
            _update_body(update_workflow_request, _contract_yaml(declared_need=False)),
            request_header,
        )

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["coverage"]["analysed"] is True
    assert [w["kind"] for w in body["warnings"]] == ["contract_validation"]
    assert "warnings_truncated" not in body


@pytest.mark.asyncio
async def test_update_flag_on_reports_the_number_of_warnings_the_cap_cut(update_workflow_request, request_header):
    cut = ContractIssues([], [{"kind": "contract_validation"}], {"analysed": True}, 50)
    with ExitStack() as stack:
        _enter_pipeline_patches(stack, flag=True)
        stack.enter_context(patch(f"{_SAVE_VALIDATION}.build_contract_issues", return_value=cut))
        response = await _send(
            "PUT",
            f"/v1/workflows/{workflow_config_data.id}",
            _update_body(update_workflow_request, _contract_yaml(declared_need=False)),
            request_header,
        )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["warnings_truncated"] == 50


@pytest.mark.asyncio
async def test_saved_dry_run_flag_on_returns_coverage_and_the_contract_warning(update_workflow_request, request_header):
    with ExitStack() as stack:
        _enter_pipeline_patches(stack, flag=True)
        response = await _send(
            "POST",
            f"/v1/workflows/{workflow_config_data.id}/validate",
            _update_body(update_workflow_request, _contract_yaml(declared_need=False)),
            request_header,
        )

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["message"] == "Workflow configuration is valid"
    assert body["coverage"]["analysed"] is True
    assert [w["kind"] for w in body["warnings"]] == ["contract_validation"]
    assert "warnings_truncated" not in body


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["create", "update", "validate"])
async def test_flag_off_bodies_carry_neither_coverage_nor_warnings_truncated(
    route, create_workflow_request, update_workflow_request, request_header
):
    yaml_text = _contract_yaml(declared_need=False)
    with ExitStack() as stack:
        _enter_pipeline_patches(stack, flag=False)
        if route == "create":
            response = await _send(
                "POST", "/v1/workflows", _create_body(create_workflow_request, yaml_text), request_header
            )
        else:
            suffix = "/validate" if route == "validate" else ""
            method = "POST" if route == "validate" else "PUT"
            response = await _send(
                method,
                f"/v1/workflows/{workflow_config_data.id}{suffix}",
                _update_body(update_workflow_request, yaml_text),
                request_header,
            )

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert "coverage" not in body
    assert "warnings_truncated" not in body
    assert body["warnings"] == []


@pytest.mark.asyncio
async def test_create_in_restricted_mcp_mode_surfaces_the_governance_refusal(create_workflow_request, request_header):
    body = _create_body(
        create_workflow_request,
        _contract_yaml(declared_need=False),
        assistants=[{"id": "a1", "mcp_servers": [_CUSTOM_MCP]}],
    )
    with ExitStack() as stack:
        _enter_pipeline_patches(stack, flag=False)
        customer = stack.enter_context(patch("codemie.service.mcp.access_control.customer_config"))
        customer.is_component_enabled.side_effect = lambda name: name == "mcpCustomServersDisabled"
        response = await _send("POST", "/v1/workflows", body, request_header)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    message = response.json()["error"]["message"]
    assert "custom server" in message
    assert message != "Workflow Configuration error"


@pytest.mark.asyncio
async def test_create_database_error_during_validation_is_a_503(create_workflow_request, request_header):
    with ExitStack() as stack:
        _enter_pipeline_patches(stack, flag=False)
        stack.enter_context(patch(f"{_SAVE_VALIDATION}.validate", side_effect=SQLAlchemyError("db down")))
        response = await _send(
            "POST",
            "/v1/workflows",
            _create_body(create_workflow_request, _contract_yaml(declared_need=False)),
            request_header,
        )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["error"]["message"] == "Workflow database is unavailable"
    assert "db down" not in response.text


# ---------------------------------------------------------------------------------------------------------------------
# POST /v1/workflows/validate (EPMCDME-16504, T8): pre-save dry-run of a workflow that does not exist yet
# ---------------------------------------------------------------------------------------------------------------------
_VALIDATE_NEW = "/v1/workflows/validate"


def _validate_new_body(yaml_text: str, **extra) -> dict:
    """What a UI sends before the user has named the workflow: no name, no description."""
    return {"project": "demo", "yaml_config": yaml_text, **extra}


@pytest.mark.asyncio
async def test_validate_new_workflow_without_name_or_description_returns_coverage_and_saves_nothing(request_header):
    with ExitStack() as stack:
        _enter_pipeline_patches(stack, flag=True)
        create = stack.enter_context(patch("codemie.service.workflow_service.WorkflowService.create_workflow"))
        update = stack.enter_context(patch("codemie.service.workflow_service.WorkflowService.update_workflow"))
        response = await _send(
            "POST", _VALIDATE_NEW, _validate_new_body(_contract_yaml(declared_need=False)), request_header
        )

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["message"] == "Workflow configuration is valid"
    assert body["coverage"]["analysed"] is True
    assert [w["kind"] for w in body["warnings"]] == ["contract_validation"]
    assert "warnings_truncated" not in body
    create.assert_not_called()
    update.assert_not_called()


@pytest.mark.asyncio
async def test_validate_new_workflow_flag_off_carries_neither_coverage_nor_warnings_truncated(request_header):
    with ExitStack() as stack:
        _enter_pipeline_patches(stack, flag=False)
        response = await _send(
            "POST", _VALIDATE_NEW, _validate_new_body(_contract_yaml(declared_need=False)), request_header
        )

    assert response.status_code == status.HTTP_200_OK
    assert "coverage" not in response.json()
    assert "warnings_truncated" not in response.json()


@pytest.mark.asyncio
async def test_validate_new_workflow_rejects_an_unsatisfied_contract_with_the_envelope(request_header):
    with ExitStack() as stack:
        _enter_pipeline_patches(stack, flag=True)
        response = await _send(
            "POST",
            _VALIDATE_NEW,
            _validate_new_body(_contract_yaml(declared_need=True)),
            request_header,
            error_format="json",
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    details = response.json()["error"]["details"]
    assert details["error_type"] == "contract_validation"
    assert details["errors"][0]["config_path"] == "input_schema.properties.x"
    assert "coverage" in details


@pytest.mark.asyncio
async def test_validate_new_workflow_for_a_non_member_is_refused_before_any_lookup(request_header):
    refusal = ExtendedHTTPException(
        code=status.HTTP_403_FORBIDDEN, message="Access denied", details="No access to 'demo'.", help=""
    )
    with ExitStack() as stack:
        _enter_pipeline_patches(stack, flag=True)
        stack.enter_context(patch("codemie.rest_api.routers.workflow.project_access_check", side_effect=refusal))
        prepare = stack.enter_context(patch(f"{_SAVE_VALIDATION}.prepare"))
        validate = stack.enter_context(patch(f"{_SAVE_VALIDATION}.validate"))
        response = await _send(
            "POST", _VALIDATE_NEW, _validate_new_body(_contract_yaml(declared_need=False)), request_header
        )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    prepare.assert_not_called()
    validate.assert_not_called()


@pytest.mark.asyncio
async def test_validate_new_workflow_autonomous_mode_is_gone_before_any_lookup(request_header):
    with ExitStack() as stack:
        _enter_pipeline_patches(stack, flag=True)
        prepare = stack.enter_context(patch(f"{_SAVE_VALIDATION}.prepare"))
        response = await _send(
            "POST",
            _VALIDATE_NEW,
            _validate_new_body(_contract_yaml(declared_need=False), mode="Autonomous", supervisor_prompt="x"),
            request_header,
        )

    assert response.status_code == status.HTTP_410_GONE
    prepare.assert_not_called()


@pytest.mark.asyncio
async def test_validate_new_workflow_in_restricted_mcp_mode_refuses_a_raw_request_custom_server(request_header):
    body = _validate_new_body(
        _contract_yaml(declared_need=False), assistants=[{"id": "a1", "mcp_servers": [_CUSTOM_MCP]}]
    )
    with ExitStack() as stack:
        _enter_pipeline_patches(stack, flag=False)
        customer = stack.enter_context(patch("codemie.service.mcp.access_control.customer_config"))
        customer.is_component_enabled.side_effect = lambda name: name == "mcpCustomServersDisabled"
        response = await _send("POST", _VALIDATE_NEW, body, request_header)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    message = response.json()["error"]["message"]
    assert "custom server" in message
    assert message != "Workflow Configuration error"


@pytest.mark.asyncio
async def test_validate_new_workflow_database_error_is_a_safe_503(request_header):
    with ExitStack() as stack:
        _enter_pipeline_patches(stack, flag=False)
        stack.enter_context(patch(f"{_SAVE_VALIDATION}.validate", side_effect=SQLAlchemyError("db down")))
        response = await _send(
            "POST", _VALIDATE_NEW, _validate_new_body(_contract_yaml(declared_need=False)), request_header
        )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert "db down" not in response.text


@pytest.mark.asyncio
async def test_validate_new_workflow_null_mode_is_a_422_and_leaves_the_table_flag_on(request_header):
    from codemie.core.workflow_models import WorkflowConfig

    with ExitStack() as stack:
        _enter_pipeline_patches(stack, flag=False)
        response = await _send(
            "POST", _VALIDATE_NEW, _validate_new_body(_contract_yaml(declared_need=False), mode=None), request_header
        )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert WorkflowConfig.model_config.get("table") is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,expected_status", [(SQLAlchemyError("db down"), 503), (RuntimeError("model lookup failed"), 400)]
)
async def test_validate_new_workflow_failure_while_preparing_the_candidate_is_classified(
    request_header, failure, expected_status
):
    with ExitStack() as stack:
        _enter_pipeline_patches(stack, flag=False)
        stack.enter_context(patch(f"{_SAVE_VALIDATION}.prepare", side_effect=failure))
        response = await _send(
            "POST", _VALIDATE_NEW, _validate_new_body(_contract_yaml(declared_need=False)), request_header
        )

    assert response.status_code == expected_status
    assert response.json()["error"]["message"] == (
        "Workflow database is unavailable" if expected_status == 503 else "Workflow Configuration error"
    )


def _openapi_response_schema(path: str, method: str) -> dict:
    schema = app.openapi()
    ref = schema["paths"][path][method]["responses"]["200"]["content"]["application/json"]["schema"]
    return schema["components"]["schemas"][ref["$ref"].rsplit("/", 1)[-1]]


@pytest.mark.parametrize(
    "path, method",
    [
        ("/v1/workflows", "post"),
        ("/v1/workflows/{workflow_id}", "put"),
        ("/v1/workflows/validate", "post"),
        ("/v1/workflows/{workflow_id}/validate", "post"),
    ],
)
def test_openapi_documents_the_save_and_dry_run_response_fields(path, method):
    properties = _openapi_response_schema(path, method)["properties"]

    assert {"warnings", "coverage", "warnings_truncated"} <= set(properties)


headroom_yaml_config = """
headroom:
  enabled: true
  strategy: aggressive
assistants:
  - id: dev
    assistant_id: d98bd4b7-e8b9-4bb9-92d8-9fbc19b250b0
    model: 'gpt-4o-2024-11-20'
    headroom:
      enabled: false
states:
  - id: dev
    assistant_id: dev
    task: do it
    next:
      state_id: end
"""

headroom_removed_yaml_config = headroom_yaml_config.replace(
    "headroom:\n  enabled: true\n  strategy: aggressive\n", ""
).replace("    headroom:\n      enabled: false\n", "")

malformed_headroom_yaml_config = headroom_yaml_config.replace("strategy: aggressive", "strategy: turbo")


def _headroom_write_patches(catalog=()):
    """Patches shared by the headroom POST/PUT tests; the first two entered contexts are the service writes."""
    return (
        patch("codemie.service.workflow_service.WorkflowService.save_workflow_schema"),
        patch("codemie.workflows.workflow.WorkflowExecutor.validate_workflow_and_draw"),
        patch("codemie.workflows.workflow.validate_workflow_config_resources_availability"),
        patch(
            "codemie.workflows.workflow.WorkflowExecutor.create_executor",
            return_value=MagicMock(_init_workflow=MagicMock(return_value=None)),
        ),
        patch(f"{_SAVE_VALIDATION}.llm_service.get_allowed_chat_models", return_value=list(catalog)),
        patch(f"{_SAVE_VALIDATION}._get_project_for_workflow", return_value=None),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
    )


async def _post_workflow(create_workflow_request, request_header, yaml_text, catalog=()):
    from contextlib import ExitStack

    request = create_workflow_request.model_copy(update={"yaml_config": yaml_text})
    with ExitStack() as stack:
        create_workflow = stack.enter_context(
            patch("codemie.service.workflow_service.WorkflowService.create_workflow", return_value=workflow_config_data)
        )
        stack.enter_context(
            patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
        )
        for p in _headroom_write_patches(catalog):
            stack.enter_context(p)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as ac:
            response = await ac.post("/v1/workflows", json=request.model_dump(), headers=request_header)
    return response, create_workflow


async def _put_workflow(workflow_config, update_workflow_request, request_header, yaml_text, catalog=()):
    from contextlib import ExitStack

    request = update_workflow_request.model_copy(update={"yaml_config": yaml_text})
    with ExitStack() as stack:
        stack.enter_context(
            patch("codemie.service.workflow_service.WorkflowService.get_workflow", return_value=workflow_config)
        )
        update_workflow = stack.enter_context(
            patch("codemie.service.workflow_service.WorkflowService.update_workflow", return_value=workflow_config_data)
        )
        stack.enter_context(patch("codemie.core.ability.Ability.can", return_value=True))
        guardrails = stack.enter_context(
            patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments")
        )
        guardrails.return_value = None
        for p in _headroom_write_patches(catalog):
            stack.enter_context(p)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as ac:
            response = await ac.put(
                f"/v1/workflows/{workflow_config.id}", json=request.model_dump(), headers=request_header
            )
    return response, update_workflow


@pytest.mark.asyncio
async def test_post_workflow_preserves_headroom_blocks(create_workflow_request, request_header):
    response, create_workflow = await _post_workflow(create_workflow_request, request_header, headroom_yaml_config)

    assert response.status_code == status.HTTP_200_OK
    stored = create_workflow.call_args.args[0]
    assert stored.yaml_config == headroom_yaml_config
    assert stored.headroom_config.enabled is True
    assert stored.headroom_config.strategy.value == "aggressive"
    assert stored.assistants[0].headroom.enabled is False


@pytest.mark.asyncio
async def test_put_workflow_preserves_headroom_blocks(workflow_config, update_workflow_request, request_header):
    response, update_workflow = await _put_workflow(
        workflow_config, update_workflow_request, request_header, headroom_yaml_config
    )

    assert response.status_code == status.HTTP_200_OK
    stored = update_workflow.call_args.args[1]
    assert stored.yaml_config == headroom_yaml_config
    assert stored.headroom_config.enabled is True
    assert stored.assistants[0].headroom.enabled is False


@pytest.mark.asyncio
async def test_put_workflow_headroom_survives_model_id_normalization(
    workflow_config, update_workflow_request, request_header
):
    catalog = [LLMModel(base_name="gpt-4o-2024-11-20", deployment_name="gpt-4o-deployment-x", enabled=True)]

    response, update_workflow = await _put_workflow(
        workflow_config, update_workflow_request, request_header, headroom_yaml_config, catalog
    )

    assert response.status_code == status.HTTP_200_OK
    persisted = yaml.safe_load(update_workflow.call_args.args[1].yaml_config)
    assert persisted["assistants"][0]["model"] == "gpt-4o-deployment-x"
    assert persisted["headroom"] == {"enabled": True, "strategy": "aggressive"}
    assert persisted["assistants"][0]["headroom"] == {"enabled": False}


@pytest.mark.asyncio
async def test_put_workflow_removing_headroom_clears_headroom_config(
    workflow_config, update_workflow_request, request_header
):
    response, update_workflow = await _put_workflow(
        workflow_config, update_workflow_request, request_header, headroom_removed_yaml_config
    )

    assert response.status_code == status.HTTP_200_OK
    stored = update_workflow.call_args.args[1]
    assert stored.headroom_config is None
    assert stored.assistants[0].headroom is None
    assert "headroom" not in stored.yaml_config


@pytest.mark.asyncio
async def test_put_workflow_malformed_headroom_returns_400(workflow_config, update_workflow_request, request_header):
    response, update_workflow = await _put_workflow(
        workflow_config, update_workflow_request, request_header, malformed_headroom_yaml_config
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["error"]["message"] == workflow_router.WORKFLOW_CONFIGURATION_ERROR
    update_workflow.assert_not_called()


@pytest.mark.asyncio
async def test_post_workflow_malformed_headroom_defers_to_validation(create_workflow_request, request_header):
    with patch(
        "codemie.workflows.workflow.WorkflowExecutor.validate_workflow_with_report",
        side_effect=ValueError("schema: headroom.strategy"),
    ) as validate:
        response, create_workflow = await _post_workflow(
            create_workflow_request, request_header, malformed_headroom_yaml_config
        )

    # Parsing failed and was deferred: yaml_config reaches validation untouched, and nothing is persisted.
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    validate.assert_called_once()
    assert validate.call_args.args[0].yaml_config == malformed_headroom_yaml_config
    create_workflow.assert_not_called()


@pytest.mark.asyncio
@patch("codemie.service.workflow_config.workflow_config_index_service.WorkflowConfigIndexService.run")
@pytest.mark.parametrize("raw_filters", ["5", '"text"', "[1, 2]", "true"])
async def test_list_workflows_rejects_non_object_filters_with_400(mock_index_workflows, request_header, raw_filters):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.get("/v1/workflows", params={"filters": raw_filters}, headers=request_header)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    mock_index_workflows.assert_not_called()


_YAML_WITH_UNAVAILABLE_LINK = """
assistants:
  - id: va
    model: gpt-4.1
    system_prompt: test
    mcp_servers:
      - name: gone
        enabled: true
        mcp_config_id: cfg-missing
states:
  - id: va
    assistant_id: va
    task: say ok
    next:
      state_id: end
"""


def _unavailable_link_request(assistants=None):
    from codemie.core.workflow_models import CreateWorkflowRequest

    return CreateWorkflowRequest(
        name="Unavailable Link",
        description="d",
        project="demo",
        icon_url="i",
        yaml_config=_YAML_WITH_UNAVAILABLE_LINK,
        mode=WorkflowMode.SEQUENTIAL,
        assistants=assistants or [],
        states=[],
    )


async def _post_unavailable_link_workflow(request_header, error_format, *, assistants=None, catalog_error=None):
    """POST /v1/workflows with a catalogue link whose entry is missing; returns (response, create_spy)."""
    request = _unavailable_link_request(assistants)
    mode = MagicMock()
    mode.is_component_enabled.return_value = False
    catalog = {"side_effect": catalog_error} if catalog_error else {"return_value": []}
    with (
        patch("codemie.service.mcp.access_control.customer_config", mode),
        patch("codemie.service.mcp.access_control.MCPConfig.get_by_ids", **catalog),
        patch("codemie.rest_api.routers.workflow.project_access_check"),
        patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments"),
        patch("codemie.service.workflow_service.WorkflowService.create_workflow") as create_spy,
        patch("codemie.workflows.workflow.WorkflowExecutor.create_executor"),
    ):
        create_spy.return_value = workflow_config_data
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post(
                f"/v1/workflows?error_format={error_format}", json=request.model_dump(), headers=request_header
            )
    return response, create_spy


@pytest.mark.asyncio
async def test_create_workflow_json_reports_unavailable_link_as_resource_validation(request_header):
    response, create_spy = await _post_unavailable_link_workflow(request_header, "json")

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    details = response.json()["error"]["details"]
    assert details["error_type"] == "resource_validation"
    errors = [e for e in details["errors"] if e.get("path") == "name"]
    assert len(errors) == 1
    assert errors[0]["state_id"] == "va"
    assert errors[0]["config_line"] == 7
    assert errors[0]["message"] == (
        "MCP server 'gone' is not available. Remove it, choose another server, or set `enabled: false`."
    )
    create_spy.assert_not_called()


@pytest.mark.asyncio
async def test_create_workflow_json_reports_entry_on_raw_and_parsed_candidates_once(request_header):
    from codemie.rest_api.models.assistant import MCPServerDetails

    raw = [
        WorkflowAssistant(
            id="va", mcp_servers=[MCPServerDetails(name="gone", enabled=True, mcp_config_id="cfg-missing")]
        )
    ]
    response, create_spy = await _post_unavailable_link_workflow(request_header, "json", assistants=raw)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    errors = response.json()["error"]["details"]["errors"]
    assert len([e for e in errors if e.get("path") == "name"]) == 1
    create_spy.assert_not_called()


@pytest.mark.asyncio
async def test_create_workflow_text_keeps_early_plain_catalogue_message(request_header):
    response, create_spy = await _post_unavailable_link_workflow(request_header, "string")

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "MCP server not available in the catalogue: 'gone'" in response.json()["error"]["message"]
    create_spy.assert_not_called()


@pytest.mark.asyncio
async def test_create_workflow_json_catalogue_read_failure_is_not_a_config_error(request_header):
    response, create_spy = await _post_unavailable_link_workflow(
        request_header, "json", catalog_error=RuntimeError("db down")
    )

    assert "resource_validation" not in response.text
    assert "Workflow Configuration error" not in response.text
    create_spy.assert_not_called()


@pytest.mark.asyncio
async def test_validate_endpoint_json_reports_unavailable_link(request_header, workflow_config):
    from codemie.core.workflow_models import UpdateWorkflowRequest

    request = UpdateWorkflowRequest(
        name="Updated",
        description="d",
        project="demo",
        icon_url="i",
        yaml_config=_YAML_WITH_UNAVAILABLE_LINK,
        mode=WorkflowMode.SEQUENTIAL,
    )
    mode = MagicMock()
    mode.is_component_enabled.return_value = False
    with (
        patch("codemie.service.workflow_service.WorkflowService.get_workflow", return_value=workflow_config),
        patch("codemie.core.ability.Ability.can", return_value=True),
        patch("codemie.service.mcp.access_control.customer_config", mode),
        patch("codemie.service.mcp.access_control.MCPConfig.get_by_ids", return_value=[]),
        patch("codemie.workflows.workflow.WorkflowExecutor.create_executor"),
        patch("codemie.rest_api.routers.workflow.GuardrailService.sync_guardrail_assignments_for_entity"),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post(
                f"/v1/workflows/{workflow_config.id}/validate?error_format=json",
                json=request.model_dump(),
                headers=request_header,
            )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    details = response.json()["error"]["details"]
    assert details["error_type"] == "resource_validation"
    assert [e["path"] for e in details["errors"] if e.get("path") == "name"] == ["name"]


_YAML_WITH_TOOL_NODE_MCP = """
tools:
  - id: mcp_tool
    tool: search
    mcp_server:
      name: ''
      enabled: true
      mcp_config_id: cfg-1
states:
  - id: call_tool
    tool_id: mcp_tool
    next:
      state_id: end
"""


def _tool_node_request(request_cls):
    return request_cls(
        name="Unreachable Tool Node",
        description="d",
        project="demo",
        icon_url="i",
        yaml_config=_YAML_WITH_TOOL_NODE_MCP,
        mode=WorkflowMode.SEQUENTIAL,
    )


def _unreachable_patches(stack):
    from codemie.service.mcp.models import MCPToolLoadException

    mode = MagicMock()
    mode.is_component_enabled.return_value = False
    entry = MagicMock(id="cfg-1", is_active=True, is_public=True)
    entry.name = "Catalogue Search"
    for target, kwargs in (
        ("codemie.service.mcp.access_control.customer_config", {"new": mode}),
        ("codemie.service.mcp.access_control.MCPConfig.get_by_ids", {"return_value": [entry]}),
        (
            "codemie.workflows.validation.resources.MCPToolkitService.get_mcp_server_tools",
            {"side_effect": MCPToolLoadException("Catalogue Search", Exception("connection closed"))},
        ),
        # Patch through the class resources.py holds: another test module reloads toolkit_service,
        # which leaves resources.py with an old class whose singleton is not initialised.
        ("codemie.workflows.validation.resources.MCPToolkitService.get_instance", {}),
        ("codemie.rest_api.routers.workflow.project_access_check", {}),
        ("codemie.service.guardrail.guardrail_service.GuardrailService.get_entity_guardrail_assignments", {}),
        ("codemie.rest_api.routers.workflow.GuardrailService.sync_guardrail_assignments_for_entity", {}),
        ("codemie.service.workflow_service.WorkflowService.get_workflow", {"return_value": workflow_config_data}),
        ("codemie.service.workflow_service.WorkflowService.create_workflow", {"return_value": workflow_config_data}),
        ("codemie.service.workflow_service.WorkflowService.update_workflow", {"return_value": workflow_config_data}),
        ("codemie.workflows.workflow.WorkflowExecutor.create_executor", {}),
        ("codemie.core.ability.Ability.can", {"return_value": True}),
    ):
        stack.enter_context(patch(target, **kwargs))


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create", "update", "validate"])
async def test_json_reports_unreachable_tool_node_server_as_resource_validation(operation, request_header):
    from contextlib import ExitStack

    from codemie.core.workflow_models import UpdateWorkflowRequest

    request_cls = CreateWorkflowRequest if operation == "create" else UpdateWorkflowRequest
    body = _tool_node_request(request_cls).model_dump()
    method, url = {
        "create": ("POST", "/v1/workflows"),
        "update": ("PUT", f"/v1/workflows/{workflow_config_data.id}"),
        "validate": ("POST", f"/v1/workflows/{workflow_config_data.id}/validate"),
    }[operation]

    with ExitStack() as stack:
        _unreachable_patches(stack)
        response = await _send(method, url, body, request_header, error_format="json")

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    details = response.json()["error"]["details"]
    assert isinstance(details, dict)
    assert details["error_type"] == "resource_validation"
    issues = [e for e in details["errors"] if e.get("path") == "mcp_server.name"]
    assert len(issues) == 1
    assert issues[0]["state_id"] == "call_tool"
    assert issues[0]["meta"] == {"mcp_name": "Catalogue Search"}
    assert "could not be reached" in issues[0]["message"]


@pytest.mark.asyncio
async def test_string_format_keeps_plain_string_for_unreachable_tool_node_server(request_header):
    from contextlib import ExitStack

    body = _tool_node_request(CreateWorkflowRequest).model_dump()
    with ExitStack() as stack:
        _unreachable_patches(stack)
        response = await _send("POST", "/v1/workflows", body, request_header, error_format="string")

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert isinstance(response.json()["error"]["details"], str)
    assert "resource_validation" not in response.text
