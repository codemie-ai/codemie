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

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from codemie.datasource.confluence_datasource_processor import (
    IndexKnowledgeBaseConfluenceConfig,
)
from codemie.rest_api.models.index import ConfluenceIndexInfo, IndexInfo, JiraIndexInfo
from codemie.rest_api.security.user import User


# New fixture for mock_logger
@pytest.fixture
def mock_logger():
    with patch("codemie.triggers.actors.datasource.logger") as mock_log:
        yield mock_log


@pytest.fixture
def mock_user():
    user = MagicMock(spec=User)
    user.id = "test_user_id"
    user.roles = []
    user.is_admin = False
    user.is_maintainer = False
    user.is_admin_or_maintainer = False
    return user


@pytest.fixture
def mock_base_index_info():
    mock_info = MagicMock(spec=IndexInfo)
    mock_info.id = "mock_index_id"
    mock_info.description = "A generic description"
    mock_info.prompt = "A generic prompt"
    mock_info.embeddings_model = "test-embedding-model"
    mock_info.summarization_model = "test-summarization-model"
    mock_info.text = "Some text content"
    mock_info.full_name = "Mock Full Name"
    mock_info.created_by = MagicMock(id="user123", email="user@example.com")
    mock_info.branch = "main"
    mock_info.link = "http://localhost:8080"
    mock_info.files_filter = "*.py"
    mock_info.google_doc_link = None
    mock_info.confluence = None
    mock_info.jira = None
    mock_info.setting_id = "test_setting_id"
    mock_info.tokens_usage = MagicMock(total_tokens=100, prompt_tokens=50, completion_tokens=50)
    mock_info.processing_info = {}
    mock_info.provider_fields = MagicMock(aws=MagicMock(region="us-east-1"))
    mock_info.bedrock = MagicMock(region="us-east-1", kb_id="kb-123", ds_id="ds-123")
    mock_info.project_space_visible = True
    return mock_info


@pytest.fixture
def mock_git_repo_get_by_fields(monkeypatch):
    from unittest.mock import MagicMock

    mock_repo_instance = MagicMock()
    mock_repo_instance.name = "mock_repo_name"
    mock_repo_instance.id = "repo_id_123"
    mock_repo_instance.project_name = "test_project"
    mock_repo_instance.repo_name = "test_resource"

    mock_get_by_fields_method = MagicMock(return_value=mock_repo_instance)
    monkeypatch.setattr('codemie.core.models.GitRepo.get_by_fields', mock_get_by_fields_method)
    return mock_get_by_fields_method


@pytest.fixture
def patch_settings_service_get_confluence_creds():
    with patch("codemie.service.settings.settings.SettingsService.get_confluence_creds") as mock_get_creds:
        mock_creds = MagicMock()
        mock_get_creds.return_value = mock_creds
        yield mock_get_creds


@pytest.fixture
def patch_settings_service_get_jira_creds():
    with patch("codemie.service.settings.settings.SettingsService.get_jira_creds") as mock_get_creds:
        mock_creds = MagicMock()
        mock_get_creds.return_value = mock_creds
        yield mock_get_creds


# NEW FIXTURES FOR PROCESSORS
@pytest.fixture
def mock_code_processor_class():
    with patch("codemie.triggers.actors.datasource.CodeDatasourceProcessor") as mock:
        yield mock


@pytest.fixture
def mock_jira_processor_class():
    with patch("codemie.triggers.actors.datasource.JiraDatasourceProcessor") as mock:
        yield mock


@pytest.fixture
def mock_confluence_processor_class():
    with patch("codemie.triggers.actors.datasource.ConfluenceDatasourceProcessor") as mock:
        yield mock


@pytest.fixture
def mock_google_doc_processor_class():
    with patch("codemie.triggers.actors.datasource.GoogleDocDatasourceProcessor") as mock:
        yield mock


@pytest.fixture
def mock_code_index_info(mock_base_index_info):
    mock_base_index_info.index_type = "code"
    mock_base_index_info.setting_id = "test_setting_id_code"
    return mock_base_index_info


# Test for reindex_code
def test_reindex_code(
    mock_logger, mock_user, mock_git_repo_get_by_fields, mock_code_processor_class, mock_code_index_info
):
    from codemie.triggers.actors.datasource import CodeReindexTask, reindex_code

    project_name = 'test_project'
    resource_name = 'test_resource'
    resource_id = 'test_job_id'
    repo_id = 'repo_id_123'

    mock_processor_instance = MagicMock()
    mock_code_processor_class.create_processor.return_value = mock_processor_instance

    payload = CodeReindexTask(
        resource_id=resource_id,
        project_name=project_name,
        resource_name=resource_name,
        user=mock_user,
        repo_id=repo_id,
        index_info=mock_code_index_info,
    )

    reindex_code(payload)

    mock_git_repo_get_by_fields.assert_called_once_with({"id": repo_id, "setting_id": mock_code_index_info.setting_id})

    mock_code_processor_class.create_processor.assert_called_once()
    _, create_kwargs = mock_code_processor_class.create_processor.call_args
    assert create_kwargs["git_repo"] == mock_git_repo_get_by_fields.return_value
    assert create_kwargs["user"] == mock_user
    assert create_kwargs["index"] == mock_code_index_info
    # Fresh UUID generated per run — must not reuse the permanent resource_id
    assert create_kwargs["request_uuid"] != resource_id
    uuid.UUID(create_kwargs["request_uuid"])  # raises if not a valid UUID

    mock_processor_instance.reprocess.assert_called_once()

    mock_logger.info.assert_any_call(
        "Starting reindexing for %s datasource (Trigger Invoked, job_id: %s, project: %s, resource: %s).",
        mock_code_index_info.index_type,
        resource_id,
        project_name,
        resource_name,
    )
    mock_logger.info.assert_any_call(
        "Successfully initiated reindexing for %s datasource (Trigger Invoked, job_id: %s, project: %s, resource: %s).",
        mock_code_index_info.index_type,
        resource_id,
        project_name,
        resource_name,
    )


@pytest.fixture
def mock_jira_index_info(mock_base_index_info):
    mock_base_index_info.index_type = "jira"
    mock_base_index_info.setting_id = "test_setting_id_jira"
    mock_base_index_info.jira = MagicMock(spec=JiraIndexInfo)
    mock_base_index_info.description = "Jira description"
    mock_base_index_info.project_space_visible = True
    return mock_base_index_info


def test_reindex_jira(
    mock_jira_processor_class,
    mock_user,
    mock_jira_index_info,
    mock_logger,
    patch_settings_service_get_jira_creds,
):
    from codemie.triggers.actors.datasource import JiraReindexTask, reindex_jira

    project_name = 'test_project'
    resource_name = 'test_resource'
    jql = 'test_jql'
    resource_id = 'test_job_id'

    mock_processor_instance = MagicMock()
    mock_jira_processor_class.return_value = mock_processor_instance
    patch_settings_service_get_jira_creds.return_value = MagicMock()

    payload = JiraReindexTask(
        resource_id=resource_id,
        project_name=project_name,
        resource_name=resource_name,
        user=mock_user,
        jql=jql,
        index_info=mock_jira_index_info,
    )
    reindex_jira(payload)

    patch_settings_service_get_jira_creds.assert_called_once_with(
        user_id=mock_user.id,
        project_name=project_name,
        setting_id=mock_jira_index_info.setting_id,
    )

    mock_jira_processor_class.assert_called_once()
    args, kwargs = mock_jira_processor_class.call_args
    assert kwargs["datasource_name"] == resource_name
    assert kwargs["user"] == mock_user
    assert kwargs["project_name"] == project_name
    assert kwargs["credentials"] == patch_settings_service_get_jira_creds.return_value
    assert kwargs["jql"] == jql
    # Fresh UUID generated per run — must not reuse the permanent resource_id
    assert kwargs["request_uuid"] != resource_id
    uuid.UUID(kwargs["request_uuid"])  # raises if not a valid UUID
    assert kwargs["index_info"] == mock_jira_index_info
    assert kwargs["description"] == mock_jira_index_info.description
    assert kwargs["project_space_visible"] == mock_jira_index_info.project_space_visible
    assert kwargs["embedding_model"] == mock_jira_index_info.embeddings_model

    mock_processor_instance.incremental_reindex.assert_called_once()

    mock_logger.info.assert_any_call(
        "Starting reindexing for %s datasource (Trigger Invoked, job_id: %s, project: %s, resource: %s).",
        mock_jira_index_info.index_type,
        resource_id,
        project_name,
        resource_name,
    )
    mock_logger.info.assert_any_call(
        "Successfully initiated reindexing for %s datasource (Trigger Invoked, job_id: %s, project: %s, resource: %s).",
        mock_jira_index_info.index_type,
        resource_id,
        project_name,
        resource_name,
    )


@pytest.fixture
def mock_confluence_index_info_full(mock_base_index_info):
    mock_confluence_info = MagicMock(spec=ConfluenceIndexInfo)
    mock_confluence_info.cql = "test_cql_query"
    mock_confluence_info.include_restricted_content = False

    mock_base_index_info.index_type = "confluence"
    mock_base_index_info.setting_id = "test_setting_id_confluence"
    mock_base_index_info.confluence = mock_confluence_info
    mock_base_index_info.description = "Confluence description"
    mock_base_index_info.project_space_visible = True
    return mock_base_index_info


# Test for reindex_confluence
def test_reindex_confluence(
    mock_confluence_processor_class,
    mock_user,
    mock_confluence_index_info_full,
    patch_settings_service_get_confluence_creds,
    mock_logger,
):
    from codemie.triggers.actors.datasource import ConfluenceReindexTask, reindex_confluence

    project_name = 'test_project'
    resource_name = 'test_resource'
    resource_id = 'test_job_id'

    mock_processor_instance = MagicMock()
    mock_confluence_processor_class.return_value = mock_processor_instance

    payload = ConfluenceReindexTask(
        resource_id=resource_id,
        project_name=project_name,
        resource_name=resource_name,
        user=mock_user,
        index_info=mock_confluence_index_info_full,
        confluence_index_info=mock_confluence_index_info_full.confluence,
    )
    reindex_confluence(payload)

    patch_settings_service_get_confluence_creds.assert_called_once_with(
        user_id=mock_user.id,
        project_name=project_name,
        setting_id=mock_confluence_index_info_full.setting_id,
    )

    mock_confluence_processor_class.assert_called_once()
    args, kwargs = mock_confluence_processor_class.call_args
    assert kwargs["datasource_name"] == resource_name
    assert kwargs["user"] == mock_user
    assert kwargs["project_name"] == project_name
    assert kwargs["confluence"] == patch_settings_service_get_confluence_creds.return_value
    assert isinstance(kwargs["index_knowledge_base_config"], IndexKnowledgeBaseConfluenceConfig)
    assert kwargs["index_knowledge_base_config"].cql == "test_cql_query"
    assert kwargs["description"] == mock_confluence_index_info_full.description
    assert kwargs["project_space_visible"] is mock_confluence_index_info_full.project_space_visible
    assert kwargs["index"] == mock_confluence_index_info_full
    # Fresh UUID generated per run — must not reuse the permanent resource_id
    assert kwargs["request_uuid"] != resource_id
    uuid.UUID(kwargs["request_uuid"])  # raises if not a valid UUID
    assert kwargs["embedding_model"] == mock_confluence_index_info_full.embeddings_model

    mock_processor_instance.reprocess.assert_called_once()

    mock_logger.info.assert_any_call(
        "Starting reindexing for %s datasource (Trigger Invoked, job_id: %s, project: %s, resource: %s).",
        mock_confluence_index_info_full.index_type,
        resource_id,
        project_name,
        resource_name,
    )
    mock_logger.info.assert_any_call(
        "Successfully initiated reindexing for %s datasource (Trigger Invoked, job_id: %s, project: %s, resource: %s).",
        mock_confluence_index_info_full.index_type,
        resource_id,
        project_name,
        resource_name,
    )


@pytest.fixture
def mock_google_index_info(mock_base_index_info):
    mock_base_index_info.index_type = "google"
    mock_base_index_info.google_doc_link = "http://mock.google.doc/link"
    mock_base_index_info.repo_name = "test_resource_google"
    mock_base_index_info.project_name = "test_project_google"
    return mock_base_index_info


# Test for reindex_google
def test_reindex_google(
    mock_google_doc_processor_class,
    mock_user,
    mock_google_index_info,
    mock_logger,
):
    from codemie.triggers.actors.datasource import GoogleReindexTask, reindex_google

    project_name = 'test_project'
    resource_name = 'test_resource'
    resource_id = 'test_job_id'

    mock_processor_instance = MagicMock()
    mock_google_doc_processor_class.return_value = mock_processor_instance

    payload = GoogleReindexTask(
        resource_id=resource_id,
        project_name=project_name,
        resource_name=resource_name,
        user=mock_user,
        index_info=mock_google_index_info,
        google_doc_link=mock_google_index_info.google_doc_link,
    )
    reindex_google(payload)

    mock_google_doc_processor_class.assert_called_once()
    args, kwargs = mock_google_doc_processor_class.call_args
    assert kwargs["datasource_name"] == mock_google_index_info.repo_name
    assert kwargs["user"] == mock_user
    assert kwargs["project_name"] == mock_google_index_info.project_name
    assert kwargs["google_doc"] == mock_google_index_info.google_doc_link
    assert kwargs["description"] == mock_google_index_info.description
    # Fresh UUID generated per run — must not reuse the permanent resource_id
    assert kwargs["request_uuid"] != resource_id
    uuid.UUID(kwargs["request_uuid"])  # raises if not a valid UUID
    assert kwargs["index_info"] == mock_google_index_info
    assert kwargs["embedding_model"] == mock_google_index_info.embeddings_model

    mock_processor_instance.reprocess.assert_called_once()

    mock_logger.info.assert_any_call(
        "Starting reindexing for %s datasource (Trigger Invoked, job_id: %s, project: %s, resource: %s).",
        mock_google_index_info.index_type,
        resource_id,
        project_name,
        resource_name,
    )
    mock_logger.info.assert_any_call(
        "Successfully initiated reindexing for %s datasource (Trigger Invoked, job_id: %s, project: %s, resource: %s).",
        mock_google_index_info.index_type,
        resource_id,
        project_name,
        resource_name,
    )


# ---------------------------------------------------------------------------
# Tests for resume_stale_datasource and its helpers
# ---------------------------------------------------------------------------


def _make_index_info(index_type: str, index_id: str = "idx-1") -> MagicMock:
    """Build a minimal mock IndexInfo for watchdog resume tests."""
    mock_info = MagicMock(spec=IndexInfo)
    mock_info.id = index_id
    mock_info.index_type = index_type
    mock_info.repo_name = "test-repo"
    mock_info.project_name = "test-project"
    mock_info.description = "desc"
    mock_info.project_space_visible = False
    mock_info.embeddings_model = "embed-model"
    mock_info.setting_id = "setting-123"
    mock_info.created_by = MagicMock(id="user-1")
    mock_info.google_doc_link = None
    mock_info.confluence = None
    mock_info.jira = None
    mock_info.sharepoint = None
    mock_info.xray = None
    return mock_info


@pytest.fixture(autouse=True)
def _resume_owner_active():
    """The watchdog checks the datasource owner before resuming; these tests run with an active owner."""
    with patch("codemie.triggers.bindings.utils.is_trigger_owner_active", return_value=True):
        yield


class TestResumeStaleDataSource:
    """Tests for resume_stale_datasource dispatch function."""

    def test_skips_and_ends_the_row_when_owner_is_deactivated(self, mock_logger):
        """A deactivated owner's interrupted index is not resumed and is moved to an error state."""
        from codemie.triggers.actors.datasource import _RESUME_DISPATCH, resume_stale_datasource

        index_info = _make_index_info("knowledge_base_jira")
        handler = MagicMock()

        with (
            patch("codemie.triggers.bindings.utils.is_trigger_owner_active", return_value=False) as check,
            patch.dict(_RESUME_DISPATCH, {"knowledge_base_jira": handler}),
        ):
            resume_stale_datasource(index_info)

        check.assert_called_once_with("user-1")
        handler.assert_not_called()
        index_info.set_error.assert_called_once_with(
            "Indexing was interrupted and was not resumed because its owner is not active."
        )

    def test_resumes_when_owner_is_active(self, mock_logger):
        from codemie.triggers.actors.datasource import _RESUME_DISPATCH, resume_stale_datasource

        index_info = _make_index_info("knowledge_base_jira")
        handler = MagicMock()

        with patch.dict(_RESUME_DISPATCH, {"knowledge_base_jira": handler}):
            resume_stale_datasource(index_info)

        handler.assert_called_once()
        index_info.set_error.assert_not_called()

    def test_skips_unsupported_type(self, mock_logger):
        """Unsupported index types are skipped with a warning."""
        from codemie.triggers.actors.datasource import resume_stale_datasource

        index_info = _make_index_info("knowledge_base_file")
        resume_stale_datasource(index_info)

        mock_logger.warning.assert_called()

    def test_skips_when_created_by_missing(self, mock_logger):
        """Missing created_by causes an error log and early return."""
        from codemie.triggers.actors.datasource import resume_stale_datasource

        index_info = _make_index_info("knowledge_base_jira")
        index_info.created_by = None

        resume_stale_datasource(index_info)

        mock_logger.error.assert_called()

    def test_skips_when_created_by_id_missing(self, mock_logger):
        """Missing created_by.id causes an error log and early return."""
        from codemie.triggers.actors.datasource import resume_stale_datasource

        index_info = _make_index_info("knowledge_base_jira")
        index_info.created_by = MagicMock(id=None)

        resume_stale_datasource(index_info)

        mock_logger.error.assert_called()

    def test_resume_runs_as_the_resolved_creator(self, mock_logger):
        """EPMCDME-16625 D7: the watchdog reindexes as the creator with real memberships, not a bare stub."""
        from codemie.triggers.actors import datasource as actor

        index_info = _make_index_info("knowledge_base_jira")
        owner = MagicMock()
        handler = MagicMock()

        with (
            patch.object(actor.IndexInfo, "find_by_id", return_value=index_info),
            patch.object(actor.IndexInfo, "stamp_reindex_triggered_at"),
            patch.object(actor, "resolve_trigger_user", return_value=owner) as resolve,
            patch.dict(actor._RESUME_DISPATCH, {"knowledge_base_jira": handler}),
        ):
            actor.resume_stale_datasource(index_info)

        resolve.assert_called_once_with("user-1")
        assert handler.call_args.args[1] is owner

    def test_warns_for_unrecognised_type(self, mock_logger):
        """An unrecognised (but not explicitly unsupported) type logs a warning."""
        from codemie.triggers.actors.datasource import resume_stale_datasource

        index_info = _make_index_info("some_unknown_type")

        resume_stale_datasource(index_info)

        mock_logger.warning.assert_called()

    def test_dispatches_to_jira_handler(self, mock_logger):
        """Dispatches to _resume_jira for knowledge_base_jira type."""
        import codemie.triggers.actors.datasource as ds_module
        from codemie.triggers.actors.datasource import resume_stale_datasource

        index_info = _make_index_info("knowledge_base_jira")
        mock_handler = MagicMock()
        original = ds_module._RESUME_DISPATCH.get("knowledge_base_jira")
        try:
            ds_module._RESUME_DISPATCH["knowledge_base_jira"] = mock_handler
            resume_stale_datasource(index_info)
        finally:
            ds_module._RESUME_DISPATCH["knowledge_base_jira"] = original

        mock_handler.assert_called_once()

    def test_dispatches_to_confluence_handler(self, mock_logger):
        """Dispatches to _resume_confluence for knowledge_base_confluence type."""
        import codemie.triggers.actors.datasource as ds_module
        from codemie.triggers.actors.datasource import resume_stale_datasource

        index_info = _make_index_info("knowledge_base_confluence")
        mock_handler = MagicMock()
        original = ds_module._RESUME_DISPATCH.get("knowledge_base_confluence")
        try:
            ds_module._RESUME_DISPATCH["knowledge_base_confluence"] = mock_handler
            resume_stale_datasource(index_info)
        finally:
            ds_module._RESUME_DISPATCH["knowledge_base_confluence"] = original

        mock_handler.assert_called_once()

    def test_dispatches_to_sharepoint_handler(self, mock_logger):
        """Dispatches to _resume_sharepoint for knowledge_base_sharepoint type."""
        import codemie.triggers.actors.datasource as ds_module
        from codemie.triggers.actors.datasource import resume_stale_datasource

        index_info = _make_index_info("knowledge_base_sharepoint")
        mock_handler = MagicMock()
        original = ds_module._RESUME_DISPATCH.get("knowledge_base_sharepoint")
        try:
            ds_module._RESUME_DISPATCH["knowledge_base_sharepoint"] = mock_handler
            resume_stale_datasource(index_info)
        finally:
            ds_module._RESUME_DISPATCH["knowledge_base_sharepoint"] = original

        mock_handler.assert_called_once()

    def test_dispatches_to_google_doc_handler(self, mock_logger):
        """Dispatches to _resume_google_doc for llm_routing_google type."""
        import codemie.triggers.actors.datasource as ds_module
        from codemie.triggers.actors.datasource import resume_stale_datasource

        index_info = _make_index_info("llm_routing_google")
        mock_handler = MagicMock()
        original = ds_module._RESUME_DISPATCH.get("llm_routing_google")
        try:
            ds_module._RESUME_DISPATCH["llm_routing_google"] = mock_handler
            resume_stale_datasource(index_info)
        finally:
            ds_module._RESUME_DISPATCH["llm_routing_google"] = original

        mock_handler.assert_called_once()


class TestResumeJira:
    """Tests for _resume_jira helper."""

    def test_logs_error_when_no_jira_creds(self, mock_logger):
        """Logs error and returns early when jira credentials are not found."""
        from codemie.triggers.actors.datasource import _resume_jira

        index_info = _make_index_info("knowledge_base_jira")
        index_info.jira = MagicMock(jql="project = X")
        user = MagicMock(id="u1")

        with patch(
            "codemie.triggers.actors.datasource.SettingsService.get_jira_creds",
            return_value=None,
        ):
            _resume_jira(index_info, user, "req-1")

        mock_logger.error.assert_called()

    def test_calls_resume_when_creds_found(self):
        """Calls .resume() on processor when credentials are found."""
        from codemie.triggers.actors.datasource import _resume_jira

        index_info = _make_index_info("knowledge_base_jira")
        index_info.jira = MagicMock(jql="project = X")
        user = MagicMock(id="u1")

        mock_processor = MagicMock()
        with (
            patch(
                "codemie.triggers.actors.datasource.SettingsService.get_jira_creds",
                return_value=MagicMock(),
            ),
            patch(
                "codemie.triggers.actors.datasource.JiraDatasourceProcessor",
                return_value=mock_processor,
            ),
        ):
            _resume_jira(index_info, user, "req-1")

        mock_processor.resume.assert_called_once()


class TestResumeConfluence:
    """Tests for _resume_confluence helper."""

    def test_logs_error_when_no_confluence_index_info(self, mock_logger):
        """Logs error when confluence index info is missing."""
        from codemie.triggers.actors.datasource import _resume_confluence

        index_info = _make_index_info("knowledge_base_confluence")
        index_info.confluence = None
        user = MagicMock(id="u1")

        _resume_confluence(index_info, user, "req-1")

        mock_logger.error.assert_called()

    def test_logs_error_when_no_confluence_creds(self, mock_logger):
        """Logs error when confluence credentials are not found."""
        from codemie.triggers.actors.datasource import _resume_confluence

        index_info = _make_index_info("knowledge_base_confluence")
        index_info.confluence = MagicMock()
        user = MagicMock(id="u1")

        with patch(
            "codemie.triggers.actors.datasource.SettingsService.get_confluence_creds",
            return_value=None,
        ):
            _resume_confluence(index_info, user, "req-1")

        mock_logger.error.assert_called()

    def test_calls_resume_when_creds_found(self):
        """Calls .resume() on processor when credentials are found."""
        from codemie.triggers.actors.datasource import _resume_confluence

        index_info = _make_index_info("knowledge_base_confluence")
        index_info.confluence = MagicMock()
        user = MagicMock(id="u1")

        mock_processor = MagicMock()
        with (
            patch(
                "codemie.triggers.actors.datasource.SettingsService.get_confluence_creds",
                return_value=MagicMock(),
            ),
            patch(
                "codemie.triggers.actors.datasource.ConfluenceDatasourceProcessor",
                return_value=mock_processor,
            ),
            patch(
                "codemie.triggers.actors.datasource.IndexKnowledgeBaseConfluenceConfig.from_confluence_index_info",
                return_value=MagicMock(),
            ),
        ):
            _resume_confluence(index_info, user, "req-1")

        mock_processor.resume.assert_called_once()


class TestResumeGoogleDoc:
    """Tests for _resume_google_doc helper."""

    def test_logs_error_when_no_google_doc_link(self, mock_logger):
        """Logs error when google_doc_link is missing."""
        from codemie.triggers.actors.datasource import _resume_google_doc

        index_info = _make_index_info("llm_routing_google")
        index_info.google_doc_link = None
        user = MagicMock(id="u1")

        _resume_google_doc(index_info, user, "req-1")

        mock_logger.error.assert_called()

    def test_calls_resume_when_link_present(self):
        """Calls .resume() on processor when google_doc_link is present."""
        from codemie.triggers.actors.datasource import _resume_google_doc

        index_info = _make_index_info("llm_routing_google")
        index_info.google_doc_link = "https://docs.google.com/doc/1"
        user = MagicMock(id="u1")

        mock_processor = MagicMock()
        with patch(
            "codemie.triggers.actors.datasource.GoogleDocDatasourceProcessor",
            return_value=mock_processor,
        ):
            _resume_google_doc(index_info, user, "req-1")

        mock_processor.resume.assert_called_once()


class TestGetSharepointOauthCreds:
    """Tests for _get_sharepoint_oauth_creds helper."""

    def test_returns_none_when_token_missing(self, mock_logger):
        """Returns None and logs warning when access_token is empty."""
        from codemie.triggers.actors.datasource import _get_sharepoint_oauth_creds
        import time

        sp_index_info = MagicMock()
        sp_index_info.access_token = ""
        sp_index_info.expires_at = int(time.time()) + 3600
        index_info = _make_index_info("knowledge_base_sharepoint")

        result = _get_sharepoint_oauth_creds(sp_index_info, index_info)

        assert result is None
        mock_logger.warning.assert_called()

    def test_returns_none_when_token_expired(self, mock_logger):
        """Returns None and logs warning when token is expired."""
        from codemie.triggers.actors.datasource import _get_sharepoint_oauth_creds

        sp_index_info = MagicMock()
        sp_index_info.access_token = "expired-token"
        sp_index_info.expires_at = 1  # Unix epoch — definitely expired
        index_info = _make_index_info("knowledge_base_sharepoint")

        result = _get_sharepoint_oauth_creds(sp_index_info, index_info)

        assert result is None
        mock_logger.warning.assert_called()

    def test_returns_creds_when_token_valid(self):
        """Returns SharePointCredentials when token is present and not expired."""
        import time
        from codemie.triggers.actors.datasource import _get_sharepoint_oauth_creds

        sp_index_info = MagicMock()
        sp_index_info.access_token = "encrypted-tok"
        sp_index_info.expires_at = int(time.time()) + 3600

        index_info = _make_index_info("knowledge_base_sharepoint")

        # _decrypt_oauth_token is imported lazily inside _get_sharepoint_oauth_creds
        # so patch it at its definition location.
        with patch(
            "codemie.datasource.sharepoint.sharepoint_datasource_processor._decrypt_oauth_token",
            return_value="plain-token",
        ):
            result = _get_sharepoint_oauth_creds(sp_index_info, index_info)

        assert result is not None
        assert result.access_token == "plain-token"


class TestResumeSharepoint:
    """Tests for _resume_sharepoint helper."""

    def test_logs_error_when_no_sharepoint_index_info(self, mock_logger):
        """Logs error when sharepoint config is missing on index."""
        from codemie.triggers.actors.datasource import _resume_sharepoint

        index_info = _make_index_info("knowledge_base_sharepoint")
        index_info.sharepoint = None
        user = MagicMock(id="u1")

        _resume_sharepoint(index_info, user, "req-1")

        mock_logger.error.assert_called()

    def test_skips_when_oauth_creds_expired(self, mock_logger):
        """Returns early without creating processor when OAuth token is expired."""
        from codemie.triggers.actors.datasource import _resume_sharepoint

        index_info = _make_index_info("knowledge_base_sharepoint")
        sp_info = MagicMock()
        sp_info.auth_type = "oauth_codemie"
        sp_info.access_token = ""
        sp_info.expires_at = 1
        index_info.sharepoint = sp_info
        user = MagicMock(id="u1")

        with patch("codemie.triggers.actors.datasource.SharePointDatasourceProcessor") as mock_proc_class:
            _resume_sharepoint(index_info, user, "req-1")

        mock_proc_class.assert_not_called()

    def test_calls_resume_for_integration_auth(self):
        """Creates processor and calls .resume() for integration auth type."""
        from codemie.triggers.actors.datasource import _resume_sharepoint

        index_info = _make_index_info("knowledge_base_sharepoint")
        sp_info = MagicMock()
        sp_info.auth_type = "integration"
        sp_info.site_url = "https://tenant.sharepoint.com/sites/test"
        sp_info.include_pages = True
        sp_info.include_documents = True
        sp_info.include_lists = True
        sp_info.max_file_size_mb = 50
        sp_info.files_filter = ""
        sp_info.oauth_client_id = None
        sp_info.oauth_tenant_id = None
        index_info.sharepoint = sp_info
        user = MagicMock(id="u1")

        mock_processor = MagicMock()
        with (
            patch(
                "codemie.triggers.actors.datasource.SettingsService.get_sharepoint_creds",
                return_value=MagicMock(),
            ),
            patch(
                "codemie.triggers.actors.datasource.SharePointDatasourceProcessor",
                return_value=mock_processor,
            ),
        ):
            _resume_sharepoint(index_info, user, "req-1")

        mock_processor.resume.assert_called_once()


class TestReindexActorStampsTriggeredAt:
    """Each reindex actor must stamp last_reindex_triggered_at before any processor logic.

    Stamping uses IndexInfo.stamp_reindex_triggered_at (raw SQL, no update_date bump),
    so index_info.update() must NOT be called by the stamping step.
    """

    def _make_payload(self, index_type="knowledge_base_jira"):
        mock_info = MagicMock(spec=IndexInfo)
        mock_info.last_reindex_triggered_at = None
        mock_info.index_type = index_type
        mock_info.setting_id = "sid"
        mock_info.description = "desc"
        mock_info.project_space_visible = True
        mock_info.embeddings_model = "ada-002"
        mock_info.jira = MagicMock(jql="project = TEST")
        mock_info.confluence = MagicMock()
        mock_info.google_doc_link = "https://docs.google.com/document/d/abc"
        mock_info.azure_devops_wiki = MagicMock(wiki_query="", wiki_name=None)
        mock_info.azure_devops_work_item = MagicMock(wiql_query="")
        mock_info.created_by = MagicMock(id="user123")

        mock_payload = MagicMock()
        mock_payload.index_info = mock_info
        mock_payload.resource_id = "rid"
        mock_payload.project_name = "proj"
        mock_payload.resource_name = "repo"
        mock_payload.repo_id = "repoid"
        mock_payload.jql = "project = TEST"
        mock_payload.azure_devops_work_item_index_info = MagicMock(wiql_query="")
        return mock_payload

    @patch.object(IndexInfo, "stamp_reindex_triggered_at")
    @patch("codemie.triggers.actors.datasource.datasource_concurrency_manager")
    @patch("codemie.triggers.actors.datasource.CodeDatasourceProcessor")
    @patch("codemie.core.models.GitRepo.get_by_fields")
    def test_reindex_code_stamps_triggered_at(self, mock_get_repo, mock_processor_cls, mock_concurrency, mock_stamp):
        from codemie.triggers.actors.datasource import reindex_code

        mock_get_repo.return_value = MagicMock()
        payload = self._make_payload(index_type="code")

        reindex_code(payload)

        mock_stamp.assert_called_once_with(payload.index_info.id)
        payload.index_info.update.assert_not_called()

    @patch.object(IndexInfo, "stamp_reindex_triggered_at")
    @patch("codemie.triggers.actors.datasource.datasource_concurrency_manager")
    @patch("codemie.triggers.actors.datasource.JiraDatasourceProcessor")
    @patch("codemie.triggers.actors.datasource.SettingsService")
    def test_reindex_jira_stamps_triggered_at(self, mock_settings, mock_processor_cls, mock_concurrency, mock_stamp):
        from codemie.triggers.actors.datasource import reindex_jira

        mock_settings.get_jira_creds.return_value = MagicMock()
        payload = self._make_payload(index_type="knowledge_base_jira")

        reindex_jira(payload)

        mock_stamp.assert_called_once_with(payload.index_info.id)
        payload.index_info.update.assert_not_called()

    @patch.object(IndexInfo, "stamp_reindex_triggered_at")
    @patch("codemie.triggers.actors.datasource.datasource_concurrency_manager")
    @patch("codemie.triggers.actors.datasource.IndexKnowledgeBaseConfluenceConfig")
    @patch("codemie.triggers.actors.datasource.ConfluenceDatasourceProcessor")
    @patch("codemie.triggers.actors.datasource.SettingsService")
    def test_reindex_confluence_stamps_triggered_at(
        self, mock_settings, mock_processor_cls, mock_kb_config, mock_concurrency, mock_stamp
    ):
        from codemie.triggers.actors.datasource import reindex_confluence

        mock_settings.get_confluence_creds.return_value = MagicMock()
        mock_kb_config.from_confluence_index_info.return_value = MagicMock()
        payload = self._make_payload(index_type="knowledge_base_confluence")

        reindex_confluence(payload)

        mock_stamp.assert_called_once_with(payload.index_info.id)
        payload.index_info.update.assert_not_called()

    @patch.object(IndexInfo, "stamp_reindex_triggered_at")
    @patch.object(IndexInfo, "find_by_id", return_value=MagicMock())
    def test_resume_stale_datasource_stamps_triggered_at(self, mock_find_by_id, mock_stamp):
        from codemie.triggers.actors.datasource import resume_stale_datasource

        index_info = MagicMock(spec=IndexInfo)
        index_info.last_reindex_triggered_at = None
        index_info.index_type = "knowledge_base_file"  # unsupported — exits early after stamp
        index_info.created_by = MagicMock(id="user123")

        resume_stale_datasource(index_info)

        mock_stamp.assert_called_once_with(index_info.id)
        index_info.update.assert_not_called()

    @patch.object(IndexInfo, "stamp_reindex_triggered_at")
    @patch("codemie.triggers.actors.datasource.datasource_concurrency_manager")
    @patch("codemie.triggers.actors.datasource.GoogleDocDatasourceProcessor")
    def test_reindex_google_stamps_triggered_at(self, mock_processor_cls, mock_concurrency, mock_stamp):
        from codemie.triggers.actors.datasource import reindex_google

        payload = self._make_payload(index_type="llm_routing_google")

        reindex_google(payload)

        mock_stamp.assert_called_once_with(payload.index_info.id)
        payload.index_info.update.assert_not_called()

    @patch.object(IndexInfo, "stamp_reindex_triggered_at")
    @patch("codemie.triggers.actors.datasource.datasource_concurrency_manager")
    @patch("codemie.triggers.actors.datasource.AzureDevOpsWikiDatasourceProcessor")
    @patch("codemie.triggers.actors.datasource.SettingsService")
    def test_reindex_azure_devops_wiki_stamps_triggered_at(
        self, mock_settings, mock_processor_cls, mock_concurrency, mock_stamp
    ):
        from codemie.triggers.actors.datasource import reindex_azure_devops_wiki

        mock_settings.get_azure_devops_creds.return_value = MagicMock()
        payload = self._make_payload(index_type="knowledge_base_azure_devops_wiki")

        reindex_azure_devops_wiki(payload)

        mock_stamp.assert_called_once_with(payload.index_info.id)
        payload.index_info.update.assert_not_called()

    @patch.object(IndexInfo, "stamp_reindex_triggered_at")
    @patch("codemie.triggers.actors.datasource.datasource_concurrency_manager")
    @patch("codemie.triggers.actors.datasource.AzureDevOpsWorkItemDatasourceProcessor")
    @patch("codemie.triggers.actors.datasource.SettingsService")
    def test_reindex_azure_devops_work_item_stamps_triggered_at(
        self, mock_settings, mock_processor_cls, mock_concurrency, mock_stamp
    ):
        from codemie.triggers.actors.datasource import reindex_azure_devops_work_item

        mock_settings.get_azure_devops_creds.return_value = MagicMock()
        payload = self._make_payload(index_type="knowledge_base_azure_devops_work_item")

        reindex_azure_devops_work_item(payload)

        mock_stamp.assert_called_once_with(payload.index_info.id)
        payload.index_info.update.assert_not_called()

    @patch.object(IndexInfo, "stamp_reindex_triggered_at")
    @patch("codemie.triggers.actors.datasource.datasource_concurrency_manager")
    @patch("codemie.triggers.actors.datasource.XrayDatasourceProcessor")
    @patch("codemie.triggers.actors.datasource.SettingsService")
    def test_reindex_xray_stamps_triggered_at(self, mock_settings, mock_processor_cls, mock_concurrency, mock_stamp):
        from codemie.triggers.actors.datasource import reindex_xray

        mock_settings.get_xray_creds.return_value = MagicMock()
        payload = self._make_payload(index_type="knowledge_base_xray")
        payload.index_info.xray = MagicMock(jql="test_jql")

        reindex_xray(payload)

        mock_stamp.assert_called_once_with(payload.index_info.id)
        payload.index_info.update.assert_not_called()

    @patch.object(IndexInfo, "stamp_reindex_triggered_at")
    @patch("codemie.triggers.actors.datasource.datasource_concurrency_manager")
    @patch("codemie.triggers.actors.datasource.SharePointDatasourceProcessor")
    @patch("codemie.triggers.actors.datasource.SettingsService")
    def test_reindex_sharepoint_stamps_triggered_at(
        self, mock_settings, mock_processor_cls, mock_concurrency, mock_stamp
    ):
        from codemie.triggers.actors.datasource import reindex_sharepoint

        mock_settings.get_sharepoint_creds.return_value = MagicMock()
        payload = self._make_payload(index_type="knowledge_base_sharepoint")
        payload.index_info.sharepoint = MagicMock(
            site_url="https://tenant.sharepoint.com/sites/test",
            include_pages=True,
            include_documents=True,
            include_lists=True,
            max_file_size_mb=50,
            files_filter="",
            auth_type="integration",
            oauth_client_id=None,
            oauth_tenant_id=None,
        )

        with patch.object(IndexInfo, "find_by_id", return_value=payload.index_info):
            reindex_sharepoint(payload)

        mock_stamp.assert_called_once_with(payload.index_info.id)
        payload.index_info.update.assert_not_called()


class TestEarlyReturnsReportFailedOutcome:
    """Actors that cannot start return a failed outcome so the scheduler run is not recorded as completed."""

    @staticmethod
    def _payload(**index_overrides):
        payload = MagicMock()
        payload.index_info = MagicMock(id="idx-1", index_type="knowledge_base_confluence", **index_overrides)
        payload.resource_id = "rid"
        payload.project_name = "proj"
        payload.resource_name = "res"
        return payload

    @patch.object(IndexInfo, "stamp_reindex_triggered_at")
    def test_confluence_without_index_info_returns_failed(self, _stamp, mock_logger):
        from codemie.triggers.actors.datasource import reindex_confluence

        outcome = reindex_confluence.__wrapped__(self._payload(confluence=None))

        assert outcome["status"] == "failed"
        assert "Confluence index not found" in outcome["reason"]

    @patch.object(IndexInfo, "stamp_reindex_triggered_at")
    @patch("codemie.triggers.actors.datasource.SettingsService")
    def test_confluence_without_creds_returns_failed_and_logs_five_args(self, mock_settings, _stamp, mock_logger):
        from codemie.triggers.actors.datasource import REINDEX_FAILED_MSG, reindex_confluence

        mock_settings.get_confluence_creds.return_value = None
        payload = self._payload(confluence=MagicMock())

        outcome = reindex_confluence.__wrapped__(payload)

        assert outcome == {"status": "failed", "reason": "Confluence credentials not found for project 'proj'."}
        args = mock_logger.error.call_args[0]
        assert len(args) == 6
        assert args[0] == REINDEX_FAILED_MSG
        assert args[1] == payload.index_info.index_type

    @patch.object(IndexInfo, "stamp_reindex_triggered_at")
    @patch("codemie.triggers.actors.datasource.SVNRepo")
    def test_svn_missing_repo_returns_failed(self, mock_svn_repo, _stamp, mock_logger):
        from codemie.triggers.actors.datasource import reindex_svn

        mock_svn_repo.get_by_fields.return_value = None

        outcome = reindex_svn.__wrapped__(self._payload())

        assert outcome["status"] == "failed"
        assert "SVN repository" in outcome["reason"]


class TestReindexProvider:
    """Tests for reindex_provider actor."""

    def _make_provider_payload(self):
        """Build a minimal provider reindex payload."""
        mock_info = MagicMock(spec=IndexInfo)
        mock_info.id = "provider-idx-1"
        mock_info.index_type = "provider"
        mock_info.repo_name = "test-provider"
        mock_info.project_name = "test-project"
        mock_info.setting_id = "setting-123"

        payload = MagicMock()
        payload.index_info = mock_info
        payload.resource_id = "rid"
        payload.project_name = "proj"
        payload.resource_name = "provider-ds"
        payload.user = MagicMock(id="user-1")
        return payload

    def test_reindex_provider_skips_when_claim_fails(self):
        """Service is not called and outcome is skipped when try_claim_provider_reindex returns False."""
        from codemie.triggers.actors.datasource import reindex_provider

        payload = self._make_provider_payload()

        with (
            patch.object(IndexInfo, "find_by_id", return_value=payload.index_info),
            patch.object(IndexInfo, "try_claim_provider_reindex", return_value=False),
            patch("codemie.triggers.actors.datasource.ProviderDatasourceReindexService") as mock_service_cls,
        ):
            outcome = reindex_provider.__wrapped__(payload)

        mock_service_cls.assert_not_called()
        assert outcome["status"] == "skipped"

    def test_reindex_provider_fails_without_touching_state_when_no_credential(self):
        """No credential: the run is failed, and the datasource is neither claimed nor dispatched."""
        from codemie.triggers.actors.datasource import reindex_provider

        payload = self._make_provider_payload()

        with (
            patch.object(IndexInfo, "find_by_id", return_value=payload.index_info),
            patch.object(IndexInfo, "try_claim_provider_reindex") as mock_claim,
            patch("codemie.triggers.actors.datasource.ProviderAPIClient.can_authenticate", return_value=False),
            patch("codemie.triggers.actors.datasource.ProviderDatasourceReindexService") as mock_service_cls,
        ):
            outcome = reindex_provider.__wrapped__(payload)

        mock_claim.assert_not_called()
        mock_service_cls.assert_not_called()
        assert outcome["status"] == "failed"

    def test_reindex_provider_dispatches_when_claim_succeeds(self):
        """Service.run() is called exactly once and outcome is completed when claim succeeds."""
        from codemie.triggers.actors.datasource import reindex_provider
        from codemie.service.provider.datasource.provider_datasource_reindex_service import ProviderReindexResult

        payload = self._make_provider_payload()
        mock_service_instance = MagicMock()
        mock_service_instance.run.return_value = ProviderReindexResult(dispatched=True, status="Started")

        with (
            patch.object(IndexInfo, "find_by_id", return_value=payload.index_info),
            patch.object(IndexInfo, "try_claim_provider_reindex", return_value=True),
            patch(
                "codemie.triggers.actors.datasource.ProviderDatasourceReindexService",
                return_value=mock_service_instance,
            ),
        ):
            outcome = reindex_provider.__wrapped__(payload)

        mock_service_instance.run.assert_called_once()
        assert outcome["status"] == "completed"

    def test_reindex_provider_opts_into_scheduler_token_fallback(self):
        """EPMCDME-13593 review finding: the cron-triggered actor has no live request, so it
        must explicitly opt into the scheduler service-token fallback on the reindex service."""
        from codemie.triggers.actors.datasource import reindex_provider
        from codemie.service.provider.datasource.provider_datasource_reindex_service import ProviderReindexResult

        payload = self._make_provider_payload()
        mock_service_instance = MagicMock()
        mock_service_instance.run.return_value = ProviderReindexResult(dispatched=True, status="Started")

        with (
            patch.object(IndexInfo, "find_by_id", return_value=payload.index_info),
            patch.object(IndexInfo, "try_claim_provider_reindex", return_value=True),
            patch(
                "codemie.triggers.actors.datasource.ProviderDatasourceReindexService",
                return_value=mock_service_instance,
            ) as mock_service_cls,
        ):
            reindex_provider.__wrapped__(payload)

        _, kwargs = mock_service_cls.call_args
        assert kwargs.get("allow_scheduler_fallback") is True

    def test_reindex_provider_reloads_fresh_index_info(self):
        """find_by_id is called with the index_info id from the payload."""
        from codemie.triggers.actors.datasource import reindex_provider
        from codemie.service.provider.datasource.provider_datasource_reindex_service import ProviderReindexResult

        payload = self._make_provider_payload()
        mock_service_instance = MagicMock()
        mock_service_instance.run.return_value = ProviderReindexResult(dispatched=True, status="Started")

        with (
            patch.object(IndexInfo, "find_by_id", return_value=payload.index_info) as mock_find,
            patch.object(IndexInfo, "try_claim_provider_reindex", return_value=True),
            patch(
                "codemie.triggers.actors.datasource.ProviderDatasourceReindexService",
                return_value=mock_service_instance,
            ),
        ):
            reindex_provider.__wrapped__(payload)

        mock_find.assert_any_call(payload.index_info.id)

    def test_reindex_provider_handles_missing_index_info(self):
        """Returns failed outcome without calling service when find_by_id returns None."""
        from codemie.triggers.actors.datasource import reindex_provider

        payload = self._make_provider_payload()

        with (
            patch.object(IndexInfo, "find_by_id", return_value=None),
            patch("codemie.triggers.actors.datasource.ProviderDatasourceReindexService") as mock_service_cls,
        ):
            outcome = reindex_provider.__wrapped__(payload)

        mock_service_cls.assert_not_called()
        assert outcome["status"] == "failed"

    def test_reindex_provider_sets_error_flag_when_service_raises(self):
        """When service raises after a successful claim, fresh_info.error is set to True and saved."""
        from codemie.triggers.actors.datasource import reindex_provider

        payload = self._make_provider_payload()
        mock_fresh_info = MagicMock(spec=IndexInfo)
        mock_fresh_info.id = payload.index_info.id
        mock_fresh_info.index_type = "provider"
        mock_fresh_info.error = False

        with (
            patch.object(IndexInfo, "find_by_id", return_value=mock_fresh_info),
            patch.object(IndexInfo, "try_claim_provider_reindex", return_value=True),
            patch(
                "codemie.triggers.actors.datasource.ProviderDatasourceReindexService",
                side_effect=RuntimeError("provider deleted"),
            ),
        ):
            outcome = reindex_provider.__wrapped__(payload)

        assert outcome["status"] == "failed"
        assert mock_fresh_info.error is True
        mock_fresh_info.save.assert_called()

    def test_reindex_provider_rereads_index_info_after_claim(self):
        """find_by_id is called a second time after the atomic claim to get fresh DB state."""
        from codemie.triggers.actors.datasource import reindex_provider
        from codemie.service.provider.datasource.provider_datasource_reindex_service import ProviderReindexResult

        payload = self._make_provider_payload()
        fresh_post_claim = MagicMock(spec=IndexInfo)
        fresh_post_claim.id = payload.index_info.id
        fresh_post_claim.index_type = "provider"
        mock_service_instance = MagicMock()
        mock_service_instance.run.return_value = ProviderReindexResult(dispatched=True, status="Started")

        # Return initial info on first call, post-claim info on second call
        find_returns = iter([payload.index_info, fresh_post_claim])

        with (
            patch.object(IndexInfo, "find_by_id", side_effect=find_returns),
            patch.object(IndexInfo, "try_claim_provider_reindex", return_value=True),
            patch(
                "codemie.triggers.actors.datasource.ProviderDatasourceReindexService",
                return_value=mock_service_instance,
            ) as mock_svc_cls,
        ):
            outcome = reindex_provider.__wrapped__(payload)

        assert outcome["status"] == "completed"
        # Service must receive the post-claim fresh copy, not the stale pre-claim one
        mock_svc_cls.assert_called_once_with(
            datasource=fresh_post_claim, user=payload.user, allow_scheduler_fallback=True
        )


def _sharepoint_info(auth_type: str = "integration") -> MagicMock:
    return MagicMock(
        site_url="https://tenant.sharepoint.com/sites/test",
        include_pages=True,
        include_documents=True,
        include_lists=True,
        max_file_size_mb=50,
        files_filter="",
        auth_type=auth_type,
        oauth_client_id=None,
        oauth_tenant_id=None,
        access_token="",
        expires_at=1,
    )


class TestSharePointRunTokenRotation:
    """EPMCDME-13219: every SharePoint job request rotates the run token and hands it to the processor."""

    @staticmethod
    def _scheduled_run(saved_row, *, rotated_token="tok-new"):
        """Run reindex_sharepoint with a payload captured before saved_row was stored."""
        from codemie.triggers.actors import datasource as actor

        payload = MagicMock()
        payload.index_info = _make_index_info("knowledge_base_sharepoint")
        payload.index_info.sharepoint = _sharepoint_info()
        order = MagicMock()

        with (
            patch.object(IndexInfo, "stamp_reindex_triggered_at"),
            patch.object(actor.SettingsService, "get_sharepoint_creds", return_value=MagicMock()) as get_creds,
            patch.object(actor.IndexInfo, "find_by_id", return_value=saved_row),
            patch.object(actor.IndexInfo, "rotate_run_token", return_value=rotated_token) as rotate,
            patch.object(actor, "SharePointDatasourceProcessor") as processor_cls,
            patch.object(actor, "datasource_concurrency_manager") as concurrency,
        ):
            order.attach_mock(rotate, "rotate")
            order.attach_mock(concurrency.run, "run")
            outcome = actor.reindex_sharepoint.__wrapped__(payload)

        return SimpleNamespace(
            outcome=outcome,
            payload=payload,
            get_creds=get_creds,
            rotate=rotate,
            processor_cls=processor_cls,
            run=concurrency.run,
            order=[c[0] for c in order.mock_calls],
        )

    @staticmethod
    def _saved_row(auth_type: str = "integration"):
        row = _make_index_info("knowledge_base_sharepoint")
        row.run_token = "tok-read"
        row.setting_id = "setting-corrected"
        row.sharepoint = _sharepoint_info(auth_type)
        row.sharepoint.site_url = "https://tenant.sharepoint.com/sites/corrected"
        return row

    def test_reindex_sharepoint_rotates_before_concurrency_run(self, mock_logger):
        saved_row = self._saved_row()

        result = self._scheduled_run(saved_row)

        result.rotate.assert_called_once_with(saved_row.id, unchanged_row=saved_row)
        assert result.processor_cls.call_args.kwargs["run_token"] == "tok-new"
        assert result.order == ["rotate", "run"]

    def test_reindex_sharepoint_uses_the_saved_settings_not_the_scheduled_copy(self, mock_logger):
        saved_row = self._saved_row()

        result = self._scheduled_run(saved_row)

        kwargs = result.processor_cls.call_args.kwargs
        assert kwargs["sp_config"].site_url == "https://tenant.sharepoint.com/sites/corrected"
        assert kwargs["setting_id"] == "setting-corrected"
        assert kwargs["index_info"] is saved_row
        assert result.get_creds.call_args.kwargs["setting_id"] == "setting-corrected"

    def test_reindex_sharepoint_skips_when_a_newer_run_took_over(self, mock_logger):
        result = self._scheduled_run(self._saved_row(), rotated_token=None)

        assert result.outcome["status"] == "skipped"
        result.processor_cls.assert_not_called()
        result.run.assert_not_called()

    def test_reindex_sharepoint_skips_a_deleted_datasource(self, mock_logger):
        result = self._scheduled_run(None)

        assert result.outcome["status"] == "skipped"
        result.rotate.assert_not_called()
        result.run.assert_not_called()

    @pytest.mark.parametrize("auth_type", ["oauth_codemie", "oauth_custom"])
    def test_reindex_sharepoint_leaves_a_microsoft_sign_in_run_alone(self, auth_type, mock_logger):
        """A datasource switched to Microsoft sign-in keeps its old schedule, which has no token to fetch with."""
        result = self._scheduled_run(self._saved_row(auth_type))

        assert result.outcome["status"] == "skipped"
        result.rotate.assert_not_called()
        result.run.assert_not_called()

    @patch.object(IndexInfo, "stamp_reindex_triggered_at")
    def test_reindex_sharepoint_credential_failure_writes_no_token(self, _stamp, mock_logger):
        from codemie.triggers.actors import datasource as actor

        payload = MagicMock()
        payload.index_info = _make_index_info("knowledge_base_sharepoint")

        with (
            patch.object(actor.SettingsService, "get_sharepoint_creds", side_effect=ValueError("missing")),
            patch.object(actor.IndexInfo, "find_by_id", return_value=self._saved_row()),
            patch.object(actor.IndexInfo, "rotate_run_token") as rotate,
        ):
            outcome = actor.reindex_sharepoint.__wrapped__(payload)

        assert outcome["status"] == "failed"
        rotate.assert_not_called()

    def test_resume_sharepoint_rotates_only_token_after_claim(self, mock_logger):
        from codemie.triggers.actors import datasource as actor

        index_info = _make_index_info("knowledge_base_sharepoint")
        index_info.sharepoint = _sharepoint_info()

        with (
            patch.object(actor.SettingsService, "get_sharepoint_creds", return_value=MagicMock()),
            patch.object(actor.IndexInfo, "rotate_run_token", return_value="tok-resume") as rotate,
            patch.object(actor, "SharePointDatasourceProcessor") as processor_cls,
        ):
            actor._resume_sharepoint(index_info, MagicMock(id="u1"), "req-1")

        # Plain mode: only the token is written, no fetch-start or error columns.
        rotate.assert_called_once_with(index_info.id)
        assert processor_cls.call_args.kwargs["run_token"] == "tok-resume"
        processor_cls.return_value.resume.assert_called_once()

    @pytest.mark.parametrize("auth_type", ["integration", "oauth_codemie"])
    def test_resume_sharepoint_credential_early_return_writes_no_token(self, auth_type, mock_logger):
        from codemie.triggers.actors import datasource as actor

        index_info = _make_index_info("knowledge_base_sharepoint")
        index_info.sharepoint = _sharepoint_info(auth_type)

        with (
            patch.object(actor.SettingsService, "get_sharepoint_creds", side_effect=ValueError("missing")),
            patch.object(actor, "_get_sharepoint_oauth_creds", return_value=None),
            patch.object(actor.IndexInfo, "rotate_run_token") as rotate,
            patch.object(actor, "SharePointDatasourceProcessor") as processor_cls,
        ):
            actor._resume_sharepoint(index_info, MagicMock(id="u1"), "req-1")

        rotate.assert_not_called()
        processor_cls.assert_not_called()

    def test_inactive_owner_sharepoint_row_with_token_reaches_error(self, mock_logger):
        from codemie.triggers.actors import datasource as actor

        index_info = _make_index_info("knowledge_base_sharepoint")
        fresh_row = MagicMock(run_token="tok-row")
        order = MagicMock()
        order.attach_mock(index_info.bind_job_token, "bind")
        order.attach_mock(index_info.set_error, "set_error")

        with (
            patch.object(actor.IndexInfo, "find_by_id", return_value=fresh_row),
            patch.object(actor.IndexInfo, "stamp_reindex_triggered_at"),
            patch("codemie.triggers.bindings.utils.is_trigger_owner_active", return_value=False),
        ):
            actor.resume_stale_datasource.__wrapped__(index_info)

        index_info.bind_job_token.assert_called_once_with("tok-row")
        assert [c[0] for c in order.mock_calls] == ["bind", "set_error"]
