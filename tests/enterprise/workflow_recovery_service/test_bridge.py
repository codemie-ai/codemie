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

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
import redis

from codemie.configs.config import Config
from codemie.enterprise import loader
from codemie.enterprise.workflow_recovery_service import bridge
from codemie.workflows.execution_registry import execution_registry
from codemie.enterprise.workflow_recovery_service.port import BackendRecoveryPort

pytestmark = pytest.mark.asyncio


def _install(monkeypatch, **cfg_kw) -> Config:
    cfg = Config(_env_file=None, **cfg_kw)
    monkeypatch.setattr(bridge, "config", cfg)
    return cfg


class _FakeService:
    instances: list = []

    def __init__(self, settings, port, redis_client=None):
        self.settings = settings
        self.port = port
        self.redis_client = redis_client
        self.start = AsyncMock(return_value=True)
        self.stop = AsyncMock()
        _FakeService.instances.append(self)


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    _FakeService.instances = []
    monkeypatch.setattr(bridge, "_workflow_recovery_service", None)
    monkeypatch.setattr(bridge, "_heartbeat_reader", None)
    previous = execution_registry.enabled
    execution_registry.set_enabled(False)
    yield
    execution_registry.set_enabled(previous)


@pytest.fixture(autouse=True)
def from_url(monkeypatch):
    mock = MagicMock(side_effect=lambda *_a, **_kw: MagicMock(name="redis-client"))
    monkeypatch.setattr(redis.Redis, "from_url", mock)
    return mock


class _Logs:
    def __init__(self, mock) -> None:
        self._mock = mock

    @property
    def text(self) -> str:
        return " ".join(str(call.args[0]) for call in self._mock.method_calls if call.args)


@pytest.fixture
def logs(monkeypatch):
    mock = MagicMock()
    monkeypatch.setattr(bridge, "logger", mock)
    return _Logs(mock)


async def test_flag_false_logs_off_and_does_not_start(monkeypatch, logs) -> None:
    _install(monkeypatch)
    monkeypatch.setattr(loader, "WorkflowRecoveryService", _FakeService)
    assert await bridge.start_workflow_recovery(False) is None
    assert _FakeService.instances == []
    assert "recovery off: flag off" in logs.text


async def test_valid_settings_start_once_with_settings_and_port(monkeypatch, logs) -> None:
    _install(monkeypatch, PLATFORM_HEARTBEAT_INTERVAL_SECONDS=20, REDIS_HOST="redis.local", REDIS_PASSWORD="topsecret")
    monkeypatch.setattr(loader, "WorkflowRecoveryService", _FakeService)
    service = await bridge.start_workflow_recovery(True)
    assert service is _FakeService.instances[0]
    service.start.assert_awaited_once()
    assert service.settings.heartbeat_interval == 20
    assert service.settings.pod_dead_after == 60
    assert service.settings.redis.url.get_secret_value().startswith("redis://:topsecret@redis.local:6379")
    assert isinstance(service.port, BackendRecoveryPort)
    assert service.redis_client is not None
    assert "recovery service started" in logs.text
    assert "redis.local" in logs.text
    assert "topsecret" not in logs.text


@pytest.mark.parametrize("jitter,ok", [(0, False), (1.5, False), (1, True)])
async def test_package_validation_error_is_fail_open(monkeypatch, logs, jitter, ok) -> None:
    _install(monkeypatch, WORKFLOW_RECOVERY_JITTER=jitter)
    monkeypatch.setattr(loader, "WorkflowRecoveryService", _FakeService)
    service = await bridge.start_workflow_recovery(True)
    assert (service is not None) is ok
    if not ok:
        assert "recovery off" in logs.text
        assert "jitter" in logs.text


async def test_invalid_settings_keep_recovery_off(monkeypatch, logs) -> None:
    _install(monkeypatch, PLATFORM_HEARTBEAT_POD_DEAD_AFTER_SECONDS=29)
    monkeypatch.setattr(loader, "WorkflowRecoveryService", _FakeService)
    assert await bridge.start_workflow_recovery(True) is None
    assert _FakeService.instances == []
    assert "PLATFORM_HEARTBEAT_POD_DEAD_AFTER_SECONDS" in logs.text


async def test_start_raising_keeps_recovery_off(monkeypatch, logs) -> None:
    _install(monkeypatch)

    class Boom(_FakeService):
        def __init__(self, settings, port, **kwargs):
            super().__init__(settings, port, **kwargs)
            self.start = AsyncMock(side_effect=RuntimeError("secret-detail"))

    monkeypatch.setattr(loader, "WorkflowRecoveryService", Boom)
    assert await bridge.start_workflow_recovery(True) is None
    assert "recovery off: start failed" in logs.text
    assert "RuntimeError" in logs.text
    assert "secret-detail" not in logs.text


async def test_start_timeout_keeps_recovery_off(monkeypatch, logs) -> None:
    _install(monkeypatch)

    class Slow(_FakeService):
        def __init__(self, settings, port, **kwargs):
            super().__init__(settings, port, **kwargs)

            async def hang():
                await asyncio.sleep(5)

            self.start = hang

    monkeypatch.setattr(loader, "WorkflowRecoveryService", Slow)
    monkeypatch.setattr(bridge, "START_TIMEOUT_SECONDS", 0.05)
    assert await bridge.start_workflow_recovery(True) is None
    assert "recovery off: start failed" in logs.text
    assert "TimeoutError" in logs.text


async def test_missing_module_logs_reason(monkeypatch, logs) -> None:
    _install(monkeypatch)
    monkeypatch.setattr(loader, "HAS_WORKFLOW_RECOVERY", False)
    assert await bridge.start_workflow_recovery(True) is None
    assert "recovery off: package missing" in logs.text


async def test_stop_calls_service_stop_and_accepts_none() -> None:
    service = MagicMock()
    service.stop = AsyncMock()
    await bridge.stop_workflow_recovery(service)
    service.stop.assert_awaited_once()
    await bridge.stop_workflow_recovery(None)


async def test_failed_start_stops_partially_started_service(monkeypatch, logs) -> None:
    _install(monkeypatch)

    class Boom(_FakeService):
        def __init__(self, settings, port, **kwargs):
            super().__init__(settings, port, **kwargs)
            self.start = AsyncMock(side_effect=RuntimeError("x"))

    monkeypatch.setattr(loader, "WorkflowRecoveryService", Boom)
    assert await bridge.start_workflow_recovery(True) is None
    Boom.instances[0].stop.assert_awaited_once()


async def test_failed_start_survives_failing_cleanup(monkeypatch, logs) -> None:
    _install(monkeypatch)

    class Boom(_FakeService):
        def __init__(self, settings, port, **kwargs):
            super().__init__(settings, port, **kwargs)
            self.start = AsyncMock(side_effect=RuntimeError("x"))
            self.stop = AsyncMock(side_effect=RuntimeError("y"))

    monkeypatch.setattr(loader, "WorkflowRecoveryService", Boom)
    assert await bridge.start_workflow_recovery(True) is None


async def test_bad_redis_url_port_does_not_abort_start(monkeypatch, logs) -> None:
    _install(monkeypatch, WORKFLOW_RECOVERY_REDIS_URL="redis://host:99999999/0")
    monkeypatch.setattr(loader, "WorkflowRecoveryService", _FakeService)
    monkeypatch.setattr(bridge, "_build_settings", lambda: (MagicMock(), "redis://host:99999999/0"))
    service = await bridge.start_workflow_recovery(True)
    assert service is _FakeService.instances[0]
    assert "unparsed" in logs.text


def test_redis_endpoint_placeholder_on_bad_url() -> None:
    assert bridge._redis_endpoint("redis://host:abc/0") == "unparsed"
    assert bridge._redis_endpoint("redis://h:6379/0") == "h:6379"


async def test_stop_timeout_is_bounded_and_swallowed(monkeypatch, logs) -> None:
    async def hang():
        await asyncio.sleep(5)

    service = MagicMock()
    service.stop = hang
    monkeypatch.setattr(bridge, "STOP_TIMEOUT_SECONDS", 0.05)
    await bridge.stop_workflow_recovery(service)
    assert "TimeoutError" in logs.text


async def test_stop_failure_is_swallowed(logs) -> None:
    service = MagicMock()
    service.stop = AsyncMock(side_effect=RuntimeError("boom"))
    await bridge.stop_workflow_recovery(service)
    assert "RuntimeError" in logs.text


async def test_attach_reads_flag_once_and_stores_service(monkeypatch) -> None:
    service, reader = object(), object()
    flag = MagicMock(return_value=True)
    start = AsyncMock(return_value=(service, reader))
    monkeypatch.setattr(bridge.workflow_recovery_flag, "is_workflow_recovery_enabled", flag)
    monkeypatch.setattr(bridge, "_start", start)
    await bridge.attach_workflow_recovery(MagicMock())
    flag.assert_called_once()
    start.assert_awaited_once_with(True)
    assert bridge.get_workflow_recovery_service() is service
    assert bridge.get_heartbeat_reader() is reader


async def test_attach_failed_start_stores_nothing(monkeypatch) -> None:
    monkeypatch.setattr(bridge.workflow_recovery_flag, "is_workflow_recovery_enabled", MagicMock(return_value=True))
    monkeypatch.setattr(bridge, "_start", AsyncMock(return_value=None))
    await bridge.attach_workflow_recovery(MagicMock())
    assert bridge.get_workflow_recovery_service() is None
    assert bridge.get_heartbeat_reader() is None


async def test_detach_stops_stored_service(monkeypatch) -> None:
    service = object()
    monkeypatch.setattr(bridge, "_workflow_recovery_service", service)
    monkeypatch.setattr(bridge, "_heartbeat_reader", object())
    stop = AsyncMock()
    monkeypatch.setattr(bridge, "stop_workflow_recovery", stop)
    await bridge.detach_workflow_recovery(MagicMock())
    stop.assert_awaited_once_with(service)
    assert bridge.get_workflow_recovery_service() is None
    assert bridge.get_heartbeat_reader() is None


async def test_service_and_reader_share_one_redis_client(monkeypatch, from_url) -> None:
    _install(monkeypatch)
    monkeypatch.setattr(loader, "WorkflowRecoveryService", _FakeService)
    service, reader = await bridge._start(True)
    from_url.assert_called_once()
    assert reader._redis is service.redis_client


def _workers_warnings(logs) -> list:
    return [c for c in logs._mock.warning.call_args_list if "WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD" in str(c)]


async def test_attach_enables_registry_even_if_start_fails(monkeypatch, logs) -> None:
    _install(monkeypatch)
    app = MagicMock()

    async def failing_start(flag_enabled):
        bridge._off("start failed (RuntimeError)")
        return None

    monkeypatch.setattr(bridge.workflow_recovery_flag, "is_workflow_recovery_enabled", MagicMock(return_value=True))
    monkeypatch.setattr(bridge, "_start", failing_start)
    await bridge.attach_workflow_recovery(app)
    assert bridge.get_workflow_recovery_service() is None
    assert execution_registry.enabled is True


async def test_attach_flag_off_leaves_registry_disabled(monkeypatch, logs) -> None:
    _install(monkeypatch, WORKERS=2)
    app = MagicMock()
    start = AsyncMock(return_value=None)
    monkeypatch.setattr(bridge.workflow_recovery_flag, "is_workflow_recovery_enabled", MagicMock(return_value=False))
    monkeypatch.setattr(bridge, "_start", start)
    await bridge.attach_workflow_recovery(app)
    start.assert_awaited_once_with(False)
    assert execution_registry.enabled is False
    assert logs._mock.method_calls == []


async def test_workers_warning_once(monkeypatch, logs) -> None:
    _install(monkeypatch, WORKERS=2)
    bridge.enable_execution_registry(True)
    assert execution_registry.enabled is True
    warnings = _workers_warnings(logs)
    assert len(warnings) == 1
    assert "per process" in str(warnings[0])
    assert "2" not in str(warnings[0])


@pytest.mark.parametrize(("workers", "enabled"), [(1, True), (2, False)])
async def test_no_warning_single_worker_or_flag_off(monkeypatch, logs, workers, enabled) -> None:
    _install(monkeypatch, WORKERS=workers)
    bridge.enable_execution_registry(enabled)
    assert execution_registry.enabled is enabled
    assert logs._mock.method_calls == []
