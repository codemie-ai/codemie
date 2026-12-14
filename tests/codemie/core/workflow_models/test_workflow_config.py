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

from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm.exc import StaleDataError
from sqlmodel import Session, SQLModel

from codemie.configs import config
from codemie.core.exceptions import NotFoundException
from codemie.core.workflow_models import (
    WorkflowConfig,
    WorkflowRetryPolicy,
    YamlConfigHistory,
    RETRY_POLICY_DEFAULT_BACKOFF_FACTOR,
    RETRY_POLICY_DEFAULT_MAX_INTERVAL,
    RETRY_POLICY_DEFAULT_MAX_ATTEMPTS,
    RETRY_POLICY_DEFAULT_INITIAL_INTERVAL,
)
from codemie.rest_api.models.base import BaseModelWithSQLSupport
from codemie.rest_api.security.user import User
from codemie.core.workflow_models.workflow_config import WorkflowConfigListResponse


# WorkflowConfig's JSONB-typed columns have no SQLite compiler by default. Registering a
# fallback (render JSONB as plain JSON on SQLite) is a test-only concern -- it doesn't touch
# production code -- and lets these tests exercise a real in-memory SQLite session instead of
# a fully-mocked one.
@compiles(JSONB, "sqlite")
def _compile_jsonb_as_json_on_sqlite(element, compiler, **kw):
    return "JSON"


class TestWorkflowConfig:
    @pytest.fixture
    def mock_user(self):
        return User(
            id="user",
            project_names=["app"],
            admin_project_names=["app"],
        )

    @pytest.fixture
    def mock_non_admin_user(self):
        mock_user = MagicMock()
        mock_user.is_admin = False
        return mock_user

    def test_parse_yaml_config(self):
        yaml_data = """
        name: Sequential Workflow Example
        description: Example of sequential workflow
        start_hint: Start by describing your goal
        mode: Sequential

        execution_config:
            assistants:
              - id: "assistant_1"
                assistant_id: "assistant_1"
                name: "Test Assistant"
                description: "This is a test assistant."
                model: "test_model"
        """
        result = WorkflowConfig.from_yaml(yaml_data)
        assert isinstance(result, WorkflowConfig)
        assert result.start_hint == "Start by describing your goal"
        assert len(result.assistants) == 1
        assert result.assistants[0].id == "assistant_1"

    def test_start_hint_property(self):
        """Test that start_hint property can be set and retrieved."""
        wf = WorkflowConfig(
            id="wf-test",
            name="Test Workflow",
            description="Test description",
            start_hint="This is a helpful hint to get started",
        )
        assert wf.start_hint == "This is a helpful hint to get started"

    def test_start_hint_optional_none(self):
        """Test that start_hint can be None."""
        wf = WorkflowConfig(
            id="wf-test-2",
            name="Test Workflow 2",
            description="Test description without hint",
            start_hint=None,
        )
        assert wf.start_hint is None

    def test_start_hint_in_model_dump(self):
        """Test that start_hint is included in model dump."""
        wf = WorkflowConfig(
            id="wf-test-3",
            name="Test Workflow 3",
            description="Test description",
            start_hint="Start by analyzing the requirements",
        )
        dumped = wf.model_dump()
        assert dumped["start_hint"] == "Start by analyzing the requirements"

    def test_get_effective_retry_policy(self, workflow_config):
        # Set up a workflow config with a default retry policy
        default_retry_policy = WorkflowRetryPolicy(
            max_attempts=3, initial_interval=1.0, backoff_factor=2.0, max_interval=60.0
        )
        workflow_config.retry_policy = default_retry_policy

        # Define a specific retry policy for a state
        specific_state_retry_policy = WorkflowRetryPolicy(
            max_attempts=5, initial_interval=0.5, backoff_factor=2.5, max_interval=30.0
        )
        workflow_config.states[0].retry_policy = specific_state_retry_policy

        # Test getting effective retry policy for a state with a specific policy
        state_retry_policy = workflow_config.get_effective_retry_policy(workflow_config.states[0])
        assert state_retry_policy.initial_interval == specific_state_retry_policy.initial_interval
        assert state_retry_policy.backoff_factor == specific_state_retry_policy.backoff_factor
        assert state_retry_policy.max_interval == specific_state_retry_policy.max_interval
        assert state_retry_policy.max_attempts == specific_state_retry_policy.max_attempts

        # Test getting effective retry policy for a state without a specific policy
        no_policy_state_retry_policy = workflow_config.get_effective_retry_policy(workflow_config.states[1])
        assert no_policy_state_retry_policy.initial_interval == default_retry_policy.initial_interval
        assert no_policy_state_retry_policy.backoff_factor == default_retry_policy.backoff_factor
        assert no_policy_state_retry_policy.max_interval == default_retry_policy.max_interval
        assert no_policy_state_retry_policy.max_attempts == default_retry_policy.max_attempts

        # Test getting effective retry policy when no policy is defined at both levels
        workflow_config.retry_policy = WorkflowRetryPolicy()
        workflow_config.states[0].retry_policy = WorkflowRetryPolicy()
        fallback_retry_policy = workflow_config.get_effective_retry_policy(workflow_config.states[0])
        assert fallback_retry_policy.initial_interval == RETRY_POLICY_DEFAULT_INITIAL_INTERVAL
        assert fallback_retry_policy.backoff_factor == RETRY_POLICY_DEFAULT_BACKOFF_FACTOR
        assert fallback_retry_policy.max_interval == RETRY_POLICY_DEFAULT_MAX_INTERVAL
        assert fallback_retry_policy.max_attempts == RETRY_POLICY_DEFAULT_MAX_ATTEMPTS

    def test_get_max_concurrency(self, workflow_config):
        workflow_config.max_concurrency = None
        assert workflow_config.get_max_concurrency() == config.WORKFLOW_DEFAULT_CONCURRENCY

        workflow_config.max_concurrency = config.WORKFLOW_MAX_CONCURRENCY
        assert workflow_config.get_max_concurrency() == config.WORKFLOW_MAX_CONCURRENCY

        workflow_config.max_concurrency = 0
        assert workflow_config.get_max_concurrency() == 1

        workflow_config.max_concurrency = config.WORKFLOW_MAX_CONCURRENCY + 1
        assert workflow_config.get_max_concurrency() == config.WORKFLOW_MAX_CONCURRENCY


class TestWorkflowConfigConversationStarters:
    def test_default_is_empty_list(self):
        assert WorkflowConfig(name="wf", description="d", project="p").conversation_starters == []

    def test_none_coerced_to_empty_list(self):
        assert (
            WorkflowConfig(name="wf", description="d", project="p", conversation_starters=None).conversation_starters
            == []
        )

    def test_entries_trimmed_and_empties_dropped(self):
        wf = WorkflowConfig(name="wf", description="d", project="p", conversation_starters=[" a ", "", "  "])
        assert wf.conversation_starters == ["a"]


_STARTERS_YAML = (
    "name: wf\n"
    "description: d\n"
    "mode: Sequential\n"
    "{starters}"
    "execution_config:\n"
    "  assistants: []\n"
    "  states: []\n"
)


class TestWorkflowConfigYamlConversationStarters:
    def test_from_yaml_parses_starters(self):
        wf = WorkflowConfig.from_yaml(_STARTERS_YAML.format(starters="conversation_starters: [a, b]\n"))
        assert wf.conversation_starters == ["a", "b"]

    def test_from_yaml_missing_key_yields_empty_list(self):
        assert WorkflowConfig.from_yaml(_STARTERS_YAML.format(starters="")).conversation_starters == []

    def test_template_from_yaml_parses_starters(self):
        from codemie.core.workflow_models.workflow_config import WorkflowConfigTemplate

        raw = _STARTERS_YAML.format(starters="conversation_starters: [a, b]\n") + "slug: s\n"
        assert WorkflowConfigTemplate.from_yaml(raw).conversation_starters == ["a", "b"]

    def test_template_model_construct_fallback_carries_starters(self):
        from codemie.core.workflow_models.workflow_config import WorkflowConfigTemplate

        raw = (
            _STARTERS_YAML.format(starters="conversation_starters: [a, b]\nslug: s\n")
            + "  messages_limit_before_summarization: ${input:limit}\n"
        )
        tmpl = WorkflowConfigTemplate.from_yaml(raw)
        assert tmpl.conversation_starters == ["a", "b"]

    def test_template_model_construct_fallback_missing_key_yields_empty_list(self):
        from codemie.core.workflow_models.workflow_config import WorkflowConfigTemplate

        raw = _STARTERS_YAML.format(starters="slug: s\n") + "  messages_limit_before_summarization: ${input:limit}\n"
        assert WorkflowConfigTemplate.from_yaml(raw).conversation_starters == []


_INVALID_STARTERS_YAML = [
    pytest.param("conversation_starters: [a, b, c, d, e]\n", id="more-than-four"),
    pytest.param("conversation_starters: ['" + "x" * 201 + "']\n", id="over-200-chars"),
    pytest.param("conversation_starters: [a, '  ']\n", id="blank-entry"),
    pytest.param("conversation_starters: just a string\n", id="scalar-not-a-list"),
]


class TestWorkflowConfigYamlConversationStartersLimits:
    """YAML import and templates enforce the same starter limits as the create/update requests."""

    @pytest.mark.parametrize("starters", _INVALID_STARTERS_YAML)
    def test_from_yaml_rejects_invalid_starters(self, starters):
        assert WorkflowConfig.from_yaml(_STARTERS_YAML.format(starters=starters)) is None

    @pytest.mark.parametrize("starters", _INVALID_STARTERS_YAML)
    def test_template_from_yaml_rejects_invalid_starters(self, starters):
        from codemie.core.workflow_models.workflow_config import WorkflowConfigTemplate

        raw = _STARTERS_YAML.format(starters=starters) + "slug: s\n"
        assert WorkflowConfigTemplate.from_yaml(raw) is None

    @pytest.mark.parametrize("starters", _INVALID_STARTERS_YAML)
    def test_template_model_construct_fallback_rejects_invalid_starters(self, starters):
        from codemie.core.workflow_models.workflow_config import WorkflowConfigTemplate

        raw = (
            _STARTERS_YAML.format(starters=starters + "slug: s\n")
            + "  messages_limit_before_summarization: ${input:limit}\n"
        )
        assert WorkflowConfigTemplate.from_yaml(raw) is None

    def test_from_yaml_accepts_four_starters_of_200_chars_and_trims(self):
        longest = "x" * 200
        wf = WorkflowConfig.from_yaml(
            _STARTERS_YAML.format(starters=f"conversation_starters: [' a ', b, c, '{longest}']\n")
        )
        assert wf.conversation_starters == ["a", "b", "c", longest]

    def test_from_yaml_empty_list_and_null_give_empty_list(self):
        for value in ("conversation_starters: []\n", "conversation_starters:\n"):
            assert WorkflowConfig.from_yaml(_STARTERS_YAML.format(starters=value)).conversation_starters == []


class TestWorkflowConfigListResponse:
    def test_conversation_starters_in_dump(self):
        item = WorkflowConfigListResponse(
            name="n", description="d", project="app", shared=True, mode="Sequential", conversation_starters=["a"]
        )
        assert item.model_dump()["conversation_starters"] == ["a"]

    def test_start_hint_is_present_in_dump(self):
        """Test that start_hint property is included in model dump."""
        item = WorkflowConfigListResponse(
            id="wf-1",
            name="Test Workflow",
            description="Test workflow description",
            start_hint="Try: summarize the repo and suggest next steps",
            project="app",
            shared=True,
            mode="Sequential",
        )
        dumped = item.model_dump()
        assert dumped["start_hint"] == "Try: summarize the repo and suggest next steps"

    def test_start_hint_optional(self):
        """Test that start_hint is optional and can be None."""
        item = WorkflowConfigListResponse(
            id="wf-2",
            name="Test Workflow 2",
            description="Test workflow without start hint",
            start_hint=None,
            project="app",
            shared=False,
            mode="Autonomous",
        )
        dumped = item.model_dump()
        assert dumped["start_hint"] is None


class TestParseExecutionConfigSkillIds:
    """Tests that parse_execution_config correctly handles skill_ids from YAML,
    including the edge case where YAML has 'skill_ids:' with no value (null)."""

    def test_parse_execution_config_null_skill_ids_coerced_to_empty_list(self):
        """YAML with 'skill_ids:' (null value) must produce skill_ids=[] not None."""
        import yaml

        yaml_config = yaml.dump(
            {
                "assistants": [{"id": "a1", "model": "gpt-4.1", "skill_ids": None}],
                "states": [],
            }
        )
        wf = WorkflowConfig(id="wf1", name="WF", description="", yaml_config=yaml_config)
        wf.parse_execution_config()

        assert len(wf.assistants) == 1
        assert (
            wf.assistants[0].skill_ids == []
        ), "skill_ids must be [] not None when YAML has 'skill_ids:' with no value"

    def test_parse_execution_config_populated_skill_ids_preserved(self):
        """YAML with actual skill IDs must populate skill_ids correctly."""
        import yaml

        yaml_config = yaml.dump(
            {
                "assistants": [{"id": "a1", "model": "gpt-4.1", "skill_ids": ["skill-abc"]}],
                "states": [],
            }
        )
        wf = WorkflowConfig(id="wf2", name="WF", description="", yaml_config=yaml_config)
        wf.parse_execution_config()

        assert len(wf.assistants) == 1
        assert wf.assistants[0].skill_ids == ["skill-abc"]

    def test_parse_execution_config_missing_skill_ids_defaults_to_empty_list(self):
        """YAML assistant without skill_ids field must default to []."""
        import yaml

        yaml_config = yaml.dump(
            {
                "assistants": [{"id": "a1", "model": "gpt-4.1"}],
                "states": [],
            }
        )
        wf = WorkflowConfig(id="wf3", name="WF", description="", yaml_config=yaml_config)
        wf.parse_execution_config()

        assert len(wf.assistants) == 1
        assert wf.assistants[0].skill_ids == []


class TestWorkflowConfigPoolFields:
    def test_parse_execution_config_pool_config(self):
        import yaml

        yaml_config = yaml.dump(
            {
                "pool_config": {
                    "enabled": True,
                    "min_size": 3,
                    "max_size": 10,
                    "refill_interval_seconds": 60,
                },
                "states": [],
            }
        )
        wf = WorkflowConfig(name="Test", description="Test", yaml_config=yaml_config)
        wf.parse_execution_config()
        assert wf.pool_config is not None
        assert wf.pool_config.enabled is True
        assert wf.pool_config.min_size == 3
        assert wf.pool_config.max_size == 10
        assert wf.pool_config.refill_interval_seconds == 60

    def test_parse_execution_config_no_pool_config_defaults_to_none(self):
        import yaml

        yaml_config = yaml.dump({"states": []})
        wf = WorkflowConfig(name="Test", description="Test", yaml_config=yaml_config)
        wf.parse_execution_config()
        assert wf.pool_config is None

    def test_parse_execution_config_max_nesting_level(self):
        import yaml

        yaml_config = yaml.dump({"max_nesting_level": 3, "states": []})
        wf = WorkflowConfig(name="Test", description="Test", yaml_config=yaml_config)
        wf.parse_execution_config()
        assert wf.max_nesting_level == 3

    def test_parse_execution_config_no_max_nesting_level_defaults_to_none(self):
        import yaml

        yaml_config = yaml.dump({"states": []})
        wf = WorkflowConfig(name="Test", description="Test", yaml_config=yaml_config)
        wf.parse_execution_config()
        assert wf.max_nesting_level is None

    def test_pool_config_field_defaults_to_none(self):
        wf = WorkflowConfig(name="Test", description="Test")
        assert wf.pool_config is None

    def test_max_nesting_level_defaults_to_none(self):
        wf = WorkflowConfig(name="Test", description="Test")
        assert wf.max_nesting_level is None


class TestWorkflowConfigUpdatePreservesHistory:
    def test_update_restores_db_history_when_not_passed(self):
        current = WorkflowConfig(
            id="wf_1",
            name="Old",
            description="d",
            yaml_config_history=[YamlConfigHistory(yaml_config="prior-yaml", date=datetime(2026, 1, 1))],
        )
        workflow = WorkflowConfig(id="wf_1", name="New", description="d", yaml_config_history=[])

        with (
            patch.object(WorkflowConfig, "find_by_id", return_value=current),
            patch.object(BaseModelWithSQLSupport, "update") as mock_super_update,
        ):
            workflow.update()

        assert [entry.yaml_config for entry in workflow.yaml_config_history] == ["prior-yaml"]
        mock_super_update.assert_called_once_with(refresh=False, validate=True)

    def test_update_preserves_null_history_when_not_passed(self):
        current = WorkflowConfig(id="wf_1", name="Old", description="d")
        current.yaml_config_history = None
        workflow = WorkflowConfig(id="wf_1", name="New", description="d", yaml_config_history=[])

        with (
            patch.object(WorkflowConfig, "find_by_id", return_value=current),
            patch.object(BaseModelWithSQLSupport, "update"),
        ):
            workflow.update()

        assert workflow.yaml_config_history is None

    def test_update_uses_explicit_history(self):
        current = WorkflowConfig(
            id="wf_1",
            name="Old",
            description="d",
            yaml_config_history=[YamlConfigHistory(yaml_config="prior-yaml", date=datetime(2026, 1, 1))],
        )
        workflow = WorkflowConfig(id="wf_1", name="New", description="d", yaml_config_history=[])
        explicit = [YamlConfigHistory(yaml_config="old: yaml", date=datetime(2026, 2, 1))]

        with (
            patch.object(WorkflowConfig, "find_by_id", return_value=current),
            patch.object(BaseModelWithSQLSupport, "update") as mock_super_update,
        ):
            workflow.update(yaml_config_history=explicit)

        assert workflow.yaml_config_history is explicit
        mock_super_update.assert_called_once_with(refresh=False, validate=True)

    def test_update_raises_when_workflow_is_missing(self):
        workflow = WorkflowConfig(id="missing", name="n", description="d")

        with (
            patch.object(WorkflowConfig, "find_by_id", return_value=None),
            pytest.raises(NotFoundException, match="WorkflowConfig missing not found"),
        ):
            workflow.update()

    def test_update_propagates_stale_data_error_when_deleted_after_find_by_id(self):
        engine = create_engine("sqlite:///:memory:")
        SQLModel.metadata.create_all(engine, tables=[WorkflowConfig.__table__])

        with patch.object(WorkflowConfig, "get_engine", return_value=engine):
            workflow = WorkflowConfig(id="wf_stale", name="Old", description="d")
            workflow.save()

            real_find_by_id = WorkflowConfig.find_by_id

            def _find_by_id_then_delete(id_):
                # WorkflowConfig.update()'s own pre-check succeeds here (the row still
                # exists), then the row is deleted directly via the engine before control
                # returns to update() -- simulating a delete that lands between the
                # subclass's find_by_id pre-check and the base class's own session.get().
                result = real_find_by_id(id_)
                with Session(engine) as other_session:
                    obj = other_session.get(WorkflowConfig, id_)
                    if obj is not None:
                        other_session.delete(obj)
                        other_session.commit()
                return result

            with patch.object(WorkflowConfig, "find_by_id", side_effect=_find_by_id_then_delete):
                with pytest.raises(StaleDataError):
                    workflow.update()

            with Session(engine) as session:
                assert session.get(WorkflowConfig, "wf_stale") is None


def test_get_by_icon_url_returns_only_workflows_with_that_exact_url():
    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine, tables=[WorkflowConfig.__table__])

    with patch.object(WorkflowConfig, "get_engine", return_value=engine):
        WorkflowConfig(id="wf_a", name="A", description="d", icon_url="icon-a").save()
        WorkflowConfig(id="wf_b", name="B", description="d", icon_url="icon-b").save()
        WorkflowConfig(id="wf_c", name="C", description="d", icon_url="icon-a").save()

        matches = WorkflowConfig.get_by_icon_url("icon-a")

    assert sorted(workflow.id for workflow in matches) == ["wf_a", "wf_c"]


def test_template_from_yaml_extracts_required_variables():
    raw = (
        "name: Example\n"
        "description: Team ${input:team_name}\n"
        "slug: template-placeholder-test\n"
        "mode: Sequential\n"
        "start_hint: ${input:start_hint}\n"
        "execution_config:\n"
        "  assistants: []\n"
        "  states:\n"
        "    - id: step\n"
        '      assistant_id: "${input:assistant_id}"\n'
        "      task: do work\n"
        "      next: {}\n"
    )
    from codemie.core.workflow_models.workflow_config import WorkflowConfigTemplate

    tmpl = WorkflowConfigTemplate.from_yaml(raw)
    assert tmpl is not None
    assert tmpl.slug == "template-placeholder-test"
    assert "${input:team_name}" in tmpl.description
    assert "${input:assistant_id}" in tmpl.yaml_config
    assert tmpl.template_source == raw
    assert tmpl.required_variables == ["team_name", "start_hint", "assistant_id"]


def test_template_from_yaml_loads_mid_string_quoted_placeholder():
    raw = '''name: Example
description: "Process ${input:topic} data"
slug: template-placeholder-mid-string
mode: Sequential
start_hint: hint
execution_config:
  assistants: []
  states: []
'''
    from codemie.core.workflow_models.workflow_config import WorkflowConfigTemplate

    tmpl = WorkflowConfigTemplate.from_yaml(raw)
    assert tmpl is not None
    assert tmpl.description == "Process ${input:topic} data"
    assert tmpl.required_variables == ["topic"]


def test_template_from_yaml_keeps_template_with_numeric_field_placeholder():
    raw = (
        "name: Example\n"
        "description: desc\n"
        "slug: cr001-test\n"
        "mode: Sequential\n"
        "execution_config:\n"
        "  assistants: []\n"
        "  states: []\n"
        "  messages_limit_before_summarization: ${input:limit}\n"
    )
    from codemie.core.workflow_models.workflow_config import WorkflowConfigTemplate

    tmpl = WorkflowConfigTemplate.from_yaml(raw)
    assert tmpl is not None
    assert tmpl.required_variables == ["limit"]
    assert tmpl.template_source == raw


def test_template_required_variables_include_name_placeholders():
    raw = (
        "name: Workflow for ${input:wf_name}\n"
        "description: desc\n"
        "slug: cr004-test\n"
        "mode: Sequential\n"
        "execution_config:\n"
        "  assistants: []\n"
        "  states: []\n"
    )
    from codemie.core.workflow_models.workflow_config import WorkflowConfigTemplate

    tmpl = WorkflowConfigTemplate.from_yaml(raw)
    assert tmpl is not None
    assert tmpl.required_variables == ["wf_name"]


def test_template_required_variables_include_wrapper_placeholders():
    raw = (
        "name: Example\n"
        "description: desc\n"
        "slug: cr004-supervisor-test\n"
        "mode: Sequential\n"
        "supervisor_prompt: Handle ${input:supervisor_var} cases\n"
        "execution_config:\n"
        "  assistants: []\n"
        "  states: []\n"
    )
    from codemie.core.workflow_models.workflow_config import WorkflowConfigTemplate

    tmpl = WorkflowConfigTemplate.from_yaml(raw)
    assert tmpl is not None
    assert tmpl.required_variables == ["supervisor_var"]


def test_template_from_yaml_returns_none_when_execution_config_is_not_a_mapping():
    raw = (
        "name: Example\n"
        "description: desc\n"
        "slug: non-mapping-execution-config\n"
        "mode: Sequential\n"
        "execution_config: ${input:execution_config}\n"
    )
    from codemie.core.workflow_models.workflow_config import WorkflowConfigTemplate

    assert WorkflowConfigTemplate.from_yaml(raw) is None


@pytest.mark.parametrize("yaml_mode", ["Legacy", "Autonomous", "42"])
def test_parse_execution_config_ignores_mode_key_in_yaml(yaml_mode):
    """The run path parses yaml_config too: a top-level `mode` in it must not change or break the workflow mode."""
    from codemie.core.workflow_models import WorkflowMode

    workflow = WorkflowConfig(
        name="wf",
        description="d",
        yaml_config=(
            f"mode: {yaml_mode}\n"
            "assistants:\n- id: helper\n"
            "states:\n- id: ask\n  assistant_id: helper\n  task: Say hello\n  next:\n    state_id: end\n"
        ),
    )

    workflow.parse_execution_config()

    assert workflow.mode == WorkflowMode.SEQUENTIAL
    assert [state.id for state in workflow.states] == ["ask"]


class TestWorkflowConfigHeadroomFields:
    def _parse(self, data):
        import yaml

        wf = WorkflowConfig(name="Test", description="Test", yaml_config=yaml.dump(data))
        wf.parse_execution_config()
        return wf

    def test_parse_execution_config_headroom(self):
        from codemie.service.headroom.models import HeadroomOverride, HeadroomStrategy

        wf = self._parse({"headroom": {"strategy": "aggressive"}, "states": []})

        assert wf.headroom_config == HeadroomOverride(strategy=HeadroomStrategy.AGGRESSIVE)
        assert wf.headroom_config.enabled is None
        assert wf.headroom_config.compress_user_messages is None
        assert wf.headroom_config.compress_tool_outputs is None

    def test_parse_execution_config_assistant_headroom(self):
        from codemie.service.headroom.models import HeadroomOverride

        wf = self._parse(
            {
                "assistants": [
                    {"id": "a1", "system_prompt": "p", "headroom": {"enabled": True}},
                    {"id": "a2", "system_prompt": "p"},
                ],
                "states": [],
            }
        )

        assert wf.assistants[0].headroom == HeadroomOverride(enabled=True)
        assert wf.assistants[1].headroom is None

    def test_parse_execution_config_absent_headroom_is_none(self):
        wf = self._parse({"headroom": {"enabled": True}, "states": []})
        assert wf.headroom_config is not None

        wf = self._parse({"states": []})
        assert wf.headroom_config is None

    def test_headroom_config_defaults_to_none(self):
        assert WorkflowConfig(name="Test", description="Test").headroom_config is None

    def test_template_inherits_headroom_config(self):
        from codemie.core.workflow_models.workflow_config import WorkflowConfigTemplate

        assert "headroom_config" in WorkflowConfigTemplate.model_fields


def test_headroom_config_visibility_in_responses():
    from codemie.core.workflow_models.workflow_config import (
        WorkflowConfigBase,
        WorkflowConfigListResponse,
        WorkflowConfigTemplate,
    )

    assert "headroom_config" in WorkflowConfigBase.model_fields
    assert "headroom_config" in WorkflowConfigTemplate.model_fields
    # The minimal list model excludes heavy fields; the editor reads headroom_config from the detail endpoint.
    assert "headroom_config" not in WorkflowConfigListResponse.model_fields
