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

"""CR-005 regression: ToolsService.find_toolkit_for_tool must not silently resolve an
ambiguous tool name (one that exists in more than one available toolkit) to whichever
toolkit happens to be last in iteration order. `strict=True` is the opt-in used by
toolkit governance enforcement to fail closed on that collision instead of guessing;
`strict=False` (the default) is unchanged so every other existing caller keeps its
current last-match behavior.
"""

from unittest.mock import MagicMock, patch

import pytest

from codemie.rest_api.security.user import User
from codemie.service.tools.tool_service import AmbiguousToolNameError, ToolsService


def _toolkit(name, tool_names):
    return {"toolkit": name, "tools": [{"name": n} for n in tool_names]}


@pytest.fixture
def user() -> User:
    return MagicMock(spec=User)


@patch.object(ToolsService, "_get_available_toolkits")
def test_strict_raises_on_ambiguous_tool_name(mock_get_toolkits, user):
    mock_get_toolkits.return_value = [
        _toolkit("DataManagement", ["read_file"]),
        _toolkit("Git", ["read_file"]),
    ]

    with pytest.raises(AmbiguousToolNameError, match="read_file"):
        ToolsService.find_toolkit_for_tool(user, "read_file", strict=True)


@patch.object(ToolsService, "_get_available_toolkits")
def test_strict_resolves_unambiguous_tool_name(mock_get_toolkits, user):
    mock_get_toolkits.return_value = [
        _toolkit("DataManagement", ["other_tool"]),
        _toolkit("Git", ["git_read_file"]),
    ]

    result = ToolsService.find_toolkit_for_tool(user, "git_read_file", strict=True)

    assert result["toolkit"] == "Git"


@patch.object(ToolsService, "_get_available_toolkits")
def test_non_strict_default_keeps_last_match_for_backward_compatibility(mock_get_toolkits, user):
    """Every pre-existing caller (tool execution, workflow validation, ...) calls without
    `strict`, and must keep today's behavior unchanged: last match wins, no raise."""
    mock_get_toolkits.return_value = [
        _toolkit("DataManagement", ["read_file"]),
        _toolkit("Git", ["read_file"]),
    ]

    result = ToolsService.find_toolkit_for_tool(user, "read_file")

    assert result["toolkit"] == "Git"


@patch.object(ToolsService, "_get_available_toolkits")
def test_strict_still_raises_value_error_when_tool_not_found(mock_get_toolkits, user):
    mock_get_toolkits.return_value = [_toolkit("Git", ["git_read_file"])]

    with pytest.raises(ValueError):
        ToolsService.find_toolkit_for_tool(user, "no_such_tool", strict=True)
