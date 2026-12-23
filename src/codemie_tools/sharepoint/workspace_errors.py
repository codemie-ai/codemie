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

import logging

from codemie_tools.base.workspace_errors import WorkspaceContext, WorkspaceError, workspace_error as _workspace_error

logger = logging.getLogger(__name__)


class SharePointWorkspaceError(WorkspaceError):
    """A classified SharePoint workspace failure with a safe user-facing message."""


def workspace_error(stage: str, error: Exception, *, reason: str | None = None) -> SharePointWorkspaceError:
    # Built per call: tests replace this module's ``logger``.
    context = WorkspaceContext(
        vendor="SharePoint", logger=logger, subject="Workspace", error_class=SharePointWorkspaceError
    )
    return _workspace_error(stage, error, context, reason=reason)  # type: ignore[return-value]
