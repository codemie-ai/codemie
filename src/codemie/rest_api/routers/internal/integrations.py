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


from fastapi import APIRouter, Request, Response

from codemie.service.internal_requests.base import InternalRequestOrigins
from codemie.service.internal_requests.integrations import InternalIntegrationsService, ResolvedIntegration

router = APIRouter(prefix="/v1/internal/integrations", include_in_schema=False)


@router.post("/resolve")
async def resolve_integration(request: Request, response: Response) -> list[ResolvedIntegration]:
    response.headers["Cache-Control"] = "no-store"
    return await InternalIntegrationsService(origin=InternalRequestOrigins.CONTROL_PLANE).run(request)
