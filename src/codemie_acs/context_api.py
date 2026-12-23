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

from typing import TYPE_CHECKING

from codemie_acs.rest_api.streams import route_streams
from codemie_acs.service.audit_values import forget_audit_settings, install_before_a_write
from codemie_acs.service.context import AcsChannel, make_context, set_request_context
from codemie_acs.service.worker_context import enter_worker_context, subject_context

if TYPE_CHECKING:
    from fastapi.routing import APIRoute, APIWebSocketRoute

    from codemie.rest_api.security.user import User

__all__ = [
    "AcsChannel",
    "attach_request_context",
    "enter_worker_context",
    "forget_audit_settings",
    "install_before_a_write",
    "subject_context",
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
