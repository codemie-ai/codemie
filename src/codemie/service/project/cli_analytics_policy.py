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

"""Who may see and change the per-project ``cli_analytics_enabled`` setting.

Write is reserved for global admins/maintainers. Read adds Project Admins of that one project.
``is_applications_admin``, auditors and the ``platform_admin`` role label never grant either.

``view_scope`` is the single source of that read rule: the response mask (``can_view``) and the list
filter's SQL predicate both derive from it. Auditors never get a scope (``is_admin`` is not consulted).
"""

from __future__ import annotations

from dataclasses import dataclass

from codemie.core.exceptions import ExtendedHTTPException
from codemie.repository.application_repository import CliAnalyticsFilter
from codemie.rest_api.security.user import User

FIELD = "cli_analytics_enabled"


@dataclass(frozen=True)
class CliAnalyticsScope:
    """Projects whose CLI analytics setting a viewer may see."""

    global_view: bool
    project_names: frozenset[str]

    def allows(self, project_name: str) -> bool:
        return self.global_view or project_name in self.project_names

    def visible_value(self, project_name: str, value: bool) -> bool | None:
        """The value for a viewer allowed to see it, else None (the response key is then omitted)."""
        return value if self.allows(project_name) else None


def view_scope(user: User) -> CliAnalyticsScope:
    return CliAnalyticsScope(
        global_view=user.is_admin_or_maintainer,
        project_names=frozenset(user.admin_project_names or []),
    )


def list_filter(user: User, enabled: bool | None) -> CliAnalyticsFilter | None:
    """The list filter for the ``cli_analytics_enabled`` query value: none when absent, else complete with the scope.

    ``false`` is a real filter. The scope comes from ``view_scope``, so the filter and the response mask cannot diverge.
    """
    if enabled is None:
        return None
    scope = view_scope(user)
    return CliAnalyticsFilter(enabled=enabled, global_view=scope.global_view, project_names=scope.project_names)


def can_view(user: User, project_name: str) -> bool:
    return view_scope(user).allows(project_name)


def visible_value(user: User, project_name: str, value: bool) -> bool | None:
    """The value for a viewer allowed to see it, else None (the response key is then omitted)."""
    return view_scope(user).visible_value(project_name, value)


def require_write(user: User, fields_set: set[str]) -> None:
    """403 when the request carries the field (any value, even null/unchanged) without global write."""
    if FIELD in fields_set and not user.is_admin_or_maintainer:
        raise ExtendedHTTPException(
            code=403,
            message="Access denied",
            details="Only global administrators and maintainers can change the CLI analytics setting.",
        )
