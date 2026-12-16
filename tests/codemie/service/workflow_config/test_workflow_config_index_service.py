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

import pytest
from unittest.mock import patch, MagicMock
from codemie.configs import config
from codemie.rest_api.security.user import User
from codemie.service.workflow_config.workflow_config_index_service import WorkflowConfigIndexService


@pytest.fixture
def mock_admin_user():
    return User(id='test', roles=['admin'], is_admin=True)


@pytest.fixture
def mock_user():
    with patch.object(config, 'ENV', 'dev'):
        return User(id='test_user', roles=['user'], project_names=['demo'], is_admin=False)


@patch('codemie.service.workflow_config.workflow_config_index_service.Session')
def test_workflow_config_index_service_filter_by_user(mock_session_class, mock_admin_user):
    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    mock_session.exec.return_value.all.return_value = []
    mock_session.exec.return_value.one.return_value = 0

    WorkflowConfigIndexService.run(user=mock_admin_user, filter_by_user=True, page=1, per_page=20)

    actual_query = str(mock_session.exec.call_args[0][0])
    expected_conditions = "WHERE workflows.is_global = false AND workflows.created_by[:created_by_1] = :param_1 AND workflows.mode = :mode_1 ORDER BY workflows.update_date DESC NULLS LAST, workflows.id ASC\n LIMIT :param_2 OFFSET :param_3"

    assert actual_query.endswith(expected_conditions)


@patch('codemie.service.workflow_config.workflow_config_index_service.Session')
def test_workflow_config_index_service_all_for_admin(mock_session_class, mock_admin_user):
    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    mock_session.exec.return_value.all.return_value = []
    mock_session.exec.return_value.one.return_value = 0

    WorkflowConfigIndexService.run(user=mock_admin_user, filter_by_user=False, page=0, per_page=20)

    # For admin, no additional where clauses should be added
    actual_query = str(mock_session.exec.call_args[0][0])
    expected_conditions = "WHERE workflows.is_global = false AND workflows.mode = :mode_1 ORDER BY workflows.update_date DESC NULLS LAST, workflows.id ASC\n LIMIT :param_1 OFFSET :param_2"

    assert actual_query.endswith(expected_conditions)


@patch('codemie.service.workflow_config.workflow_config_index_service.Session')
def test_workflow_config_index_service_filters_by_ids(mock_session_class, mock_admin_user):
    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    mock_session.exec.return_value.all.return_value = []
    mock_session.exec.return_value.one.return_value = 0

    WorkflowConfigIndexService.run(
        user=mock_admin_user,
        filter_by_user=False,
        page=0,
        per_page=2,
        filters={"id": ["workflow-1", "workflow-2"]},
    )

    actual_query = str(mock_session.exec.call_args[0][0])

    assert "workflows.id IN (__[POSTCOMPILE_id_1])" in actual_query


@patch('codemie.service.workflow_config.workflow_config_index_service.Session')
def test_workflow_config_index_service_all_for_user(mock_session_class, mock_user):
    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    mock_session.exec.return_value.all.return_value = []
    mock_session.exec.return_value.one.return_value = 0

    WorkflowConfigIndexService.run(user=mock_user, filter_by_user=False, page=0, per_page=20)

    actual_query = str(mock_session.exec.call_args[0][0])
    expected_conditions = "WHERE workflows.is_global = false AND (workflows.project IN (__[POSTCOMPILE_project_1]) AND workflows.shared OR workflows.project IN (__[POSTCOMPILE_project_2]) OR (workflows.created_by ->> :created_by_1) = :param_1) AND workflows.mode = :mode_1 ORDER BY workflows.update_date DESC NULLS LAST, workflows.id ASC\n LIMIT :param_2 OFFSET :param_3"
    assert actual_query.endswith(expected_conditions)


@patch('codemie.service.workflow_config.workflow_config_index_service.Session')
def test_workflow_config_index_service_marketplace_scope(mock_session_class, mock_user):
    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    mock_session.exec.return_value.all.return_value = []
    mock_session.exec.return_value.one.return_value = 0

    WorkflowConfigIndexService.run(user=mock_user, filter_by_user=False, page=0, per_page=20, scope="marketplace")

    actual_query = str(mock_session.exec.call_args[0][0])
    expected_conditions = "WHERE workflows.mode = :mode_1 AND workflows.is_global = true ORDER BY workflows.update_date DESC NULLS LAST, workflows.id ASC\n LIMIT :param_1 OFFSET :param_2"
    assert actual_query.endswith(expected_conditions)
    assert "is_global = false" not in actual_query


@patch('codemie.service.workflow_config.workflow_config_index_service.Session')
def test_get_users_for_admin(mock_session_class, mock_admin_user):
    """Test get_users() returns all distinct workflow creators for admin users"""
    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session

    # Mock database response - these are CreatedByUser objects from workflow's created_by field
    # The created_by field stores objects with user_id, username, and name
    mock_creator1 = MagicMock()
    mock_creator1.user_id = "user1"
    mock_creator1.username = "user1"
    mock_creator1.name = "User One"

    mock_creator2 = MagicMock()
    mock_creator2.user_id = "user2"
    mock_creator2.username = "user2"
    mock_creator2.name = "User Two"

    mock_session.exec.return_value.all.return_value = [mock_creator1, mock_creator2]

    result = WorkflowConfigIndexService.get_users(user=mock_admin_user)

    assert len(result) == 2
    assert result[0].id == "user1"
    assert result[0].username == "user1"
    assert result[0].name == "User One"
    assert result[1].id == "user2"
    assert result[1].username == "user2"
    assert result[1].name == "User Two"

    # Verify query was called
    mock_session.exec.assert_called_once()
    actual_query = str(mock_session.exec.call_args[0][0])

    # Admin should see all non-global workflows, so is_global = false must be applied
    assert "SELECT DISTINCT workflows.created_by" in actual_query
    assert "workflows.mode = :mode_1" in actual_query
    assert "is_global = false" in actual_query


@patch('codemie.service.workflow_config.workflow_config_index_service.Session')
def test_get_users_for_regular_user(mock_session_class, mock_user):
    """Test get_users() returns only visible workflow creators for regular users"""
    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session

    # Mock database response - these are creator objects from workflow's created_by field
    mock_creator = MagicMock()
    mock_creator.user_id = "user1"
    mock_creator.username = "user1"
    mock_creator.name = "User One"

    mock_session.exec.return_value.all.return_value = [mock_creator]

    result = WorkflowConfigIndexService.get_users(user=mock_user)

    assert len(result) == 1
    assert result[0].id == "user1"
    assert result[0].username == "user1"
    assert result[0].name == "User One"

    # Verify query includes visibility filters for regular user
    actual_query = str(mock_session.exec.call_args[0][0])
    assert "SELECT DISTINCT workflows.created_by" in actual_query
    # Should include project/shared conditions for non-admin
    assert "workflows.project" in actual_query


@patch('codemie.service.workflow_config.workflow_config_index_service.Session')
def test_get_users_filters_out_empty_names(mock_session_class, mock_admin_user):
    """Test get_users() filters out users with empty names"""
    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session

    # Mock response with some users having empty names and None values
    mock_creator1 = MagicMock()
    mock_creator1.user_id = "user1"
    mock_creator1.username = "user1"
    mock_creator1.name = "User One"

    mock_creator2 = MagicMock()
    mock_creator2.user_id = "user2"
    mock_creator2.username = "user2"
    mock_creator2.name = ""  # Empty name - should be filtered out

    mock_creator3 = MagicMock()
    mock_creator3.user_id = "user3"
    mock_creator3.username = "user3"
    mock_creator3.name = "User Three"

    mock_session.exec.return_value.all.return_value = [
        mock_creator1,
        mock_creator2,
        mock_creator3,
        None,  # None value - should be filtered out
    ]

    result = WorkflowConfigIndexService.get_users(user=mock_admin_user)

    # Should only return users with non-empty names
    assert len(result) == 2
    assert result[0].id == "user1"
    assert result[0].name == "User One"
    assert result[1].id == "user3"
    assert result[1].name == "User Three"

    # Should filter out None and users with empty names
    assert all(creator and creator.name for creator in result)


@patch('codemie.service.workflow_config.workflow_config_index_service.Session')
def test_get_users_marketplace_scope(mock_session_class, mock_user):
    """Test get_users() with scope=marketplace returns only creators of globally published workflows"""
    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session

    mock_creator = MagicMock()
    mock_creator.user_id = "user1"
    mock_creator.username = "user1"
    mock_creator.name = "User One"

    mock_session.exec.return_value.all.return_value = [mock_creator]

    result = WorkflowConfigIndexService.get_users(user=mock_user, scope="marketplace")

    assert len(result) == 1
    assert result[0].id == "user1"

    actual_query = str(mock_session.exec.call_args[0][0])
    assert "workflows.is_global = true" in actual_query
    assert "is_global = false" not in actual_query
    assert "workflows.project" not in actual_query


@patch('codemie.service.workflow_config.workflow_config_index_service.Session')
def test_get_users_no_scope_excludes_global_for_regular_user(mock_session_class, mock_user):
    """Test get_users() without scope excludes globally published workflows for regular users"""
    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    mock_session.exec.return_value.all.return_value = []

    WorkflowConfigIndexService.get_users(user=mock_user)

    actual_query = str(mock_session.exec.call_args[0][0])
    assert "workflows.is_global = false" in actual_query
    assert "is_global = true" not in actual_query


@patch('codemie.service.workflow_config.workflow_config_index_service.Session')
def test_exclude_self_modifier_adds_where_clause(mock_session_class, mock_admin_user):
    """ExcludeSelfModifier appends WHERE id != <workflow_id> to the query."""
    from codemie.service.workflow_config.workflow_config_index_service import ExcludeSelfModifier

    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    mock_session.exec.return_value.all.return_value = []
    mock_session.exec.return_value.one.return_value = 0

    WorkflowConfigIndexService.run(
        user=mock_admin_user,
        filter_by_user=False,
        page=0,
        per_page=20,
        extra_modifiers=[ExcludeSelfModifier("wf-abc")],
    )

    actual_query = str(mock_session.exec.call_args[0][0])
    assert "workflows.id != :id_1" in actual_query


@patch('codemie.service.workflow_config.workflow_config_index_service.Session')
def test_run_without_extra_modifiers_unchanged(mock_session_class, mock_admin_user):
    """run() without extra_modifiers produces the same query as before."""
    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    mock_session.exec.return_value.all.return_value = []
    mock_session.exec.return_value.one.return_value = 0

    WorkflowConfigIndexService.run(user=mock_admin_user, filter_by_user=False, page=0, per_page=20)

    actual_query = str(mock_session.exec.call_args[0][0])
    expected_conditions = "WHERE workflows.is_global = false AND workflows.mode = :mode_1 ORDER BY workflows.update_date DESC NULLS LAST, workflows.id ASC\n LIMIT :param_1 OFFSET :param_2"
    assert actual_query.endswith(expected_conditions)


@patch('codemie.service.workflow_config.workflow_config_index_service.Session')
def test_workflow_config_index_service_filter_by_categories(mock_session_class, mock_admin_user):
    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    mock_session.exec.return_value.all.return_value = []
    mock_session.exec.return_value.one.return_value = 0

    WorkflowConfigIndexService.run(
        user=mock_admin_user,
        filter_by_user=False,
        page=0,
        per_page=20,
        filters={"categories": ["cat-1"]},
    )

    actual_query = str(mock_session.exec.call_args[0][0])
    assert "@>" in actual_query


@patch('codemie.service.workflow_config.workflow_config_index_service.Ability')
@patch.object(WorkflowConfigIndexService, '_query_postgres')
def test_run_minimal_response_carries_conversation_starters(mock_query, mock_ability, mock_admin_user):
    from codemie.core.workflow_models import WorkflowConfig

    mock_ability.return_value.list.return_value = []
    entry = WorkflowConfig(name="wf", description="d", project="p", conversation_starters=["a", "b"])
    mock_query.return_value = ([entry], 1)

    result = WorkflowConfigIndexService.run(
        user=mock_admin_user, filter_by_user=False, page=0, per_page=20, minimal_response=True
    )

    assert result.data[0].conversation_starters == ["a", "b"]


@patch('codemie.service.workflow_config.workflow_config_index_service.Ability')
@patch.object(WorkflowConfigIndexService, '_query_postgres')
def test_run_minimal_response_handles_legacy_null_conversation_starters(mock_query, mock_ability, mock_admin_user):
    from codemie.core.workflow_models import WorkflowConfig

    mock_ability.return_value.list.return_value = []
    entry = WorkflowConfig(name="wf", description="d", project="p")
    entry.conversation_starters = None
    mock_query.return_value = ([entry], 1)

    result = WorkflowConfigIndexService.run(
        user=mock_admin_user, filter_by_user=False, page=0, per_page=20, minimal_response=True
    )

    assert result.data[0].conversation_starters == []


def _list_query(user, categories, **kwargs):
    """The SQL text ``WorkflowConfigIndexService.run`` hands the session for a category-filtered list."""
    with patch('codemie.service.workflow_config.workflow_config_index_service.Session') as session_class:
        session = MagicMock()
        session_class.return_value.__enter__.return_value = session
        session.exec.return_value.all.return_value = []
        session.exec.return_value.one.return_value = 0
        WorkflowConfigIndexService.run(
            user=user, filter_by_user=False, page=0, per_page=20, filters={"categories": categories}, **kwargs
        )
    return str(session.exec.call_args[0][0])


def test_category_filtered_admin_list_without_scope_is_the_non_global_sequential_workflows(mock_admin_user):
    """The project split of the category count: non-global workflows, sequential only, in the category."""
    query = _list_query(mock_admin_user, ["cat-1"])

    assert "workflows.is_global = false" in query
    assert "workflows.is_global = true" not in query
    assert "workflows.mode = :mode_1" in query
    assert query.count("@>") == 1


def test_category_filtered_marketplace_list_is_the_global_sequential_workflows(mock_admin_user):
    """The marketplace split of the category count: global workflows, sequential only, in the category."""
    query = _list_query(mock_admin_user, ["cat-1"], scope="marketplace")

    assert "workflows.is_global = true" in query
    assert "is_global = false" not in query
    assert "workflows.mode = :mode_1" in query
    assert query.count("@>") == 1


def test_two_category_ids_are_any_of_two_containment_terms(mock_admin_user):
    query = _list_query(mock_admin_user, ["cat-1", "cat-2"])

    assert query.count("@>") == 2
    first, second = (query.index("@>"), query.rindex("@>"))
    assert " OR " in query[first:second]
