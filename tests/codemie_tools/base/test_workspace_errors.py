# Copyright 2026 EPAM Systems, Inc. ("EPAM")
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

from unittest.mock import MagicMock

from codemie_tools.base.workspace_errors import WorkspaceContext, WorkspaceError, workspace_error
from codemie_tools.sharepoint.workspace_errors import SharePointWorkspaceError
from codemie_tools.sharepoint.workspace_errors import workspace_error as sharepoint_workspace_error


def test_jira_vendor_message_names_jira_not_sharepoint():
    logger = MagicMock()

    result = workspace_error("save", PermissionError("private"), WorkspaceContext("Jira", logger))

    assert isinstance(result, WorkspaceError)
    assert str(result).startswith("Jira workspace save failed: storage permission was denied. Reference: ")
    assert "SharePoint" not in str(result)
    assert logger.error.call_args.args[0].startswith("Jira workspace failure")
    assert "private" not in str(logger.error.call_args)


def test_sharepoint_binding_message_is_unchanged():
    result = sharepoint_workspace_error("save", PermissionError("private"))

    assert isinstance(result, SharePointWorkspaceError)
    assert isinstance(result, WorkspaceError)
    assert str(result).startswith("Workspace save failed: storage permission was denied. Reference: ")


def test_already_classified_error_is_returned_as_is():
    original = WorkspaceError("Workspace save failed: x. Reference: 1.")

    assert workspace_error("save", original, WorkspaceContext("Jira")) is original
