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

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from sqlalchemy import ColumnElement, false, literal, true
from sqlmodel import and_, or_

from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.models.permission import ResourceType
from codemie.rest_api.security.user import User
from codemie.service.permission.named_grant_service import granted_ids_statement

DEFAULT_PAGE_ALIAS = "list_page"
DEFAULT_ROW_ATTRIBUTE = "_list_verbs"


class ListAccessShape(Protocol):
    """The one access a list composes with each scope: a filter, a named-grant term and how to read a page."""

    filter: ColumnElement[bool]
    path_term: ColumnElement[bool]
    verbs: ColumnElement | None
    params: Mapping[str, Any]
    page_alias: str
    row_attribute: str
    external_user_limit: bool


@dataclass(frozen=True)
class DefaultListAccess:
    """The access the repository builds itself when a caller passes none."""

    filter: ColumnElement[bool]
    path_term: ColumnElement[bool]
    verbs: ColumnElement | None
    params: Mapping[str, Any]
    page_alias: str
    row_attribute: str
    external_user_limit: bool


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


def default_list_access(user: User) -> DefaultListAccess:
    """The access of a caller that passes none: today's rule, today's named grants and the marketplace limit."""
    return DefaultListAccess(
        filter=assistant_access_condition(user),
        path_term=assistant_named_grant_condition(user),
        verbs=None,
        params={},
        page_alias=DEFAULT_PAGE_ALIAS,
        row_attribute=DEFAULT_ROW_ATTRIBUTE,
        external_user_limit=True,
    )
