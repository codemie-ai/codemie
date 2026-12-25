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

"""Lifespan wiring of the CodeMinions runtime and its FastAPI dependency."""

from __future__ import annotations

import asyncio
from contextlib import ExitStack, asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import grpc
import pytest
import pytest_asyncio
from fastapi import FastAPI

from codemie.service.codeminions.sandbox.substrate.ateapi.v1 import ateapi_pb2
from codemie.configs import config
from codemie.rest_api.main import _start_codeminions, _stop_codeminions, lifespan
from codemie.service.codeminions import feature, wiring
from codemie.service.codeminions_chat import wiring as chat_wiring
from codemie.service.codeminions.channel import tokens
from codemie.service.codeminions.runtime import CodeMinionsRuntime, codeminions_runtime
from codemie.service.codeminions.sandbox.substrate.settings import SENTINEL_ATESPACE
from codemie.service.model_provider_readiness import ModelProviderReadiness, ModelProviderStatus
from tests.codemie.service.codeminions.provider_env import clean_provider_env
from tests.codemie.service.codeminions.sandbox.substrate.conftest import (
    TEST_SERVER_NAME,
    FakeControlServer,
    FakeStatus,
    TestPki,
)

_STUB_READINESS = ModelProviderReadiness(status=ModelProviderStatus.NOT_CHECKED, provider=None, missing=[])

# Heavy lifespan startup steps, patched the way tests/codemie/rest_api/test_startup_integration.py does.
_STARTUP_PATCHES = (
    ("alembic_upgrade_postgres", {}),
    ("alembic_upgrade_enterprise_postgres", {}),
    ("bootstrap.run_startup_steps", {}),
    ("create_default_applications", {}),
    ("_initialize_litellm_models", {}),
    ("manage_preconfigured_assistants", {}),
    ("manage_preconfigured_skills", {}),
    ("create_preconfigured_workflows", {}),
    ("import_preconfigured_katas", {}),
    ("initialize_litellm_from_config", {"return_value": None}),
    ("is_litellm_enabled", {"return_value": False}),
    ("set_global_litellm_service", {}),
    ("close_llm_proxy_client", {"new_callable": AsyncMock}),
    ("initialize_mcp_auth", {}),
    ("shutdown_mcp_auth", {"new_callable": AsyncMock}),
    ("ensure_predefined_budgets", {"new_callable": AsyncMock}),
    ("get_observability_provider", {"return_value": MagicMock()}),
    ("_setup_memory_profiling_scheduler", {}),
    ("_setup_activity_events_retention_scheduler", {}),
    ("check_model_provider_readiness", {"return_value": _STUB_READINESS}),
)


@pytest.fixture(autouse=True)
def provider_env(monkeypatch):
    """No provider setting leaks in from the developer's environment or env files; tests set them with setenv."""
    clean_provider_env(monkeypatch)


def _no_channel(*_args, **_kwargs):
    raise AssertionError("no gRPC channel may be built")


@pytest.mark.asyncio
async def test_default_settings_start_unavailable_without_any_grpc_call(monkeypatch):
    monkeypatch.setenv("CODEMINIONS_SUBSTRATE_ENDPOINT", "")
    app = FastAPI()

    with (
        patch("grpc.aio.secure_channel", side_effect=_no_channel),
        patch("codemie.service.codeminions.sandbox.substrate.channel.ChannelManager.get", side_effect=_no_channel),
    ):
        await _start_codeminions(app)

    runtime = app.state.codeminions
    assert isinstance(runtime, CodeMinionsRuntime)
    verdict = runtime.availability_nowait()
    assert verdict.available is False
    assert "CODEMINIONS_SUBSTRATE_ENDPOINT" in verdict.reason


@pytest.mark.asyncio
async def test_unreadable_ca_path_completes_startup_and_names_the_setting(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEMINIONS_SUBSTRATE_ENDPOINT", "substrate.example:443")
    monkeypatch.setenv("CODEMINIONS_SUBSTRATE_ATESPACE", "space-a")
    monkeypatch.setenv("CODEMINIONS_SUBSTRATE_CA_PATH", str(tmp_path / "missing-ca.pem"))
    app = FastAPI()

    await _start_codeminions(app)

    verdict = app.state.codeminions.availability_nowait()
    assert verdict.available is False
    assert "CODEMINIONS_SUBSTRATE_CA_PATH" in verdict.reason
    await _stop_codeminions(app)


def test_dependency_returns_the_app_state_runtime():
    sentinel = object()
    request = MagicMock()
    request.app.state.codeminions = sentinel

    assert codeminions_runtime(request) is sentinel


@pytest.mark.asyncio
async def test_stop_closes_the_runtime_and_tolerates_close_errors():
    app = FastAPI()
    app.state.codeminions = CodeMinionsRuntime(config)
    await _stop_codeminions(app)
    assert app.state.codeminions.availability_nowait().available is False

    failing = MagicMock()
    failing.close.side_effect = RuntimeError("boom")

    async def _fail():
        raise RuntimeError("boom")

    failing.close = _fail
    app.state.codeminions = failing
    await _stop_codeminions(app)
    await _stop_codeminions(FastAPI())


@pytest.mark.asyncio
async def test_lifespan_starts_the_runtime_and_closes_it_on_shutdown(monkeypatch):
    monkeypatch.setenv("CODEMINIONS_SUBSTRATE_ENDPOINT", "")
    app = FastAPI()

    with ExitStack() as stack:
        for name, kwargs in _STARTUP_PATCHES:
            stack.enter_context(patch(f"codemie.rest_api.main.{name}", **kwargs))
        async with lifespan(app):
            runtime = app.state.codeminions
            assert isinstance(runtime, CodeMinionsRuntime)
            close = stack.enter_context(patch.object(runtime, "close", wraps=runtime.close))

    close.assert_awaited_once()


@pytest.mark.asyncio
async def test_lifespan_starts_the_feed_wake_with_codeminions_off_and_stops_it(monkeypatch):
    from codemie.service.live_wake import hub as live_hub, runtime as feed_wake_runtime

    monkeypatch.setenv("CODEMINIONS_SUBSTRATE_ENDPOINT", "")
    monkeypatch.setattr(feature, "codeminions_enabled", lambda: False)
    monkeypatch.setattr(feed_wake_runtime, "listens_on_postgres", lambda: False)
    app = FastAPI()

    with ExitStack() as stack:
        for name, kwargs in _STARTUP_PATCHES:
            stack.enter_context(patch(f"codemie.rest_api.main.{name}", **kwargs))
        async with lifespan(app):
            assert live_hub.current() is not None
            assert not feed_wake_runtime.shutdown().is_set()

    assert live_hub.current() is None
    assert feed_wake_runtime.shutdown().is_set()


@pytest.mark.asyncio
async def test_lifespan_starts_the_gateway_listener_and_stops_it_before_codeminions(monkeypatch):
    from codemie.rest_api import integration_gateway_listener

    monkeypatch.setenv("CODEMINIONS_SUBSTRATE_ENDPOINT", "")
    order: list[str] = []
    fake = MagicMock()
    fake.stop = AsyncMock(side_effect=lambda: order.append("gateway"))
    start = AsyncMock(return_value=fake)
    monkeypatch.setattr(integration_gateway_listener, "start_gateway_listener", start)
    app = FastAPI()

    with ExitStack() as stack:
        for name, kwargs in _STARTUP_PATCHES:
            stack.enter_context(patch(f"codemie.rest_api.main.{name}", **kwargs))
        async with lifespan(app):
            assert app.state.integration_gateway_listener is fake
            runtime = app.state.codeminions
            real_close = runtime.close

            async def close():
                order.append("codeminions")
                await real_close()

            stack.enter_context(patch.object(runtime, "close", close))

    start.assert_awaited_once_with(config)
    fake.stop.assert_awaited_once()
    assert order == ["gateway", "codeminions"]
    assert app.state.integration_gateway_listener is None


@pytest_asyncio.fixture
async def substrate(tmp_path):
    pki = TestPki(tmp_path)
    fake = FakeControlServer(pki)
    await fake.start()

    def list_actors(request, context):
        if request.atespace == SENTINEL_ATESPACE:
            return FakeStatus(grpc.StatusCode.PERMISSION_DENIED, "no role")
        return ateapi_pb2.ListActorsResponse()

    fake.set_default("ListActors", list_actors)
    try:
        yield pki, fake
    finally:
        await fake.stop()


@pytest.mark.asyncio
async def test_configured_endpoint_probes_at_startup_and_reports_available(monkeypatch, substrate):
    pki, fake = substrate
    for name, value in {
        "ENDPOINT": fake.address,
        "VERSION": "v1.0.0",
        "ATESPACE": "cm-test",
        "CA_PATH": pki.ca_path,
        "BUNDLE_PATH": pki.bundle_path,
        "TLS_SERVER_NAME": TEST_SERVER_NAME,
    }.items():
        monkeypatch.setenv(f"CODEMINIONS_SUBSTRATE_{name}", value)
    app = FastAPI()

    await _start_codeminions(app)
    try:
        assert app.state.codeminions.availability_nowait().available is True
        assert [call.request.atespace for call in fake.calls_to("ListActors")] == ["cm-test", SENTINEL_ATESPACE]
    finally:
        await _stop_codeminions(app)


def _lock(acquired: bool):
    @asynccontextmanager
    async def _ctx(_lock_id):
        yield acquired

    return _ctx


async def _run_loop_for_a_moment(monkeypatch, *, acquired: bool, run_pass: AsyncMock) -> None:
    monkeypatch.setattr(wiring, "async_leader_lock", _lock(acquired))
    monkeypatch.setattr(wiring, "reconciler", lambda _runtime: MagicMock(run_pass=run_pass))
    monkeypatch.setattr(config, "CODEMINIONS_RECONCILE_INTERVAL_S", 3600)
    task = asyncio.create_task(wiring.reconcile_forever(MagicMock()))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_loop_without_the_lock_runs_no_pass(monkeypatch):
    run_pass = AsyncMock()
    await _run_loop_for_a_moment(monkeypatch, acquired=False, run_pass=run_pass)
    run_pass.assert_not_awaited()


@pytest.mark.asyncio
async def test_loop_with_the_lock_runs_one_pass_per_period(monkeypatch):
    run_pass = AsyncMock()
    await _run_loop_for_a_moment(monkeypatch, acquired=True, run_pass=run_pass)
    run_pass.assert_awaited_once()


@pytest.mark.asyncio
async def test_loop_survives_a_failing_pass(monkeypatch):
    run_pass = AsyncMock(side_effect=RuntimeError("boom"))
    monkeypatch.setattr(config, "CODEMINIONS_RECONCILE_INTERVAL_S", 0)
    monkeypatch.setattr(wiring, "async_leader_lock", _lock(True))
    monkeypatch.setattr(wiring, "reconciler", lambda _runtime: MagicMock(run_pass=run_pass))
    task = asyncio.create_task(wiring.reconcile_forever(MagicMock()))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert run_pass.await_count > 1


@pytest.mark.asyncio
async def test_stop_cancels_and_awaits_the_loop_before_closing_the_runtime():
    events: list[str] = []

    async def _loop():
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            events.append("loop-cancelled")
            raise

    async def _close():
        events.append("runtime-closed")

    app = FastAPI()
    app.state.codeminions = MagicMock(close=_close)
    app.state.codeminions_reconcile = asyncio.create_task(_loop())
    await asyncio.sleep(0)

    await _stop_codeminions(app)

    assert events == ["loop-cancelled", "runtime-closed"]


@pytest.mark.asyncio
async def test_start_launches_the_reconcile_task_and_stop_ends_it(monkeypatch):
    monkeypatch.setenv("CODEMINIONS_SUBSTRATE_ENDPOINT", "")
    started = asyncio.Event()

    async def _fake_loop(_runtime):
        started.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(wiring, "reconcile_forever", _fake_loop)
    app = FastAPI()

    await _start_codeminions(app)
    await asyncio.wait_for(started.wait(), 1)
    task = app.state.codeminions_reconcile
    await _stop_codeminions(app)

    assert task.cancelled()


# --- the owner supervisor (slice 3b) ---------------------------------------------------------------------------------


class _FakeOwner:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    async def start(self) -> None:
        self.events.append("owner-started")

    async def stop(self) -> None:
        self.events.append("owner-stopped")


@pytest.fixture
def owner_events(monkeypatch):
    events: list[str] = []

    async def _fake_loop(_runtime):
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            events.append("reconcile-cancelled")
            raise

    async def _close_wiring(drain_s=0):
        events.append("wiring-closed")

    monkeypatch.setattr(wiring, "reconcile_forever", _fake_loop)
    monkeypatch.setattr(wiring, "close_wiring", _close_wiring)
    monkeypatch.setattr(wiring.CodeMinionsWiring, "owner", lambda self, **_kw: _FakeOwner(events))
    monkeypatch.setattr(tokens, "warn_if_weak", lambda: events.append("weak-checked"))
    monkeypatch.setattr(feature, "codeminions_enabled", lambda: True)
    return events


@pytest.mark.asyncio
async def test_without_an_endpoint_no_owner_is_started(monkeypatch, owner_events):
    monkeypatch.setenv("CODEMINIONS_SUBSTRATE_ENDPOINT", "")
    app = FastAPI()

    await _start_codeminions(app)
    assert app.state.codeminions_owner is None
    await _stop_codeminions(app)

    assert "owner-started" not in owner_events


@pytest.mark.asyncio
async def test_with_the_feature_off_owner_starts_in_cleanup_mode_when_configured(monkeypatch, owner_events):
    monkeypatch.setenv("CODEMINIONS_SUBSTRATE_ENDPOINT", "substrate.example:443")
    app = FastAPI()
    with (
        patch("codemie.service.codeminions.feature.codeminions_enabled", return_value=False),
        patch.object(CodeMinionsRuntime, "availability", AsyncMock(return_value=MagicMock(available=False))),
    ):
        await _start_codeminions(app)

    assert app.state.codeminions_owner is not None
    assert "owner-started" in owner_events
    assert "weak-checked" in owner_events
    await _stop_codeminions(app)
    assert app.state.codeminions_owner is None
    assert "owner-stopped" in owner_events


@pytest.mark.asyncio
async def test_start_runs_the_owner_beside_reconcile_and_stop_ends_it_before_the_runtime(monkeypatch, owner_events):
    monkeypatch.setenv("CODEMINIONS_SUBSTRATE_ENDPOINT", "substrate.example:443")
    app = FastAPI()
    with patch.object(CodeMinionsRuntime, "availability", AsyncMock(return_value=MagicMock(available=False))):
        await _start_codeminions(app)
    assert owner_events == ["weak-checked", "owner-started"]
    assert app.state.codeminions_reconcile is not None
    await asyncio.sleep(0)  # let the reconcile task begin
    runtime = app.state.codeminions

    with patch.object(runtime, "close", AsyncMock(side_effect=lambda: owner_events.append("runtime-closed"))):
        await _stop_codeminions(app)

    assert owner_events[2:] == ["owner-stopped", "reconcile-cancelled", "wiring-closed", "runtime-closed"]
    assert app.state.codeminions_owner is None


@pytest.mark.asyncio
async def test_an_owner_that_fails_to_start_leaves_reconcile_running(monkeypatch, owner_events):
    monkeypatch.setenv("CODEMINIONS_SUBSTRATE_ENDPOINT", "substrate.example:443")

    def _broken(self, **_kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(wiring.CodeMinionsWiring, "owner", _broken)
    app = FastAPI()
    with patch.object(CodeMinionsRuntime, "availability", AsyncMock(return_value=MagicMock(available=False))):
        await _start_codeminions(app)

    assert app.state.codeminions_owner is None
    assert not app.state.codeminions_reconcile.done()
    await _stop_codeminions(app)


# --- the process wiring --------------------------------------------------------------------------------------------


def test_wiring_owner_routes_to_the_shared_engine_and_delivers_on_the_shared_channel(monkeypatch):
    from codemie.service.codeminions.channel import owner as owner_module

    renew_engines: list[float] = []
    monkeypatch.setattr(owner_module, "renew_engine", lambda renew_s: renew_engines.append(renew_s) or MagicMock())
    built = wiring.CodeMinionsWiring.from_config(None)

    supervisor = built.owner()

    deps = supervisor._deps
    assert deps.channel is built.host
    assert deps.router._hooks is built.snapshots
    assert built.session_service()._host is built.host
    assert built.snapshot_admin()._snapshots is built.snapshots
    assert renew_engines == [config.CODEMINIONS_OWNER_RENEW_S]


@pytest.mark.asyncio
async def test_wiring_for_is_one_per_runtime_and_close_closes_its_transport(monkeypatch):
    await wiring.close_wiring()
    runtime = MagicMock()
    first = wiring.wiring_for(runtime)
    assert wiring.wiring_for(runtime) is first
    assert wiring.reconciler(runtime)._engine is first.snapshots

    close = AsyncMock()
    monkeypatch.setattr(first._transport, "close", close)
    await wiring.close_wiring()

    close.assert_awaited_once()
    assert wiring.wiring_for(runtime) is not first
    await wiring.close_wiring()


@pytest.mark.asyncio
async def test_stop_passes_the_shutdown_drain_setting_to_close_wiring(monkeypatch, owner_events):
    monkeypatch.setenv("CODEMINIONS_SUBSTRATE_ENDPOINT", "substrate.example:443")
    monkeypatch.setattr(config, "CODEMINIONS_SHUTDOWN_DRAIN_S", 7.5)
    seen = []

    async def _close_wiring(drain_s=0):
        seen.append(drain_s)

    monkeypatch.setattr(wiring, "close_wiring", _close_wiring)
    app = FastAPI()
    with patch.object(CodeMinionsRuntime, "availability", AsyncMock(return_value=MagicMock(available=False))):
        await _start_codeminions(app)
    await _stop_codeminions(app)

    # What the one shutdown deadline has left: the setting less the time the stop spent before the channel drain.
    assert len(seen) == 1
    assert 6.5 < seen[0] <= 7.5


async def _blocked_step(wired, started, cancelled):
    async def _step():
        started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    wired.snapshots._spawn(_step())
    await started.wait()


@pytest.mark.asyncio
async def test_stop_bounds_a_blocked_step_logs_the_count_and_cancels_before_the_transport_closes(monkeypatch):
    await wiring.close_wiring()
    monkeypatch.setattr(config, "CODEMINIONS_SHUTDOWN_DRAIN_S", 0.05)
    runtime = MagicMock()
    runtime.close = AsyncMock()
    wired = wiring.wiring_for(runtime)
    order: list[str] = []
    cancelled: list[bool] = []
    monkeypatch.setattr(
        wired._transport, "close", AsyncMock(side_effect=lambda: order.append(f"transport:{len(cancelled)}"))
    )
    await _blocked_step(wired, asyncio.Event(), cancelled)
    app = FastAPI()
    app.state.codeminions = runtime
    messages: list[str] = []
    monkeypatch.setattr(wiring.logger, "warning", lambda m, *a, **k: messages.append(m))

    await asyncio.wait_for(_stop_codeminions(app), timeout=2)

    assert cancelled == [True]
    assert order == ["transport:1"]  # the step was cancelled before the transport closed
    assert any("1" in m and "pending" in m for m in messages)
    runtime.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_drain_that_raises_is_logged_and_the_stop_still_cancels_and_closes(monkeypatch):
    await wiring.close_wiring()
    runtime = MagicMock()
    wired = wiring.wiring_for(runtime)
    transport_close = AsyncMock()
    monkeypatch.setattr(wired._transport, "close", transport_close)
    monkeypatch.setattr(wired.snapshots, "drain", AsyncMock(side_effect=RuntimeError("boom")))
    cancel = AsyncMock()
    monkeypatch.setattr(wired.snapshots, "cancel_pending", cancel)
    messages: list[str] = []
    monkeypatch.setattr(wiring.logger, "warning", lambda m, *a, **k: messages.append(m))

    await wiring.close_wiring(1.0)

    cancel.assert_awaited_once()
    transport_close.assert_awaited_once()
    assert any("RuntimeError" in m for m in messages)


# --- the history pair schedule ------------------------------------------------------------------------------------


@pytest.fixture
def pairs_events(monkeypatch, owner_events):
    monkeypatch.setattr(
        chat_wiring.ChatWiring,
        "start_pairs",
        AsyncMock(side_effect=lambda: owner_events.append("pairs-started")),
    )

    async def _stop_pairs():
        owner_events.append("pairs-stopped")

    monkeypatch.setattr(chat_wiring, "stop_pairs", _stop_pairs)
    return owner_events


@pytest.mark.asyncio
async def test_history_pair_schedule_started_before_the_owner_and_stopped_before_close_wiring(
    monkeypatch, pairs_events
):
    monkeypatch.setenv("CODEMINIONS_SUBSTRATE_ENDPOINT", "substrate.example:443")
    app = FastAPI()
    with patch.object(CodeMinionsRuntime, "availability", AsyncMock(return_value=MagicMock(available=False))):
        await _start_codeminions(app)
    assert pairs_events == ["pairs-started", "weak-checked", "owner-started"]
    await asyncio.sleep(0)

    await _stop_codeminions(app)

    assert pairs_events[3:6] == ["owner-stopped", "reconcile-cancelled", "pairs-stopped"]
    assert pairs_events[6] == "wiring-closed"
    chat_wiring.ChatWiring.start_pairs.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_history_pair_schedule_not_started_without_an_endpoint_but_started_when_feature_off(
    monkeypatch, pairs_events
):
    app = FastAPI()
    monkeypatch.setenv("CODEMINIONS_SUBSTRATE_ENDPOINT", "")
    await _start_codeminions(app)
    assert "pairs-started" not in pairs_events

    monkeypatch.setenv("CODEMINIONS_SUBSTRATE_ENDPOINT", "substrate.example:443")
    monkeypatch.setattr(feature, "codeminions_enabled", lambda: False)
    with patch.object(CodeMinionsRuntime, "availability", AsyncMock(return_value=MagicMock(available=False))):
        await _start_codeminions(app)

    assert "pairs-started" in pairs_events
    await _stop_codeminions(app)


@pytest.mark.asyncio
async def test_history_pair_schedule_a_failed_start_is_logged_by_type_and_the_owner_still_starts(
    monkeypatch, pairs_events
):
    monkeypatch.setenv("CODEMINIONS_SUBSTRATE_ENDPOINT", "substrate.example:443")
    monkeypatch.setattr(chat_wiring.ChatWiring, "start_pairs", AsyncMock(side_effect=ConnectionError("dsn-secret")))
    logged = MagicMock()
    monkeypatch.setattr("codemie.rest_api.main.logger", logged)
    app = FastAPI()
    with patch.object(CodeMinionsRuntime, "availability", AsyncMock(return_value=MagicMock(available=False))):
        await _start_codeminions(app)

    assert "owner-started" in pairs_events
    messages = " ".join(str(c.args[0]) for c in logged.method_calls if c.args)
    assert "ConnectionError" in messages
    assert "dsn-secret" not in messages
    await _stop_codeminions(app)


@pytest.mark.asyncio
async def test_lifespan_wires_and_clears_customer_config_invalidation_hooks(monkeypatch):
    from codemie.service import customer_config_invalidation, customer_config_service

    monkeypatch.setenv("CODEMINIONS_SUBSTRATE_ENDPOINT", "")
    app = FastAPI()
    feature.register_fresh_refresh_hook(None)
    feature.register_async_fresh_refresh_hook(None)

    real_start = customer_config_invalidation.start_customer_config_invalidation_listener

    def _start_no_listen():
        return real_start(listen=False)

    with ExitStack() as stack:
        for name, kwargs in _STARTUP_PATCHES:
            stack.enter_context(patch(f"codemie.rest_api.main.{name}", **kwargs))
        stack.enter_context(
            patch(
                "codemie.service.customer_config_invalidation.start_customer_config_invalidation_listener",
                side_effect=_start_no_listen,
            )
        )
        async with lifespan(app):
            assert feature._fresh_refresh_hook is customer_config_service.ensure_fresh_overrides_sync
            assert feature._async_fresh_refresh_hook is customer_config_service.ensure_fresh_overrides_async

    assert feature._fresh_refresh_hook is None
    assert feature._async_fresh_refresh_hook is None
