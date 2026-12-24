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
from unittest.mock import MagicMock, patch

import pytest
from fastapi import status
from sqlalchemy.exc import IntegrityError

from codemie.core.exceptions import ExtendedHTTPException
from codemie.repository.category_usage import CategoryUsage
from codemie.rest_api.models.category import Category
from codemie.service.assistant.category_service import DatabaseCategoryService


@pytest.fixture
def category_service():
    return DatabaseCategoryService()


@pytest.fixture
def mock_session():
    """Mock SQLModel Session for database operations."""
    session = MagicMock()
    return session


@pytest.fixture
def mock_category_engine():
    """Mock Category.get_engine() to return a mock engine."""
    with patch('codemie.rest_api.models.category.Category.get_engine') as mock_engine:
        yield mock_engine


@pytest.fixture
def sample_categories():
    """Sample category data for testing."""
    return [
        Category(id="engineering", name="Engineering", description="Engineering category"),
        Category(id="data-analytics", name="Data Analytics", description="Data analytics category"),
        Category(id="business-analysis", name="Business Analysis", description="Business analysis category"),
    ]


class TestGetCategories:
    """Tests for get_categories method."""

    @patch('codemie.service.assistant.category_service.Session')
    def test_get_categories_returns_all(self, mock_session_cls, category_service, sample_categories):
        """Test that get_categories returns all categories sorted by name."""
        mock_session = MagicMock()
        mock_session_cls.return_value.__enter__.return_value = mock_session
        mock_session.exec.return_value.all.return_value = sample_categories

        result = category_service.get_categories()

        assert len(result) == 3
        assert all(isinstance(cat, Category) for cat in result)

    @patch('codemie.service.assistant.category_service.Session')
    def test_get_categories_empty(self, mock_session_cls, category_service):
        """Test that get_categories handles empty database."""
        mock_session = MagicMock()
        mock_session_cls.return_value.__enter__.return_value = mock_session
        mock_session.exec.return_value.all.return_value = []

        result = category_service.get_categories()

        assert result == []


class TestRequireValidCategoryIds:
    """Tests for require_valid_category_ids: the normalised list or a 422."""

    @patch.object(DatabaseCategoryService, '_get_categories_by_ids')
    def test_returns_each_id_once_in_sent_order(self, mock_get_cats, category_service):
        mock_get_cats.return_value = [Category(id="a", name="A"), Category(id="b", name="B")]

        assert category_service.require_valid_category_ids(["b", "a", "b"]) == ["b", "a"]

    @patch.object(DatabaseCategoryService, '_get_categories_by_ids')
    def test_unknown_ids_raise_422_naming_them_in_sent_order(self, mock_get_cats, category_service):
        mock_get_cats.return_value = [Category(id="a", name="A")]

        with pytest.raises(ExtendedHTTPException) as exc:
            category_service.require_valid_category_ids(["a", "x", "y"])

        assert exc.value.code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert exc.value.message == "Invalid category IDs: ['x', 'y']"
        assert exc.value.help == "Get the valid ids from GET /v1/skills/categories"

    @patch.object(DatabaseCategoryService, '_get_categories_by_ids')
    def test_empty_list_returns_empty_without_a_query(self, mock_get_cats, category_service):
        assert category_service.require_valid_category_ids([]) == []
        mock_get_cats.assert_not_called()


class TestValidateCategoryIds:
    """Tests for validate_category_ids method."""

    @patch.object(DatabaseCategoryService, '_get_categories_by_ids')
    def test_validate_all_valid_ids(self, mock_get_cats, category_service, sample_categories):
        """Test validation with all valid category IDs."""
        mock_get_cats.return_value = sample_categories
        category_ids = ["engineering", "data-analytics", "business-analysis"]

        result = category_service.validate_category_ids(category_ids)

        assert result == category_ids

    @patch.object(DatabaseCategoryService, '_get_categories_by_ids')
    def test_validate_with_invalid_ids(self, mock_get_cats, category_service):
        """Test validation raises ValueError for invalid IDs."""
        mock_get_cats.return_value = [Category(id="engineering", name="Engineering", description="Test")]
        category_ids = ["engineering", "invalid-id"]

        with pytest.raises(ValueError) as exc:
            category_service.validate_category_ids(category_ids)

        assert "Invalid category IDs" in str(exc.value)
        assert "invalid-id" in str(exc.value)

    def test_validate_empty_list(self, category_service):
        """Test validation with empty list returns empty list."""
        result = category_service.validate_category_ids([])
        assert result == []


class TestFilterValidCategoryIds:
    """Tests for filter_valid_category_ids method."""

    @patch.object(DatabaseCategoryService, '_get_categories_by_ids')
    def test_filter_all_valid(self, mock_get_cats, category_service, sample_categories):
        """Test filtering with all valid IDs returns all."""
        mock_get_cats.return_value = sample_categories
        category_ids = ["engineering", "data-analytics", "business-analysis"]

        result = category_service.filter_valid_category_ids(category_ids)

        assert result == category_ids

    @patch.object(DatabaseCategoryService, '_get_categories_by_ids')
    def test_filter_with_invalid_ids(self, mock_get_cats, category_service):
        """Test filtering removes invalid IDs."""
        mock_get_cats.return_value = [Category(id="engineering", name="Engineering", description="Test")]
        category_ids = ["engineering", "invalid-id", "another-invalid"]

        result = category_service.filter_valid_category_ids(category_ids)

        assert result == ["engineering"]

    @patch.object(DatabaseCategoryService, '_get_categories_by_ids')
    def test_filter_preserves_order(self, mock_get_cats, category_service):
        """Test that filtering preserves original order."""
        mock_get_cats.return_value = [
            Category(id="data-analytics", name="Data Analytics", description="Test"),
            Category(id="engineering", name="Engineering", description="Test"),
        ]
        category_ids = ["data-analytics", "invalid", "engineering"]

        result = category_service.filter_valid_category_ids(category_ids)

        assert result == ["data-analytics", "engineering"]

    def test_filter_empty_list(self, category_service):
        """Test filtering empty list returns empty list."""
        result = category_service.filter_valid_category_ids([])
        assert result == []

    @patch.object(DatabaseCategoryService, '_get_categories_by_ids')
    def test_filter_handles_exceptions(self, mock_get_cats, category_service):
        """Test that exceptions are caught and empty list returned."""
        mock_get_cats.side_effect = Exception("Database error")

        result = category_service.filter_valid_category_ids(["engineering"])

        assert result == []


class TestEnrichCategories:
    """Tests for enrich_categories method."""

    @patch.object(DatabaseCategoryService, '_get_categories_by_ids')
    def test_enrich_categories_success(self, mock_get_cats, category_service, sample_categories):
        """Test enriching category IDs with full objects."""
        mock_get_cats.return_value = sample_categories
        category_ids = ["engineering", "data-analytics", "business-analysis"]

        result = category_service.enrich_categories(category_ids)

        assert len(result) == 3
        assert all(isinstance(cat, Category) for cat in result)

    @patch.object(DatabaseCategoryService, '_get_categories_by_ids')
    def test_enrich_preserves_order(self, mock_get_cats, category_service):
        """Test that enrichment preserves input order."""
        categories = [
            Category(id="data-analytics", name="Data Analytics", description="Test"),
            Category(id="engineering", name="Engineering", description="Test"),
        ]
        mock_get_cats.return_value = categories
        category_ids = ["data-analytics", "engineering"]

        result = category_service.enrich_categories(category_ids)

        assert [cat.id for cat in result] == category_ids

    @patch.object(DatabaseCategoryService, '_get_categories_by_ids')
    def test_enrich_skips_missing(self, mock_get_cats, category_service):
        """Test that missing categories are skipped gracefully."""
        mock_get_cats.return_value = [Category(id="engineering", name="Engineering", description="Test")]
        category_ids = ["engineering", "nonexistent"]

        result = category_service.enrich_categories(category_ids)

        assert len(result) == 1
        assert result[0].id == "engineering"

    def test_enrich_empty_list(self, category_service):
        """Test enriching empty list returns empty list."""
        result = category_service.enrich_categories([])
        assert result == []

    @patch.object(DatabaseCategoryService, '_get_categories_by_ids')
    def test_enrich_handles_exceptions(self, mock_get_cats, category_service):
        """Test that exceptions are caught and empty list returned."""
        mock_get_cats.side_effect = Exception("Database error")

        result = category_service.enrich_categories(["engineering"])

        assert result == []


class TestCreateCategory:
    """Tests for create_category method."""

    @patch('codemie.rest_api.models.base.get_session')
    @patch('codemie.rest_api.models.category.Category.get_engine')
    def test_create_category_success(self, mock_get_engine, mock_get_session, category_service):
        """Test successful category creation."""
        # Mock the database session to avoid actual database operations
        mock_session = MagicMock()
        mock_get_session.return_value.__enter__.return_value = mock_session
        mock_get_session.return_value.__exit__.return_value = None
        mock_get_engine.return_value = MagicMock()

        result = category_service.create_category("Engineering", "Test description")

        assert result.name == "Engineering"
        assert result.description == "Test description"
        assert result.id is not None  # ID should be set by save()
        assert isinstance(result.id, str)  # ID should be a string
        # Verify it's a valid UUID format
        try:
            uuid.UUID(result.id)
        except ValueError:
            pytest.fail(f"Expected ID to be a valid UUID, got: {result.id}")
        # Verify session operations were called
        mock_session.add.assert_called_once()
        mock_session.commit.assert_called_once()

    @patch('codemie.rest_api.models.category.Category.save')
    def test_create_category_duplicate_name(self, mock_save, category_service):
        """Test that duplicate name raises 409 Conflict."""
        from psycopg2.errors import UniqueViolation

        # Create a proper psycopg2 UniqueViolation error as orig
        # This mimics what psycopg2 would actually raise
        orig_error = UniqueViolation('duplicate key value violates unique constraint "categories_name_key"')

        # Wrap it in SQLAlchemy's IntegrityError
        integrity_error = IntegrityError(
            statement="INSERT INTO categories (name, description) VALUES (%(name)s, %(description)s)",
            params={'name': 'Engineering', 'description': 'Test description'},
            orig=orig_error,
        )
        mock_save.side_effect = integrity_error

        with pytest.raises(ExtendedHTTPException) as exc:
            category_service.create_category("Engineering", "Test description")

        assert exc.value.code == status.HTTP_409_CONFLICT
        assert "already exists" in exc.value.message


class TestUpdateCategory:
    """Tests for update_category method."""

    @patch('codemie.rest_api.models.category.Category.find_by_id')
    @patch('codemie.rest_api.models.category.Category.update')
    def test_update_category_success(self, mock_update, mock_find, category_service):
        """Test successful category update."""
        existing_category = Category(id="engineering", name="Engineering", description="Old description")
        mock_find.return_value = existing_category

        result = category_service.update_category("engineering", "Engineering Updated", "New description")

        # Verify the category fields were updated
        assert result.name == "Engineering Updated"
        assert result.description == "New description"
        # Verify the same object was returned
        assert result is existing_category
        # Verify update() was called to persist changes
        mock_update.assert_called_once()

    @patch('codemie.rest_api.models.category.Category.find_by_id')
    def test_update_category_not_found(self, mock_find, category_service):
        """Test updating non-existent category raises 404."""
        mock_find.return_value = None

        with pytest.raises(ExtendedHTTPException) as exc:
            category_service.update_category("nonexistent", "Name", "Description")

        assert exc.value.code == status.HTTP_404_NOT_FOUND


USAGE_PATH = 'codemie.service.assistant.category_service.count_category_usage'


def _names(*values):
    r = MagicMock()
    r.all.return_value = list(values)
    return r


def _category_result():
    r = MagicMock()
    r.first.return_value = Category(id="engineering", name="Engineering", description="Test")
    return r


class TestDeleteCategory:
    """Tests for delete_category method."""

    @patch(USAGE_PATH)
    @patch('codemie.service.assistant.category_service.Session')
    def test_delete_category_success(self, mock_session_cls, mock_usage, category_service):
        """Test successful category deletion when nothing is assigned."""
        mock_session = MagicMock()
        mock_session_cls.return_value.__enter__.return_value = mock_session
        category_result = _category_result()
        mock_session.exec.side_effect = [category_result]
        mock_usage.return_value = {"engineering": CategoryUsage()}

        category_service.delete_category("engineering")

        mock_session.delete.assert_called_once_with(category_result.first.return_value)
        mock_session.commit.assert_called_once()

    @patch('codemie.service.assistant.category_service.Session')
    def test_delete_category_not_found(self, mock_session_cls, category_service):
        """Test deleting non-existent category raises 404."""
        mock_session = MagicMock()
        mock_session_cls.return_value.__enter__.return_value = mock_session
        mock_category_result = MagicMock()
        mock_category_result.first.return_value = None
        mock_session.exec.return_value = mock_category_result

        with pytest.raises(ExtendedHTTPException) as exc:
            category_service.delete_category("nonexistent")

        assert exc.value.code == status.HTTP_404_NOT_FOUND

    @patch(USAGE_PATH)
    @patch('codemie.service.assistant.category_service.Session')
    def test_delete_category_with_assistants(self, mock_session_cls, mock_usage, category_service):
        """Test deleting category with assigned assistants raises 409."""
        mock_session = MagicMock()
        mock_session_cls.return_value.__enter__.return_value = mock_session
        mock_session.exec.side_effect = [_category_result(), _names("A1", "A2")]
        mock_usage.return_value = {"engineering": CategoryUsage(marketplace_assistants=3, project_assistants=2)}

        with pytest.raises(ExtendedHTTPException) as exc:
            category_service.delete_category("engineering")

        assert exc.value.code == status.HTTP_409_CONFLICT
        assert "5 assigned assistants (A1, A2)" in exc.value.details
        assert "workflows" not in exc.value.details
        mock_session.delete.assert_not_called()

    @patch(USAGE_PATH)
    @patch('codemie.service.assistant.category_service.Session')
    def test_delete_category_used_only_by_workflow(self, mock_session_cls, mock_usage, category_service):
        """A category used only by workflows is rejected, with count and names."""
        mock_session = MagicMock()
        mock_session_cls.return_value.__enter__.return_value = mock_session
        mock_session.exec.side_effect = [_category_result(), _names(*[f"WF{i}" for i in range(10)])]
        mock_usage.return_value = {"engineering": CategoryUsage(marketplace_workflows=7, project_workflows=5)}

        with pytest.raises(ExtendedHTTPException) as exc:
            category_service.delete_category("engineering")

        assert exc.value.code == status.HTTP_409_CONFLICT
        assert "12 assigned workflows (WF0, WF1" in exc.value.details
        assert "WF9)" in exc.value.details
        assert "assistants" not in exc.value.details
        assert "hosted applications" not in exc.value.details
        # the names query is capped at 10 per type
        assert "LIMIT" in str(mock_session.exec.call_args_list[1].args[0]).upper()
        mock_session.delete.assert_not_called()

    @patch(USAGE_PATH)
    @patch('codemie.service.assistant.category_service.Session')
    def test_delete_category_used_only_by_hosted_app(self, mock_session_cls, mock_usage, category_service):
        """A category used only by a live hosted application is rejected, with count and name."""
        mock_session = MagicMock()
        mock_session_cls.return_value.__enter__.return_value = mock_session
        mock_session.exec.side_effect = [_category_result(), _names("My App")]
        mock_usage.return_value = {"engineering": CategoryUsage(project_hosted_apps=1)}

        with pytest.raises(ExtendedHTTPException) as exc:
            category_service.delete_category("engineering")

        assert exc.value.code == status.HTTP_409_CONFLICT
        assert "1 assigned hosted applications (My App)" in exc.value.details
        assert "assistants" not in exc.value.details
        assert "workflows" not in exc.value.details
        # the names query excludes soft-deleted apps
        names_stmt = str(mock_session.exec.call_args_list[1].args[0]).upper()
        assert "DELETED_AT IS NULL" in names_stmt
        mock_session.delete.assert_not_called()

    @patch(USAGE_PATH)
    @patch('codemie.service.assistant.category_service.Session')
    def test_delete_category_used_only_by_private_skill(self, mock_session_cls, mock_usage, category_service):
        """A category used only by a private skill is rejected, with count and the skill name."""
        mock_session = MagicMock()
        mock_session_cls.return_value.__enter__.return_value = mock_session
        mock_session.exec.side_effect = [_category_result(), _names("My Skill")]
        mock_usage.return_value = {"engineering": CategoryUsage(project_skills=1)}

        with pytest.raises(ExtendedHTTPException) as exc:
            category_service.delete_category("engineering")

        assert exc.value.code == status.HTTP_409_CONFLICT
        assert exc.value.message == "Cannot delete category"
        assert "1 assigned skills (My Skill)" in exc.value.details
        assert "assistants" not in exc.value.details
        assert "workflows" not in exc.value.details
        assert "hosted applications" not in exc.value.details
        mock_session.delete.assert_not_called()

    @patch(USAGE_PATH)
    @patch('codemie.service.assistant.category_service.Session')
    def test_delete_category_lists_at_most_ten_skill_names(self, mock_session_cls, mock_usage, category_service):
        """Eleven skills are counted, ten names are listed."""
        mock_session = MagicMock()
        mock_session_cls.return_value.__enter__.return_value = mock_session
        mock_session.exec.side_effect = [_category_result(), _names(*[f"S{i}" for i in range(10)])]
        mock_usage.return_value = {"engineering": CategoryUsage(marketplace_skills=6, project_skills=5)}

        with pytest.raises(ExtendedHTTPException) as exc:
            category_service.delete_category("engineering")

        assert "11 assigned skills (S0, S1" in exc.value.details
        assert "S9)" in exc.value.details
        assert "S10" not in exc.value.details
        assert "LIMIT" in str(mock_session.exec.call_args_list[1].args[0]).upper()

    @patch(USAGE_PATH)
    @patch('codemie.service.assistant.category_service.Session')
    def test_delete_category_names_every_kind_in_use(self, mock_session_cls, mock_usage, category_service):
        mock_session = MagicMock()
        mock_session_cls.return_value.__enter__.return_value = mock_session
        mock_session.exec.side_effect = [_category_result(), _names("Bot"), _names("Skill")]
        mock_usage.return_value = {"engineering": CategoryUsage(project_assistants=2, marketplace_skills=1)}

        with pytest.raises(ExtendedHTTPException) as exc:
            category_service.delete_category("engineering")

        assert "2 assigned assistants (Bot) and 1 assigned skills (Skill)" in exc.value.details

    @pytest.mark.parametrize(
        "usage",
        [
            CategoryUsage(),  # none, or only a soft-deleted hosted app (not counted by the helper)
            CategoryUsage(project_workflows=1),
            CategoryUsage(marketplace_hosted_apps=1),
            CategoryUsage(project_skills=1),
        ],
    )
    @patch(USAGE_PATH)
    @patch('codemie.service.assistant.category_service.Session')
    def test_stats_total_agrees_with_delete_guard(self, mock_session_cls, mock_usage, usage, category_service):
        """Stats total is 0 exactly when delete succeeds; a refused delete implies total > 0."""
        mock_session = MagicMock()
        mock_session_cls.return_value.__enter__.return_value = mock_session
        mock_session.exec.side_effect = [_category_result(), _names("X")]
        mock_usage.return_value = {"engineering": usage}

        total = category_service.get_category_stats("engineering")["total_usage_count"]
        try:
            category_service.delete_category("engineering")
            deleted = True
        except ExtendedHTTPException as e:
            assert e.code == status.HTTP_409_CONFLICT
            deleted = False

        assert (total == 0) == deleted


class TestGetCategoryStats:
    """Tests for get_category_stats method."""

    @patch(USAGE_PATH)
    @patch('codemie.service.assistant.category_service.Session')
    def test_get_category_stats(self, mock_session_cls, mock_usage, category_service):
        """Stats return all eight counts plus the total."""
        mock_usage.return_value = {"engineering": CategoryUsage(10, 5, 3, 2, 1, 4, 6, 7)}

        result = category_service.get_category_stats("engineering")

        assert result == {
            "marketplace_assistants_count": 10,
            "project_assistants_count": 5,
            "marketplace_workflow_count": 3,
            "project_workflow_count": 2,
            "marketplace_hosted_app_count": 1,
            "project_hosted_app_count": 4,
            "marketplace_skill_count": 6,
            "project_skill_count": 7,
            "total_usage_count": 38,
        }

    @patch(USAGE_PATH)
    @patch('codemie.service.assistant.category_service.Session')
    def test_get_category_stats_unused(self, mock_session_cls, mock_usage, category_service):
        """Statistics for an unused category are all zero."""
        mock_usage.return_value = {"engineering": CategoryUsage()}

        result = category_service.get_category_stats("engineering")

        assert result["total_usage_count"] == 0
        assert result["marketplace_assistants_count"] == 0
