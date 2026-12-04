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

"""
REST API router for the built-in toolkit governance policy.

Exposes full-replacement PUT and read-through GET of the stored
approved-list policy. Both routes are gated by the existing
admin_access_only dependency. The stored policy is enforced by
``codemie.service.toolkit_governance_service`` on every save path and at
run time.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, status

from codemie.rest_api.models.toolkit_governance_policy import ToolkitGovernancePolicy
from codemie.rest_api.security.authentication import authenticate, admin_access_only
from codemie.rest_api.security.user import User
from codemie.service.toolkit_governance_service import save_policy, get_policy

router = APIRouter(tags=["Toolkit Management"], prefix="/v1")


@router.put(
    "/toolkit-management/policy",
    status_code=status.HTTP_200_OK,
    response_model=ToolkitGovernancePolicy,
    summary="Replace the approved built-in toolkit/tool policy",
    description="Full-replacement write of the approved list (Admin/Maintainer only).",
    dependencies=[Depends(authenticate), Depends(admin_access_only)],
)
def put_toolkit_governance_policy(
    policy: ToolkitGovernancePolicy,
    user: User = Depends(authenticate),  # noqa: B008 - FastAPI dependency injection
) -> ToolkitGovernancePolicy:
    return save_policy(policy, actor=user)


@router.get(
    "/toolkit-management/policy",
    status_code=status.HTTP_200_OK,
    response_model=ToolkitGovernancePolicy,
    summary="Get the current approved built-in toolkit/tool policy",
    dependencies=[Depends(authenticate), Depends(admin_access_only)],
)
def get_toolkit_governance_policy() -> ToolkitGovernancePolicy:
    return get_policy()
