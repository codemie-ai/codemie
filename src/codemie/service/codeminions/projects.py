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

"""Per-project CodeMinions enablement (spec "Enablement"): a project without a row, or with ``enabled=false``, is off.

``is_project_enabled`` is the reader other services call; ``set_enabled`` is the admin write and refuses a project
that does not exist or is soft-deleted (404), so no row is created for a name nobody can use.
"""

from __future__ import annotations

from collections.abc import Callable

from codemie.clients.postgres import get_session
from codemie.core.exceptions import ExtendedHTTPException
from codemie.repository.application_repository import application_repository
from codemie.repository.codeminions_project_repository import CodeMinionsProjectRepository
from codemie.rest_api.models.codeminions import CodeMinionsProject


class CodeMinionsProjects:
    def __init__(
        self,
        repository: CodeMinionsProjectRepository | None = None,
        project_exists: Callable[[str], bool] | None = None,
    ) -> None:
        self._repository = repository or CodeMinionsProjectRepository()
        self._project_exists = project_exists or self._active_project_exists

    def _active_project_exists(self, name: str) -> bool:
        with get_session(self._repository.engine) as db:
            return application_repository.get_active_by_name(db, name) is not None

    def is_project_enabled(self, project: str) -> bool:
        row = self._repository.get(project)
        return row is not None and row.enabled

    def list_all(self) -> list[CodeMinionsProject]:
        return self._repository.list()

    def set_enabled(self, project: str, enabled: bool, updated_by: str) -> CodeMinionsProject:
        if not self._project_exists(project):
            raise ExtendedHTTPException(code=404, message="Project not found")
        return self._repository.upsert(project, enabled, updated_by)


_default = CodeMinionsProjects()


def is_project_enabled(project: str) -> bool:
    return _default.is_project_enabled(project)


def set_enabled(project: str, enabled: bool, updated_by: str) -> CodeMinionsProject:
    return _default.set_enabled(project, enabled, updated_by)
