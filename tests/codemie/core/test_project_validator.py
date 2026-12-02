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

"""Tests for project validation utilities."""

import pytest

from codemie.core.project_validator import (
    ProjectRequiredException,
    require_valid_project,
)


class TestRequireValidProject:
    """Test project validation logic."""

    def test_require_valid_project_with_valid_project(self):
        """Test validation succeeds with valid project."""
        result = require_valid_project("valid-project")
        assert result == "valid-project"

    def test_require_valid_project_rejects_none(self):
        """Test validation fails when project is None."""
        with pytest.raises(ProjectRequiredException) as exc_info:
            require_valid_project(None)
        assert "project is required" in str(exc_info.value).lower()

    def test_require_valid_project_rejects_empty_string(self):
        """Test validation fails when project is empty string."""
        with pytest.raises(ProjectRequiredException) as exc_info:
            require_valid_project("")
        assert "project is required" in str(exc_info.value).lower()

    def test_require_valid_project_rejects_whitespace_only(self):
        """Test validation fails when project is whitespace."""
        with pytest.raises(ProjectRequiredException) as exc_info:
            require_valid_project("   ")
        assert "project is required" in str(exc_info.value).lower()
