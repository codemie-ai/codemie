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

"""The lifespan starts the SharePoint fetch time limit, trigger engine or not (EPMCDME-13219)."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from codemie.rest_api import main


def test_the_sweep_is_started_as_a_background_task():
    created = MagicMock(return_value="task-handle")
    with (
        patch.object(main.asyncio, "create_task", created),
        # A plain mock, so no coroutine is created that nothing awaits.
        patch(
            "codemie.service.index.sharepoint_fetch_sweep.run_sharepoint_fetch_sweep", new_callable=MagicMock
        ) as sweep,
    ):
        task = main._start_sharepoint_fetch_sweep()

    sweep.assert_called_once_with()
    assert created.call_args.args[0] is sweep.return_value
    assert created.call_args.kwargs["name"] == "sharepoint_fetch_sweep"
    assert task == "task-handle"


# Aborts lifespan() right after the background tasks are scheduled.
_STOP_HERE = RuntimeError("stop-test-here")

_SYNC_STARTUP = (
    "initialize_mcp_auth",
    "_initialize_database_and_defaults",
    "_setup_litellm_features",
    "_initialize_preconfigured_content",
    "_instrument_sqlalchemy_engines",
    "register_prometheus_db_pool_metrics",
    "_initialize_jwt_keys",
    "_bootstrap_superadmin",
    "_initialize_optional_features",
    "_check_sharepoint_pkce_redis",
    "_check_usage_attribution_settings",
    "_run_standalone_startup",
    "assert_oauth_state_signing_secret_configured",
    "assert_token_vault_available",
    "warn_insecure_oauth_storage_for_enabled_providers",
    "warn_marketplace_approval_gate_enabled",
    "_initialize_deployment_version",
    "_schedule_customer_config_refresh",
    "_schedule_litellm_models_recovery",
    "retrieval_available",
)
_ASYNC_STARTUP = (
    "_initialize_enterprise_services",
    "_run_keycloak_migration",
    "_warm_customer_config",
    "_check_model_provider_readiness",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger_engine_enabled", [False, True])
async def test_the_lifespan_starts_the_sweep_with_or_without_the_trigger_engine(monkeypatch, trigger_engine_enabled):
    for name in _SYNC_STARTUP:
        monkeypatch.setattr(main, name, MagicMock())
    for name in _ASYNC_STARTUP:
        monkeypatch.setattr(main, name, AsyncMock())
    monkeypatch.setattr("codemie.core.event_loop.set_main_event_loop", MagicMock())
    monkeypatch.setattr("codemie.enterprise.idp.register_enterprise_idps", MagicMock())
    monkeypatch.setattr(main, "NodeController", MagicMock(return_value=MagicMock(start=AsyncMock())))
    monkeypatch.setattr(main, "_initialize_plugin_service", AsyncMock(side_effect=_STOP_HERE))
    monkeypatch.setattr(
        main,
        "config",
        MagicMock(
            JWKS_VALIDATION_ENABLED=False, PROMETHEUS_ENABLED=False, TRIGGER_ENGINE_ENABLED=trigger_engine_enabled
        ),
    )
    start = MagicMock(return_value="sweep-task")
    monkeypatch.setattr(main, "_start_sharepoint_fetch_sweep", start)

    with pytest.raises(RuntimeError, match="stop-test-here"):
        async with main.lifespan(MagicMock()):
            pass

    start.assert_called_once()
    assert (
        "sweep-task" in main._schedule_customer_config_refresh.call_args.args[0]
    ), "in the tasks list shutdown cancels"
