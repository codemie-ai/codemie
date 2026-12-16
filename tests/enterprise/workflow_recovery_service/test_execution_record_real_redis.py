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

"""Execution recovery record through the hooks and the real package against a real Redis.

Opt-in: skipped unless REQUIRE_REAL_REDIS=1 (see tests/conftest.py). With it set, an unreachable Redis fails the test.
"""

import threading
import uuid

import pytest
import redis
from datetime import datetime, timezone

from codemie_enterprise.workflow_recovery import PodHeartbeat, RecoveryRecord, heartbeat_key, record_key

from codemie.configs.config import Config
from codemie.enterprise import loader
from codemie.enterprise.workflow_recovery_service import bridge, hooks
from codemie.enterprise.workflow_recovery_service.port import BackendRecoveryPort
from codemie.enterprise.workflow_recovery_service.redis_url import build_redis_url

pytestmark = pytest.mark.real_redis


def _port(pod_id: str) -> BackendRecoveryPort:
    port = BackendRecoveryPort()
    port.pod_id = lambda: pod_id  # type: ignore[method-assign]
    return port


def _redis(monkeypatch):
    cfg = Config(
        _env_file=None,
        **{name: getattr(bridge.config, name) for name in ("REDIS_HOST", "REDIS_PORT", "REDIS_PASSWORD", "REDIS_DB")},
    )
    monkeypatch.setattr(bridge, "config", cfg)
    client = redis.Redis.from_url(build_redis_url(cfg), socket_connect_timeout=1, socket_timeout=1)
    try:
        client.ping()
    except Exception as exc:
        pytest.fail(f"Redis is unreachable ({type(exc).__name__})")
    settings, _ = bridge._build_settings()
    return client, settings


def _install(monkeypatch, settings, client, pod_id):
    """Run the hooks as pod `pod_id`, with one client for the service and the heartbeat reader."""
    service = loader.WorkflowRecoveryService(settings, _port(pod_id), redis_client=client)
    monkeypatch.setattr(bridge, "_workflow_recovery_service", service)
    monkeypatch.setattr(bridge, "_heartbeat_reader", loader.PodHeartbeatReader(settings, client))
    monkeypatch.setenv("POD_NAME", pod_id)
    return service


def test_create_release_and_late_claim(monkeypatch) -> None:
    client, settings = _redis(monkeypatch)
    suffix = uuid.uuid4().hex[:8]
    pod_a, pod_b, execution_id = f"test-pod-a-{suffix}", f"test-pod-b-{suffix}", f"test-exec-{suffix}"
    service_a = _install(monkeypatch, settings, client, pod_a)
    service_b = loader.WorkflowRecoveryService(settings, _port(pod_b))
    key = record_key(execution_id)
    try:
        assert hooks.create_record(execution_id) == "created"
        record = service_a._store().get(execution_id)
        assert isinstance(record, RecoveryRecord)
        assert record.owner_pod_id == pod_a
        assert record.generation == 1
        assert hooks.is_owned_by_running_pod(execution_id) is True
        assert hooks.create_record(execution_id) == "exists"

        # The lease loop needs the registry (16735): lease_renewed_at growth is not asserted here.
        hooks.release_terminal(execution_id, "SUCCEEDED")
        released = service_a._store().get(execution_id)
        assert isinstance(released, RecoveryRecord)
        assert released.owner_pod_id is None
        assert client.ttl(key) > 0

        assert hooks.is_owned_by_running_pod(execution_id) is False
        assert service_b.claim(execution_id, 2).value == "not_applied"
    finally:
        client.delete(key)


def test_owner_counts_as_running_only_with_a_fresh_heartbeat(monkeypatch) -> None:
    """Pod loss: the owner pod is gone, so a manual resume on another pod must not get 409 forever."""
    client, settings = _redis(monkeypatch)
    suffix = uuid.uuid4().hex[:8]
    dead_pod, other_pod, execution_id = f"test-pod-x-{suffix}", f"test-pod-y-{suffix}", f"test-exec-{suffix}"
    keys = [record_key(execution_id), heartbeat_key(dead_pod)]
    try:
        _install(monkeypatch, settings, client, dead_pod)
        assert hooks.create_record(execution_id) == "created"

        _install(monkeypatch, settings, client, other_pod)
        assert hooks.manual_resume_claim(execution_id).result == "not_applied"
        assert hooks.is_owned_by_running_pod(execution_id) is False  # no heartbeat key of the owner

        beat = PodHeartbeat(pod_id=dead_pod, heartbeat_at=datetime.now(timezone.utc))
        client.set(heartbeat_key(dead_pod), beat.to_json(), ex=60)
        assert hooks.is_owned_by_running_pod(execution_id) is True  # the owner is alive

        # A restarted pod with the owner's id holds nothing: the record is a leftover of the old process.
        _install(monkeypatch, settings, client, dead_pod)
        assert hooks.is_owned_by_running_pod(execution_id) is False
    finally:
        client.delete(*keys)


def test_failed_resume_of_a_terminal_execution_keeps_its_expiry(monkeypatch) -> None:
    client, settings = _redis(monkeypatch)
    suffix = uuid.uuid4().hex[:8]
    pod_a, execution_id = f"test-pod-a-{suffix}", f"test-exec-{suffix}"
    key = record_key(execution_id)
    try:
        _install(monkeypatch, settings, client, pod_a)
        assert hooks.create_record(execution_id) == "created"
        hooks.release_terminal(execution_id, "SUCCEEDED")
        assert client.ttl(key) > 0

        assert hooks.manual_resume_claim(execution_id).result == "applied"
        assert client.ttl(key) == -1  # the claim removed the expiry
        hooks.safe_release_claim(execution_id, "SUCCEEDED")  # what resume_locally does after a failed start

        released = (
            loader.WorkflowRecoveryService(settings, _port(pod_a), redis_client=client)._store().get(execution_id)
        )
        assert isinstance(released, RecoveryRecord) and released.owner_pod_id is None
        assert client.ttl(key) > 0
    finally:
        client.delete(key)


def _race(first, second):
    """Run both calls at the same moment; return their results in call order."""
    barrier = threading.Barrier(2)
    results: list = [None, None]

    def run(index, call):
        barrier.wait(timeout=10)
        results[index] = call()

    threads = [threading.Thread(target=run, args=(0, first)), threading.Thread(target=run, args=(1, second))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    return results


def _interrupted_record(settings, client, pod_id, execution_id):
    """A record with no owner at generation 1, as after an interruption: open to a manual resume and to a claim."""
    service = loader.WorkflowRecoveryService(settings, _port(pod_id), redis_client=client)
    service.create(execution_id)
    service.release_interruption(execution_id)


@pytest.mark.parametrize("rounds", [20])
def test_two_concurrent_manual_resumes_apply_exactly_one_claim(monkeypatch, rounds) -> None:
    client, settings = _redis(monkeypatch)
    suffix = uuid.uuid4().hex[:8]
    pod_a, pod_b, pod_c = f"test-pod-a-{suffix}", f"test-pod-b-{suffix}", f"test-pod-c-{suffix}"
    _install(monkeypatch, settings, client, pod_b)  # the hooks run as pod b
    service_c = loader.WorkflowRecoveryService(settings, _port(pod_c), redis_client=client)
    keys = []
    try:
        for index in range(rounds):
            execution_id = f"test-exec-{suffix}-{index}"
            keys.append(record_key(execution_id))
            _interrupted_record(settings, client, pod_a, execution_id)

            hook_claim, service_claim = _race(
                lambda e=execution_id: hooks.manual_resume_claim(e),
                lambda e=execution_id: service_c.manual_resume(e).result.value,
            )

            assert sorted([hook_claim.result, service_claim]) == ["applied", "not_applied"]
            winner = pod_b if hook_claim.result == "applied" else pod_c
            record = service_c._store().get(execution_id)
            assert record.owner_pod_id == winner and record.generation == 2
    finally:
        if keys:
            client.delete(*keys)


@pytest.mark.parametrize("rounds", [20])
def test_manual_resume_and_automatic_claim_apply_exactly_one(monkeypatch, rounds) -> None:
    client, settings = _redis(monkeypatch)
    suffix = uuid.uuid4().hex[:8]
    pod_a, pod_b, pod_c = f"test-pod-a-{suffix}", f"test-pod-b-{suffix}", f"test-pod-c-{suffix}"
    _install(monkeypatch, settings, client, pod_b)  # the manual resume runs through the hooks as pod b
    launcher = loader.WorkflowRecoveryService(settings, _port(pod_c), redis_client=client)
    keys = []
    try:
        for index in range(rounds):
            execution_id = f"test-exec-{suffix}-{index}"
            keys.append(record_key(execution_id))
            _interrupted_record(settings, client, pod_a, execution_id)

            manual, automatic = _race(
                lambda e=execution_id: hooks.manual_resume_claim(e),
                lambda e=execution_id: launcher.claim(e, 1).value,
            )

            assert sorted([manual.result, automatic]) == ["applied", "not_applied"]
            record = launcher._store().get(execution_id)
            if manual.result == "applied":
                assert record.owner_pod_id == pod_b and record.generation == 2
            else:
                assert record.owner_pod_id == pod_c and record.generation == 1
    finally:
        if keys:
            client.delete(*keys)
