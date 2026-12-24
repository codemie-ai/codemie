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

"""Tests for CategoryRepository."""

from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

from codemie.repository.category_repository import CategoryRepository
from codemie.repository.category_usage import CategoryUsage
from codemie.rest_api.models.category import Category


@pytest.fixture
def mock_categories():
    """Mock category data."""
    return [
        Category(
            id="engineering",
            name="Engineering",
            description="Software engineering",
            date=datetime(2024, 1, 1, tzinfo=UTC),
            update_date=datetime(2024, 1, 1, tzinfo=UTC),
        ),
        Category(
            id="data-analytics",
            name="Data Analytics",
            description="Data analysis",
            date=datetime(2024, 1, 2, tzinfo=UTC),
            update_date=datetime(2024, 1, 2, tzinfo=UTC),
        ),
        Category(
            id="business-analysis",
            name="Business Analysis",
            description="Business analysis",
            date=datetime(2024, 1, 3, tzinfo=UTC),
            update_date=datetime(2024, 1, 3, tzinfo=UTC),
        ),
    ]


def _usage_for(*ids, **overrides):
    return {i: overrides.get(i, CategoryUsage()) for i in ids}


USAGE_PATH = "codemie.repository.category_repository.count_category_usage"


class TestCategoryRepositoryNameSort:
    """Tests for name-based sorting query logic."""

    @patch(USAGE_PATH)
    @patch("codemie.repository.category_repository.Session")
    def test_name_sort_pagination_applied(self, mock_session_cls, mock_usage, mock_categories):
        """Test that OFFSET and LIMIT are correctly applied in name sort."""
        mock_session = MagicMock()
        mock_session_cls.return_value.__enter__.return_value = mock_session
        mock_session.exec.return_value.one.return_value = 10
        mock_session.exec.return_value.all.return_value = [mock_categories[0]]
        mock_usage.return_value = _usage_for("engineering")

        CategoryRepository.query(page=2, per_page=5)

        query = mock_session.exec.call_args_list[1][0][0]
        sql_str = str(query.compile(compile_kwargs={"literal_binds": True})).lower()
        assert "limit" in sql_str
        assert "offset" in sql_str

    @patch(USAGE_PATH)
    @patch("codemie.repository.category_repository.Session")
    def test_name_sort_counts_only_page_ids_in_one_call(self, mock_session_cls, mock_usage, mock_categories):
        mock_session = MagicMock()
        mock_session_cls.return_value.__enter__.return_value = mock_session
        mock_session.exec.return_value.one.return_value = 3
        mock_session.exec.return_value.all.return_value = [mock_categories[0], mock_categories[1]]
        mock_usage.return_value = _usage_for("engineering", "data-analytics")

        CategoryRepository.query(page=0, per_page=2)

        mock_usage.assert_called_once_with(mock_session, ["engineering", "data-analytics"])

    @patch(USAGE_PATH)
    @patch("codemie.repository.category_repository.Session")
    def test_name_sort_combines_categories_with_all_counts(self, mock_session_cls, mock_usage, mock_categories):
        """A category used by assistant, workflow, hosted app and skill gets all eight counts and the total."""
        mock_session = MagicMock()
        mock_session_cls.return_value.__enter__.return_value = mock_session
        mock_session.exec.return_value.one.return_value = 3
        mock_session.exec.return_value.all.return_value = [mock_categories[0], mock_categories[1]]
        mock_usage.return_value = _usage_for(
            "engineering", "data-analytics", engineering=CategoryUsage(5, 3, 2, 1, 4, 6, 8, 9)
        )

        result = CategoryRepository.query(page=0, per_page=2)

        first, second = result["categories"]
        assert first["id"] == "engineering"
        assert first["marketplace_assistants_count"] == 5
        assert first["project_assistants_count"] == 3
        assert first["marketplace_workflow_count"] == 2
        assert first["project_workflow_count"] == 1
        assert first["marketplace_hosted_app_count"] == 4
        assert first["project_hosted_app_count"] == 6
        assert first["marketplace_skill_count"] == 8
        assert first["project_skill_count"] == 9
        assert first["total_usage_count"] == 38
        assert second["id"] == "data-analytics"
        assert second["total_usage_count"] == 0
        assert second["marketplace_assistants_count"] == 0


class TestCategoryRepositoryPaginationLogic:
    """Tests for pagination calculation and metadata."""

    @pytest.mark.parametrize(
        "total,per_page,expected_pages",
        [
            (0, 10, 0),  # No items
            (5, 10, 1),  # Less than one page
            (10, 10, 1),  # Exactly one page
            (11, 10, 2),  # Just over one page
            (100, 10, 10),  # Exact multiple
            (105, 10, 11),  # Not exact multiple
            (5, 0, 1),  # Division by zero edge case
        ],
    )
    @patch("codemie.repository.category_repository.Session")
    def test_pages_calculation(self, mock_session_cls, total, per_page, expected_pages):
        """Test that pages are calculated correctly for different scenarios."""
        mock_session = MagicMock()
        mock_session_cls.return_value.__enter__.return_value = mock_session

        # Setup mocks
        mock_session.exec.return_value.one.return_value = total
        mock_session.exec.return_value.all.return_value = []

        # Execute
        result = CategoryRepository.query(page=0, per_page=per_page)

        # Verify pages calculation
        assert result["pages"] == expected_pages
        assert result["total"] == total
        assert result["per_page"] == per_page

    @pytest.mark.parametrize("page", [0, 1, 5, 100])
    @patch("codemie.repository.category_repository.Session")
    def test_page_number_preserved_in_result(self, mock_session_cls, page):
        """Test that requested page number is preserved in result metadata."""
        mock_session = MagicMock()
        mock_session_cls.return_value.__enter__.return_value = mock_session

        # Setup mocks
        mock_session.exec.return_value.one.return_value = 10
        mock_session.exec.return_value.all.return_value = []

        # Execute
        result = CategoryRepository.query(page=page, per_page=10)

        # Verify page is preserved
        assert result["page"] == page


class TestCategoryRepositoryDefaultBehavior:
    """Tests for default parameter behavior."""

    @patch(USAGE_PATH)
    @patch("codemie.repository.category_repository.Session")
    def test_default_order_by_is_name(self, mock_session_cls, mock_usage, mock_categories):
        """Test that when order_by is None, it defaults to NAME sorting."""
        mock_session = MagicMock()
        mock_session_cls.return_value.__enter__.return_value = mock_session

        # Setup mocks
        mock_session.exec.return_value.one.return_value = 1
        mock_session.exec.return_value.all.return_value = [mock_categories[0]]
        mock_usage.return_value = _usage_for("engineering")

        CategoryRepository.query(page=0, per_page=10)

        # total count + categories page; counts come from the shared helper
        assert mock_session.exec.call_count == 2
        mock_usage.assert_called_once()


class TestCategoryRepositoryEmptyResults:
    """Tests for empty result handling."""

    @patch("codemie.repository.category_repository.Session")
    def test_empty_database_returns_empty_list(self, mock_session_cls):
        """Test that empty database returns empty results correctly."""
        mock_session = MagicMock()
        mock_session_cls.return_value.__enter__.return_value = mock_session

        # Setup mocks for empty database
        mock_session.exec.return_value.one.return_value = 0
        mock_session.exec.return_value.all.return_value = []

        # Execute
        result = CategoryRepository.query(page=0, per_page=10)

        # Verify empty results
        assert result["categories"] == []
        assert result["total"] == 0
        assert result["pages"] == 0

    @patch("codemie.repository.category_repository.Session")
    def test_name_sort_empty_page_returns_empty_list(self, mock_session_cls):
        """Test that requesting page beyond available data returns empty list."""
        mock_session = MagicMock()
        mock_session_cls.return_value.__enter__.return_value = mock_session

        # Setup mocks
        mock_session.exec.return_value.one.return_value = 5  # 5 total items
        mock_session.exec.return_value.all.return_value = []  # But page 100 has no items

        # Execute
        result = CategoryRepository.query(page=100, per_page=10)

        # Verify empty results but correct metadata
        assert result["categories"] == []
        assert result["total"] == 5
        assert result["page"] == 100
