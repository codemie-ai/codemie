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

"""
Tests for git datasource validation when token is missing.
Tests both create and reindex operations.
"""

import pytest
from unittest.mock import Mock, patch

from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.routers.index.code_repositories import CreateIndexRequest


class TestCreateDatasourceValidation:
    """Test that create datasource operation validates git credentials."""

    @patch('codemie.rest_api.routers.index.code_repositories.ensure_application_exists')
    @patch('codemie.rest_api.routers.index.code_repositories.index_code_datasource_in_background')
    @patch('codemie.rest_api.routers.index._common.SettingsService.get_git_creds')
    @patch('codemie.rest_api.routers.index.code_repositories.Application.get_by_id')
    @patch('codemie.rest_api.routers.index._common.IndexInfo.filter_by_project_and_repo_ignore_case')
    @patch('codemie.rest_api.routers.index.code_repositories.request_summary_manager.create_request_summary')
    def test_create_datasource_validates_credentials(
        self, mock_summary, mock_index_filter, mock_get_app, mock_get_creds, mock_index_bg, mock_ensure_app
    ):
        """Test that creating a datasource validates git credentials."""
        from codemie.rest_api.routers.index.code_repositories import create_index_application

        # Mock that no existing datasource exists
        mock_index_filter.return_value = []

        mock_app = Mock()
        mock_app.name = "test-app"
        mock_get_app.return_value = mock_app

        mock_get_creds.return_value = Mock(token="valid-token")

        mock_request = Mock()
        mock_request.state.uuid = "uuid123"
        mock_request.state.user.is_demo_user = False
        mock_user_model = Mock()
        mock_request.state.user.as_user_model.return_value = mock_user_model

        mock_user = Mock()
        mock_user.id = "user123"

        create_git_repo_request = CreateIndexRequest(
            name="test-repo",
            link="https://gitlab.com/repo",
            branch="main",
            setting_id="setting123",
            description="Test repo",
            index_type="code",
            guardrail_assignments=None,
        )

        # Act
        create_index_application(
            app_name="test-app",
            create_git_repo_request=create_git_repo_request,
            request=mock_request,
            tasks=Mock(),
            user=mock_user,
        )

        # Assert - verify credentials were validated
        mock_get_creds.assert_called_with(
            user_id="user123",
            project_name="test-app",
            repo_link="https://gitlab.com/repo",
            setting_id="setting123",
        )
        assert mock_get_creds.call_count >= 1

    @patch('codemie.rest_api.routers.index.code_repositories.ensure_application_exists')
    @patch('codemie.rest_api.routers.index._common.SettingsService.get_git_creds')
    @patch('codemie.rest_api.routers.index.code_repositories.Application.get_by_id')
    @patch('codemie.rest_api.routers.index._common.IndexInfo.filter_by_project_and_repo_ignore_case')
    @patch('codemie.rest_api.routers.index.code_repositories.request_summary_manager.create_request_summary')
    def test_create_datasource_fails_with_missing_token(
        self, mock_summary, mock_index_filter, mock_get_app, mock_get_creds, mock_ensure_app
    ):
        """Test that creating a datasource fails with proper error when token is missing."""
        from codemie.rest_api.routers.index.code_repositories import create_index_application

        mock_index_filter.return_value = []

        mock_app = Mock()
        mock_app.name = "test-app"
        mock_get_app.return_value = mock_app

        # Simulate missing token error
        mock_get_creds.side_effect = Exception(
            "1 validation error for Credentials\ntoken\n  Field required [type=missing]"
        )

        mock_request = Mock()
        mock_request.state.uuid = "uuid123"
        mock_request.state.user.is_demo_user = False
        mock_user_model = Mock()
        mock_request.state.user.as_user_model.return_value = mock_user_model

        mock_user = Mock()
        mock_user.id = "user123"

        create_git_repo_request = CreateIndexRequest(
            name="test-repo",
            link="https://gitlab.com/repo",
            branch="main",
            setting_id="setting123",
            description="Test repo",
            index_type="code",
            guardrail_assignments=None,
        )

        # Act & Assert
        with pytest.raises(ExtendedHTTPException) as exc_info:
            create_index_application(
                app_name="test-app",
                create_git_repo_request=create_git_repo_request,
                request=mock_request,
                tasks=Mock(),
                user=mock_user,
            )

        assert exc_info.value.code == 422
        assert exc_info.value.message == "Invalid Git Integration Configuration"
        assert "missing a required token" in exc_info.value.details

    @patch('codemie.rest_api.routers.index._common.GitBatchLoader.test_public_access')
    @patch('codemie.rest_api.routers.index.code_repositories.ensure_application_exists')
    @patch('codemie.rest_api.routers.index.code_repositories.index_code_datasource_in_background')
    @patch('codemie.rest_api.routers.index.code_repositories.Application.get_by_id')
    @patch('codemie.rest_api.routers.index._common.IndexInfo.filter_by_project_and_repo_ignore_case')
    @patch('codemie.rest_api.routers.index.code_repositories.request_summary_manager.create_request_summary')
    def test_create_datasource_without_setting_id_probes_public_access(
        self,
        mock_summary,
        mock_index_filter,
        mock_get_app,
        mock_index_bg,
        mock_ensure_app,
        mock_test_public_access,
    ):
        """Test that creating a datasource without integration probes public accessibility."""
        from codemie.rest_api.routers.index.code_repositories import create_index_application

        mock_index_filter.return_value = []
        mock_app = Mock()
        mock_app.name = "test-app"
        mock_get_app.return_value = mock_app
        mock_test_public_access.return_value = None  # public access succeeds

        mock_request = Mock()
        mock_request.state.uuid = "uuid123"
        mock_request.state.user.is_demo_user = False
        mock_request.state.user.as_user_model.return_value = Mock()

        mock_user = Mock()
        mock_user.id = "user123"

        create_git_repo_request = CreateIndexRequest(
            name="test-repo",
            link="https://github.com/owner/public-repo",
            branch="main",
            setting_id=None,
            description="Test repo",
            index_type="code",
            guardrail_assignments=None,
        )

        result = create_index_application(
            app_name="test-app",
            create_git_repo_request=create_git_repo_request,
            request=mock_request,
            tasks=Mock(),
            user=mock_user,
        )

        mock_test_public_access.assert_called_once_with("https://github.com/owner/public-repo")
        assert result.message == "Indexing of datasource test-repo has been started in the background"

    @patch('codemie.rest_api.routers.index._common.GitBatchLoader.test_public_access')
    @patch('codemie.rest_api.routers.index.code_repositories.ensure_application_exists')
    @patch('codemie.rest_api.routers.index.code_repositories.Application.get_by_id')
    @patch('codemie.rest_api.routers.index._common.IndexInfo.filter_by_project_and_repo_ignore_case')
    @patch('codemie.rest_api.routers.index.code_repositories.request_summary_manager.create_request_summary')
    def test_create_datasource_public_repo_inaccessible(
        self,
        mock_summary,
        mock_index_filter,
        mock_get_app,
        mock_ensure_app,
        mock_test_public_access,
    ):
        """Test that creating a datasource with inaccessible public URL raises 422."""
        from codemie.datasource.exceptions import ConnectionException
        from codemie.rest_api.routers.index.code_repositories import create_index_application

        mock_index_filter.return_value = []
        mock_app = Mock()
        mock_app.name = "test-app"
        mock_get_app.return_value = mock_app
        mock_test_public_access.side_effect = ConnectionException("git", "Repository not publicly accessible")

        mock_request = Mock()
        mock_request.state.uuid = "uuid123"
        mock_request.state.user.is_demo_user = False
        mock_request.state.user.as_user_model.return_value = Mock()

        mock_user = Mock()
        mock_user.id = "user123"

        create_git_repo_request = CreateIndexRequest(
            name="test-repo",
            link="https://github.com/owner/private-repo",
            branch="main",
            setting_id=None,
            description="Test repo",
            index_type="code",
            guardrail_assignments=None,
        )

        with pytest.raises(ExtendedHTTPException) as exc_info:
            create_index_application(
                app_name="test-app",
                create_git_repo_request=create_git_repo_request,
                request=mock_request,
                tasks=Mock(),
                user=mock_user,
            )

        assert exc_info.value.code == 422
        assert exc_info.value.message == "Repository Not Publicly Accessible"
        assert "Please select a Git integration" in exc_info.value.details

    @patch('codemie.rest_api.routers.index._common.GitBatchLoader.test_public_access')
    @patch('codemie.rest_api.routers.index.code_repositories.update_code_datasource_in_background')
    @patch('codemie.rest_api.routers.index._repository_support.GitRepo.get_by_app_id')
    @patch('codemie.rest_api.routers.index.code_repositories.Application.get_by_id')
    @patch('codemie.rest_api.routers.index.code_repositories.IndexInfo.filter_by_project_and_repo')
    @patch('codemie.rest_api.routers.index.code_repositories.request_summary_manager.create_request_summary')
    @patch('codemie.rest_api.routers.index.code_repositories.Ability')
    def test_reindex_public_repo_probes_accessibility(
        self,
        mock_ability,
        mock_summary,
        mock_index_info,
        mock_get_app,
        mock_get_repos,
        mock_update_bg,
        mock_test_public_access,
    ):
        """Test that reindexing a datasource with setting_id=None probes public accessibility."""
        from codemie.rest_api.routers.index.code_repositories import update_index_application

        mock_index = Mock()
        mock_index.project_name = "test-project"
        mock_index.index_type = "git"
        mock_index_info.return_value = [mock_index]

        mock_ability_instance = Mock()
        mock_ability_instance.can.return_value = True
        mock_ability.return_value = mock_ability_instance

        mock_app = Mock()
        mock_app.name = "test-app"
        mock_get_app.return_value = mock_app

        mock_repo = Mock()
        mock_repo.name = "test-repo"
        mock_repo.link = "https://github.com/owner/public-repo"
        mock_repo.setting_id = None  # previously created without integration
        mock_get_repos.return_value = [mock_repo]

        mock_test_public_access.return_value = None

        mock_request = Mock()
        mock_request.name = None
        mock_request.model_fields_set = set()

        mock_raw_request = Mock()
        mock_raw_request.state.uuid = "uuid123"

        mock_user = Mock()
        mock_user.id = "user123"
        mock_user.as_user_model.return_value = Mock()

        update_index_application(
            app_name="test-app",
            repo_name="test-repo",
            tasks=Mock(),
            request=mock_request,
            raw_request=mock_raw_request,
            full_reindex=True,
            skip_reindex=False,
            resume_indexing=False,
            user=mock_user,
        )

        mock_test_public_access.assert_called_once_with("https://github.com/owner/public-repo")

    @patch('codemie.rest_api.routers.index._common.GitBatchLoader.test_public_access')
    @patch('codemie.rest_api.routers.index.code_repositories.update_code_datasource_in_background')
    @patch('codemie.rest_api.routers.index._repository_support.GitRepo.get_by_app_id')
    @patch('codemie.rest_api.routers.index.code_repositories.Application.get_by_id')
    @patch('codemie.rest_api.routers.index.code_repositories.IndexInfo.filter_by_project_and_repo')
    @patch('codemie.rest_api.routers.index.code_repositories.request_summary_manager.create_request_summary')
    @patch('codemie.rest_api.routers.index.code_repositories.Ability')
    def test_reindex_public_repo_inaccessible(
        self,
        mock_ability,
        mock_summary,
        mock_index_info,
        mock_get_app,
        mock_get_repos,
        mock_update_bg,
        mock_test_public_access,
    ):
        """Test that reindexing raises 422 when public repo becomes inaccessible."""
        from codemie.datasource.exceptions import ConnectionException
        from codemie.rest_api.routers.index.code_repositories import update_index_application

        mock_index = Mock()
        mock_index.project_name = "test-project"
        mock_index.index_type = "git"
        mock_index_info.return_value = [mock_index]

        mock_ability_instance = Mock()
        mock_ability_instance.can.return_value = True
        mock_ability.return_value = mock_ability_instance

        mock_app = Mock()
        mock_app.name = "test-app"
        mock_get_app.return_value = mock_app

        mock_repo = Mock()
        mock_repo.name = "test-repo"
        mock_repo.link = "https://github.com/owner/now-private-repo"
        mock_repo.setting_id = None
        mock_get_repos.return_value = [mock_repo]

        mock_test_public_access.side_effect = ConnectionException("git", "Repository not publicly accessible")

        mock_request = Mock()
        mock_request.name = None
        mock_request.model_fields_set = set()

        mock_raw_request = Mock()
        mock_raw_request.state.uuid = "uuid123"

        mock_user = Mock()
        mock_user.id = "user123"
        mock_user.as_user_model.return_value = Mock()

        with pytest.raises(ExtendedHTTPException) as exc_info:
            update_index_application(
                app_name="test-app",
                repo_name="test-repo",
                tasks=Mock(),
                request=mock_request,
                raw_request=mock_raw_request,
                full_reindex=True,
                skip_reindex=False,
                resume_indexing=False,
                user=mock_user,
            )

        assert exc_info.value.code == 422
        assert exc_info.value.message == "Repository Not Publicly Accessible"


class TestReindexValidation:
    """Test that reindex operations validate git credentials."""

    @patch('codemie.rest_api.routers.index.code_repositories.update_code_datasource_in_background')
    @patch('codemie.rest_api.routers.index._common.SettingsService.get_git_creds')
    @patch('codemie.rest_api.routers.index._repository_support.GitRepo.get_by_app_id')
    @patch('codemie.rest_api.routers.index.code_repositories.Application.get_by_id')
    @patch('codemie.rest_api.routers.index.code_repositories.IndexInfo.filter_by_project_and_repo')
    @patch('codemie.rest_api.routers.index.code_repositories.request_summary_manager.create_request_summary')
    @patch('codemie.rest_api.routers.index.code_repositories.Ability')
    def test_full_reindex_validates_credentials(
        self, mock_ability, mock_summary, mock_index_info, mock_get_app, mock_get_repos, mock_get_creds, mock_update_bg
    ):
        """Test that full reindex action validates git credentials."""
        from codemie.rest_api.routers.index.code_repositories import update_index_application

        mock_index = Mock()
        mock_index.project_name = "test-project"
        mock_index.index_type = "git"
        mock_index_info.return_value = [mock_index]

        mock_ability_instance = Mock()
        mock_ability_instance.can.return_value = True
        mock_ability.return_value = mock_ability_instance

        mock_app = Mock()
        mock_app.name = "test-app"
        mock_get_app.return_value = mock_app

        mock_repo = Mock()
        mock_repo.name = "test-repo"
        mock_repo.link = "https://gitlab.com/repo"
        mock_repo.setting_id = "setting123"
        mock_get_repos.return_value = [mock_repo]

        mock_get_creds.return_value = Mock(token="valid-token")

        mock_request = Mock()
        mock_request.name = None
        mock_request.model_fields_set = set()  # Add model_fields_set for Pydantic compatibility

        mock_raw_request = Mock()
        mock_raw_request.state.uuid = "uuid123"

        mock_user = Mock()
        mock_user.id = "user123"
        mock_user.as_user_model.return_value = Mock()

        # Act
        update_index_application(
            app_name="test-app",
            repo_name="test-repo",
            tasks=Mock(),
            request=mock_request,
            raw_request=mock_raw_request,
            full_reindex=True,
            skip_reindex=False,
            resume_indexing=False,
            user=mock_user,
        )

        # Assert - verify credentials were validated
        mock_get_creds.assert_called_with(
            user_id="user123",
            project_name="test-project",
            repo_link="https://gitlab.com/repo",
            setting_id="setting123",
        )
        assert mock_get_creds.call_count >= 1

    @patch('codemie.rest_api.routers.index._common.SettingsService.get_git_creds')
    @patch('codemie.rest_api.routers.index._repository_support.GitRepo.get_by_app_id')
    @patch('codemie.rest_api.routers.index.code_repositories.Application.get_by_id')
    @patch('codemie.rest_api.routers.index.code_repositories.IndexInfo.filter_by_project_and_repo')
    @patch('codemie.rest_api.routers.index.code_repositories.request_summary_manager.create_request_summary')
    @patch('codemie.rest_api.routers.index.code_repositories.Ability')
    def test_full_reindex_fails_when_validation_fails(
        self, mock_ability, mock_summary, mock_index_info, mock_get_app, mock_get_repos, mock_get_creds
    ):
        """Test that full reindex fails with proper error when validation fails."""
        from codemie.rest_api.routers.index.code_repositories import update_index_application

        mock_index = Mock()
        mock_index.project_name = "test-project"
        mock_index.index_type = "git"
        mock_index_info.return_value = [mock_index]

        mock_ability_instance = Mock()
        mock_ability_instance.can.return_value = True
        mock_ability.return_value = mock_ability_instance

        mock_app = Mock()
        mock_app.name = "test-app"
        mock_get_app.return_value = mock_app

        mock_repo = Mock()
        mock_repo.name = "test-repo"
        mock_repo.setting_id = "setting123"
        mock_get_repos.return_value = [mock_repo]

        # Simulate missing token error
        mock_get_creds.side_effect = Exception(
            "1 validation error for Credentials\ntoken\n  Field required [type=missing]"
        )

        mock_request = Mock()
        mock_request.name = None
        mock_request.model_fields_set = set()  # Add model_fields_set for Pydantic compatibility

        mock_raw_request = Mock()
        mock_raw_request.state.uuid = "uuid123"

        mock_user = Mock()
        mock_user.id = "user123"
        mock_user.as_user_model.return_value = Mock()

        # Act & Assert
        with pytest.raises(ExtendedHTTPException) as exc_info:
            update_index_application(
                app_name="test-app",
                repo_name="test-repo",
                tasks=Mock(),
                request=mock_request,
                raw_request=mock_raw_request,
                full_reindex=True,
                skip_reindex=False,
                resume_indexing=False,
                user=mock_user,
            )

        assert exc_info.value.code == 422
        assert exc_info.value.message == "Invalid Git Integration Configuration"
        assert "missing a required token" in exc_info.value.details

    @patch('codemie.rest_api.routers.index.code_repositories.update_code_datasource_in_background')
    @patch('codemie.rest_api.routers.index._common.SettingsService.get_git_creds')
    @patch('codemie.rest_api.routers.index._repository_support.GitRepo.get_by_app_id')
    @patch('codemie.rest_api.routers.index.code_repositories.Application.get_by_id')
    @patch('codemie.rest_api.routers.index.code_repositories.IndexInfo.filter_by_project_and_repo')
    @patch('codemie.rest_api.routers.index.code_repositories.request_summary_manager.create_request_summary')
    @patch('codemie.rest_api.routers.index.code_repositories.Ability')
    def test_save_and_reindex_validates_credentials(
        self, mock_ability, mock_summary, mock_index_info, mock_get_app, mock_get_repos, mock_get_creds, mock_update_bg
    ):
        """Test that save and reindex validates git credentials."""
        from codemie.rest_api.routers.index.code_repositories import update_index_application

        mock_index = Mock()
        mock_index.project_name = "test-project"
        mock_index.index_type = "git"
        mock_index.update_index = Mock()
        mock_index_info.return_value = [mock_index]

        mock_ability_instance = Mock()
        mock_ability_instance.can.return_value = True
        mock_ability.return_value = mock_ability_instance

        mock_app = Mock()
        mock_app.name = "test-app"
        mock_get_app.return_value = mock_app

        mock_repo = Mock()
        mock_repo.name = "test-repo"
        mock_repo.link = "https://gitlab.com/repo"
        mock_repo.setting_id = "setting123"
        mock_repo.update = Mock()
        mock_get_repos.return_value = [mock_repo]

        mock_get_creds.return_value = Mock(token="valid-token")

        mock_request = Mock()
        mock_request.name = "test-repo"  # Name provided = save and reindex
        mock_request.new_project_name = None
        mock_request.description = "Updated"
        mock_request.branch = "main"
        mock_request.link = "https://gitlab.com/repo"
        mock_request.setting_id = "setting123"
        mock_request.model_fields_set = set()  # Add model_fields_set for Pydantic compatibility

        mock_raw_request = Mock()
        mock_raw_request.state.uuid = "uuid123"

        mock_user = Mock()
        mock_user.id = "user123"
        mock_user.as_user_model.return_value = Mock()

        # Act
        update_index_application(
            app_name="test-app",
            repo_name="test-repo",
            tasks=Mock(),
            request=mock_request,
            raw_request=mock_raw_request,
            full_reindex=False,
            skip_reindex=False,
            resume_indexing=False,
            user=mock_user,
        )

        # Assert - verify credentials were validated
        mock_get_creds.assert_called_with(
            user_id="user123",
            project_name="test-project",
            repo_link="https://gitlab.com/repo",
            setting_id="setting123",
        )
        assert mock_get_creds.call_count >= 1


class TestCaseInsensitiveUniqueness:
    """EPMCDME-12093: datasource names differing only by letter case collide within a project."""

    @staticmethod
    def _existing_rows(rows):
        """Side effect emulating IndexInfo.filter_by_project_and_repo_ignore_case over (project, repo) rows."""

        def _lookup(project_name, repo_name):
            return [row for row in rows if row[0] == project_name and row[1].lower() == repo_name.lower()]

        return _lookup

    @staticmethod
    def _create(name):
        from codemie.rest_api.routers.index.code_repositories import create_index_application

        mock_request = Mock()
        mock_request.state.uuid = "uuid123"
        mock_request.state.user.is_demo_user = False
        mock_user = Mock()
        mock_user.id = "user123"
        create_request = CreateIndexRequest(
            name=name,
            link="https://gitlab.com/repo",
            branch="main",
            setting_id="setting123",
            description="Test repo",
            index_type="code",
            guardrail_assignments=None,
        )
        return create_index_application(
            app_name="proj",
            create_git_repo_request=create_request,
            request=mock_request,
            tasks=Mock(),
            user=mock_user,
        )

    @pytest.mark.parametrize("requested_name", ["MyRepo", "myrepo"])
    def test_create_rejects_name_differing_only_by_case(self, requested_name):
        with (
            patch('codemie.rest_api.routers.index.code_repositories.ensure_application_exists'),
            patch('codemie.rest_api.routers.index._common.IndexInfo.filter_by_project_and_repo') as exact,
            patch(
                'codemie.rest_api.routers.index._common.IndexInfo.filter_by_project_and_repo_ignore_case',
                side_effect=self._existing_rows([("proj", "myrepo")]),
            ),
            patch('codemie.rest_api.routers.index.code_repositories.request_summary_manager.create_request_summary'),
        ):
            with pytest.raises(ExtendedHTTPException) as exc_info:
                self._create(requested_name)

        assert exc_info.value.code == 409
        assert exc_info.value.details == (
            f"An index with the name '{requested_name}' already exists in the project 'proj'."
        )
        exact.assert_not_called()

    def test_create_accepts_same_name_in_another_project(self):
        with (
            patch('codemie.rest_api.routers.index.code_repositories.ensure_application_exists'),
            patch('codemie.rest_api.routers.index.code_repositories.index_code_datasource_in_background'),
            patch('codemie.rest_api.routers.index._common.SettingsService.get_git_creds') as get_creds,
            patch('codemie.rest_api.routers.index.code_repositories.Application.get_by_id') as get_app,
            patch('codemie.rest_api.routers.index._common.IndexInfo.filter_by_project_and_repo') as exact,
            patch(
                'codemie.rest_api.routers.index._common.IndexInfo.filter_by_project_and_repo_ignore_case',
                side_effect=self._existing_rows([("other", "myrepo")]),
            ),
            patch('codemie.rest_api.routers.index.code_repositories.request_summary_manager.create_request_summary'),
        ):
            get_creds.return_value = Mock(token="valid-token")
            get_app.return_value.name = "proj"

            self._create("MyRepo")

        exact.assert_not_called()

    def test_project_move_rejects_name_differing_only_by_case(self):
        from codemie.rest_api.routers.index._common import _validate_project_change

        user = Mock()
        user.has_access_to_application.return_value = True
        with (
            patch('codemie.rest_api.routers.index._common.Application.get_by_id'),
            patch('codemie.rest_api.routers.index._common.IndexInfo.filter_by_project_and_repo') as exact,
            patch(
                'codemie.rest_api.routers.index._common.IndexInfo.filter_by_project_and_repo_ignore_case',
                side_effect=self._existing_rows([("proj", "myrepo")]),
            ),
        ):
            with pytest.raises(ExtendedHTTPException) as exc_info:
                _validate_project_change("proj", "old", "MyRepo", user)

        assert exc_info.value.code == 409
        assert exc_info.value.details == "An index with the name 'MyRepo' already exists in the project 'proj'."
        exact.assert_not_called()
