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

from fastapi.routing import APIRoute, APIWebSocketRoute

from codemie.rest_api.security.user import User
from codemie_acs.rest_api.schemas import AcsMode
from codemie_acs.rest_api.security import Authorized, Gate, Visible, anonymous_context, route_streams
from codemie_acs.service.ability_reader import AbilityPageReader
from codemie_acs.service.authorize import authorize
from codemie_acs.service.context import AcsChannel, AcsContext, make_context, set_request_context
from codemie_acs.service.decision import (
    NO_HOOK,
    PAGE_ALIAS,
    AcsVerbs,
    ListAccess,
    ListText,
    ObjectDecision,
    ObjectTarget,
    OwnedTarget,
    PageReader,
    PageRow,
    ProjectTarget,
    user_abilities,
)
from codemie_acs.service.facade import list_text, page_row_verbs, page_user_abilities, visible
from codemie_acs.service.list_page import PageWindow, list_count, list_page, list_page_rows
from codemie_acs.service.parameters import DuplicateParameterError, merge_parameters
from codemie_acs.service.system_context import system_context

__all__ = [
    "NO_HOOK",
    "PAGE_ALIAS",
    "AbilityPageReader",
    "AcsChannel",
    "AcsContext",
    "AcsMode",
    "AcsVerbs",
    "Authorized",
    "DuplicateParameterError",
    "Gate",
    "ListAccess",
    "ListText",
    "ObjectDecision",
    "ObjectTarget",
    "OwnedTarget",
    "PageReader",
    "PageRow",
    "PageWindow",
    "ProjectTarget",
    "Visible",
    "anonymous_context",
    "attach_request_context",
    "authorize",
    "list_count",
    "list_page",
    "list_page_rows",
    "list_text",
    "merge_parameters",
    "page_row_verbs",
    "page_user_abilities",
    "system_context",
    "user_abilities",
    "visible",
]


def attach_request_context(
    user: User,
    correlation_id: str | None,
    *,
    caller: User | None = None,
    channel: AcsChannel | None = None,
    route: APIRoute | APIWebSocketRoute | None = None,
) -> None:
    set_request_context(
        make_context(
            user,
            correlation_id,
            caller=caller,
            channel=channel,
            stream=route_streams(route),
        )
    )
