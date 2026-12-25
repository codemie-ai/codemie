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

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from codemie.configs import component_resolution
from codemie.rest_api.security.user import User
from codemie.service import customer_config_invalidation as inv
from codemie.service import customer_config_service as ccs
from codemie.service.codeminions import feature


@pytest.mark.asyncio
async def test_listener_ignores_own_echo_and_refreshes_on_any_component():
    refreshed = asyncio.Event()
    callbacks: list = []

    async def _on_invalidate():
        refreshed.set()

    fake_conn = MagicMock()
    fake_conn.get_server_pid.return_value = 100
    fake_conn.is_closed.return_value = False
    fake_conn.execute = AsyncMock()
    fake_conn.close = AsyncMock()
    fake_conn.add_listener = AsyncMock(side_effect=lambda _ch, cb: callbacks.append(cb))
    fake_conn.add_termination_listener = MagicMock()

    listener = inv.CustomerConfigInvalidationListener(
        on_invalidate=_on_invalidate,
        connect=AsyncMock(return_value=fake_conn),
    )
    listener.start()
    await asyncio.wait_for(refreshed.wait(), timeout=2.0)
    refreshed.clear()

    # Own echo is ignored
    callbacks[0](fake_conn, 100, inv.CHANNEL, "features:codeminions")
    await asyncio.sleep(0.05)
    assert not refreshed.is_set()

    # Any component triggers refresh from another pod
    callbacks[0](fake_conn, 200, inv.CHANNEL, "mermaid")
    await asyncio.wait_for(refreshed.wait(), timeout=2.0)

    await listener.stop()


@pytest.mark.asyncio
async def test_listener_retries_with_backoff_after_refresh_error_until_success():
    attempts = 0
    succeeded = asyncio.Event()
    sleeps: list[float] = []

    async def _on_invalidate():
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise RuntimeError("transient db error")
        succeeded.set()

    async def _fast_sleep(delay: float) -> None:
        sleeps.append(delay)
        await asyncio.sleep(0)

    fake_conn = MagicMock()
    fake_conn.get_server_pid.return_value = 100
    fake_conn.is_closed.return_value = False
    fake_conn.execute = AsyncMock()
    fake_conn.close = AsyncMock()
    fake_conn.add_listener = AsyncMock()
    fake_conn.add_termination_listener = MagicMock()

    listener = inv.CustomerConfigInvalidationListener(
        on_invalidate=_on_invalidate,
        connect=AsyncMock(return_value=fake_conn),
        sleep=_fast_sleep,
    )
    listener.start()
    await asyncio.wait_for(succeeded.wait(), timeout=2.0)
    await asyncio.sleep(0.02)

    assert attempts == 3
    assert listener.is_dirty() is False
    assert len(sleeps) >= 2
    assert sleeps[1] >= sleeps[0]
    await listener.stop()


@pytest.mark.asyncio
async def test_override_cache_raise_on_error_propagates_or_falls_back():
    cache = ccs.OverrideCache(ttl_seconds=60)
    with patch.object(ccs, "_load_overrides", new=AsyncMock(side_effect=RuntimeError("db down"))):
        assert await cache.get(raise_on_error=False) == {}
        with pytest.raises(RuntimeError, match="db down"):
            await cache.get(raise_on_error=True)


@pytest.mark.asyncio
async def test_save_and_reset_broadcast_invalidation_for_any_declared_component():
    actor = User(id="u-admin", is_admin=True)
    with (
        patch.object(ccs.DynamicConfigService, "aset", new=AsyncMock()),
        patch.object(ccs.DynamicConfigService, "adelete", new=AsyncMock(return_value=True)),
        patch.object(ccs.DynamicConfigService, "aget_by_key", new=AsyncMock(return_value=None)),
        patch.object(ccs, "refresh_overrides", new=AsyncMock()),
        patch.object(ccs, "_audit", new=AsyncMock()),
        patch.object(ccs, "notify_customer_config_changed", new=AsyncMock(return_value=True)) as mock_notify,
    ):
        await ccs.save_setting("features:codeminions", {"enabled": False}, actor)
        await ccs.reset_setting("features:codeminions", actor)
        await ccs.save_setting("features:webSearch", {"enabled": True}, actor)
        await ccs.reset_setting("features:webSearch", actor)

    assert [call.args for call in mock_notify.await_args_list] == [
        ("features:codeminions",),
        ("features:codeminions",),
        ("features:webSearch",),
        ("features:webSearch",),
    ]


@pytest.mark.asyncio
async def test_notify_degrades_gracefully_on_non_postgres_and_sends_on_postgres(monkeypatch):
    monkeypatch.setattr(inv, "listens_on_postgres", lambda: False)
    assert await inv.notify_customer_config_changed("mermaid") is False

    monkeypatch.setattr(inv, "listens_on_postgres", lambda: True)
    fake_conn = MagicMock()
    fake_conn.execute = AsyncMock()
    fake_conn.close = AsyncMock()
    sent = await inv.notify_customer_config_changed("mermaid", connect=AsyncMock(return_value=fake_conn))
    assert sent is True
    fake_conn.execute.assert_awaited_once_with(
        inv._NOTIFY_SQL,
        inv.CHANNEL,
        "mermaid",
        timeout=inv.STATEMENT_TIMEOUT_S,
    )
    fake_conn.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_ensure_fresh_overrides_async_coalesces_and_skips_when_healthy(monkeypatch):
    ccs.reset_fresh_coalesce_state()
    calls = 0

    async def _slow_refresh(*, raise_on_error: bool = False):  # noqa: ARG001
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)

    monkeypatch.setattr(ccs, "refresh_overrides", _slow_refresh)

    # Healthy listener -> fast-path no-op
    monkeypatch.setattr(ccs, "is_invalidation_healthy", lambda: True)
    await ccs.ensure_fresh_overrides_async()
    assert calls == 0

    # Unhealthy listener -> concurrent calls coalesce into 1 refresh
    monkeypatch.setattr(ccs, "is_invalidation_healthy", lambda: False)
    await asyncio.gather(*(ccs.ensure_fresh_overrides_async() for _ in range(5)))
    assert calls == 1


def test_ensure_fresh_overrides_sync_coalesces_and_skips_when_healthy(monkeypatch):
    ccs.reset_fresh_coalesce_state()
    prev_snapshot = dict(component_resolution.current_snapshot())
    try:
        # Healthy -> no-op
        monkeypatch.setattr(ccs, "is_invalidation_healthy", lambda: True)
        with patch.object(ccs.DynamicConfigService, "list_by_key_prefix") as mock_list:
            ccs.ensure_fresh_overrides_sync()
            mock_list.assert_not_called()

        # Unhealthy -> loads once and coalesces subsequent immediate calls
        monkeypatch.setattr(ccs, "is_invalidation_healthy", lambda: False)
        row = SimpleNamespace(key="CUSTOMER_CONFIG__FEATURES__CODEMINIONS", value='{"enabled": false}')
        with patch.object(ccs.DynamicConfigService, "list_by_key_prefix", return_value=[row]) as mock_list:
            ccs.ensure_fresh_overrides_sync()
            ccs.ensure_fresh_overrides_sync()
            mock_list.assert_called_once()
        assert component_resolution.current_snapshot()["features:codeminions"] == {"enabled": False}
    finally:
        component_resolution.publish_snapshot(prev_snapshot)


@pytest.mark.asyncio
async def test_codeminions_enabled_fresh_async_invokes_hook():
    called: list[bool] = []

    async def _hook():
        called.append(True)

    feature.register_async_fresh_refresh_hook(_hook)
    try:
        with patch.object(feature, "codeminions_enabled", return_value=True):
            assert await feature.codeminions_enabled_fresh_async() is True
        assert called == [True]
    finally:
        feature.register_async_fresh_refresh_hook(None)
