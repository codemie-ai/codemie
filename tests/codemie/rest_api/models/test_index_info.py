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
from datetime import datetime
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import class_mapper
from sqlalchemy.orm.exc import StaleDataError
from unittest.mock import MagicMock, patch

from codemie.rest_api.models.index import (
    IndexInfo,
    IndexDeletedException,
    JiraIndexInfo,
    LifecycleState,
    ProgressUpdate,
    StaleRunException,
)
from codemie.rest_api.security.user import User

NULLABLE_DEFAULT_FIELDS = (
    "embeddings_model",
    "summarization_model",
    "created_by",
    "branch",
    "link",
    "user_abilities",
    "confluence",
    "jira",
    "setting_id",
    "tokens_usage",
    "prompt",
)


@pytest.fixture
def mock_update_path():
    return 'codemie.rest_api.models.base.BaseModelWithSQLSupport.update'


@pytest.fixture
def index_info(request):
    index_obj = IndexInfo(
        project_name="Test Project",
        description="Test Project Description",
        repo_name="Test Repo",
        index_type="Test index type",
        id="1234",
        error=True,
    )

    return index_obj


@patch('codemie.rest_api.routers.index.queries.IndexStatusService.get_index_info_list')
@pytest.mark.asyncio
async def test_index_indexes_progress_no_filters(mock_get_index_info):
    mock_get_index_info.return_value = {}
    mock_get_index_info(user=None, filters=None, per_page=10, page=0)
    mock_get_index_info.assert_called_once()


@patch('codemie.rest_api.routers.index.queries.IndexStatusService.get_index_info_list')
@pytest.mark.asyncio
async def test_index_indexes_progress_with_filters(mock_get_index_info):
    filters = json.dumps({"key": "value"})
    mock_get_index_info.return_value = {}
    mock_get_index_info(user=None, filters=filters, per_page=10, page=0)
    mock_get_index_info.assert_called_once_with(user=None, filters='{"key": "value"}', per_page=10, page=0)


def test_update_index_fields_should_be_updated(index_info, mock_update_path):
    with patch(mock_update_path, return_value=True) as mock_update:
        index_info.update_index(
            user=MagicMock(spec=User),
            project_space_visible=True,
            description="New Project Description",
            docs_generation=True,
            branch="New Branch",
            link="New Link",
            files_filter="*.py\n*.txt",
            embeddings_model="New model",
            reset_error=True,
        )

        mock_update.assert_called_once()

        assert index_info.description == "New Project Description"
        assert index_info.docs_generation
        assert index_info.branch == "New Branch"
        assert index_info.link == "New Link"
        assert index_info.files_filter == "*.py\n*.txt"
        assert index_info.embeddings_model == "New model"
        assert not index_info.error


def test_update_index_empty_setting_id_clears(index_info, mock_update_path):
    index_info.setting_id = "old"
    with patch(mock_update_path, return_value=True):
        index_info.update_index(user=MagicMock(spec=User), setting_id="")

    assert index_info.setting_id is None


def test_update_index_none_setting_id_keeps_value(index_info, mock_update_path):
    index_info.setting_id = "old"
    with patch(mock_update_path, return_value=True):
        index_info.update_index(user=MagicMock(spec=User), setting_id=None)

    assert index_info.setting_id == "old"


def test_update_index_empty_setting_id_keeps_integration_for_required_type(
    index_info: IndexInfo, mock_update_path: str
) -> None:
    index_info.index_type = "knowledge_base_jira"
    index_info.setting_id = "old"
    with patch(mock_update_path, return_value=True):
        index_info.update_index(user=MagicMock(spec=User), setting_id="")

    assert index_info.setting_id == "old"


def test_update_index_empty_setting_id_when_already_none(index_info, mock_update_path):
    index_info.setting_id = None
    with patch(mock_update_path, return_value=True):
        index_info.update_index(user=MagicMock(spec=User), setting_id="")

    assert index_info.setting_id is None


def test_update_index_syncs_schedule_after_persist(index_info, mock_update_path):
    calls = []
    with (
        patch(mock_update_path, side_effect=lambda *a, **k: calls.append("update")),
        patch(
            "codemie.service.settings.scheduler_settings_service.SchedulerSettingsService.sync_datasource_schedule",
            side_effect=lambda idx: calls.append(("sync", idx.project_name, idx.project_space_visible)),
        ) as mock_sync,
    ):
        index_info.update_index(
            user=MagicMock(spec=User),
            project_space_visible=False,
            project_name="new-project",
        )

    mock_sync.assert_called_once_with(index_info)
    assert calls == ["update", ("sync", "new-project", False)]


def test_update_index_fields_default_set(index_info, mock_update_path):
    with patch(mock_update_path, return_value=True) as mock_update:
        index_info.update_index(
            user=MagicMock(spec=User),
            project_space_visible=True,
            description="New Project Description",
            docs_generation=True,
            branch="New Branch",
            link="New Link",
            embeddings_model="New model",
            reset_error=True,
            setting_id="test-id",
        )

        mock_update.assert_called_once()

        assert index_info.description == "New Project Description"
        assert index_info.docs_generation
        assert index_info.branch == "New Branch"
        assert index_info.link == "New Link"
        assert index_info.files_filter == ""
        assert index_info.embeddings_model == "New model"
        assert not index_info.error
        assert index_info.setting_id == "test-id"


def test_test_update_index_does_not_reset_error(index_info, mock_update_path):
    with patch(mock_update_path, return_value=True) as mock_update:
        index_info.error = True

        index_info.update_index(user=MagicMock(spec=User), description="New Project Description", reset_error=False)

        mock_update.assert_called_once()

        assert index_info.description == "New Project Description"
        assert index_info.error


def test_update_index_not_found(mocker, index_info):
    mocker.patch(
        'codemie.rest_api.models.base.BaseModelWithSQLSupport.update',
        side_effect=StaleDataError,
    )

    with pytest.raises(IndexDeletedException):
        index_info.update()


def test_start_fetching(mocker, index_info):
    mocker.patch('codemie.rest_api.models.base.BaseModelWithSQLSupport.update')

    index_info.start_fetching()

    assert index_info.is_fetching
    assert not index_info.error
    assert not index_info.completed
    assert not index_info.completed
    assert index_info.current_state == 0
    assert index_info.complete_state == 0
    assert index_info.current__chunks_state == 0
    assert index_info.processed_files == []


def test_start_fetching_incremental(mocker, index_info):
    mocker.patch('codemie.rest_api.models.base.BaseModelWithSQLSupport.update')
    index_info.complete_state = 10
    index_info.current__chunks_state = 20
    index_info.processed_files = ['file1', 'file2']
    index_info.current_state = 5

    index_info.start_fetching(is_incremental=True)
    assert index_info.is_fetching
    assert not index_info.error
    assert not index_info.completed
    assert index_info.current_state == 5
    assert index_info.complete_state == 10
    assert index_info.current__chunks_state == 20
    assert index_info.processed_files == ['file1', 'file2']


def test_start_progress(mocker, index_info):
    mocker.patch('codemie.rest_api.models.base.BaseModelWithSQLSupport.update')

    index_info.start_progress(
        complete_state=10,
    )

    assert not index_info.is_fetching
    assert not index_info.error
    assert not index_info.completed
    assert not index_info.completed
    assert not index_info.completed
    assert index_info.current_state == 0
    assert index_info.complete_state == 10
    assert index_info.current__chunks_state == 0
    assert index_info.processed_files == []


def test_start_progress_incremental(mocker, index_info):
    mocker.patch('codemie.rest_api.models.base.BaseModelWithSQLSupport.update')
    index_info.complete_state = 10
    index_info.current__chunks_state = 20
    index_info.processed_files = ['file1', 'file2']
    index_info.current_state = 10

    index_info.start_progress(
        complete_state=10,
        is_incremental=True,
    )

    assert not index_info.completed
    assert not index_info.is_fetching
    assert index_info.complete_state == 20
    assert index_info.current__chunks_state == 20
    assert index_info.processed_files == ['file1', 'file2']
    assert index_info.current_state == 10


def test_move_progress(mocker, index_info):
    mocker.patch('codemie.rest_api.models.base.BaseModelWithSQLSupport.update')
    index_info.processed_files = ['file1']

    index_info.move_progress(count=2, chunks_count=10, complete_state=10, processed_file='file2')

    assert index_info.current_state == 2
    assert index_info.complete_state == 10
    assert index_info.processed_files == ['file1', 'file2']
    assert not index_info.completed


def test_decrease_progress(mocker, index_info):
    """Test decrease_progress decrements counters and removes processed file."""
    mocker.patch('codemie.rest_api.models.base.BaseModelWithSQLSupport.update')
    index_info.current_state = 10
    index_info.current__chunks_state = 20
    index_info.complete_state = 10
    index_info.processed_files = ['file1', 'file2', 'file3']

    index_info.decrease_progress(count=2, chunks_count=5, processed_file='file2')

    assert index_info.current_state == 8
    assert index_info.current__chunks_state == 15
    assert index_info.complete_state == 8
    assert index_info.processed_files == ['file1', 'file3']
    assert not index_info.is_fetching
    assert not index_info.completed


def test_decrease_progress_with_explicit_complete_state(mocker, index_info):
    """Test decrease_progress with explicit complete_state parameter."""
    mocker.patch('codemie.rest_api.models.base.BaseModelWithSQLSupport.update')
    index_info.current_state = 10
    index_info.current__chunks_state = 20
    index_info.complete_state = 10

    index_info.decrease_progress(count=2, chunks_count=5, complete_state=15)

    assert index_info.current_state == 8
    assert index_info.current__chunks_state == 15
    assert index_info.complete_state == 15


def test_decrease_progress_does_not_go_negative(mocker, index_info):
    """Test decrease_progress does not allow negative values."""
    mocker.patch('codemie.rest_api.models.base.BaseModelWithSQLSupport.update')
    index_info.current_state = 2
    index_info.current__chunks_state = 3
    index_info.complete_state = 2

    index_info.decrease_progress(count=5, chunks_count=10)

    assert index_info.current_state == 0
    assert index_info.current__chunks_state == 0
    assert index_info.complete_state == 0


def test_decrease_progress_without_processed_file(mocker, index_info):
    """Test decrease_progress works without processed_file parameter."""
    mocker.patch('codemie.rest_api.models.base.BaseModelWithSQLSupport.update')
    index_info.current_state = 10
    index_info.current__chunks_state = 20
    index_info.complete_state = 10
    index_info.processed_files = ['file1', 'file2']

    index_info.decrease_progress(count=1, chunks_count=2)

    assert index_info.current_state == 9
    assert index_info.current__chunks_state == 18
    assert index_info.complete_state == 9
    assert index_info.processed_files == ['file1', 'file2']


def test_decrease_progress_file_not_in_list(mocker, index_info):
    """Test decrease_progress handles file not in processed_files gracefully."""
    mocker.patch('codemie.rest_api.models.base.BaseModelWithSQLSupport.update')
    index_info.current_state = 10
    index_info.processed_files = ['file1', 'file2']

    index_info.decrease_progress(count=1, chunks_count=1, processed_file='file3')

    assert index_info.current_state == 9
    assert index_info.processed_files == ['file1', 'file2']


def test_complete_progress(mocker, index_info):
    mocker.patch('codemie.rest_api.models.base.BaseModelWithSQLSupport.update')

    index_info.complete_progress()

    assert index_info.completed
    assert not index_info.is_fetching


def test_error(mocker, index_info):
    mocker.patch('codemie.rest_api.models.base.BaseModelWithSQLSupport.update')

    index_info.set_error(message='Error')

    assert index_info.error
    assert index_info.text == 'Error'
    assert not index_info.is_fetching
    assert not index_info.completed


@pytest.mark.parametrize(
    "link",
    (
        "   https://example.com/repo.git",
        "https://example.com/repo.git   ",
        "   https://example.com/repo.git   ",
    ),
    ids=("both_sides_spaces", "trailing_spaces", "leading_spaces"),
)
def test_trim_link(link: str) -> None:
    expected_trimmed_link = "https://example.com/repo.git"

    index_info = IndexInfo(
        project_name="test-project", description="Test description", repo_name="test-repo", index_type="code", link=link
    )

    assert index_info.link == expected_trimmed_link


@pytest.mark.parametrize("optional_nullable_explicit_set", ({}, dict.fromkeys(NULLABLE_DEFAULT_FIELDS)))
def test_optional_fields(optional_nullable_explicit_set: dict) -> None:
    index_type = "code"
    repo_name = "test-repo"
    description = "Test description"
    project_name = "test-project"
    expected_empty_str_default_fields = ("text", "files_filter", "google_doc_link")
    expected_false_default_fields = ("error", "completed", "docs_generation", "is_fetching")
    expected_empty_list_default_field = "processed_files"
    expected_zero_default_fields = ("current_state", "complete_state", "current__chunks_state")
    identifier = str(uuid4())
    expected_full_name = f"{identifier}-{project_name}-{repo_name}-{index_type}"

    index_info = IndexInfo(
        id=identifier,
        project_name=project_name,
        description=description,
        repo_name=repo_name,
        index_type=index_type,
        **optional_nullable_explicit_set,
    )

    assert index_info.full_name == expected_full_name, "full_name"
    assert index_info.project_space_visible is True, "project_space_visible"
    assert index_info.processing_info == {}, "processing_info"
    for field in expected_zero_default_fields:
        assert getattr(index_info, field) == 0, field
    for field in expected_false_default_fields:
        assert getattr(index_info, field) is False, field
    for field in expected_empty_str_default_fields:
        assert getattr(index_info, field) == "", field
    for field in NULLABLE_DEFAULT_FIELDS:
        assert getattr(index_info, field) is None, field

    assert getattr(index_info, expected_empty_list_default_field) == []


class TestIndexInfoGetIndexIdentifier:
    """Tests for IndexInfo.get_index_identifier() ES index name sanitization (EPMCDME-11324)."""

    def _make_code_index(self, project_name: str, repo_name: str) -> IndexInfo:
        return IndexInfo(
            project_name=project_name,
            description="desc",
            repo_name=repo_name,
            index_type="code",
        )

    def test_code_index_lowercased(self):
        index = self._make_code_index("MyProject", "my-repo")
        assert index.get_index_identifier() == "myproject-my-repo-code"

    def test_code_index_email_like_project_name_at_sign_preserved(self):
        # @ is valid in Elasticsearch index names and is intentionally kept as-is
        index = self._make_code_index("Kostiantyn.Khomenko@medecision.com", "awf-rules")
        assert index.get_index_identifier() == "kostiantyn.khomenko@medecision.com-awf-rules-code"

    def test_code_index_already_lowercase_unchanged(self):
        index = self._make_code_index("myapp", "my-repo")
        assert index.get_index_identifier() == "myapp-my-repo-code"

    def test_code_index_space_in_project_name_replaced(self):
        index = self._make_code_index("My Project", "repo")
        assert index.get_index_identifier() == "my_project-repo-code"


@patch.object(IndexInfo, 'new')
def test_create_from_file_processor_sets_uploaded_files(mock_new):
    mock_processor = MagicMock()
    mock_processor.uploaded_files = ["a.pdf", "b.csv"]
    mock_processor.embedding_model = None

    IndexInfo.create_from_file_processor(mock_processor, MagicMock(spec=User))

    _, kwargs = mock_new.call_args
    assert kwargs["uploaded_files"] == ["a.pdf", "b.csv"]


@patch.object(IndexInfo, 'new')
def test_create_from_file_processor_empty_uploaded_files(mock_new):
    mock_processor = MagicMock()
    mock_processor.uploaded_files = []
    mock_processor.embedding_model = None

    IndexInfo.create_from_file_processor(mock_processor, MagicMock(spec=User))

    _, kwargs = mock_new.call_args
    assert kwargs["uploaded_files"] == []


class TestBuildProgressUpdateKwargsLifecycle:
    def test_lifecycle_state_included_when_provided(self, index_info):
        kwargs = index_info._build_progress_update_kwargs(ProgressUpdate(lifecycle_state=LifecycleState.ARCHIVED))
        assert kwargs.get("lifecycle_state") == LifecycleState.ARCHIVED

    def test_lifecycle_state_excluded_when_none(self, index_info):
        kwargs = index_info._build_progress_update_kwargs(ProgressUpdate())
        assert "lifecycle_state" not in kwargs

    def test_clear_marked_stale_at_adds_marked_stale_at_none(self, index_info):
        kwargs = index_info._build_progress_update_kwargs(ProgressUpdate(clear_marked_stale_at=True))
        assert "marked_stale_at" in kwargs
        assert kwargs["marked_stale_at"] is None

    def test_clear_marked_stale_at_false_does_not_include_marked_stale_at(self, index_info):
        kwargs = index_info._build_progress_update_kwargs(ProgressUpdate())
        assert "marked_stale_at" not in kwargs


class TestCompleteProgressReactivation:
    def test_complete_progress_reactivates_stale_datasource(self, mocker, index_info):
        mocker.patch("codemie.rest_api.models.base.BaseModelWithSQLSupport.update")
        from datetime import datetime

        index_info.lifecycle_state = LifecycleState.STALE
        index_info.marked_stale_at = datetime(2026, 1, 1)

        index_info.complete_progress()

        assert index_info.lifecycle_state == LifecycleState.ACTIVE
        assert index_info.marked_stale_at is None

    def test_complete_progress_reactivates_archived_datasource(self, mocker, index_info):
        mocker.patch("codemie.rest_api.models.base.BaseModelWithSQLSupport.update")
        from datetime import datetime

        index_info.lifecycle_state = LifecycleState.ARCHIVED
        index_info.marked_stale_at = datetime(2026, 1, 1)

        index_info.complete_progress()

        assert index_info.lifecycle_state == LifecycleState.ACTIVE
        assert index_info.marked_stale_at is None

    def test_set_error_does_not_reactivate_stale_datasource(self, mocker, index_info):
        mocker.patch("codemie.rest_api.models.base.BaseModelWithSQLSupport.update")
        index_info.lifecycle_state = LifecycleState.STALE

        index_info.set_error("some error")

        assert index_info.lifecycle_state == LifecycleState.STALE


@pytest.fixture
def jira_index_info():
    return IndexInfo(
        project_name="Test Project",
        description="Test Project Description",
        repo_name="Test Repo",
        index_type="knowledge_base_jira",
        id="1234",
        jira=JiraIndexInfo(jql="project = TEST", custom_fields=["customfield_10001"]),
    )


def test_update_index_replaces_custom_fields(jira_index_info, mock_update_path):
    with patch(mock_update_path, return_value=True):
        jira_index_info.update_index(
            user=MagicMock(spec=User),
            jql="project = TEST",
            custom_fields=["customfield_10002", "customfield_10003"],
        )

    assert jira_index_info.jira.custom_fields == ["customfield_10002", "customfield_10003"]


def test_update_index_empty_list_clears_custom_fields(jira_index_info, mock_update_path):
    """An empty list is how the form clears the configuration; it must not read as 'unchanged'."""
    with patch(mock_update_path, return_value=True):
        jira_index_info.update_index(user=MagicMock(spec=User), jql="project = TEST", custom_fields=[])

    assert jira_index_info.jira.custom_fields == []


def test_update_index_omitted_custom_fields_left_unchanged(jira_index_info, mock_update_path):
    """None means 'not supplied' — a PUT without the key must not wipe the stored configuration."""
    with patch(mock_update_path, return_value=True):
        jira_index_info.update_index(user=MagicMock(spec=User), description="New description")

    assert jira_index_info.jira.custom_fields == ["customfield_10001"]


def test_update_index_flags_jira_column_as_modified(jira_index_info, mock_update_path):
    """SQLAlchemy does not detect in-place JSON mutation, so the flag is what persists the write."""
    with patch(mock_update_path, return_value=True), patch('codemie.rest_api.models.index.flag_modified') as mock_flag:
        # No jql: that branch flags the same column, and would mask a missing flag here
        jira_index_info.update_index(user=MagicMock(spec=User), custom_fields=["customfield_10002"])

    mock_flag.assert_called_once_with(jira_index_info, 'jira')


def test_update_index_does_not_touch_custom_fields_for_xray(mock_update_path):
    """Xray shares the update path but stores its JQL elsewhere and has no custom fields."""
    xray_index = IndexInfo(
        project_name="Test Project",
        description="Test Project Description",
        repo_name="Test Repo",
        index_type="knowledge_base_xray",
        id="1234",
        jira=JiraIndexInfo(jql="project = TEST", custom_fields=["customfield_10001"]),
    )

    with patch(mock_update_path, return_value=True):
        xray_index.update_index(user=MagicMock(spec=User), custom_fields=["customfield_99999"])

    assert xray_index.jira.custom_fields == ["customfield_10001"]


class TestFaqIndexInfoFixes:
    def test_get_index_identifier_llm_routing_faq_uses_kb_name(self):
        from codemie.rest_api.models.index import IndexInfo

        info = IndexInfo(
            project_name="proj",
            repo_name="ds",
            index_type="llm_routing_faq",
        )

        assert info.get_index_identifier() == "proj-ds"


CLEANUP = "codemie.service.assistant.datasource_cleanup.detach_datasource_from_assistants"


def _kb_index():
    return IndexInfo(
        project_name="proj", repo_name="kb-x", index_type="knowledge_base_file", description="d", id="ds-1"
    )


def _delete_with_mocks(index, cleanup_side_effect=None):
    calls = []
    with (
        patch("codemie.rest_api.models.index.ElasticSearchClient") as es,
        patch("codemie.rest_api.models.index.SchedulerSettingsService"),
        patch(
            "codemie.rest_api.models.base.BaseModelWithSQLSupport.delete", side_effect=lambda *args: calls.append("row")
        ),
        patch(CLEANUP, side_effect=cleanup_side_effect or (lambda ds: calls.append("cleanup") or 1)) as cleanup,
    ):
        es.get_client.return_value.indices.exists.return_value = False
        index.delete()
    return calls, cleanup


def test_delete_detaches_datasource_from_assistants():
    index = _kb_index()
    calls, cleanup = _delete_with_mocks(index)
    cleanup.assert_called_once_with(index)
    assert calls == ["row", "cleanup"]


def test_delete_survives_cleanup_failure():
    index = _kb_index()
    calls, cleanup = _delete_with_mocks(index, cleanup_side_effect=RuntimeError("db down"))
    cleanup.assert_called_once_with(index)
    assert calls == ["row"]


class TestStampReindexTriggeredAt:
    def test_stamp_reindex_triggered_at_returns_written_timestamp(self):
        with patch("codemie.rest_api.models.index.Session") as mock_session, patch.object(IndexInfo, "get_engine"):
            session = mock_session.return_value.__enter__.return_value

            returned = IndexInfo.stamp_reindex_triggered_at("idx-1")

        params = session.execute.call_args[0][0].compile().params
        assert returned == params["last_reindex_triggered_at"]
        assert "update_date" not in params
        session.commit.assert_called_once()


class TestTryClaimProviderReindex:
    def test_try_claim_provider_reindex_succeeds_when_completed(self):
        """Returns True when the row was in completed=True state and was claimed."""
        with (
            patch("codemie.rest_api.models.index.Session") as mock_session,
            patch("codemie.rest_api.models.index.sa_update"),
            patch.object(IndexInfo, "get_engine"),
        ):
            session = mock_session.return_value.__enter__.return_value
            session.execute.return_value.rowcount = 1

            result = IndexInfo.try_claim_provider_reindex("idx-1")

        assert result is True
        session.commit.assert_called_once()

    def test_try_claim_provider_reindex_has_no_time_based_escape_hatch(self):
        """Claim only matches completed/errored rows; elapsed time never reclaims an in-progress run."""
        with (
            patch("codemie.rest_api.models.index.Session") as mock_session,
            patch.object(IndexInfo, "get_engine"),
        ):
            session = mock_session.return_value.__enter__.return_value
            session.execute.return_value.rowcount = 0

            IndexInfo.try_claim_provider_reindex("idx-1")

        sql = str(session.execute.call_args[0][0].compile())
        assert "completed" in sql and "error" in sql
        assert "last_reindex_triggered_at" not in sql.split("WHERE", 1)[1]
        assert "update_date" not in sql.split("WHERE", 1)[1]
        assert not hasattr(IndexInfo, "PROVIDER_REINDEX_STUCK_HOURS")

    def test_try_claim_provider_reindex_fails_when_in_progress(self):
        """Returns False when the row was in-progress (completed=False, error=False) and was not claimed."""
        with (
            patch("codemie.rest_api.models.index.Session") as mock_session,
            patch("codemie.rest_api.models.index.sa_update"),
            patch.object(IndexInfo, "get_engine"),
        ):
            session = mock_session.return_value.__enter__.return_value
            session.execute.return_value.rowcount = 0

            result = IndexInfo.try_claim_provider_reindex("idx-1")

        assert result is False
        session.commit.assert_called_once()


def _mock_session(mocker, rowcount=1, existing_row=None):
    """Patch codemie.rest_api.models.index.Session for every `with Session(...)` call site.

    `execute(...).rowcount` drives the guarded-write success/miss branch; `get(...)` drives the
    existence check `_raise_for_missed_write()`/`ensure_current_run()` run on a miss.
    """
    mock_session_cls = mocker.patch('codemie.rest_api.models.index.Session')
    session = mock_session_cls.return_value.__enter__.return_value
    session.execute.return_value.rowcount = rowcount
    session.get.return_value = existing_row
    return session


def _bare_index_info() -> IndexInfo:
    """Build an unbound IndexInfo the way SQLAlchemy hydrates a loaded row: __new__ plus
    instance-state setup (no __init__), leaving __pydantic_private__ as None -- the shape
    bind_job_token's docstring calls out as incompatible with a PrivateAttr default.
    tests/conftest.py:143-149 mocks get_engine, so a real DB load is impossible here.
    """
    obj = IndexInfo.__new__(IndexInfo)
    class_mapper(IndexInfo).class_manager.setup_instance(obj)
    for name, value in {
        "id": "idx-null-token",
        "project_name": "proj",
        "repo_name": "repo",
        "index_type": "knowledge_base_sharepoint",
        "description": "",
        "current_state": 0,
        "complete_state": 0,
        "current__chunks_state": 0,
        "processed_files": [],
        "completed": False,
        "error": False,
        "is_fetching": False,
        "is_queued": False,
        "text": "",
        "processing_info": {},
        "lifecycle_state": LifecycleState.ACTIVE,
        "marked_stale_at": None,
        "run_token": None,
        "fetch_started_at": None,
        "update_date": None,
    }.items():
        object.__setattr__(obj, name, value)
    assert obj.__pydantic_private__ is None
    return obj


class TestGuardedWrites:
    def test_guarded_write_dropped_on_token_mismatch(self, mocker, index_info):
        index_info.bind_job_token("a")
        _mock_session(mocker, rowcount=0, existing_row=MagicMock())

        with pytest.raises(StaleRunException):
            index_info.set_error("x")

    def test_guarded_write_deleted_row_raises_index_deleted(self, mocker, index_info):
        index_info.bind_job_token("a")
        _mock_session(mocker, rowcount=0, existing_row=None)

        with pytest.raises(IndexDeletedException):
            index_info.set_error("x")

    def test_update_progress_stale_not_converted_to_index_deleted(self, mocker, index_info):
        index_info.bind_job_token("a")
        _mock_session(mocker, rowcount=0, existing_row=MagicMock())

        with pytest.raises(StaleRunException) as exc_info:
            index_info.update_progress(ProgressUpdate(current_state=1))

        assert not isinstance(exc_info.value, IndexDeletedException)

    def test_guarded_sql_uses_is_not_distinct_from(self, mocker, index_info):
        session = _mock_session(mocker, rowcount=1)

        index_info.set_error("boom")

        stmt = session.execute.call_args[0][0]
        compiled = stmt.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        assert "run_token IS NOT DISTINCT FROM" in sql
        # Unbound instance: the bound token is None, which renders as a literal NULL, not a param.
        assert "run_token IS NOT DISTINCT FROM NULL" in sql
        assert "run_token" not in compiled.params

    def test_ensure_current_run_noop_when_unbound(self, mocker, index_info):
        mock_session_cls = mocker.patch('codemie.rest_api.models.index.Session')

        index_info.ensure_current_run()

        mock_session_cls.assert_not_called()

    def test_ensure_current_run_raises_stale_run_exception_on_mismatch(self, mocker, index_info):
        index_info.bind_job_token("a")
        _mock_session(mocker, existing_row=MagicMock(run_token="b"))

        with pytest.raises(StaleRunException):
            index_info.ensure_current_run()

    def test_ensure_current_run_raises_index_deleted_when_row_gone(self, mocker, index_info):
        index_info.bind_job_token("a")
        _mock_session(mocker, existing_row=None)

        with pytest.raises(IndexDeletedException):
            index_info.ensure_current_run()


class TestNullTokenLifecycle:
    def test_null_token_lifecycle(self, mocker):
        obj = _bare_index_info()
        session = _mock_session(mocker, rowcount=1)

        obj.start_fetching()
        obj.set_queued()
        obj.clear_queued()
        obj.start_progress(complete_state=10)
        obj.move_progress(count=1)
        obj.complete_progress()

        assert obj.completed is True
        assert obj.is_queued is False
        assert len(session.execute.call_args_list) == 6

        set_queued_stmt = session.execute.call_args_list[1].args[0]
        clear_queued_stmt = session.execute.call_args_list[2].args[0]
        for stmt in (set_queued_stmt, clear_queued_stmt):
            assert "update_date" in stmt.compile().params


class TestRotateRunToken:
    def test_rotate_plain_writes_token_only(self, mocker):
        session = _mock_session(mocker, rowcount=1)

        token = IndexInfo.rotate_run_token("idx-1")

        params = session.execute.call_args[0][0].compile().params
        assert params["run_token"] == token
        assert "update_date" not in params
        assert "fetch_started_at" not in params
        assert "is_fetching" not in params

    def test_rotate_set_fetch_start_columns(self, mocker):
        session = _mock_session(mocker, rowcount=1)

        IndexInfo.rotate_run_token("idx-1", set_fetch_start=True)

        params = session.execute.call_args[0][0].compile().params
        assert "run_token" in params
        assert "fetch_started_at" in params
        assert params["is_fetching"] is True
        assert params["is_queued"] is False
        assert params["error"] is False
        assert params["text"] == ""

    def test_rotate_error_text_columns(self, mocker):
        session = _mock_session(mocker, rowcount=1)

        IndexInfo.rotate_run_token("idx-1", error_text="boom")

        params = session.execute.call_args[0][0].compile().params
        assert "run_token" in params
        assert "fetch_started_at" not in params
        assert params["error"] is True
        assert params["text"] == "boom"
        assert params["is_fetching"] is False
        assert params["is_queued"] is False


def test_start_fetching_sets_fetch_started_at(mocker, index_info):
    _mock_session(mocker, rowcount=1)
    before = datetime.now()

    index_info.start_fetching()

    assert index_info.fetch_started_at is not None
    assert index_info.fetch_started_at >= before


def test_start_fetching_persists_fetch_started_at(mocker, index_info):
    session = _mock_session(mocker, rowcount=1)

    index_info.start_fetching()

    params = session.execute.call_args[0][0].compile().params
    assert params["fetch_started_at"] is not None
    assert params["fetch_started_at"] == index_info.fetch_started_at


def test_update_merge_never_writes_run_token_or_fetch_started_at(index_info):
    """A full-object update() leaves run_token/fetch_started_at out of the merge's UPDATE, so a
    rotation committed by another session after the row was read is never overwritten."""
    from sqlalchemy import inspect as sa_inspect

    persisted_start = datetime(2026, 1, 1, 12, 0)
    existing = MagicMock(run_token="rotated-token", fetch_started_at=persisted_start)
    merged = _bare_index_info()
    object.__setattr__(merged, "run_token", "stale-token")
    object.__setattr__(merged, "fetch_started_at", None)
    index_info.run_token = "stale-token"
    session = MagicMock()
    session.get.return_value = existing
    session.merge.return_value = merged

    with patch('codemie.rest_api.models.base.get_session') as mock_get_session:
        mock_get_session.return_value.__enter__.return_value = session
        index_info.update(validate=False)

    state = sa_inspect(merged)
    assert not state.attrs.run_token.history.has_changes()
    assert not state.attrs.fetch_started_at.history.has_changes()
    assert merged.run_token == "rotated-token"
    assert merged.fetch_started_at == persisted_start
    assert index_info.run_token == "rotated-token"
    session.commit.assert_called_once()


class TestOAuthTokenClearedOnExpiry:
    """Expiring or superseding a run with an error clears the stored OAuth token in the same UPDATE."""

    @staticmethod
    def _set_clause(session) -> str:
        sql = " ".join(str(session.execute.call_args[0][0].compile(dialect=postgresql.dialect())).split())
        return sql.split(" SET ", 1)[1].split(" WHERE ", 1)[0]

    def test_try_expire_fetch_clears_oauth_token(self, mocker):
        session = _mock_session(mocker, rowcount=1)

        IndexInfo.try_expire_fetch("idx-1", 1800, "msg")

        set_clause = self._set_clause(session)
        assert "sharepoint=" in set_clause
        assert "jsonb_build_object(" in set_clause
        params = set(session.execute.call_args[0][0].compile().params.values())
        assert {"access_token", "expires_at"} <= params

    def test_rotate_error_text_clears_oauth_token(self, mocker):
        session = _mock_session(mocker, rowcount=1)

        IndexInfo.rotate_run_token("idx-1", error_text="boom")

        assert "sharepoint=" in self._set_clause(session)

    @pytest.mark.parametrize("kwargs", [{}, {"set_fetch_start": True}])
    def test_rotate_without_error_keeps_oauth_token(self, mocker, kwargs):
        session = _mock_session(mocker, rowcount=1)

        IndexInfo.rotate_run_token("idx-1", **kwargs)

        assert "sharepoint=" not in self._set_clause(session)


def test_guarded_columns_not_in_model_dump_or_schema(index_info):
    dump = index_info.model_dump()
    assert "run_token" not in dump
    assert "fetch_started_at" not in dump

    serialization_schema = IndexInfo.model_json_schema(mode="serialization")
    assert "run_token" not in serialization_schema.get("properties", {})
    assert "fetch_started_at" not in serialization_schema.get("properties", {})

    # exclude=True only drops a field from serialization; validation (input) still accepts it.
    validation_schema = IndexInfo.model_json_schema(mode="validation")
    assert "run_token" in validation_schema.get("properties", {})
    assert "fetch_started_at" in validation_schema.get("properties", {})


class TestSharePointFetchExpiry:
    def test_expires_sharepoint_fetching_over_limit_and_null_fetch_start(self, mocker):
        session = _mock_session(mocker, rowcount=1)
        session.exec.return_value.all.return_value = []

        IndexInfo.get_expired_sharepoint_fetching(1800, 5)

        sql = str(session.exec.call_args[0][0].compile(dialect=postgresql.dialect()))
        assert "index_info.is_fetching" in sql
        assert "index_info.fetch_started_at IS NULL" in sql
        assert "index_info.fetch_started_at <" in sql
        assert "LIMIT" in sql

        assert IndexInfo.try_expire_fetch("idx-1", 1800, "msg") is True
        params = session.execute.call_args[0][0].compile().params
        assert params["error"] is True
        assert params["text"] == "msg"
        assert params["is_fetching"] is False
        assert params["is_queued"] is False
        assert params["run_token"]

    def test_try_expire_fetch_sql_filters_sharepoint_type(self, mocker):
        session = _mock_session(mocker, rowcount=1)

        IndexInfo.try_expire_fetch("idx-1", 1800, "msg")

        stmt = session.execute.call_args[0][0]
        sql = str(stmt.compile(dialect=postgresql.dialect()))
        assert "index_info.index_type =" in sql
        assert "index_info.is_fetching" in sql
        assert "index_info.fetch_started_at IS NULL OR index_info.fetch_started_at <" in sql
        assert "knowledge_base_sharepoint" in stmt.compile().params.values()

    def test_does_not_touch_non_sharepoint_fetching(self, mocker):
        session = _mock_session(mocker, rowcount=0)
        session.exec.return_value.all.return_value = []

        IndexInfo.get_expired_sharepoint_fetching(1800, 5)
        select_params = session.exec.call_args[0][0].compile().params
        assert "knowledge_base_sharepoint" in select_params.values()
        assert IndexInfo.try_expire_fetch("idx-git", 1800, "msg") is False

    def test_second_claim_returns_false(self, mocker):
        session = _mock_session(mocker, rowcount=1)
        assert IndexInfo.try_expire_fetch("idx-1", 1800, "msg") is True
        session.execute.return_value.rowcount = 0
        assert IndexInfo.try_expire_fetch("idx-1", 1800, "msg") is False


# EPMCDME-13219 review fixes


def _where_sql(session) -> str:
    sql = " ".join(str(session.execute.call_args[0][0].compile(dialect=postgresql.dialect())).split())
    return sql.split(" WHERE ", 1)[1]


class TestRotateErrorTextGuard:
    def test_error_rotation_only_matches_a_fetching_row(self, mocker):
        session = _mock_session(mocker, rowcount=1)

        token = IndexInfo.rotate_run_token("idx-1", error_text="boom")

        assert token is not None
        assert "is_fetching IS true" in _where_sql(session)

    def test_error_rotation_on_finished_row_changes_nothing_and_returns_none(self, mocker):
        _mock_session(mocker, rowcount=0)

        assert IndexInfo.rotate_run_token("idx-1", error_text="boom") is None

    @pytest.mark.parametrize("kwargs", [{}, {"set_fetch_start": True}])
    def test_other_rotations_stay_unconditional(self, mocker, kwargs):
        session = _mock_session(mocker, rowcount=1)

        IndexInfo.rotate_run_token("idx-1", **kwargs)

        assert "is_fetching" not in _where_sql(session)
        assert "run_token" not in _where_sql(session)


class TestRotateUnchangedRowGuard:
    def test_rotation_only_matches_the_token_that_was_read(self, mocker):
        session = _mock_session(mocker, rowcount=1)

        token = IndexInfo.rotate_run_token("idx-1", unchanged_row=MagicMock(run_token="tok-read"))

        assert "run_token IS NOT DISTINCT FROM" in _where_sql(session)
        params = session.execute.call_args[0][0].compile(dialect=postgresql.dialect()).params
        assert "tok-read" in params.values()
        assert token == params["run_token"]

    def test_rotation_matches_a_row_that_never_had_a_run(self, mocker):
        session = _mock_session(mocker, rowcount=1)

        IndexInfo.rotate_run_token("idx-1", unchanged_row=MagicMock(run_token=None))

        assert "run_token IS NOT DISTINCT FROM NULL" in _where_sql(session)

    def test_rotation_after_another_run_took_over_returns_none(self, mocker):
        _mock_session(mocker, rowcount=0)

        assert IndexInfo.rotate_run_token("idx-1", unchanged_row=MagicMock(run_token="tok-read")) is None

    def test_failed_precheck_does_not_touch_a_run_started_meanwhile(self, mocker):
        session = _mock_session(mocker, rowcount=0)

        token = IndexInfo.rotate_run_token("idx-1", error_text="bad", unchanged_row=MagicMock(run_token="tok-read"))

        assert token is None
        where = _where_sql(session)
        assert "is_fetching IS true" in where and "run_token IS NOT DISTINCT FROM" in where


class TestWatchdogSkipsQueuedSharePoint:
    _QUEUED_SHAREPOINT_GUARD = "index_info.index_type != %(index_type_1)s OR index_info.is_queued IS NOT true"

    def test_get_stale_in_progress_excludes_queued_sharepoint(self, mocker):
        session = _mock_session(mocker)

        IndexInfo.get_stale_in_progress(threshold_seconds=300)

        stmt = session.exec.call_args[0][0]
        compiled = stmt.compile(dialect=postgresql.dialect())
        assert self._QUEUED_SHAREPOINT_GUARD in " ".join(str(compiled).split())
        assert compiled.params["index_type_1"] == "knowledge_base_sharepoint"

    def test_try_claim_for_resume_excludes_queued_sharepoint(self, mocker):
        session = _mock_session(mocker, rowcount=0)

        assert IndexInfo.try_claim_for_resume("idx-1", 300) is False

        compiled = session.execute.call_args[0][0].compile(dialect=postgresql.dialect())
        assert self._QUEUED_SHAREPOINT_GUARD in " ".join(str(compiled).split())
        assert compiled.params["index_type_1"] == "knowledge_base_sharepoint"


class TestBoundTokenGuard:
    """The guarded WHERE uses the token bound to the job, not the row's persisted run_token."""

    @pytest.mark.parametrize("write", ["set_error", "complete_progress"])
    def test_guard_uses_bound_job_token(self, mocker, index_info, write):
        index_info.run_token = "persisted"
        index_info.bind_job_token("job")
        session = _mock_session(mocker, rowcount=1)

        getattr(index_info, write)(*(["boom"] if write == "set_error" else []))

        compiled = session.execute.call_args[0][0].compile(dialect=postgresql.dialect())
        sql = str(compiled)
        assert "run_token IS NOT DISTINCT FROM %(run_token_1)s" in sql
        assert compiled.params["run_token_1"] == "job"
        assert "persisted" not in compiled.params.values()


class TestPreservingRunState:
    """A plain save merges config but leaves the run state and the stored OAuth token alone."""

    @staticmethod
    def _merge(index_info, existing, merged):
        session = MagicMock()
        session.get.return_value = existing
        session.merge.return_value = merged
        with patch('codemie.rest_api.models.base.get_session') as mock_get_session:
            mock_get_session.return_value.__enter__.return_value = session
            index_info.update(validate=False)
        return session

    @staticmethod
    def _rows():
        from codemie.rest_api.models.index import SharePointIndexInfo

        site = "https://t.sharepoint.com/sites/a"
        existing = MagicMock(
            run_token="rotated",
            fetch_started_at=None,
            is_fetching=False,
            is_queued=False,
            error=True,
            text="expired",
            sharepoint=SharePointIndexInfo(site_url=site, access_token="", expires_at=0),
        )
        merged = _bare_index_info()
        for name, value in {"is_fetching": True, "error": False, "text": "", "is_queued": False}.items():
            object.__setattr__(merged, name, value)
        return existing, merged, SharePointIndexInfo(site_url=site + "-new", access_token="old-enc", expires_at=99)

    def test_state_columns_and_oauth_token_kept_from_the_row(self, index_info):
        from sqlalchemy import inspect as sa_inspect

        existing, merged, stale_config = self._rows()
        index_info.is_fetching, index_info.error, index_info.text = True, False, ""
        index_info.sharepoint = stale_config

        with index_info.preserving_run_state():
            session = self._merge(index_info, existing, merged)

        state = sa_inspect(merged)
        for name in ("is_fetching", "error", "text", "is_queued"):
            assert not getattr(state.attrs, name).history.has_changes(), name
        written = session.merge.call_args[0][0].sharepoint
        assert written.site_url.endswith("-new")
        assert (written.access_token, written.expires_at) == ("", 0)
        assert (index_info.is_fetching, index_info.error, index_info.text) == (False, True, "expired")

    def test_plain_save_locks_the_row_so_a_cleared_token_cannot_come_back(self, index_info):
        existing, merged, stale_config = self._rows()
        index_info.sharepoint = stale_config

        with index_info.preserving_run_state():
            session = self._merge(index_info, existing, merged)

        assert session.get.call_args.kwargs["with_for_update"] == {"key_share": True}

    def test_other_updates_do_not_lock_the_row(self, index_info):
        existing, merged, stale_config = self._rows()
        index_info.sharepoint = stale_config

        session = self._merge(index_info, existing, merged)

        assert not session.get.call_args.kwargs.get("with_for_update")

    def test_full_update_unchanged_outside_the_context(self, index_info):
        existing, merged, stale_config = self._rows()
        index_info.sharepoint = stale_config

        with index_info.preserving_run_state():
            pass
        session = self._merge(index_info, existing, merged)

        assert session.merge.call_args[0][0].sharepoint.access_token == "old-enc"
        assert index_info.error is True  # fixture value, not the row's
