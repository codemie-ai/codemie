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

"""Workflow recovery wiring in the application lifespan."""

from __future__ import annotations

import contextlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from codemie.rest_api import main

_STOP_HERE = RuntimeError("stop-test-here")


@pytest.mark.asyncio
async def test_lifespan_reads_flag_once_after_warm():
    order: list[str] = []

    async def warm():
        order.append("warm")

    async def start(app):
        order.append("recovery")

    def optional_features():
        order.append("optional")
        raise _STOP_HERE

    refresh = MagicMock()
    with (
        patch.object(
            main, "config", MagicMock(STANDALONE=False, JWKS_VALIDATION_ENABLED=False, PROMETHEUS_ENABLED=False)
        ),
        patch.object(main, "retrieval_available", return_value=True),
        patch.object(main, "_initialize_database_and_defaults"),
        patch("codemie.enterprise.idp.register_enterprise_idps"),
        patch.object(main, "initialize_mcp_auth"),
        patch.object(main, "_initialize_enterprise_services", AsyncMock()),
        patch.object(main, "_setup_litellm_features"),
        patch.object(main, "_initialize_preconfigured_content"),
        patch.object(main, "_instrument_sqlalchemy_engines"),
        patch.object(main, "register_prometheus_db_pool_metrics"),
        patch.object(main, "_initialize_jwt_keys"),
        patch.object(main, "_bootstrap_superadmin"),
        patch.object(main, "_run_keycloak_migration", AsyncMock()),
        patch.object(main, "_warm_customer_config", warm),
        patch.object(main, "attach_workflow_recovery", start),
        patch.object(main, "_initialize_optional_features", optional_features),
        patch.object(main, "_schedule_customer_config_refresh", refresh),
    ):
        with pytest.raises(RuntimeError):
            async with main.lifespan(MagicMock()):
                pass

    assert order == ["warm", "recovery", "optional"]
    refresh.assert_not_called()


@pytest.mark.asyncio
async def test_shutdown_services_calls_recovery_stop():
    app = MagicMock()
    with (
        patch.object(main, "detach_workflow_recovery", AsyncMock()) as stop,
        patch.object(main, "shutdown_mcp_auth", AsyncMock()),
        patch.object(main, "stop_cli_analytics_runtime", AsyncMock()),
        patch.object(main, "get_global_plugin_service", return_value=None),
        patch("codemie.service.llm_proxy.provider_registry.get_active_llm_proxy_provider"),
    ):
        with contextlib.suppress(Exception):
            await main._shutdown_services(app, [])
    stop.assert_awaited_once_with(app)
