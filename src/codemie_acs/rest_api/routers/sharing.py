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

from fastapi import APIRouter, Request

from codemie_acs.rest_api.schemas import AcsCapabilitiesResponse, AcsScopedPermission
from codemie_acs.service import facade
from codemie_acs.service.context import get_request_context

router = APIRouter()


@router.get("/capabilities", status_code=200)
def read_capabilities(request: Request, project: str | None = None) -> AcsCapabilitiesResponse:
    capabilities = facade.capabilities(get_request_context(), project, request.scope["route"].path)
    return AcsCapabilitiesResponse(
        mode=capabilities.mode,
        after_revert=capabilities.after_revert,
        sync_started=capabilities.sync_started,
        project=project,
        permissions=list(capabilities.permissions),
        scoped_permissions=[
            AcsScopedPermission(permission=code, projects=list(projects)) for code, projects in capabilities.scoped
        ],
    )
