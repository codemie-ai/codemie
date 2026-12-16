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

"""A run stopped in AUTHENTICATION_REQUIRED keeps a recovery record that a manual resume can claim.

Opt-in: skipped unless REQUIRE_REAL_REDIS=1 (see tests/conftest.py). With it set, an unreachable Redis fails the test.
"""

import threading
import uuid

import pytest
from codemie_enterprise.workflow_recovery import RecoveryRecord, record_key

from codemie.enterprise.workflow_recovery_service import hooks
from tests.enterprise.workflow_recovery_service.test_execution_record_real_redis import (
    _install,
    _port,
    _redis,
)
from codemie.enterprise import loader

pytestmark = pytest.mark.real_redis


def test_record_of_an_auth_required_stop_is_claimable_by_a_manual_resume(monkeypatch) -> None:
    """finish() on AUTHENTICATION_REQUIRED calls safe_release_interruption: the same hook is used here."""
    client, settings = _redis(monkeypatch)
    suffix = uuid.uuid4().hex[:8]
    pod_a, pod_b, pod_c = f"test-pod-a-{suffix}", f"test-pod-b-{suffix}", f"test-pod-c-{suffix}"
    execution_id = f"test-exec-{suffix}"
    key = record_key(execution_id)
    try:
        # Run starts on pod a; the stop in AUTHENTICATION_REQUIRED releases the record as an interruption.
        _install(monkeypatch, settings, client, pod_a)
        assert hooks.create_record(execution_id) == "created"
        hooks.safe_release_interruption(execution_id)
        store = loader.WorkflowRecoveryService(settings, _port(pod_c), redis_client=client)._store()
        record = store.get(execution_id)
        assert isinstance(record, RecoveryRecord)
        assert record.owner_pod_id is None
        assert client.ttl(key) == -1  # no expiry: the run waits without a time limit

        # Manual resume on pod b is accepted with no change to the record.
        _install(monkeypatch, settings, client, pod_b)
        outcome = hooks.manual_resume_claim(execution_id)
        assert outcome.result == "applied"
        assert outcome.generation == 2
        claimed = store.get(execution_id)
        assert claimed.owner_pod_id == pod_b

        # The resumed run stops again for the token: the record is open for the next resume.
        hooks.safe_release_interruption(execution_id)
        assert store.get(execution_id).owner_pod_id is None
        _install(monkeypatch, settings, client, pod_c)
        again = hooks.manual_resume_claim(execution_id)
        assert again.result == "applied"
        assert again.generation == 3
    finally:
        client.delete(key)


def test_two_concurrent_manual_resumes_one_wins_and_the_other_is_refused(monkeypatch) -> None:
    """Two pods claim the same stopped run at once: the record admits exactly one."""
    client, settings = _redis(monkeypatch)
    suffix = uuid.uuid4().hex[:8]
    pod_a, pod_b, pod_c = f"test-pod-a-{suffix}", f"test-pod-b-{suffix}", f"test-pod-c-{suffix}"
    execution_id = f"test-exec-{suffix}"
    key = record_key(execution_id)
    try:
        _install(monkeypatch, settings, client, pod_a)
        assert hooks.create_record(execution_id) == "created"
        hooks.safe_release_interruption(execution_id)

        # Two services, one per pod, on the same Redis. Each caller runs on its own thread.
        services = [
            loader.WorkflowRecoveryService(settings, _port(pod_b), redis_client=client),
            loader.WorkflowRecoveryService(settings, _port(pod_c), redis_client=client),
        ]
        barrier = threading.Barrier(len(services))
        results: list = [None] * len(services)

        def resume(index: int) -> None:
            barrier.wait(timeout=5)
            results[index] = services[index].manual_resume(execution_id)

        threads = [threading.Thread(target=resume, args=(i,)) for i in range(len(services))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        outcomes = sorted(result.result.value for result in results)
        assert outcomes == ["applied", "not_applied"]
        winner = next(result for result in results if result.result.value == "applied")
        assert winner.generation == 2
        owner = services[0]._store().get(execution_id).owner_pod_id
        assert owner in (pod_b, pod_c)
    finally:
        client.delete(key)
