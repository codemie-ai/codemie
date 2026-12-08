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

"""Healthcheck endpoints keep liveness and model-provider diagnostics separate."""

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from codemie.rest_api.routers.common import router
from codemie.service.model_provider_readiness import ModelProviderReadiness, ModelProviderStatus


def _app_with_readiness(readiness: ModelProviderReadiness) -> FastAPI:
    app = FastAPI()
    app.state.model_provider_readiness = readiness
    app.include_router(router)
    return app


@pytest.mark.asyncio
async def test_healthcheck_remains_a_simple_liveness_probe():
    app = _app_with_readiness(
        ModelProviderReadiness(status=ModelProviderStatus.CONFIGURED, provider="azure_openai", missing=[])
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/v1/healthcheck")

    assert response.status_code == 200
    assert response.json()["status"] == "healthy"
    assert "model_provider" not in response.json()


@pytest.mark.asyncio
async def test_model_healthcheck_reports_configured_provider():
    app = _app_with_readiness(
        ModelProviderReadiness(status=ModelProviderStatus.CONFIGURED, provider="azure_openai", missing=[])
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/v1/healthcheck/model")

    assert response.status_code == 200
    assert response.json() == {
        "status": "configured",
        "provider": "azure_openai",
        "missing": [],
        "litellm_models": "not_checked",
    }


@pytest.mark.asyncio
async def test_model_healthcheck_reports_not_configured_with_http_200():
    app = _app_with_readiness(
        ModelProviderReadiness(
            status=ModelProviderStatus.NOT_CONFIGURED,
            provider="azure_openai",
            missing=["AZURE_OPENAI_API_KEY", "AZURE_OPENAI_URL"],
        )
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/v1/healthcheck/model")

    assert response.status_code == 200
    assert response.json() == {
        "status": "not_configured",
        "provider": "azure_openai",
        "missing": ["AZURE_OPENAI_API_KEY", "AZURE_OPENAI_URL"],
        "litellm_models": "not_checked",
    }


@pytest.mark.asyncio
async def test_model_healthcheck_reports_provider_not_checked():
    app = _app_with_readiness(
        ModelProviderReadiness(status=ModelProviderStatus.NOT_CHECKED, provider="google_vertexai", missing=[])
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/v1/healthcheck/model")

    assert response.status_code == 200
    assert response.json() == {
        "status": "not_checked",
        "provider": "google_vertexai",
        "missing": [],
        "litellm_models": "not_checked",
    }


@pytest.mark.asyncio
async def test_model_healthcheck_never_500s_when_app_state_readiness_is_unset():
    """CR-002: an app that mounts this router without running main.py's lifespan() must not 500."""
    app = FastAPI()
    app.include_router(router)  # deliberately no app.state.model_provider_readiness set

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/v1/healthcheck/model")

    assert response.status_code == 200
    assert response.json() == {
        "status": "not_checked",
        "provider": None,
        "missing": [],
        "litellm_models": "not_checked",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("litellm_status", ["unavailable", "loaded", "not_applicable"])
async def test_model_healthcheck_reports_litellm_models_status(litellm_status):
    app = _app_with_readiness(
        ModelProviderReadiness(status=ModelProviderStatus.CONFIGURED, provider="azure_openai", missing=[])
    )
    app.state.litellm_models_status = litellm_status

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/v1/healthcheck/model")

    assert response.status_code == 200
    assert response.json() == {
        "status": "configured",
        "provider": "azure_openai",
        "missing": [],
        "litellm_models": litellm_status,
    }


_NOW = 1000.0


def _patch_listener(monkeypatch, *, postgres: bool, ever_connected: bool, down_since: float | None) -> None:
    from codemie.rest_api.routers import common
    from codemie.service.live_wake import runtime

    monkeypatch.setattr(runtime, "listens_on_postgres", lambda: postgres)
    monkeypatch.setattr(runtime, "ever_connected", lambda: ever_connected)
    monkeypatch.setattr(runtime, "down_since", lambda: down_since)
    monkeypatch.setattr(common.time, "monotonic", lambda: _NOW)


async def _get(path: str):
    app = FastAPI()
    app.include_router(router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.get(path)


@pytest.mark.asyncio
async def test_ready_is_200_up_while_the_listener_is_connected(monkeypatch):
    _patch_listener(monkeypatch, postgres=True, ever_connected=True, down_since=None)
    response = await _get("/v1/healthcheck/ready")
    assert response.status_code == 200
    assert response.json()["live_wake"] == "up"


@pytest.mark.asyncio
async def test_ready_is_200_up_during_a_short_reconnect_window(monkeypatch):
    _patch_listener(monkeypatch, postgres=True, ever_connected=True, down_since=_NOW - 30)
    response = await _get("/v1/healthcheck/ready")
    assert response.status_code == 200
    assert response.json()["live_wake"] == "up"


@pytest.mark.asyncio
async def test_ready_is_503_down_when_the_listener_is_down_over_60s(monkeypatch):
    _patch_listener(monkeypatch, postgres=True, ever_connected=True, down_since=_NOW - 61)
    response = await _get("/v1/healthcheck/ready")
    assert response.status_code == 503
    assert response.json()["live_wake"] == "down"


@pytest.mark.asyncio
async def test_ready_is_503_down_when_the_listener_never_connected(monkeypatch):
    _patch_listener(monkeypatch, postgres=True, ever_connected=False, down_since=_NOW - 1)
    response = await _get("/v1/healthcheck/ready")
    assert response.status_code == 503
    assert response.json()["live_wake"] == "down"


@pytest.mark.asyncio
async def test_ready_is_503_down_when_postgres_runs_no_listener(monkeypatch):
    _patch_listener(monkeypatch, postgres=True, ever_connected=False, down_since=None)
    response = await _get("/v1/healthcheck/ready")
    assert response.status_code == 503
    assert response.json()["live_wake"] == "down"


@pytest.mark.asyncio
async def test_ready_is_200_not_expected_without_postgres(monkeypatch):
    _patch_listener(monkeypatch, postgres=False, ever_connected=False, down_since=None)
    response = await _get("/v1/healthcheck/ready")
    assert response.status_code == 200
    assert response.json()["live_wake"] == "not_expected"


@pytest.mark.asyncio
async def test_liveness_stays_200_in_every_listener_state(monkeypatch):
    _patch_listener(monkeypatch, postgres=True, ever_connected=False, down_since=_NOW - 600)
    response = await _get("/v1/healthcheck")
    assert response.status_code == 200
