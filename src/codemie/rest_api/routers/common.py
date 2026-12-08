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

import time

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import JSONResponse

from codemie.configs import config
from codemie.core.constants import APP_DESCRIPTION
from codemie.core.models import DeploymentVersionItem, DeploymentVersionsResponse, InfoResponse
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service.live_wake import runtime as live_wake_runtime
from codemie.service.model_provider_readiness import ModelProviderStatus

# A pod whose wake listener has been down longer than this reports not ready, so the load balancer drains it.
LISTENER_DOWN_NOT_READY_S = 60.0

router = APIRouter(
    tags=["Common"],
    prefix="/v1",
    dependencies=[],
)


@router.get("/info", status_code=status.HTTP_200_OK, response_model=InfoResponse)
def app_info():
    return InfoResponse(
        message="Codemie",
        version=config.APP_VERSION,
        description=APP_DESCRIPTION,
        file_datasource_max_upload_count=config.FILE_DATASOURCE_MAX_UPLOAD_COUNT,
        idp_managed_enabled=config.IDP_MANAGED_ENABLED,
    )


@router.get(
    "/deployment-versions",
    status_code=status.HTTP_200_OK,
    response_model=DeploymentVersionsResponse,
)
def list_deployment_versions(user: User = Depends(authenticate)):
    from codemie.service.deployment.deployment_version_service import deployment_version_service

    records = deployment_version_service.list_deployments()
    return DeploymentVersionsResponse(
        deployments=[DeploymentVersionItem(version=r.version, deployed_at=r.deployed_at) for r in records]
    )


@router.get("/healthcheck", include_in_schema=False)
def healthcheck():
    import os
    import psutil

    process = psutil.Process(os.getpid())
    return {
        "status": "healthy",
        "memory_usage_mb": process.memory_info().rss / 1024 / 1024,
        "cpu_percent": process.cpu_percent(),
        "worker_pid": os.getpid(),
    }


def _live_wake_state() -> str:
    if not live_wake_runtime.listens_on_postgres():
        return "not_expected"
    if not live_wake_runtime.ever_connected():
        return "down"
    down_since = live_wake_runtime.down_since()
    if down_since is not None and time.monotonic() - down_since > LISTENER_DOWN_NOT_READY_S:
        return "down"
    return "up"


@router.get("/healthcheck/ready", include_in_schema=False)
def readiness_healthcheck() -> JSONResponse:
    """Readiness probe: 503 while the wake listener never connected or has been down over 60 s."""
    live_wake = _live_wake_state()
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE if live_wake == "down" else status.HTTP_200_OK,
        content={"status": "not_ready" if live_wake == "down" else "ready", "live_wake": live_wake},
    )


@router.get("/healthcheck/model", include_in_schema=False)
def model_provider_healthcheck(request: Request):
    readiness = getattr(request.app.state, "model_provider_readiness", None)
    litellm_models = getattr(request.app.state, "litellm_models_status", ModelProviderStatus.NOT_CHECKED.value)
    if readiness is None:
        return {
            "status": ModelProviderStatus.NOT_CHECKED.value,
            "provider": None,
            "missing": [],
            "litellm_models": litellm_models,
        }
    return {
        "status": readiness.status.value,
        "provider": readiness.provider,
        "missing": readiness.missing,
        "litellm_models": litellm_models,
    }
