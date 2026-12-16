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

"""Two pods against a real Redis: a stopped pod reads stale after dead_after, a live pod does not (AC7).

Opt-in: skipped unless REQUIRE_REAL_REDIS=1 (see tests/conftest.py). With it set, an unreachable Redis (address from the REDIS_* settings) fails the test instead of skipping it.
"""

import asyncio
import uuid

import pytest
import redis

from codemie.configs.config import Config
from codemie.enterprise import loader
from codemie.enterprise.workflow_recovery_service import bridge
from codemie.enterprise.workflow_recovery_service.port import BackendRecoveryPort
from codemie.enterprise.workflow_recovery_service.redis_url import build_redis_url

pytestmark = [pytest.mark.asyncio, pytest.mark.real_redis]

DEAD_AFTER = 3


def _real_redis_or_fail(url: str) -> redis.Redis:
    client = redis.Redis.from_url(url, socket_connect_timeout=1, socket_timeout=1)
    try:
        client.ping()
    except Exception as exc:
        pytest.fail(f"Redis is unreachable ({type(exc).__name__})")
    return client


def _port(pod_id: str) -> BackendRecoveryPort:
    port = BackendRecoveryPort()
    port.pod_id = lambda: pod_id  # type: ignore[method-assign]
    return port


async def test_stopped_pod_reads_stale_live_pod_not_stale(monkeypatch) -> None:
    from codemie_enterprise.workflow_recovery import PodHeartbeatReader, heartbeat_key

    cfg = Config(
        PLATFORM_HEARTBEAT_INTERVAL_SECONDS=1,
        PLATFORM_HEARTBEAT_POD_DEAD_AFTER_SECONDS=DEAD_AFTER,
        PLATFORM_HEARTBEAT_RETENTION_SECONDS=20,
        WORKFLOW_RECOVERY_REDIS_OPERATION_TIMEOUT_SECONDS=2,
        _env_file=None,
        **{name: getattr(bridge.config, name) for name in ("REDIS_HOST", "REDIS_PORT", "REDIS_PASSWORD", "REDIS_DB")},
    )
    monkeypatch.setattr(bridge, "config", cfg)
    client = _real_redis_or_fail(build_redis_url(cfg))

    settings, _ = bridge._build_settings()
    suffix = uuid.uuid4().hex[:8]
    pod_1, pod_2 = f"test-pod-1-{suffix}", f"test-pod-2-{suffix}"
    service_1 = loader.WorkflowRecoveryService(settings, _port(pod_1))
    service_2 = loader.WorkflowRecoveryService(settings, _port(pod_2))
    reader = PodHeartbeatReader(settings)
    try:
        assert await service_1.start() is True
        assert await service_2.start() is True

        # Positive twin: with both running, neither reads stale and both keys exist.
        assert client.get(heartbeat_key(pod_1)) is not None
        assert client.get(heartbeat_key(pod_2)) is not None
        assert reader.is_stale(pod_1) is False
        assert reader.is_stale(pod_2) is False

        await service_1.stop()
        await asyncio.sleep(DEAD_AFTER + 1)

        # Stale is judged by heartbeat_at age, not by key expiry: retention (20 s) has not passed.
        assert client.get(heartbeat_key(pod_1)) is not None
        assert reader.is_stale(pod_1) is True
        assert reader.is_stale(pod_2) is False
    finally:
        await service_1.stop()
        await service_2.stop()
        client.delete(heartbeat_key(pod_1), heartbeat_key(pod_2))
