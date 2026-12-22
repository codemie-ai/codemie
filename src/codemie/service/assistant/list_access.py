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

from __future__ import annotations

import functools

from sqlalchemy import ColumnElement, false, literal, true
from sqlmodel import and_, or_

from codemie.configs import config
from codemie.core.ability import Ability
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.models.permission import ResourceType
from codemie.rest_api.security.user import User
from codemie.service.permission.named_grant_service import granted_ids_statement
from codemie_acs.api import NO_HOOK, AbilityPageReader, ListAccess


def assistant_named_grant_condition(user: User) -> ColumnElement[bool]:
    """Assistants live-granted to the user by name (the shared ``live_grants`` rule, ids compared as text)."""
    if user.is_external_user:
        return false()
    return Assistant.id.in_(granted_ids_statement(ResourceType.ASSISTANT, literal(user.id)))


def assistant_created_by_condition(user: User) -> ColumnElement[bool]:
    return or_(Assistant.creator == user.id, Assistant.created_by['id'].astext == user.id)


def assistant_access_condition(user: User) -> ColumnElement[bool]:
    """Assistants the user may see in any scope: every one for an admin, else the ``all``-scope rule."""
    if user.is_admin:
        return true()
    return or_(
        and_(Assistant.project.in_(user.project_names), Assistant.shared),
        Assistant.project.in_(user.admin_project_names),
        assistant_created_by_condition(user),
        Assistant.is_global,
        assistant_named_grant_condition(user),
    )


def assistant_marketplace_limit(user: User) -> ColumnElement[bool]:
    """The project limit of an external user on global assistants: the allowed projects and the user's own."""
    if user.is_external_user:
        allowed_projects = list(set(config.EXTERNAL_USER_ALLOWED_PROJECTS + user.project_names))
        return Assistant.project.in_(allowed_projects)
    return true()


def default_list_access(user: User) -> ListAccess:
    """The access of a caller that passes none: today's rule, today's named grants and the marketplace limit."""
    return ListAccess(
        arms=(assistant_access_condition(user),),
        path_term=assistant_named_grant_condition(user),
        marketplace_limit=assistant_marketplace_limit(user),
        verbs=None,
        operations=None,
        fields=None,
        params={},
        page_reader=AbilityPageReader(Assistant, functools.partial(Ability, user)),
        hook=NO_HOOK,
    )
