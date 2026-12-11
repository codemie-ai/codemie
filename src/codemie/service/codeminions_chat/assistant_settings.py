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

"""The CodeMinion setting check as the assistant side runs it: on an assistant row, only when it is a CodeMinion."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from codemie.clients.postgres import get_session
from codemie.rest_api.models.assistant import AssistantType
from codemie.service.codeminions.assistant_settings import check_codeminion_settings

if TYPE_CHECKING:
    from codemie.rest_api.security.user import User


def check_assistant_codeminion_settings(assistant: Any, user: User, project: str | None) -> None:
    """Run the setting check for an assistant (request, merged or restored row) when it is a CodeMinion with a config.

    Every CodeMinion save path calls this: create, update and version restore.
    """
    if assistant.type != AssistantType.CODEMINION or assistant.codeminion is None:
        return
    with get_session() as db:
        check_codeminion_settings(db, assistant.codeminion, user, project)
