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

import hashlib
from datetime import datetime
from unittest.mock import patch, MagicMock
from uuid import UUID
from datetime import timezone

import pytest
from sqlmodel import Session, SQLModel
from typing import Union
from yaml import parser

from codemie.configs import config
from codemie.core.constants import ChatRole, DEMO_PROJECT
from codemie.core.models import UserEntity
from codemie.core.workflow_models import (
    CreateWorkflowRequest,
    UpdateWorkflowRequest,
    WorkflowAssistant,
    WorkflowAssistantTool,
    WorkflowConfig,
    WorkflowConfigTemplate,
    WorkflowExecution,
    WorkflowExecutionState,
    WorkflowExecutionStatusEnum,
    WorkflowMode,
    WorkflowNextState,
    WorkflowState,
    WorkflowTool,
    YamlConfigHistory,
)

from codemie.core.exceptions import ExtendedHTTPException, ValidationException
from codemie.service.agent_workspace_service import AgentWorkspaceService
from codemie_tools.base.file_object import FileObject
from codemie.rest_api.models.conversation import Conversation, GeneratedMessage
from codemie.rest_api.security.user import User
from codemie.service.workflow_service import WorkflowService
from tests.codemie.sqlite_harness import constrained_sqlite_engine

EXAMPLE_PROJECT = "example_project"


@pytest.fixture
def user():
    return User(id="123", username="testuser", name="Test User", project_names=[EXAMPLE_PROJECT])


@pytest.fixture
def admin_user():
    return User(
        id="admin_123",
        username="app_admin",
        name="App Admin User",
        project_names=[EXAMPLE_PROJECT],
        admin_project_names=[EXAMPLE_PROJECT],
    )


@pytest.fixture
def user_model():
    return UserEntity(user_id="123", username="testuser", name="Test User")


@pytest.fixture
def workflow_config():
    return WorkflowConfig(
        id="workflow_123",
        name="Test Workflow",
        description="A test workflow",
        yaml_config="",
        states=[
            WorkflowState(
                id="state1", assistant_id="assistant1", task="task1", next=WorkflowNextState(state_id="state2")
            ),
            WorkflowState(id="state2", assistant_id="assistant2", task="task2", next=WorkflowNextState(state_id="end")),
        ],
    )


@pytest.fixture
def create_workflow_request():
    return CreateWorkflowRequest(
        name="New Workflow",
        description="A new test workflow",
        project="project1",
        icon_url="http://example.com/icon.png",
    )


@pytest.fixture(params=(True, False))
def update_workflow_request(request):
    shared = request.param
    return UpdateWorkflowRequest(
        name="Updated Workflow",
        description="An updated test workflow",
        project="project2",
        mode=WorkflowMode.AUTONOMOUS,
        icon_url="http://example.com/icon3.png",
        yaml_config="{'assistants': []}",
        shared=shared,
        supervisor_prompt="example",
        categories=["cat-1"],
    )


@pytest.fixture()
def update_workflow_request_defaults(request):
    return UpdateWorkflowRequest(
        name="Test Workflow", description="A test workflow", project="demo", mode=WorkflowMode.SEQUENTIAL
    )


@pytest.fixture
def workflow_service():
    return WorkflowService()


def _history_entry_arg(mock_update) -> YamlConfigHistory | None:
    history = mock_update.call_args.kwargs.get("yaml_config_history")
    if not history:
        return None
    return history[0]


def _stub_update(workflow: WorkflowConfig) -> MagicMock:
    mock_update = MagicMock()
    object.__setattr__(workflow, "update", mock_update)
    return mock_update


def _stub_save(workflow: WorkflowConfig) -> MagicMock:
    mock_save = MagicMock()
    object.__setattr__(workflow, "save", mock_save)
    return mock_save


@pytest.fixture
def mock_workflow_executions():
    """Mock workflow execution objects with hardcoded data"""

    execution_0 = MagicMock()
    execution_0.model_dump.return_value = {
        'id': 'execution_0',
        'workflow_id': 'workflow_123',
        'project': 'project1',
        'created_by': {'user_id': '123'},
        'status': 'completed',
    }

    execution_1 = MagicMock()
    execution_1.model_dump.return_value = {
        'id': 'execution_1',
        'workflow_id': 'workflow_123',
        'project': 'project1',
        'created_by': {'user_id': 'admin_123'},
        'status': 'completed',
    }

    return [execution_0, execution_1]


@patch('codemie.core.workflow_models.WorkflowConfig.get_by_id')
def test_get_workflow(mock_get_by_id, workflow_service, workflow_config):
    mock_get_by_id.return_value = workflow_config
    result = workflow_service.get_workflow(workflow_config.id)
    assert result == workflow_config
    mock_get_by_id.assert_called_once_with(workflow_config.id)


@patch('codemie.core.workflow_models.WorkflowConfig.get_by_id')
def test_get_workflow_parses_skill_ids_from_yaml(mock_get_by_id, workflow_service):
    """get_workflow should populate assistants from yaml_config so skill_ids are included in the response."""
    import yaml

    yaml_with_skills = yaml.dump(
        {
            "assistants": [{"id": "assistant_1", "model": "gpt-4.1", "skill_ids": ["skill-abc123"]}],
            "states": [],
        }
    )
    wf = WorkflowConfig(
        id="workflow_with_skills",
        name="Workflow With Skills",
        description="Test",
        yaml_config=yaml_with_skills,
    )
    mock_get_by_id.return_value = wf

    result = workflow_service.get_workflow(wf.id)

    assert len(result.assistants) == 1
    assert result.assistants[0].skill_ids == ["skill-abc123"]


@patch('codemie.core.workflow_models.WorkflowConfig.get_by_id')
def test_get_workflow_parses_null_skill_ids_from_yaml(mock_get_by_id, workflow_service):
    """get_workflow should handle null skill_ids in YAML (skill_ids: with no value) by defaulting to []."""
    import yaml

    # Simulate YAML where skill_ids: has no value (null) — this is what happens
    # when frontend saves a workflow assistant config that had skill_ids: []
    # and js-yaml or the user edits the raw YAML leaving skill_ids: blank
    yaml_with_null_skills = yaml.dump(
        {
            "assistants": [{"id": "assistant_1", "model": "gpt-4.1", "skill_ids": None}],
            "states": [],
        }
    )
    wf = WorkflowConfig(
        id="workflow_null_skills",
        name="Workflow Null Skills",
        description="Test",
        yaml_config=yaml_with_null_skills,
    )
    mock_get_by_id.return_value = wf

    result = workflow_service.get_workflow(wf.id)

    assert len(result.assistants) == 1
    # null skill_ids must be coerced to empty list, not left as None
    assert result.assistants[0].skill_ids == []


@pytest.mark.parametrize("yaml_mode", ["Legacy", "Autonomous", "42"])
@patch('codemie.core.workflow_models.WorkflowConfig.get_by_id')
def test_get_workflow_ignores_mode_key_in_yaml(mock_get_by_id, workflow_service, yaml_mode):
    """A top-level `mode` in stored yaml_config was accepted on save and never applied; loading must ignore it."""
    import yaml

    wf = WorkflowConfig(
        id="workflow_with_yaml_mode",
        name="Workflow With Yaml Mode",
        description="Test",
        yaml_config=f"mode: {yaml_mode}\n" + yaml.dump({"assistants": [{"id": "assistant_1"}], "states": []}),
    )
    mock_get_by_id.return_value = wf

    result = workflow_service.get_workflow(wf.id)

    assert result.mode == WorkflowMode.SEQUENTIAL
    assert [assistant.id for assistant in result.assistants] == ["assistant_1"]


@patch('codemie.core.workflow_models.WorkflowConfig.get_by_id')
def test_get_workflow_invalid_id(mock_get_by_id, workflow_service):
    mock_get_by_id.side_effect = Exception("Workflow not found")
    with pytest.raises(Exception, match="Workflow not found"):
        workflow_service.get_workflow("invalid_id")


@patch('codemie.service.workflow_service.WorkflowService.delete_workflow')
def test_delete_workflow(mock_delete_workflow, workflow_service, workflow_config, user):
    mock_delete_workflow.return_value = workflow_config
    result = workflow_service.delete_workflow(workflow_config, user)
    assert result == workflow_config
    mock_delete_workflow.assert_called_once_with(workflow_config, user)


def test_update_workflow(workflow_service, workflow_config, update_workflow_request, user):
    _stub_update(workflow_config)
    update_workflow_model = update_workflow_request.model_dump()
    expected_updater = user.as_user_model()
    original_yaml = workflow_config.yaml_config

    _ = workflow_service.update_workflow(workflow_config, WorkflowConfig(**update_workflow_model), user)

    workflow_config.update.assert_called_once()
    history_entry = _history_entry_arg(workflow_config.update)
    assert history_entry is not None
    assert history_entry.yaml_config == (original_yaml or "")
    assert workflow_config.updated_by == expected_updater
    for field_name in set(workflow_service._editable_non_boolean_fields):
        update_field_request = getattr(update_workflow_request, field_name)
        updated_model_field = getattr(workflow_config, field_name)
        assert updated_model_field == update_field_request, f"Mismatch in {field_name}"


def test_update_workflow_nothing_to_update(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    update_workflow_request_defaults: UpdateWorkflowRequest,
    user: User,
) -> None:
    _stub_update(workflow_config)
    original_workflow_dict = workflow_config.model_dump()
    update_workflow_model = update_workflow_request_defaults.model_dump()
    expected_updater = user.as_user_model()

    result = workflow_service.update_workflow(workflow_config, WorkflowConfig(**update_workflow_model), user)

    assert result == workflow_config
    workflow_config.update.assert_called_once()
    assert _history_entry_arg(workflow_config.update) is None
    assert workflow_config.updated_by == expected_updater
    for field_name in set(workflow_service._editable_non_boolean_fields) - {"supervisor_prompt"}:
        original_workflow_model_field = original_workflow_dict.get(field_name)
        updated_model_field = getattr(workflow_config, field_name)
        assert updated_model_field == original_workflow_model_field, f"Mismatch in {field_name}"
    assert workflow_config.supervisor_prompt is None


def test_update_workflow_clears_description_with_empty_string(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    user: User,
) -> None:
    """An empty string description must be applied, not silently skipped."""
    _stub_update(workflow_config)
    assert workflow_config.description == "A test workflow"

    updated = WorkflowConfig(
        name=workflow_config.name,
        description="",
        project="demo",
        mode=WorkflowMode.SEQUENTIAL,
    )
    workflow_service.update_workflow(workflow_config, updated, user)

    assert workflow_config.description == ""
    workflow_config.update.assert_called_once()
    assert _history_entry_arg(workflow_config.update) is None


def test_update_workflow_skips_none_fields(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    user: User,
) -> None:
    """Optional fields set to None must not overwrite existing values."""
    _stub_update(workflow_config)
    workflow_config.icon_url = "http://example.com/icon.png"

    updated = WorkflowConfig(
        name=workflow_config.name,
        description=workflow_config.description,
        project="demo",
        mode=WorkflowMode.SEQUENTIAL,
        icon_url=None,
    )
    workflow_service.update_workflow(workflow_config, updated, user)

    assert workflow_config.icon_url == "http://example.com/icon.png"
    workflow_config.update.assert_called_once()
    assert _history_entry_arg(workflow_config.update) is None


def test_create_workflow_rejects_unapproved_top_level_tool(
    workflow_service: WorkflowService,
    user: User,
) -> None:
    """create_workflow must reject before save() when a top-level WorkflowTool is unapproved."""
    new_workflow_config = WorkflowConfig(
        id="wf_new",
        name="New Workflow",
        description="d",
        project="demo",
        tools=[WorkflowTool(id="t1", tool="unapproved_tool")],
    )
    mock_save = _stub_save(new_workflow_config)

    with patch(
        "codemie.service.workflow_service.enforce_toolkit_policy_for_tools",
        side_effect=ValidationException("Tool 'unapproved_tool' is not approved by platform policy."),
    ) as mock_enforce:
        with pytest.raises(ValidationException):
            workflow_service.create_workflow(new_workflow_config, user)

    mock_enforce.assert_called_once()
    mock_save.assert_not_called()


def test_create_workflow_rejects_unapproved_assistant_step_tool(
    workflow_service: WorkflowService,
    user: User,
) -> None:
    """create_workflow must reject before save() when a nested WorkflowAssistant.tools entry is unapproved."""
    new_workflow_config = WorkflowConfig(
        id="wf_new",
        name="New Workflow",
        description="d",
        project="demo",
        assistants=[WorkflowAssistant(id="a1", tools=[WorkflowAssistantTool(name="unapproved_tool")])],
    )
    mock_save = _stub_save(new_workflow_config)

    with patch(
        "codemie.service.workflow_service.enforce_toolkit_policy_for_tools",
        side_effect=ValidationException("Tool 'unapproved_tool' is not approved by platform policy."),
    ) as mock_enforce:
        with pytest.raises(ValidationException):
            workflow_service.create_workflow(new_workflow_config, user)

    mock_enforce.assert_called_once()
    mock_save.assert_not_called()


def test_create_workflow_passes_combined_tool_names_to_enforcement(
    workflow_service: WorkflowService,
    user: User,
) -> None:
    """The collected tool_names list must include both top-level .tool names and nested assistant .name tools."""
    new_workflow_config = WorkflowConfig(
        id="wf_new",
        name="New Workflow",
        description="d",
        project="demo",
        tools=[WorkflowTool(id="t1", tool="top_level_tool")],
        assistants=[
            WorkflowAssistant(id="a1", tools=[WorkflowAssistantTool(name="assistant_tool_1")]),
            WorkflowAssistant(id="a2", tools=[WorkflowAssistantTool(name="assistant_tool_2")]),
        ],
    )
    _stub_save(new_workflow_config)

    with patch("codemie.service.workflow_service.enforce_toolkit_policy_for_tools") as mock_enforce:
        workflow_service.create_workflow(new_workflow_config, user)

    mock_enforce.assert_called_once()
    tool_names_arg = mock_enforce.call_args.args[0]
    assert sorted(tool_names_arg) == sorted(["top_level_tool", "assistant_tool_1", "assistant_tool_2"])


def test_create_workflow_rejects_unapproved_tool_access_tool(
    workflow_service: WorkflowService,
    user: User,
) -> None:
    """create_workflow must reject before save() when a WorkflowTool.tool_access entry is
    unapproved - these are the tools an execute_workspace_script step's workspace script
    may call (ToolsService.find_tool_with_access -> ToolkitService.get_tools), reachable
    at run time exactly like an assistant step's tools."""
    new_workflow_config = WorkflowConfig(
        id="wf_new",
        name="New Workflow",
        description="d",
        project="demo",
        tools=[
            WorkflowTool(
                id="t1",
                tool="execute_workspace_script",
                tool_access=[WorkflowAssistantTool(name="unapproved_tool")],
            )
        ],
    )
    mock_save = _stub_save(new_workflow_config)

    with patch(
        "codemie.service.workflow_service.enforce_toolkit_policy_for_tools",
        side_effect=ValidationException("Tool 'unapproved_tool' is not approved by platform policy."),
    ) as mock_enforce:
        with pytest.raises(ValidationException):
            workflow_service.create_workflow(new_workflow_config, user)

    mock_enforce.assert_called_once()
    mock_save.assert_not_called()


def test_create_workflow_tool_names_include_tool_access(
    workflow_service: WorkflowService,
    user: User,
) -> None:
    """The collected tool_names list must also include a step's tool_access tool names,
    not just the step's own .tool and nested assistant .name tools."""
    new_workflow_config = WorkflowConfig(
        id="wf_new",
        name="New Workflow",
        description="d",
        project="demo",
        tools=[
            WorkflowTool(
                id="t1",
                tool="execute_workspace_script",
                tool_access=[WorkflowAssistantTool(name="script_tool_1"), WorkflowAssistantTool(name="script_tool_2")],
            )
        ],
    )
    _stub_save(new_workflow_config)

    with patch("codemie.service.workflow_service.enforce_toolkit_policy_for_tools") as mock_enforce:
        workflow_service.create_workflow(new_workflow_config, user)

    mock_enforce.assert_called_once()
    tool_names_arg = mock_enforce.call_args.args[0]
    assert sorted(tool_names_arg) == sorted(["execute_workspace_script", "script_tool_1", "script_tool_2"])


def test_create_workflow_allows_when_no_policy(
    workflow_service: WorkflowService,
    user: User,
) -> None:
    """When resolve_toolkit_policy returns None (flag off / no row), create_workflow proceeds normally."""
    new_workflow_config = WorkflowConfig(
        id="wf_new",
        name="New Workflow",
        description="d",
        project="demo",
        tools=[WorkflowTool(id="t1", tool="any_tool")],
    )
    mock_save = _stub_save(new_workflow_config)

    with patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy", return_value=None):
        result = workflow_service.create_workflow(new_workflow_config, user)

    assert result == new_workflow_config
    mock_save.assert_called_once()


def test_update_workflow_rejects_unapproved_tool_in_final_merged_state(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    user: User,
) -> None:
    """update_workflow must reject before persistence when the fully-merged final stored_config
    state contains an unapproved tool. Tools/assistants on stored_config are only refreshed via
    yaml_config parsing inside _update_workflow_values, so the violation is surfaced via yaml_config
    here rather than a direct .tools/.assistants override on the incoming WorkflowConfig."""
    import yaml as _yaml

    mock_update = _stub_update(workflow_config)
    new_yaml = _yaml.dump({"tools": [{"id": "t1", "tool": "unapproved_tool"}], "assistants": []})
    updated = WorkflowConfig(
        name=workflow_config.name,
        description=workflow_config.description,
        project="demo",
        mode=WorkflowMode.SEQUENTIAL,
        yaml_config=new_yaml,
    )

    with patch(
        "codemie.service.workflow_service.enforce_toolkit_policy_for_tools",
        side_effect=ValidationException("Tool 'unapproved_tool' is not approved by platform policy."),
    ) as mock_enforce:
        with pytest.raises(ValidationException):
            workflow_service.update_workflow(workflow_config, updated, user)

    mock_enforce.assert_called_once()
    mock_update.assert_not_called()


def test_update_workflow_passes_combined_tool_names_to_enforcement(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    user: User,
) -> None:
    """The final merged stored_config's tool_names (top-level .tool + nested assistant .name)
    must be what gets passed to enforce_toolkit_policy_for_tools."""
    import yaml as _yaml

    _stub_update(workflow_config)
    new_yaml = _yaml.dump(
        {
            "tools": [{"id": "t1", "tool": "top_level_tool"}],
            "assistants": [{"id": "a1", "tools": [{"name": "assistant_tool_1"}]}],
        }
    )
    updated = WorkflowConfig(
        name=workflow_config.name,
        description=workflow_config.description,
        project="demo",
        mode=WorkflowMode.SEQUENTIAL,
        yaml_config=new_yaml,
    )

    with patch("codemie.service.workflow_service.enforce_toolkit_policy_for_tools") as mock_enforce:
        workflow_service.update_workflow(workflow_config, updated, user)

    mock_enforce.assert_called_once()
    tool_names_arg = mock_enforce.call_args.args[0]
    assert sorted(tool_names_arg) == sorted(["top_level_tool", "assistant_tool_1"])


def test_update_workflow_rejects_unapproved_tool_access_tool(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    user: User,
) -> None:
    """update_workflow must reject before persistence when the fully-merged final stored_config
    state contains an unapproved tool_access entry."""
    import yaml as _yaml

    mock_update = _stub_update(workflow_config)
    new_yaml = _yaml.dump(
        {
            "tools": [
                {
                    "id": "t1",
                    "tool": "execute_workspace_script",
                    "tool_access": [{"name": "unapproved_tool"}],
                }
            ],
            "assistants": [],
        }
    )
    updated = WorkflowConfig(
        name=workflow_config.name,
        description=workflow_config.description,
        project="demo",
        mode=WorkflowMode.SEQUENTIAL,
        yaml_config=new_yaml,
    )

    with patch(
        "codemie.service.workflow_service.enforce_toolkit_policy_for_tools",
        side_effect=ValidationException("Tool 'unapproved_tool' is not approved by platform policy."),
    ) as mock_enforce:
        with pytest.raises(ValidationException):
            workflow_service.update_workflow(workflow_config, updated, user)

    mock_enforce.assert_called_once()
    mock_update.assert_not_called()


def test_update_workflow_tool_names_include_tool_access(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    user: User,
) -> None:
    """The final merged stored_config's tool_names must also include tool_access tool names."""
    import yaml as _yaml

    _stub_update(workflow_config)
    new_yaml = _yaml.dump(
        {
            "tools": [
                {
                    "id": "t1",
                    "tool": "execute_workspace_script",
                    "tool_access": [{"name": "script_tool_1"}],
                }
            ],
            "assistants": [{"id": "a1", "tools": [{"name": "assistant_tool_1"}]}],
        }
    )
    updated = WorkflowConfig(
        name=workflow_config.name,
        description=workflow_config.description,
        project="demo",
        mode=WorkflowMode.SEQUENTIAL,
        yaml_config=new_yaml,
    )

    with patch("codemie.service.workflow_service.enforce_toolkit_policy_for_tools") as mock_enforce:
        workflow_service.update_workflow(workflow_config, updated, user)

    mock_enforce.assert_called_once()
    tool_names_arg = mock_enforce.call_args.args[0]
    assert sorted(tool_names_arg) == sorted(["execute_workspace_script", "script_tool_1", "assistant_tool_1"])


def test_update_workflow_allows_when_no_policy(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    user: User,
) -> None:
    """When resolve_toolkit_policy returns None, update_workflow proceeds normally."""
    mock_update = _stub_update(workflow_config)
    updated = WorkflowConfig(
        name="Updated Name",
        description=workflow_config.description,
        project="demo",
        mode=WorkflowMode.SEQUENTIAL,
    )

    with patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy", return_value=None):
        workflow_service.update_workflow(workflow_config, updated, user)

    assert workflow_config.name == "Updated Name"
    mock_update.assert_called_once()


@pytest.mark.parametrize(
    "user_input, expected_prompt",
    [("Test input", "Test input"), ("", ""), (None, None)],
    ids=["with_user_input", "with_empty_input", "with_none_input"],
)
def test_create_workflow_execution(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    user_model: UserEntity,
    user_input: str,
    expected_prompt: str,
) -> None:
    with patch('uuid.uuid4', return_value=UUID('12345678-1234-5678-1234-567812345678')):
        with patch.object(WorkflowExecution, 'save') as mock_save:
            result = workflow_service.create_workflow_execution(workflow_config, user_model, user_input)

    # For non-chat executions (no conversation_id), history is no longer stored in execution
    expected_execution = {
        'workflow_id': workflow_config.id,
        'execution_id': "12345678-1234-5678-1234-567812345678",
        'overall_status': WorkflowExecutionStatusEnum.IN_PROGRESS,
        'prompt': expected_prompt,
        'created_by': user_model,
        'project': workflow_config.project,
        'history': [
            GeneratedMessage(
                role=ChatRole.USER.value,
                message=user_input,
                message_raw=user_input,
                history_index=0,
            ),
            GeneratedMessage(
                role=ChatRole.ASSISTANT.value,
                history_index=0,
                thoughts=[],
            ),
        ],  # Non-chat executions don't store history in the execution
    }

    assert isinstance(result, WorkflowExecution)

    for key, value in expected_execution.items():
        if key == 'history':
            assert len(result.history) == len(value), f"Expected history length {len(value)}, got {len(result.history)}"
        else:
            assert getattr(result, key) == value, f"Mismatch in {key}"

    mock_save.assert_called_once_with(refresh=True)


@pytest.mark.parametrize(
    "exception_instance, error_message",
    [(Exception, "Database error"), (ValueError, "Invalid input")],
    ids=["database_error", "invalid_input"],
)
@patch('codemie.service.workflow_service.logger')
def test_create_workflow_execution_logs_error(
    mock_logger: MagicMock,
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    user_model: UserEntity,
    exception_instance: Union[type(Exception), type(ValueError)],
    error_message: str,
):
    with patch.object(WorkflowExecution, 'save', side_effect=exception_instance(error_message)):
        with pytest.raises(exception_instance, match=error_message):
            workflow_service.create_workflow_execution(workflow_config, user_model)

    mock_logger.error.assert_called_once_with(f"Failed to create workflow execution: {error_message}", exc_info=True)


def test_get_prebuilt_workflows_template_count(workflow_service: WorkflowService) -> None:
    expected_templates_count = 64

    templates = workflow_service.get_prebuilt_workflows()

    actual_templates_count = len(templates)
    comparison_fail = f'Expected {expected_templates_count} prebuilt workflow templates, got {actual_templates_count}'
    assert actual_templates_count == expected_templates_count, comparison_fail


@pytest.mark.parametrize(
    ("slug", "required_variables"),
    [
        ("template-java-sonar-issues-fixer-workflow", ["default_branch", "git_project_id"]),
        ("template-newsletter-generator-workflow", ["jira_project"]),
        ("template-python-unit-tests-generation-workflow", ["jira_project"]),
        ("amna-windup-jira-resolver", ["git_datasource_id"]),
        ("amna-py-unittest-gen-simple", ["git_datasource_id"]),
        ("amna-okta-implementation-migration", ["git_datasource_id"]),
        ("amna-linq-to-sql-migration", ["git_datasource_id"]),
        ("amna-java-migration", ["git_datasource_id"]),
        ("amna-dot-net-8-migration", ["git_datasource_id", "instructions_datasource_id"]),
        ("amna-cobol-migration-java", ["jira_project"]),
    ],
)
def test_placeholder_templates_expose_and_materialize_required_variables(
    workflow_service: WorkflowService, slug: str, required_variables: list[str]
) -> None:
    template = workflow_service.get_prebuilt_workflow_by_slug(slug)

    assert template is not None
    assert template.required_variables == required_variables

    seed = workflow_service.materialize_template(
        slug,
        {name: f"value-for-{name}" for name in required_variables},
    )

    assert seed is not None
    assert "${input:" not in "\n".join(value or "" for value in seed.values())


@patch.object(WorkflowService, "_cached_prebuilt_workflows", new_callable=list)
def test_get_prebuilt_workflows_continues_after_one_template_error(
    _mock_cached_workflows, tmp_path, monkeypatch, workflow_service
):
    (tmp_path / "good_template.yaml").write_text(
        "name: Good Template\n"
        "description: ok\n"
        "slug: good-template\n"
        "mode: Sequential\n"
        "execution_config:\n"
        "  assistants: []\n"
        "  states: []\n"
    )
    (tmp_path / "explode_template.yaml").write_text("name: explode\n")
    monkeypatch.setattr(config, "WORKFLOW_TEMPLATES_DIR", str(tmp_path))

    original_from_yaml = WorkflowConfigTemplate.from_yaml

    def from_yaml_or_raise(yaml_str: str):
        if "explode" in yaml_str:
            raise RuntimeError("boom")
        return original_from_yaml(yaml_str)

    with patch.object(WorkflowConfigTemplate, "from_yaml", side_effect=from_yaml_or_raise):
        templates = workflow_service.get_prebuilt_workflows()

    assert [template.slug for template in templates] == ["good-template"]


@patch.object(WorkflowService, '_cached_prebuilt_workflows', new_callable=list)
def test_get_cached_prebuilt_workflows_default_project(mock_cached_workflows, workflow_service):
    wf = WorkflowConfigTemplate(name="Cached Workflow", description="Example", slug="test")
    assert wf.project == DEMO_PROJECT
    mock_cached_workflows.append(wf)

    workflows = workflow_service.get_prebuilt_workflows()

    assert len(workflows) == 1, "No workflows were cached"
    assert workflows[0].project == DEMO_PROJECT, f"Expected project {DEMO_PROJECT}', got '{workflows[0].project}'"


@patch(
    'codemie.core.workflow_models.WorkflowConfig.from_yaml',
    return_value=WorkflowConfigTemplate(
        project=DEMO_PROJECT, name="Cached Workflow", description="Example", slug="test"
    ),
)
def test_get_prebuilt_workflows_empty_project_when_cached_demo(_mock_from_yaml, workflow_service):
    templates = workflow_service.get_prebuilt_workflows()

    assert len(templates) > 0
    for template in templates:
        assert template.project == DEMO_PROJECT


@patch('codemie.service.workflow_service.logger')
def test_yaml_reflects_assistants_and_states(
    mock_logger: MagicMock,
    user: User,
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    update_workflow_request_defaults: UpdateWorkflowRequest,
) -> None:
    _stub_update(workflow_config)
    first_assistant = WorkflowAssistant(id="first_print", model="gpt-4o-2024-08-06", system_prompt="Print Hello")
    second_assistant = WorkflowAssistant(id="second_print", model="gpt-4.1-mini", system_prompt="Print Goodbye")
    first_state = WorkflowState(
        id='printHello',
        assistant_id='first_assistant',
        task='Say hello and adjust timing',
        next=WorkflowNextState(state_id='printGoodbye'),
    )
    second_state = WorkflowState(
        id='printGoodbye',
        assistant_id='second_assistant',
        task='Say goodbye and adjust timing',
        next=WorkflowNextState(state_id='end'),
    )
    updated_yaml_config = f"""
        assistants:
            - id: {first_assistant.id}
              model: {first_assistant.model}
              system_prompt: {first_assistant.system_prompt}
            - id: {second_assistant.id}
              model: {second_assistant.model}
              system_prompt: {second_assistant.system_prompt}
        states:
        - id: {first_state.id}
          assistant_id: {first_state.assistant_id}
          task: {first_state.task}
          next:
            state_id: {first_state.next.state_id}
        - id: {second_state.id}
          assistant_id: {second_state.assistant_id}
          task: {second_state.task}
          next:
            state_id: {second_state.next.state_id}
    """
    update_workflow_model = WorkflowConfig(**update_workflow_request_defaults.model_dump())
    update_workflow_model.yaml_config = updated_yaml_config

    workflow_service.update_workflow(workflow_config, update_workflow_model, user)

    assert workflow_config.assistants == [first_assistant, second_assistant]
    assert workflow_config.states == [first_state, second_state]
    workflow_config.update.assert_called_once()
    assert _history_entry_arg(workflow_config.update) is not None


@patch('codemie.service.workflow_service.logger')
def test_invalid_yaml_logs_error(
    mock_logger: MagicMock,
    user: User,
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    update_workflow_request_defaults: WorkflowConfig,
) -> None:
    _stub_update(workflow_config)
    invalid_yaml = "states: [missing_bracket"
    expected_error_substring = "while parsing a flow sequence"
    expected_log_error_substring = "Failed to update workflow: "
    update_workflow_model = WorkflowConfig(**update_workflow_request_defaults.model_dump())
    update_workflow_model.yaml_config = invalid_yaml

    with pytest.raises(parser.ParserError) as p_error:
        workflow_service.update_workflow(workflow_config, update_workflow_model, user)

    assert expected_error_substring in str(p_error.value)
    workflow_config.update.assert_not_called()
    mock_logger.error.assert_called_once()
    assert f"{expected_log_error_substring}{expected_error_substring}" in mock_logger.error.call_args[0][0]


# Pinned off: a local .env may turn runtime checks on, and the mocked rows have no real findings_total
@patch('codemie.service.workflow_service.runtime_checks_enabled', return_value=False)
@patch('codemie.core.workflow_models.WorkflowExecution.get_engine')
@patch('codemie.service.workflow_service.Session')
@patch('codemie.service.workflow_service.select')
@patch('codemie.service.workflow_service.func')
@patch('codemie.service.workflow_service.Ability')
@patch('codemie.service.workflow_service.WorkflowExecutionResponse')
def test_get_workflow_execution_list_admin_user(
    mock_response_class,
    mock_ability_class,
    mock_func,
    mock_select,
    mock_session_class,
    mock_get_engine,
    _runtime_checks_enabled,
    admin_user,
    mock_workflow_executions,
    user,
):
    """Test that admin users can see all workflow executions without filtering"""
    mock_get_engine.return_value = MagicMock()
    mock_session_instance = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session_instance

    # Mock query building
    mock_query = MagicMock()
    mock_select.return_value.where.return_value = mock_query
    mock_query.order_by.return_value.offset.return_value.limit.return_value = mock_query

    # Mock count query
    mock_count_query = MagicMock()
    mock_func.count.return_value = MagicMock()
    mock_select.return_value.select_from.return_value = mock_count_query
    mock_query.subquery.return_value = MagicMock()

    # Create mock result objects that have .all() and .one() methods
    mock_count_result = MagicMock()
    mock_count_result.one.return_value = 5

    mock_executions_result = MagicMock()
    mock_executions_result.all.return_value = mock_workflow_executions

    # Mock session exec calls
    mock_session_instance.exec.side_effect = [
        mock_count_result,  # Total count query result
        mock_executions_result,  # Executions query result
    ]

    mock_session_instance.exec.side_effect = [
        mock_count_result,  # Total count query result
        mock_executions_result,  # Executions query result
    ]

    # Mock ability check to allow all executions
    mock_ability = mock_ability_class.return_value
    mock_ability.list.return_value = True

    # Mock response creation
    mock_responses = []
    for execution in mock_workflow_executions:
        mock_resp = MagicMock()
        mock_resp.return_value = execution
        mock_responses.append(mock_resp)

    mock_response_class.side_effect = mock_responses

    # Call the method
    result = WorkflowService.get_workflow_execution_list(
        admin_user, "workflow_123", project=EXAMPLE_PROJECT, page=0, per_page=10
    )

    # Verify admin user doesn't get additional WHERE clauses
    assert mock_session_instance.exec.call_count == 2

    assert len(result["data"]) == 2

    executions = [workflow_exec.model_dump() for workflow_exec in mock_workflow_executions]

    assert executions[0]["created_by"]["user_id"] == user.id
    assert executions[1]["created_by"]["user_id"] == admin_user.id


@pytest.fixture
def workflow_execution_with_chat():
    """Workflow execution that is part of a conversation"""
    return WorkflowExecution(
        id="exec_with_chat_123",
        workflow_id="workflow_123",
        execution_id="exec_123",
        conversation_id="conversation_456",
        overall_status=WorkflowExecutionStatusEnum.SUCCEEDED,
    )


@pytest.fixture
def workflow_execution_without_chat():
    """Workflow execution that is standalone (not part of a conversation)"""
    return WorkflowExecution(
        id="exec_no_chat_123",
        workflow_id="workflow_123",
        execution_id="exec_456",
        conversation_id=None,
        overall_status=WorkflowExecutionStatusEnum.SUCCEEDED,
    )


def test_delete_all_executions_preserves_chat_executions(
    workflow_execution_with_chat: WorkflowExecution,
    workflow_execution_without_chat: WorkflowExecution,
):
    """Test that executions are not deleted when their conversation still exists"""
    service = WorkflowService()

    with (
        patch.object(
            WorkflowService,
            'get_workflow_executions',
            return_value=[workflow_execution_with_chat, workflow_execution_without_chat],
        ),
        patch.object(WorkflowService, 'delete_workflow_execution') as mock_delete,
        patch(
            "codemie.rest_api.models.conversation.Conversation.get_existing_ids",
            return_value={"conversation_456"},
        ),
    ):
        service.delete_all_executions_by_workflow_id("workflow_123")

    mock_delete.assert_called_once_with(workflow_execution_without_chat.id)
    assert mock_delete.call_count == 1


def test_delete_all_executions_deletes_non_chat_executions(
    workflow_execution_without_chat: WorkflowExecution,
):
    """Test that executions without conversation_id are deleted"""
    service = WorkflowService()

    with (
        patch.object(WorkflowService, 'get_workflow_executions', return_value=[workflow_execution_without_chat]),
        patch.object(WorkflowService, 'delete_workflow_execution') as mock_delete,
    ):
        service.delete_all_executions_by_workflow_id("workflow_123")

    mock_delete.assert_called_once_with(workflow_execution_without_chat.id)


def test_delete_all_executions_with_only_chat_executions(
    workflow_execution_with_chat: WorkflowExecution,
):
    """Test that no deletions occur when all executions have an existing conversation"""
    service = WorkflowService()

    with (
        patch.object(WorkflowService, 'get_workflow_executions', return_value=[workflow_execution_with_chat]),
        patch.object(WorkflowService, 'delete_workflow_execution') as mock_delete,
        patch(
            "codemie.rest_api.models.conversation.Conversation.get_existing_ids",
            return_value={"conversation_456"},
        ),
    ):
        service.delete_all_executions_by_workflow_id("workflow_123")

    mock_delete.assert_not_called()


def test_delete_all_executions_includes_orphaned_executions(
    workflow_execution_with_chat: WorkflowExecution,
    workflow_execution_without_chat: WorkflowExecution,
):
    """Test that executions with a deleted conversation are included in bulk delete"""
    service = WorkflowService()

    with (
        patch.object(
            WorkflowService,
            'get_workflow_executions',
            return_value=[workflow_execution_with_chat, workflow_execution_without_chat],
        ),
        patch.object(WorkflowService, 'delete_workflow_execution') as mock_delete,
        patch(
            "codemie.rest_api.models.conversation.Conversation.get_existing_ids",
            return_value=set(),
        ),
    ):
        service.delete_all_executions_by_workflow_id("workflow_123")

    assert mock_delete.call_count == 2


def test_delete_workflow_uses_delete_all_executions(
    workflow_config: WorkflowConfig,
    user: User,
):
    """Test that delete_workflow calls delete_all_executions_by_workflow_id"""
    service = WorkflowService()

    with (
        patch.object(WorkflowService, 'delete_all_executions_by_workflow_id') as mock_delete_all,
        patch.object(WorkflowConfig, 'delete') as mock_delete_config,
        patch('codemie.service.workflow_service.WorkflowMonitoringService'),
    ):
        service.delete_workflow(workflow_config, user)

    mock_delete_all.assert_called_once_with(workflow_config.id)
    mock_delete_config.assert_called_once_with(workflow_config.id)


class TestGetNestingDepth:
    def test_top_level_returns_zero(self):
        top = MagicMock()
        top.parent_execution_id = None
        with patch.object(WorkflowService, 'find_workflow_execution_by_id', return_value=top):
            assert WorkflowService.get_nesting_depth("exec-0") == 0

    def test_one_parent_returns_one(self):
        child = MagicMock()
        child.parent_execution_id = "parent-id"
        parent = MagicMock()
        parent.parent_execution_id = None

        def _find(eid):
            return child if eid == "child-id" else parent

        with patch.object(WorkflowService, 'find_workflow_execution_by_id', side_effect=_find):
            assert WorkflowService.get_nesting_depth("child-id") == 1

    def test_counts_true_depth_independent_of_global_default(self):
        # A chain of 3 ancestors must report depth 3 even when the global default is 1;
        # the per-workflow max_nesting_level (enforced by the caller) may exceed it.
        chain = {"n4": "n3", "n3": "n2", "n2": "n1", "n1": None}

        def _find(eid):
            m = MagicMock()
            m.parent_execution_id = chain.get(eid)
            return m

        with patch.object(WorkflowService, 'find_workflow_execution_by_id', side_effect=_find):
            with patch('codemie.service.workflow_service.config') as mock_cfg:
                mock_cfg.SUBWORKFLOW_MAX_NESTING_DEPTH = 1
                result = WorkflowService.get_nesting_depth("n4")
        assert result == 3

    def test_cyclic_lineage_terminates(self):
        # Corrupted lineage A->B->A must terminate via the visited-set guard, not loop forever.
        cycle = {"A": "B", "B": "A"}

        def _find(eid):
            m = MagicMock()
            m.parent_execution_id = cycle.get(eid)
            return m

        with patch.object(WorkflowService, 'find_workflow_execution_by_id', side_effect=_find):
            result = WorkflowService.get_nesting_depth("A")
        assert result == 2  # counted A->B and B->A, then detected the repeat and stopped


def test_create_workflow_execution_sets_lineage_when_parent_given(
    workflow_config: WorkflowConfig,
    user_model: UserEntity,
):
    parent_exec = MagicMock()
    parent_exec.active_sub_execution_id = None

    with (
        patch.object(WorkflowExecution, 'save'),
        patch.object(WorkflowService, 'find_workflow_execution_by_id', return_value=parent_exec),
        patch('uuid.uuid4', return_value=UUID('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa')),
        patch.object(WorkflowService, '_augment_user_input_with_history', return_value="input"),
    ):
        result = WorkflowService.create_workflow_execution(
            workflow_config,
            user_model,
            "task input",
            parent_execution_id="parent-exec-id",
        )

    assert result.parent_execution_id == "parent-exec-id"
    assert parent_exec.active_sub_execution_id == "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    parent_exec.save.assert_called_once()


def test_create_workflow_execution_stores_run_attributes(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    user_model: UserEntity,
):
    with patch.object(WorkflowExecution, 'save'):
        result = workflow_service.create_workflow_execution(
            workflow_config, user_model, "task input", attributes={"team": "core"}
        )

    assert result.attributes == {"team": "core"}


@pytest.mark.skip(reason="Requires database connection for conversation creation - integration test")
def test_create_workflow_execution_with_conversation_id(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    user_model: UserEntity,
):
    """Test that creating workflow execution with conversation_id sets conversation_id"""
    conversation_id = "test-conversation-123"

    with (
        patch('uuid.uuid4', return_value=UUID('12345678-1234-5678-1234-567812345678')),
        patch.object(WorkflowExecution, 'save') as mock_save,
    ):
        result = workflow_service.create_workflow_execution(
            workflow_config, user_model, user_input="test input", conversation_id=conversation_id
        )

    # Verify conversation_id is set to conversation_id
    assert result.conversation_id == conversation_id
    assert result.workflow_id == workflow_config.id
    mock_save.assert_called_once_with(refresh=True)


def test_create_workflow_execution_from_chat_is_in_progress_with_conversation(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    user_model: UserEntity,
):
    """A chat-started workflow creates an IN_PROGRESS execution linked to the conversation (AC7 start)."""
    conversation = MagicMock()
    conversation.history = []

    with (
        patch.object(WorkflowService, '_get_or_create_conversation', return_value=("conv-1", conversation, 0, False)),
        patch.object(WorkflowService, '_augment_user_input_with_history', return_value="input"),
        patch('codemie.service.workflow_service.AgentWorkspaceService'),
        patch.object(WorkflowExecution, 'save') as mock_save,
    ):
        result = workflow_service.create_workflow_execution(
            workflow_config, user_model, user_input="hi", conversation_id="conv-1"
        )

    assert result.overall_status == WorkflowExecutionStatusEnum.IN_PROGRESS
    assert result.conversation_id == "conv-1"
    mock_save.assert_called_once_with(refresh=True)


def test_create_workflow_execution_without_conversation_id(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    user_model: UserEntity,
):
    """Test that creating workflow execution without conversation_id has no conversation_id"""
    with (
        patch('uuid.uuid4', return_value=UUID('12345678-1234-5678-1234-567812345678')),
        patch.object(WorkflowExecution, 'save') as mock_save,
    ):
        result = workflow_service.create_workflow_execution(
            workflow_config,
            user_model,
            user_input="test input",
            conversation_id=None,  # No conversation
        )

    # Verify conversation_id is None
    assert result.conversation_id is None
    assert result.workflow_id == workflow_config.id
    mock_save.assert_called_once_with(refresh=True)


def test_delete_workflow_execution_calls_cascade_delete():
    """delete_workflow_execution delegates to WorkflowExecution.delete which cascades."""
    service = WorkflowService()
    with patch.object(WorkflowExecution, 'delete', return_value={"status": "deleted"}) as mock_delete:
        result = service.delete_workflow_execution("pk-id")

    mock_delete.assert_called_once_with("pk-id")
    assert result == {"status": "deleted"}


def test_delete_workflow_execution_cascade_deletes_states():
    """Confirm the service-level delete triggers cascade through WorkflowExecution.delete."""
    service = WorkflowService()

    mock_state = MagicMock(spec=WorkflowExecutionState)
    mock_state.id = "state-1"

    with patch.object(WorkflowExecution, 'delete', return_value={"status": "deleted"}) as mock_we_delete:
        result = service.delete_workflow_execution("pk-id")

    mock_we_delete.assert_called_once_with("pk-id")
    assert result == {"status": "deleted"}


def test_delete_all_executions_cascade_deletes_states_and_thoughts(
    workflow_execution_without_chat: WorkflowExecution,
):
    """delete_all_executions_by_workflow_id calls delete_workflow_execution for each non-chat execution."""
    exec_a = WorkflowExecution(id="exec-a", workflow_id="wf-1", execution_id="eid-a", conversation_id=None)
    exec_b = WorkflowExecution(id="exec-b", workflow_id="wf-1", execution_id="eid-b", conversation_id=None)
    service = WorkflowService()

    with (
        patch.object(WorkflowService, 'get_workflow_executions', return_value=[exec_a, exec_b]),
        patch.object(WorkflowService, 'delete_workflow_execution') as mock_delete,
    ):
        service.delete_all_executions_by_workflow_id("wf-1")

    assert mock_delete.call_count == 2
    mock_delete.assert_any_call(exec_a.id)
    mock_delete.assert_any_call(exec_b.id)


# ===== append_user_message_on_resume tests =====


def test_append_user_message_on_resume_appends_to_execution_history():
    """append_user_message_on_resume builds a USER GeneratedMessage and appends it to execution history."""
    service = WorkflowService()
    execution = WorkflowExecution(
        workflow_id="wf-1",
        execution_id="exec-1",
        history=[],
        conversation_id=None,
    )

    with patch.object(WorkflowExecution, "update") as mock_update:
        service.append_user_message_on_resume(execution, "hello resume")

    assert len(execution.history) == 1
    msg = execution.history[0]
    assert msg.role == ChatRole.USER.value
    assert msg.message == "hello resume"
    assert msg.message_raw == "hello resume"
    assert msg.history_index == 0
    mock_update.assert_called_once_with(refresh=True)


def test_append_user_message_on_resume_increments_history_index():
    """history_index for the new message is one higher than the current max."""
    from codemie.rest_api.models.conversation import GeneratedMessage

    service = WorkflowService()
    existing_msg = GeneratedMessage(role=ChatRole.USER.value, message="first", history_index=3)
    execution = WorkflowExecution(
        workflow_id="wf-1",
        execution_id="exec-2",
        history=[existing_msg],
        conversation_id=None,
    )

    with patch.object(WorkflowExecution, "update"):
        service.append_user_message_on_resume(execution, "second")

    assert execution.history[-1].history_index == 4


def test_append_user_message_on_resume_also_updates_conversation():
    """When conversation_id is set, the message is also appended to the Conversation."""
    service = WorkflowService()
    execution = WorkflowExecution(
        workflow_id="wf-1",
        execution_id="exec-3",
        history=[],
        conversation_id="conv-42",
    )
    mock_conversation = MagicMock()
    mock_conversation.history = []
    mock_conversation.finished_at = None

    mock_conv_class = MagicMock()
    mock_conv_class.get_by_id.return_value = mock_conversation

    with (
        patch.object(WorkflowExecution, "update"),
        patch("codemie.rest_api.models.conversation.Conversation.get_by_id", mock_conv_class.get_by_id),
    ):
        service.append_user_message_on_resume(execution, "hello conv")

    mock_conv_class.get_by_id.assert_called_once_with("conv-42")
    assert len(mock_conversation.history) == 2
    user_msg = mock_conversation.history[0]
    assert user_msg.message == "hello conv"
    assert user_msg.role == ChatRole.USER.value
    assistant_ref = mock_conversation.history[1]
    assert assistant_ref.role == ChatRole.ASSISTANT.value
    assert assistant_ref.workflow_execution_ref is True
    assert assistant_ref.execution_id == "exec-3"
    assert assistant_ref.assistant_id == "wf-1"
    assert assistant_ref.history_index == user_msg.history_index
    mock_conversation.update.assert_called_once()


def test_append_user_message_on_resume_raises_409_when_conversation_finished(user):
    execution = WorkflowExecution(
        workflow_id="wf-1",
        execution_id="exec-1",
        conversation_id="conv-1",
        history=[],
        overall_status=WorkflowExecutionStatusEnum.INTERRUPTED,
        project=EXAMPLE_PROJECT,
        created_by=user.as_user_model(),
    )
    finished_conversation = Conversation(
        id="conv-1",
        conversation_id="conv-1",
        user_id=user.id,
        history=[],
        finished_at=datetime(2026, 8, 11, 12, 0, 0),
    )
    workflow_service = WorkflowService()

    with (
        patch("codemie.rest_api.models.conversation.Conversation.get_by_id", return_value=finished_conversation),
        patch.object(WorkflowExecution, "update", return_value=None) as mock_exec_update,
    ):
        with pytest.raises(ExtendedHTTPException) as exc_info:
            workflow_service.append_user_message_on_resume(execution, "hello")
    assert exc_info.value.code == 409
    mock_exec_update.assert_not_called()


def test_create_workflow_execution_raises_409_when_existing_conversation_finished(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    user_model: UserEntity,
):
    finished_conversation = Conversation(
        id="conv-1",
        conversation_id="conv-1",
        user_id=user_model.user_id,
        history=[],
        finished_at=datetime(2026, 8, 11, 12, 0, 0),
    )

    with patch("codemie.rest_api.models.conversation.Conversation.get_by_id", return_value=finished_conversation):
        with pytest.raises(ExtendedHTTPException) as exc_info:
            workflow_service.create_workflow_execution(
                workflow_config, user_model, user_input="hi", conversation_id="conv-1"
            )
    assert exc_info.value.code == 409


def test_append_user_message_on_resume_no_conversation_update_when_no_conversation_id():
    """When conversation_id is None, no Conversation lookup or update happens."""
    service = WorkflowService()
    execution = WorkflowExecution(
        workflow_id="wf-1",
        execution_id="exec-4",
        history=[],
        conversation_id=None,
    )
    mock_conv_class = MagicMock()

    with (
        patch.object(WorkflowExecution, "update"),
        patch("codemie.rest_api.models.conversation.Conversation.get_by_id", mock_conv_class.get_by_id),
    ):
        service.append_user_message_on_resume(execution, "no conv")

    mock_conv_class.get_by_id.assert_not_called()


# ---------------------------------------------------------------------------
# Tests for _update_workflow_values – start_hint explicit update block
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "stored_hint, updated_hint, expected_hint",
    [
        ("old hint", "new hint", "new hint"),
        (None, "new hint", "new hint"),
        ("some hint", "some hint", "some hint"),
    ],
    ids=["hint_changed", "hint_set_from_none", "hint_unchanged"],
)
def test_update_workflow_values_start_hint_updated_when_different(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    user: User,
    stored_hint: str,
    updated_hint: str,
    expected_hint: str,
) -> None:
    """_update_workflow_values must assign start_hint from updated config when values differ."""
    _stub_update(workflow_config)
    workflow_config.start_hint = stored_hint

    updated_config = WorkflowConfig(
        name=workflow_config.name,
        description=workflow_config.description,
        project=workflow_config.project,
        start_hint=updated_hint,
    )

    workflow_service._update_workflow_values(workflow_config, updated_config, user)

    assert workflow_config.start_hint == expected_hint
    workflow_config.update.assert_called_once()
    assert _history_entry_arg(workflow_config.update) is None


@pytest.mark.parametrize(
    "stored_hint, updated_hint",
    [
        ("existing hint", None),
        ("existing hint", ""),
    ],
    ids=["cleared_to_none", "cleared_to_empty_string"],
)
def test_update_workflow_values_start_hint_cleared(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    user: User,
    stored_hint: str,
    updated_hint,
) -> None:
    """_update_workflow_values must support explicitly clearing start_hint to None or empty string.

    The general editable-fields loop skips falsy values, so the explicit
    start_hint block is the only path that allows clearing the field.
    """
    _stub_update(workflow_config)
    workflow_config.start_hint = stored_hint

    updated_config = WorkflowConfig(
        name=workflow_config.name,
        description=workflow_config.description,
        project=workflow_config.project,
        start_hint=updated_hint,
    )

    workflow_service._update_workflow_values(workflow_config, updated_config, user)

    assert workflow_config.start_hint == updated_hint
    workflow_config.update.assert_called_once()
    assert _history_entry_arg(workflow_config.update) is None


# ── WorkflowService execution-state helpers ───────────────────────────────────


class TestFindExecutionStateOutput:
    def test_returns_output_for_valid_state_id(self):
        mock_state = MagicMock()
        mock_state.output = "previous node result"
        with patch("codemie.service.workflow_service.WorkflowExecutionState") as mock_cls:
            mock_cls.get_by_id.return_value = mock_state
            result = WorkflowService.find_execution_state_output("state-abc")
        assert result == "previous node result"
        mock_cls.get_by_id.assert_called_once_with(id_="state-abc")

    def test_returns_none_when_state_not_found(self):
        with patch("codemie.service.workflow_service.WorkflowExecutionState") as mock_cls:
            mock_cls.get_by_id.return_value = None
            result = WorkflowService.find_execution_state_output("missing-id")
        assert result is None

    def test_returns_none_on_exception(self):
        with patch("codemie.service.workflow_service.WorkflowExecutionState") as mock_cls:
            mock_cls.get_by_id.side_effect = Exception("ES unavailable")
            result = WorkflowService.find_execution_state_output("err-id")
        assert result is None


class TestFindLastExecutionStateOutput:
    def test_returns_output_of_last_succeeded_state(self):
        succeeded = MagicMock()
        succeeded.status = WorkflowExecutionStatusEnum.SUCCEEDED
        succeeded.output = "child final answer"
        with patch("codemie.service.workflow_service.WorkflowExecutionState") as mock_cls:
            mock_cls.get_all_by_fields.return_value = [succeeded]
            result = WorkflowService.find_last_execution_state_output("exec-123")
        assert result == "child final answer"
        mock_cls.get_all_by_fields.assert_called_once_with(
            fields={"execution_id.keyword": "exec-123"},
            order_by="update_date",
            order_desc=True,
        )

    def test_skips_non_succeeded_states(self):
        failed_state = MagicMock()
        failed_state.status = WorkflowExecutionStatusEnum.FAILED
        succeeded_state = MagicMock()
        succeeded_state.status = WorkflowExecutionStatusEnum.SUCCEEDED
        succeeded_state.output = "real output"
        with patch("codemie.service.workflow_service.WorkflowExecutionState") as mock_cls:
            mock_cls.get_all_by_fields.return_value = [failed_state, succeeded_state]
            result = WorkflowService.find_last_execution_state_output("exec-xyz")
        assert result == "real output"

    def test_returns_none_when_no_succeeded_state(self):
        with patch("codemie.service.workflow_service.WorkflowExecutionState") as mock_cls:
            mock_cls.get_all_by_fields.return_value = []
            result = WorkflowService.find_last_execution_state_output("exec-empty")
        assert result is None

    def test_returns_none_on_exception(self):
        with patch("codemie.service.workflow_service.WorkflowExecutionState") as mock_cls:
            mock_cls.get_all_by_fields.side_effect = Exception("timeout")
            result = WorkflowService.find_last_execution_state_output("exec-err")
        assert result is None


class TestYamlContentChanged:
    def test_identical_strings_returns_false(self):
        assert WorkflowService._yaml_content_changed("key: value", "key: value") is False

    def test_comment_only_difference_returns_false(self):
        assert WorkflowService._yaml_content_changed("key: value", "key: value\n# comment only") is False

    @pytest.mark.parametrize(
        ("old_yaml", "new_yaml"),
        [
            ("first: 1\nsecond: 2", "second: 2\nfirst: 1"),
            ("key: value", 'key: "value"'),
            ("items:\n- one\n- two", "items: [one, two]"),
        ],
        ids=["reordered_keys", "quote_style", "block_vs_flow_list"],
    )
    def test_formatting_only_difference_returns_false(self, old_yaml: str, new_yaml: str):
        assert WorkflowService._yaml_content_changed(old_yaml, new_yaml) is False

    @pytest.mark.parametrize(
        ("old_yaml", "new_yaml"),
        [
            (None, ""),
            (None, "# comment only"),
            ("# comment only", None),
        ],
        ids=["none_to_empty", "none_to_comment", "comment_to_none"],
    )
    def test_absent_and_semantically_empty_yaml_returns_false(
        self,
        old_yaml: str | None,
        new_yaml: str | None,
    ):
        assert WorkflowService._yaml_content_changed(old_yaml, new_yaml) is False

    def test_trailing_newline_difference_returns_false(self):
        assert WorkflowService._yaml_content_changed("key: value\n", "key: value") is False

    def test_crlf_vs_lf_returns_false(self):
        assert WorkflowService._yaml_content_changed("key: value\r\n", "key: value\n") is False

    def test_different_yaml_content_returns_true(self):
        assert WorkflowService._yaml_content_changed("key: a", "key: b") is True

    def test_none_vs_none_returns_false(self):
        assert WorkflowService._yaml_content_changed(None, None) is False

    def test_none_vs_yaml_returns_true(self):
        assert WorkflowService._yaml_content_changed(None, "key: value") is True

    def test_yaml_vs_none_returns_true(self):
        assert WorkflowService._yaml_content_changed("key: value", None) is True

    def test_invalid_yaml_uses_string_comparison(self):
        assert WorkflowService._yaml_content_changed("{bad yaml", "{bad yaml") is False
        assert WorkflowService._yaml_content_changed("{bad yaml", "{different bad") is True


def _schema_files_repo(url: str = "https://example.com/wf.svg") -> MagicMock:
    mock_file_result = MagicMock()
    mock_file_result.to_encoded_url.return_value = url
    mock_files_repo = MagicMock()
    mock_files_repo.write_file.return_value = mock_file_result
    return mock_files_repo


def _save_schema(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    stored: tuple[bool, Union[str, None]],
    schema: Union[bytes, None] = b"<svg/>",
    files_repo: Union[MagicMock, None] = None,
) -> tuple[MagicMock, MagicMock]:
    files_repo = files_repo or _schema_files_repo()
    with (
        patch("codemie.service.workflow_service._workflow_config_repository") as mock_repo,
        patch("codemie.service.workflow_service.FileRepositoryFactory") as mock_factory,
    ):
        mock_repo.get_yaml_config.return_value = stored
        mock_factory.return_value.get_current_repository.return_value = files_repo
        workflow_service.save_workflow_schema(workflow_config, schema)
    return mock_repo, files_repo


def test_save_workflow_schema_keeps_owner_changed_after_config_was_loaded(workflow_service: WorkflowService) -> None:
    """The remap commits while the diagram renders; the late schema save must not hand the workflow back."""
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=[WorkflowConfig.__table__])
    old_owner = UserEntity(user_id="old-id", username="user", name="User")
    new_owner = UserEntity(user_id="new-id", username="user", name="User")

    with patch.object(WorkflowConfig, "get_engine", return_value=engine):
        WorkflowConfig(
            id="wf_1",
            name="Workflow",
            description="d",
            project="demo",
            yaml_config="",
            created_by=old_owner,
            updated_by=old_owner,
        ).save()
        stale = WorkflowConfig.find_by_id("wf_1")

        with Session(engine) as session:
            session.get(WorkflowConfig, "wf_1").created_by = new_owner
            session.commit()

        with patch("codemie.service.workflow_service.FileRepositoryFactory") as mock_factory:
            mock_factory.return_value.get_current_repository.return_value = _schema_files_repo()
            workflow_service.save_workflow_schema(stale, b"<svg/>")

        persisted = WorkflowConfig.find_by_id("wf_1")

    assert persisted.created_by.user_id == "new-id"
    assert persisted.schema_url == "https://example.com/wf.svg"
    engine.dispose()


def test_save_workflow_schema_persists_via_targeted_write(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
) -> None:
    mock_update = _stub_update(workflow_config)

    mock_repo, _ = _save_schema(workflow_service, workflow_config, (True, workflow_config.yaml_config))

    assert workflow_config.schema_url == "https://example.com/wf.svg"
    mock_repo.set_schema_url.assert_called_once_with("workflow_123", "https://example.com/wf.svg")
    mock_update.assert_not_called()


def test_save_workflow_schema_stale_job_writes_nothing(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
) -> None:
    workflow_config.yaml_config = "A"
    workflow_config.schema_url = None
    mock_update = _stub_update(workflow_config)

    mock_repo, files_repo = _save_schema(workflow_service, workflow_config, (True, "B"))

    files_repo.write_file.assert_not_called()
    mock_repo.set_schema_url.assert_not_called()
    mock_update.assert_not_called()
    assert workflow_config.schema_url is None


def test_save_workflow_schema_current_job_writes_diagram(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
) -> None:
    workflow_config.yaml_config = "A"
    _stub_update(workflow_config)

    mock_repo, files_repo = _save_schema(workflow_service, workflow_config, (True, "A"))

    files_repo.write_file.assert_called_once()
    mock_repo.set_schema_url.assert_called_once_with("workflow_123", "https://example.com/wf.svg")


def test_save_workflow_schema_workflow_deleted_mid_job(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
) -> None:
    mock_update = _stub_update(workflow_config)

    mock_repo, files_repo = _save_schema(workflow_service, workflow_config, (False, None))

    files_repo.write_file.assert_not_called()
    mock_repo.set_schema_url.assert_not_called()
    mock_update.assert_not_called()


@pytest.mark.parametrize("schema", [None, b""])
def test_save_workflow_schema_no_diagram_skips_db(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    schema: Union[bytes, None],
) -> None:
    mock_repo, files_repo = _save_schema(workflow_service, workflow_config, (True, ""), schema=schema)

    mock_repo.get_yaml_config.assert_not_called()
    mock_repo.set_schema_url.assert_not_called()
    files_repo.write_file.assert_not_called()


@pytest.mark.parametrize("stored", [(True, "A"), (True, "B")])
def test_save_workflow_schema_never_calls_update(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    stored: tuple[bool, str],
) -> None:
    workflow_config.yaml_config = "A"
    mock_update = _stub_update(workflow_config)

    with patch.object(WorkflowConfig, "update") as class_update:
        _save_schema(workflow_service, workflow_config, stored)

    mock_update.assert_not_called()
    class_update.assert_not_called()


@pytest.mark.parametrize(
    ("copy_yaml", "stored", "written"),
    [
        (None, (True, None), True),
        ("", (True, ""), True),
        (None, (True, ""), False),
    ],
)
def test_save_workflow_schema_yaml_none_and_empty_handling(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    copy_yaml: Union[str, None],
    stored: tuple[bool, Union[str, None]],
    written: bool,
) -> None:
    workflow_config.yaml_config = copy_yaml

    mock_repo, files_repo = _save_schema(workflow_service, workflow_config, stored)

    assert files_repo.write_file.called is written
    assert mock_repo.set_schema_url.called is written


def test_save_workflow_schema_swallows_repository_error(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
) -> None:
    files_repo = _schema_files_repo()
    with (
        patch("codemie.service.workflow_service._workflow_config_repository") as mock_repo,
        patch("codemie.service.workflow_service.FileRepositoryFactory") as mock_factory,
    ):
        mock_repo.get_yaml_config.side_effect = Exception("db down")
        mock_factory.return_value.get_current_repository.return_value = files_repo
        workflow_service.save_workflow_schema(workflow_config, b"<svg/>")

    files_repo.write_file.assert_not_called()
    mock_repo.set_schema_url.assert_not_called()


def test_update_workflow_yaml_change_prepends_history(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    user: User,
) -> None:
    _stub_update(workflow_config)
    workflow_config.yaml_config = "assistants: []"
    updated = WorkflowConfig(
        name=workflow_config.name,
        description=workflow_config.description,
        project="demo",
        yaml_config="assistants:\n- id: new_assistant",
    )

    workflow_service._update_workflow_values(workflow_config, updated, user)

    workflow_config.update.assert_called_once()
    assert workflow_config.yaml_config == "assistants:\n- id: new_assistant"
    history_entry = _history_entry_arg(workflow_config.update)
    assert history_entry is not None
    assert history_entry.yaml_config == "assistants: []"


def test_update_workflow_metadata_only_does_not_prepend_history(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    user: User,
) -> None:
    _stub_update(workflow_config)
    workflow_config.yaml_config = "assistants: []"
    updated = WorkflowConfig(
        name="New Name",
        description=workflow_config.description,
        project="demo",
    )

    workflow_service._update_workflow_values(workflow_config, updated, user)

    workflow_config.update.assert_called_once()
    assert _history_entry_arg(workflow_config.update) is None


def test_update_workflow_same_yaml_does_not_prepend_history(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    user: User,
) -> None:
    _stub_update(workflow_config)
    workflow_config.yaml_config = "assistants: []"
    updated = WorkflowConfig(
        name=workflow_config.name,
        description=workflow_config.description,
        project="demo",
        yaml_config="assistants: []",
    )

    workflow_service._update_workflow_values(workflow_config, updated, user)

    workflow_config.update.assert_called_once()
    assert _history_entry_arg(workflow_config.update) is None


def test_update_workflow_comment_only_yaml_does_not_drift_live_config(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    user: User,
) -> None:
    _stub_update(workflow_config)
    workflow_config.yaml_config = "key: value"
    updated = WorkflowConfig(
        name=workflow_config.name,
        description=workflow_config.description,
        project="demo",
        yaml_config="key: value\n# comment only",
    )

    workflow_service._update_workflow_values(workflow_config, updated, user)

    workflow_config.update.assert_called_once()
    assert workflow_config.yaml_config == "key: value"
    assert _history_entry_arg(workflow_config.update) is None


def test_update_workflow_comment_only_yaml_does_not_replace_absent_config_or_prepend_history(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    user: User,
) -> None:
    _stub_update(workflow_config)
    workflow_config.yaml_config = None
    updated = WorkflowConfig(
        name=workflow_config.name,
        description=workflow_config.description,
        project="demo",
        yaml_config="# comment only",
    )

    workflow_service._update_workflow_values(workflow_config, updated, user)

    workflow_config.update.assert_called_once()
    assert workflow_config.yaml_config is None
    assert _history_entry_arg(workflow_config.update) is None


def test_update_workflow_newline_only_yaml_does_not_drift_live_config(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    user: User,
) -> None:
    _stub_update(workflow_config)
    workflow_config.yaml_config = "key: value"
    updated = WorkflowConfig(
        name=workflow_config.name,
        description=workflow_config.description,
        project="demo",
        yaml_config="key: value\n",
    )

    workflow_service._update_workflow_values(workflow_config, updated, user)

    workflow_config.update.assert_called_once()
    assert workflow_config.yaml_config == "key: value"
    assert _history_entry_arg(workflow_config.update) is None


def test_update_then_save_schema_preserves_history(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    user: User,
) -> None:
    mock_update = _stub_update(workflow_config)
    workflow_config.yaml_config = "assistants: []"
    workflow_config.yaml_config_history = [
        YamlConfigHistory(
            yaml_config="assistants: []",
            date=datetime(2026, 1, 1, tzinfo=timezone.utc),
            created_by=user.as_user_model(),
        )
    ]
    updated = WorkflowConfig(
        name="Renamed Workflow",
        description=workflow_config.description,
        project="demo",
        yaml_config="assistants: []",
    )

    workflow_service.update_workflow(workflow_config, updated, user)

    assert _history_entry_arg(workflow_config.update) is None
    assert len(workflow_config.yaml_config_history) >= 1

    mock_update.reset_mock()

    mock_repo, _ = _save_schema(
        workflow_service,
        workflow_config,
        (True, workflow_config.yaml_config),
        files_repo=_schema_files_repo("https://example.com/schema.svg"),
    )

    assert workflow_config.schema_url == "https://example.com/schema.svg"
    mock_repo.set_schema_url.assert_called_once_with("workflow_123", "https://example.com/schema.svg")
    mock_update.assert_not_called()
    assert len(workflow_config.yaml_config_history) >= 1


@patch("codemie.service.workflow_service.WorkflowMonitoringService.send_update_workflow_metric")
def test_update_then_save_schema_prepends_history_then_persists_schema(
    mock_metric: MagicMock,
    workflow_service: WorkflowService,
    user: User,
) -> None:
    """YAML change prepends history via update(); schema persist writes only schema_url via the repository."""
    prior = YamlConfigHistory(yaml_config="prior-yaml", date=datetime(2026, 1, 1, tzinfo=timezone.utc))
    stored = WorkflowConfig(
        id="wf_1",
        name="Old Name",
        description="d",
        yaml_config="old: yaml",
        project="demo",
        yaml_config_history=[prior],
    )
    mock_update = _stub_update(stored)
    updated = WorkflowConfig(
        name="Old Name",
        description="d",
        project="demo",
        yaml_config="old: changed",
    )

    with (
        patch("codemie.service.workflow_service._workflow_config_repository") as mock_repo,
        patch("codemie.service.workflow_service.FileRepositoryFactory") as mock_factory,
    ):
        mock_repo.get_yaml_config.return_value = (True, "old: changed")
        mock_factory.return_value.get_current_repository.return_value = _schema_files_repo()
        workflow_service._update_workflow_values(stored, updated, user)
        workflow_service.save_workflow_schema(stored, b"<svg/>")

    assert stored.yaml_config == "old: changed"
    assert stored.schema_url == "https://example.com/wf.svg"
    assert mock_update.call_count == 1
    history = mock_update.call_args_list[0].kwargs["yaml_config_history"]
    assert [entry.yaml_config for entry in history] == ["old: yaml", "prior-yaml"]
    mock_repo.set_schema_url.assert_called_once_with("wf_1", "https://example.com/wf.svg")
    mock_metric.assert_called_once()


@patch("codemie.service.workflow_service.WorkflowMonitoringService.send_update_workflow_metric")
def test_history_sequence_with_late_schema_jobs(
    mock_metric: MagicMock,
    workflow_service: WorkflowService,
    user: User,
) -> None:
    stored = WorkflowConfig(
        id="wf_1",
        name="Name",
        description="d",
        yaml_config="v0: 0",
        project="demo",
        yaml_config_history=[],
    )
    mock_update = _stub_update(stored)
    mock_update.side_effect = lambda **kwargs: object.__setattr__(
        stored, "yaml_config_history", kwargs["yaml_config_history"]
    )
    versions = ["v1: 1", "v2: 2", "v3: 3"]
    stale_copy = WorkflowConfig(id="wf_1", name="Name", description="d", yaml_config="v0: 0", project="demo")

    for version in versions:
        updated = WorkflowConfig(name="Name", description="d", project="demo", yaml_config=version)
        workflow_service._update_workflow_values(stored, updated, user)
        _save_schema(workflow_service, stale_copy, (True, version))

    assert mock_update.call_count == len(versions)
    final_history = mock_update.call_args_list[-1].kwargs["yaml_config_history"]
    assert [entry.yaml_config for entry in final_history] == ["v2: 2", "v1: 1", "v0: 0"]


def test_create_workflow_request_rejects_more_than_3_categories():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        CreateWorkflowRequest(
            name="w",
            description="d",
            project="p",
            categories=["a", "b", "c", "d"],
        )


def test_update_workflow_request_rejects_more_than_3_categories():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        UpdateWorkflowRequest(
            name="w",
            description="d",
            project="p",
            categories=["a", "b", "c", "d"],
        )


def test_publish_workflow_request_rejects_more_than_3_categories():
    from pydantic import ValidationError

    from codemie.rest_api.models.workflow_marketplace import PublishWorkflowToMarketplaceRequest

    with pytest.raises(ValidationError):
        PublishWorkflowToMarketplaceRequest(categories=["a", "b", "c", "d"])


@patch('codemie.core.workflow_models.WorkflowConfig.update')
@patch('codemie.core.workflow_models.WorkflowConfig.refresh')
def test_update_workflow_values_propagates_categories(
    mock_refresh: MagicMock,
    mock_update: MagicMock,
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    user: User,
) -> None:
    workflow_config.categories = []
    updated_config = WorkflowConfig(
        name=workflow_config.name,
        description=workflow_config.description,
        project=workflow_config.project,
    )
    updated_config.categories = ["cat-1", "cat-2"]

    workflow_service._update_workflow_values(workflow_config, updated_config, user)

    assert workflow_config.categories == ["cat-1", "cat-2"]


class TestCreateWorkflowExecutionRegistersRunFiles:
    EXEC_ID = "12345678-1234-5678-1234-567812345678"

    def _run(
        self,
        workflow_config: WorkflowConfig,
        user_model: UserEntity,
        file_names: list[str] | None,
        conversation_id: str | None,
        register_side_effect: Exception | None = None,
        save_side_effect: Exception | None = None,
        cleanup_side_effect: Exception | None = None,
    ) -> tuple[MagicMock, MagicMock, MagicMock, MagicMock, WorkflowExecution | None, Exception | None]:
        conversation = MagicMock()
        conversation.history = []
        manager = MagicMock()
        workspace = MagicMock()
        self.repo = MagicMock()
        self.repo.delete_by_execution_id.side_effect = cleanup_side_effect
        workspace.register_run_files.side_effect = register_side_effect
        manager.attach_mock(workspace.register_run_files, "register")
        get_conv = MagicMock(return_value=(conversation_id, conversation, 0, False))
        manager.attach_mock(get_conv, "get_conv")
        manager.attach_mock(conversation.update, "conv_update")
        result: WorkflowExecution | None = None
        error: Exception | None = None
        with (
            patch('uuid.uuid4', return_value=UUID(self.EXEC_ID)),
            patch('codemie.service.workflow_service.AgentWorkspaceService', return_value=workspace),
            patch('codemie.service.workflow_service.AgentWorkspaceRepository', return_value=self.repo),
            patch.object(WorkflowService, '_get_or_create_conversation', get_conv),
            patch.object(WorkflowService, '_augment_user_input_with_history', return_value="input"),
            patch.object(WorkflowExecution, 'save', side_effect=save_side_effect),
        ):
            try:
                result = WorkflowService.create_workflow_execution(
                    workflow_config,
                    user_model,
                    "task input",
                    file_names=file_names,
                    conversation_id=conversation_id,
                )
            except Exception as e:  # noqa: BLE001
                error = e
        return manager, workspace, get_conv, conversation.update, result, error

    def test_registers_once_under_execution_id_without_conversation(self, workflow_config, user_model):
        _, workspace, get_conv, _, result, error = self._run(workflow_config, user_model, ["f1"], None)
        assert error is None
        workspace.register_run_files.assert_called_once_with(self.EXEC_ID, ["f1"], user_model)
        get_conv.assert_not_called()
        assert result.execution_id == self.EXEC_ID

    def test_registers_before_conversation_save_with_conversation(self, workflow_config, user_model):
        manager, workspace, _, _, _, error = self._run(workflow_config, user_model, ["f1"], "conv-1")
        assert error is None
        workspace.register_run_files.assert_called_once_with(self.EXEC_ID, ["f1"], user_model)
        names = [c[0] for c in manager.mock_calls if c[0] in ("register", "get_conv", "conv_update")]
        assert names.index("register") < names.index("get_conv")
        assert names.index("register") < names.index("conv_update")

    def test_registration_failure_leaves_no_conversation_side_effects(self, workflow_config, user_model):
        _, _, get_conv, conv_update, result, error = self._run(
            workflow_config, user_model, ["bad"], "conv-1", register_side_effect=ValueError("bad token")
        )
        assert isinstance(error, ValueError)
        assert result is None
        get_conv.assert_not_called()
        conv_update.assert_not_called()

    def test_empty_file_names_registers_nothing(self, workflow_config, user_model):
        _, workspace, _, _, _, error = self._run(workflow_config, user_model, [], None)
        assert error is None
        workspace.register_run_files.assert_not_called()

    def test_db_error_on_save_fails_creation(self, workflow_config, user_model):
        _, _, _, _, result, error = self._run(
            workflow_config, user_model, ["f1"], None, save_side_effect=RuntimeError("db down")
        )
        assert isinstance(error, RuntimeError)
        assert result is None

    def test_failure_after_registration_removes_execution_workspace(self, workflow_config, user_model):
        _, _, _, _, _, error = self._run(
            workflow_config, user_model, ["f1"], None, save_side_effect=RuntimeError("db down")
        )
        assert isinstance(error, RuntimeError)
        self.repo.delete_by_execution_id.assert_called_once_with(self.EXEC_ID, user_model.user_id)

    def test_conversation_failure_after_registration_removes_execution_workspace(self, workflow_config, user_model):
        conversation = MagicMock()
        conversation.history = []
        conversation.update.side_effect = RuntimeError("es down")
        get_conv = MagicMock(return_value=("conv-1", conversation, 0, False))
        repo = MagicMock()
        with (
            patch('uuid.uuid4', return_value=UUID(self.EXEC_ID)),
            patch('codemie.service.workflow_service.AgentWorkspaceService'),
            patch('codemie.service.workflow_service.AgentWorkspaceRepository', return_value=repo),
            patch.object(WorkflowService, '_get_or_create_conversation', get_conv),
            patch.object(WorkflowService, '_augment_user_input_with_history', return_value="input"),
            pytest.raises(RuntimeError, match="es down"),
        ):
            WorkflowService.create_workflow_execution(
                workflow_config, user_model, "task input", file_names=["f1"], conversation_id="conv-1"
            )
        repo.delete_by_execution_id.assert_called_once_with(self.EXEC_ID, user_model.user_id)

    def test_cleanup_error_does_not_mask_original_error(self, workflow_config, user_model):
        _, _, _, _, _, error = self._run(
            workflow_config,
            user_model,
            ["f1"],
            None,
            save_side_effect=RuntimeError("db down"),
            cleanup_side_effect=ValueError("cleanup broke"),
        )
        assert isinstance(error, RuntimeError)
        assert str(error) == "db down"

    def test_no_cleanup_without_run_files(self, workflow_config, user_model):
        self._run(workflow_config, user_model, [], None, save_side_effect=RuntimeError("db down"))
        self.repo.delete_by_execution_id.assert_not_called()

    def _real_service(self, read_error: Exception | None = None) -> AgentWorkspaceService:
        service = AgentWorkspaceService.__new__(AgentWorkspaceService)
        service.repository = MagicMock()
        service.repository.get_by_conversation_for_user.return_value = MagicMock(id="ws-1")
        service.repository.list_files.return_value = []
        service.repository.get_file.return_value = None
        service.repository.find_by_blob.return_value = None
        service.repository.save_file.side_effect = lambda workspace_file: workspace_file
        service.file_repository = MagicMock()
        service.file_repository.read_file.return_value = MagicMock(content=b"data")
        service.file_repository.read_file.side_effect = read_error
        return service

    def test_real_user_entity_and_real_workspace_service_register_owned_file(self, workflow_config, user_model):
        token = FileObject(name="a.pdf", mime_type="application/pdf", owner=user_model.user_id).to_encoded_url()
        service = self._real_service()
        with (
            patch('uuid.uuid4', return_value=UUID(self.EXEC_ID)),
            patch('codemie.service.workflow_service.AgentWorkspaceService', return_value=service),
            patch.object(WorkflowService, '_augment_user_input_with_history', return_value="input"),
            patch.object(WorkflowExecution, 'save'),
        ):
            result = WorkflowService.create_workflow_execution(workflow_config, user_model, "x", file_names=[token])
        assert result.execution_id == self.EXEC_ID

    def test_real_user_entity_missing_blob_raises_validation_error(self, workflow_config, user_model):
        token = FileObject(name="a.pdf", mime_type="application/pdf", owner=user_model.user_id).to_encoded_url()
        service = self._real_service(read_error=FileNotFoundError("gone"))
        with (
            patch('uuid.uuid4', return_value=UUID(self.EXEC_ID)),
            patch('codemie.service.workflow_service.AgentWorkspaceService', return_value=service),
            patch('codemie.service.workflow_service.AgentWorkspaceRepository'),
            patch.object(WorkflowService, '_augment_user_input_with_history', return_value="input"),
            pytest.raises(ValidationException),
        ):
            WorkflowService.create_workflow_execution(workflow_config, user_model, "x", file_names=[token])


def test_create_workflow_execution_stores_config_hash_when_runtime_checks_enabled(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    user_model: UserEntity,
) -> None:
    expected_hash = hashlib.sha256(workflow_config.yaml_config.encode("utf-8")).hexdigest()

    with patch('codemie.service.workflow_service.runtime_checks_enabled', return_value=True):
        with patch.object(WorkflowExecution, 'save'):
            result = workflow_service.create_workflow_execution(workflow_config, user_model, "input")

    assert result.config_hash == expected_hash

    workflow_config.yaml_config = workflow_config.yaml_config + "\n# edited"
    assert result.config_hash == expected_hash


def test_create_workflow_execution_leaves_config_hash_null_when_runtime_checks_disabled(
    workflow_service: WorkflowService,
    workflow_config: WorkflowConfig,
    user_model: UserEntity,
) -> None:
    with patch('codemie.service.workflow_service.runtime_checks_enabled', return_value=False):
        with patch.object(WorkflowExecution, 'save'):
            result = workflow_service.create_workflow_execution(workflow_config, user_model, "input")

    assert result.config_hash is None
