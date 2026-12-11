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

"""The public host groups a CodeMinion may pick per phase, for the CodeMinion form."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request, status

from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.public_host_groups import PublicHostGroupView
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.codeminions_gate import require_codeminions_enabled
from codemie.service.codeminions_chat.public_host_groups import public_host_group_views

router = APIRouter(
    tags=["CodeMinions"],
    prefix="/v1/codeminions/public-host-groups",
    dependencies=[Depends(require_codeminions_enabled), Depends(authenticate)],
)


@router.get("")
def list_public_host_groups(request: Request, assistant_id: str | None = None) -> list[PublicHostGroupView]:
    """Every configured group with `available: true`. With `assistant_id` (a CodeMinion the caller can read), also each
    group id it references that the config no longer holds, with `available: false`."""
    views = public_host_group_views(request.state.user, assistant_id)
    if views is None:
        raise ExtendedHTTPException(
            code=status.HTTP_404_NOT_FOUND,
            message="Assistant not found",
            details=f"No CodeMinion assistant you can read has the id '{assistant_id}'.",
            help="Check the assistant id.",
        )
    return views
