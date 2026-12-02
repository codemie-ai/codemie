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

"""Whose usage a user may see: every active app, or the active apps they manage (the access module's rule).

One function decides the scope and one builds the SQL term. They guard the one-app usage view (the app's Usage tab); the
Insights list is scoped by the analytics role instead and does not use them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

import sqlalchemy as sa

from codemie.core.hosted_applications import access

if TYPE_CHECKING:
    from codemie.rest_api.security.user import User

ScopeKind = Literal["all", "managed"]


@dataclass(frozen=True)
class UsageScope:
    kind: ScopeKind


async def usage_scope(session: Any, user: User) -> UsageScope:
    """Scope of ``user``: roles come from the database (``access.platform_user``); ``is_auditor`` from the request.

    An external, inactive or missing account gets ``managed``, which selects nothing through ``manageable``.
    """
    account = await access.platform_user(session, user)
    if access.is_eligible(account) and (access.is_platform_admin(account) or user.is_auditor):
        return UsageScope("all")
    return UsageScope("managed")


def scope_condition(scope: UsageScope, apps: Any, user_id_expr: Any) -> Any:
    """SQL term over ``apps`` for ``scope``; always limited to active applications.

    ``manageable`` covers the creator, a project admin of the app's project and a platform admin, in every project.
    """
    in_scope: Any = sa.true() if scope.kind == "all" else access.manageable(apps, user_id_expr)
    return sa.and_(in_scope, apps.c.lifecycle_state == "active")
