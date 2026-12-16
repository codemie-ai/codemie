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

"""Pod heartbeat through the real WorkflowRecoveryService, with an in-memory Redis behind redis.Redis.from_url."""

import asyncio
import json
import logging
import socket
import sys
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
import redis

from codemie.configs.config import Config
from codemie.enterprise import loader
from codemie.enterprise import workflow_recovery as flag_module
from codemie.enterprise.workflow_recovery_service import bridge

pytestmark = pytest.mark.asyncio

KEY_PREFIX = "codemie:platform:heartbeat:pod:"
PASSWORD = "dummy-password-sentinel"


class FakeRedis:
    """Holds a dict; has the calls the heartbeat writer and reader make."""

    def __init__(self, url: str = "", fail_after: int | None = None, set_delay: float = 0.0) -> None:
        self.url = url
        self.data: dict[str, str] = {}
        self.set_values: list[str] = []
        self.set_calls = 0
        self.set_times: list[float] = []
        self.fail_after = fail_after
        self.set_delay = set_delay

    def set(self, key, value, ex=None):
        self.set_calls += 1
        self.set_times.append(time.monotonic())
        if self.fail_after is not None and self.set_calls > self.fail_after:
            raise redis.ConnectionError(f"Error connecting to {self.url}")
        if self.set_delay and self.set_calls > 1:
            time.sleep(self.set_delay)
        self.data[key] = value
        self.set_values.append(value)
        return True

    def get(self, key):
        return self.data.get(key)

    def keys(self, pattern="*"):
        return list(self.data)

    def scan_iter(self, match=None, **_):
        return iter(list(self.data))


class RedisPatch:
    def __init__(self) -> None:
        self.urls: list[str] = []
        self.clients: list[FakeRedis] = []
        self.factory = lambda url: FakeRedis(url)

    def __call__(self, url, **_kwargs):
        self.urls.append(url)
        client = self.factory(url)
        self.clients.append(client)
        return client

    @property
    def keys(self) -> list[str]:
        return [key for client in self.clients for key in client.data]


@pytest.fixture
def fake_redis(monkeypatch) -> RedisPatch:
    patch = RedisPatch()
    monkeypatch.setattr(redis.Redis, "from_url", patch)
    return patch


def make_config(monkeypatch, **overrides) -> Config:
    values = {
        "PLATFORM_HEARTBEAT_INTERVAL_SECONDS": 1,
        "PLATFORM_HEARTBEAT_POD_DEAD_AFTER_SECONDS": 3,
        "PLATFORM_HEARTBEAT_RETENTION_SECONDS": 10,
        "WORKFLOW_RECOVERY_REDIS_OPERATION_TIMEOUT_SECONDS": 1,
        **overrides,
    }
    cfg = Config(_env_file=None, **values)
    monkeypatch.setattr(bridge, "config", cfg)
    return cfg


@pytest_asyncio.fixture
async def services():
    started = []
    yield started
    for service in started:
        await service.stop()  # in the test's own event loop; stop() is safe to call again


async def start(flag: bool, services: list):
    service = await bridge.start_workflow_recovery(flag)
    if service is not None:
        services.append(service)
    return service


def records(client: FakeRedis) -> list[dict]:
    return [json.loads(value) for value in client.set_values]


async def assert_writes_every_interval(client: FakeRedis, interval: float = 1.0) -> None:
    """Wait about two intervals, then check the writes are spaced by the interval.

    The package writes twice at start (start() and the first loop run), so a bare count right after start proves nothing.
    The first two writes are skipped; the gaps after them must match the interval.
    """
    await asyncio.sleep(2.3 * interval)
    times = client.set_times
    assert len(times) >= 4, times
    gaps = [later - earlier for earlier, later in zip(times[1:], times[2:])]
    assert all(0.5 * interval <= gap <= 1.6 * interval for gap in gaps), gaps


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


@pytest.fixture
def all_logs(caplog):
    """Every log record of the backend and the package, including loggers that do not propagate."""
    caplog.set_level(logging.DEBUG)
    # Neither logger propagates to the root logger, so attach the capture handler to both.
    loggers = [bridge.logger, logging.getLogger("codemie_enterprise")]
    for lg in loggers:
        lg.addHandler(caplog.handler)
    yield caplog
    for lg in loggers:
        lg.removeHandler(caplog.handler)


def log_text(caplog) -> str:
    parts = []
    for record in caplog.records:
        parts.append(record.getMessage())
        if record.exc_text:
            parts.append(record.exc_text)
        if record.exc_info and record.exc_info[1] is not None:
            parts.append(str(record.exc_info[1]))
    return "\n".join(parts)


# AC1


async def test_package_exports_resolve() -> None:
    from codemie_enterprise.workflow_recovery import PodHeartbeatReader, heartbeat_key  # noqa: F401

    assert loader.HAS_WORKFLOW_RECOVERY is True
    assert loader.WorkflowRecoveryService is not None
    assert loader.WorkflowRecoverySettings is not None
    assert loader.RecoveryRedisSettings is not None


# AC2 + AC3


async def test_key_written_with_pod_id_from_pod_name(monkeypatch, fake_redis, services) -> None:
    from codemie_enterprise.workflow_recovery import heartbeat_key

    monkeypatch.setenv("POD_NAME", "pod-abc")
    make_config(monkeypatch)
    assert await start(True, services) is not None
    client = fake_redis.clients[0]
    assert list(client.data) == [heartbeat_key("pod-abc")]
    record = json.loads(client.data[heartbeat_key("pod-abc")])
    assert record["pod_id"] == "pod-abc"
    assert record["heartbeat_at"]
    assert record["draining"] is False
    await assert_writes_every_interval(client)  # the writer keeps writing every interval


async def test_pod_id_falls_back_to_hostname(monkeypatch, fake_redis, services) -> None:
    from codemie_enterprise.workflow_recovery import heartbeat_key

    monkeypatch.delenv("POD_NAME", raising=False)
    make_config(monkeypatch)
    assert await start(True, services) is not None
    assert list(fake_redis.clients[0].data) == [heartbeat_key(socket.gethostname())]


# AC4


async def test_redis_url_override_used(monkeypatch, fake_redis, services) -> None:
    make_config(monkeypatch, WORKFLOW_RECOVERY_REDIS_URL="redis://override.local:6380/3", REDIS_HOST="other.local")
    assert await start(True, services) is not None
    # One client for the heartbeat writer, the record store (lease loop) and the heartbeat reader.
    assert fake_redis.urls == ["redis://override.local:6380/3"]


async def test_redis_fallback_settings_used(monkeypatch, fake_redis, services) -> None:
    from codemie.enterprise.workflow_recovery_service.redis_url import build_redis_url

    cfg = make_config(monkeypatch, REDIS_HOST="fallback.local", REDIS_PORT="6390", REDIS_PASSWORD="pw")
    assert await start(True, services) is not None
    assert fake_redis.urls
    assert set(fake_redis.urls) == {build_redis_url(cfg)}
    assert fake_redis.urls[0].startswith("redis://:pw@fallback.local:6390")


# AC8


async def test_flag_off_writes_nothing(monkeypatch, fake_redis, services) -> None:
    make_config(monkeypatch)
    assert await start(False, services) is None
    await asyncio.sleep(0.3)
    assert fake_redis.clients == []
    assert fake_redis.keys == []


async def test_flag_on_twin_writes_one_key(monkeypatch, fake_redis, services) -> None:
    make_config(monkeypatch)
    assert await start(True, services) is not None
    assert len(fake_redis.keys) == 1
    assert fake_redis.keys[0].startswith(KEY_PREFIX)


@pytest.mark.parametrize(("feature_on", "expected"), [(False, False), (True, True)])
async def test_flag_follows_customer_config_feature(monkeypatch, feature_on, expected) -> None:
    """Off unless the feature is on in the customer config; the config is stubbed so a live file cannot change the result."""
    # `codemie.configs.customer_config` is both a module and the instance re-exported by the package, so take the module from sys.modules.
    customer_config_module = sys.modules["codemie.configs.customer_config"]

    stub = MagicMock()
    stub.is_feature_enabled.side_effect = lambda name: feature_on and name == "workflowRecovery"
    monkeypatch.setattr(customer_config_module, "customer_config", stub)
    monkeypatch.setattr(loader, "has_enterprise", lambda: True)
    assert flag_module.is_workflow_recovery_enabled() is expected


# AC9


async def test_package_missing_writes_nothing(monkeypatch, fake_redis, services) -> None:
    make_config(monkeypatch)
    monkeypatch.setattr(loader, "HAS_WORKFLOW_RECOVERY", False)
    assert await start(True, services) is None
    await asyncio.sleep(0.3)
    assert fake_redis.urls == []
    assert fake_redis.keys == []


async def test_package_present_twin_writes(monkeypatch, fake_redis, services) -> None:
    make_config(monkeypatch)
    assert loader.HAS_WORKFLOW_RECOVERY is True
    assert await start(True, services) is not None
    assert fake_redis.urls
    assert len(fake_redis.keys) == 1


# AC10


async def test_draining_never_true(monkeypatch, fake_redis, services) -> None:
    make_config(monkeypatch)
    assert await start(True, services) is not None
    await asyncio.sleep(2.3)
    written = records(fake_redis.clients[0])
    assert len(written) >= 3
    assert all(record["draining"] is False for record in written)


# Settings that fail validation: the bridge returns None, and the positive twin proves valid ones write


async def test_invalid_settings_write_nothing_valid_twin_writes(monkeypatch, fake_redis, services, logs) -> None:
    make_config(monkeypatch, PLATFORM_HEARTBEAT_POD_DEAD_AFTER_SECONDS=2)  # < 3 x interval
    assert await start(True, services) is None
    assert fake_redis.keys == []
    assert "invalid settings" in logs.text
    make_config(monkeypatch)
    assert await start(True, services) is not None
    assert len(fake_redis.keys) == 1


# AC5


@pytest.mark.parametrize("source", ["url_override", "redis_fallback"])
async def test_redis_down_backend_keeps_running(monkeypatch, fake_redis, services, all_logs, source) -> None:
    if source == "url_override":
        make_config(monkeypatch, WORKFLOW_RECOVERY_REDIS_URL=f"redis://:{PASSWORD}@down.local:6379/0")
    else:
        make_config(monkeypatch, REDIS_HOST="down.local", REDIS_PASSWORD=PASSWORD)
    fake_redis.factory = lambda url: FakeRedis(url, fail_after=0)
    service = await start(True, services)
    assert service is not None  # a failing write never fails start
    await assert_writes_every_interval(fake_redis.clients[0])  # it retries at the next interval
    text = log_text(all_logs)
    assert "Heartbeat write failed" in text  # the failure was logged, so the scan below saw something
    assert PASSWORD not in text


@pytest.mark.parametrize("source", ["url_override", "redis_fallback"])
async def test_redis_connect_error_at_start_is_fail_open(monkeypatch, services, all_logs, source) -> None:
    if source == "url_override":
        make_config(monkeypatch, WORKFLOW_RECOVERY_REDIS_URL=f"redis://:{PASSWORD}@down.local:6379/0")
    else:
        make_config(monkeypatch, REDIS_HOST="down.local", REDIS_PASSWORD=PASSWORD)

    def boom(url, **_kwargs):
        raise redis.ConnectionError(f"Error connecting to {url}")

    monkeypatch.setattr(redis.Redis, "from_url", boom)
    assert await start(True, services) is None
    text = log_text(all_logs)
    assert "recovery off: start failed" in text
    assert PASSWORD not in text


async def test_write_fails_after_successful_start(monkeypatch, fake_redis, services, all_logs) -> None:
    make_config(monkeypatch, WORKFLOW_RECOVERY_REDIS_URL=f"redis://:{PASSWORD}@down.local:6379/0")
    fake_redis.factory = lambda url: FakeRedis(url, fail_after=1)
    assert await start(True, services) is not None
    assert len(fake_redis.keys) == 1  # the first write succeeded
    await asyncio.sleep(1.3)
    text = log_text(all_logs)
    assert "Heartbeat write failed" in text
    assert PASSWORD not in text


async def test_startup_time_redis_unreachable(monkeypatch, services) -> None:
    cfg = make_config(monkeypatch, WORKFLOW_RECOVERY_REDIS_URL="redis://127.0.0.1:1/0")
    began = time.monotonic()
    service = await start(True, services)
    elapsed = time.monotonic() - began
    assert service is not None
    # A refused connection fails at once; the first write is bounded by the Redis operation timeout, not by START_TIMEOUT_SECONDS.
    assert elapsed < cfg.WORKFLOW_RECOVERY_REDIS_OPERATION_TIMEOUT_SECONDS + 0.5


# AC6


async def test_no_write_after_stop(monkeypatch, fake_redis, services) -> None:
    make_config(monkeypatch)
    service = await start(True, services)
    assert service is not None
    client = fake_redis.clients[0]
    assert client.set_calls >= 1
    await bridge.stop_workflow_recovery(service)
    last = client.data[next(iter(client.data))]
    calls = client.set_calls
    await asyncio.sleep(2.3)
    assert client.set_calls == calls
    assert next(iter(client.data.values())) == last


async def test_no_write_after_stop_slow_redis(monkeypatch, fake_redis, services) -> None:
    make_config(monkeypatch)
    fake_redis.factory = lambda url: FakeRedis(url, set_delay=0.6)
    service = await start(True, services)
    assert service is not None
    await asyncio.sleep(1.2)  # a slow write is in flight or pending
    await bridge.stop_workflow_recovery(service)
    client = fake_redis.clients[0]
    calls = client.set_calls
    await asyncio.sleep(2.3)
    assert client.set_calls == calls


async def test_start_returning_false_logs_reason_and_returns_none(monkeypatch, fake_redis, services, logs) -> None:
    """start() returning False means the service is not running: no 'started' log, the reason is logged, None is returned."""
    make_config(monkeypatch)
    monkeypatch.setattr(loader.WorkflowRecoveryService, "start", AsyncMock(return_value=False))
    service = await bridge.start_workflow_recovery(True)
    assert service is None
    assert "start returned False" in logs.text
    assert "recovery service started" not in logs.text
