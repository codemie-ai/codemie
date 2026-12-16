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


"""Fail-open hooks over the recovery record API."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from codemie_enterprise.workflow_recovery import (
    CreateResult,
    HeartbeatReadError,
    Malformed,
    RecordResult,
    RecoveryRecord,
    RecoveryRecordError,
    ResumeResult,
)

from codemie.enterprise.workflow_recovery_service import bridge, hooks

EXEC_ID = "exec-1"
SECRET = "redis://:sekret@host:6379/0"


THIS_POD = "pod-self"


@pytest.fixture
def service(monkeypatch):
    svc = MagicMock()
    monkeypatch.setattr(bridge, "_workflow_recovery_service", svc)
    return svc


@pytest.fixture
def reader(monkeypatch):
    rdr = MagicMock()
    rdr.is_stale.return_value = False
    monkeypatch.setattr(bridge, "_heartbeat_reader", rdr)
    monkeypatch.setenv("POD_NAME", THIS_POD)
    return rdr


@pytest.fixture
def log(monkeypatch):
    mock = MagicMock()
    monkeypatch.setattr(hooks, "logger", mock)
    return mock


@pytest.fixture
def no_service(monkeypatch):
    monkeypatch.setattr(bridge, "_workflow_recovery_service", None)
    monkeypatch.setattr(bridge, "_heartbeat_reader", None)


@pytest.mark.asyncio
async def test_attach_sets_and_detach_clears_holder(monkeypatch):
    svc = MagicMock()

    async def fake_stop(s):
        return None

    monkeypatch.setattr(bridge, "_start", AsyncMock(return_value=(svc, MagicMock())))
    monkeypatch.setattr(bridge, "stop_workflow_recovery", fake_stop)
    app = MagicMock()
    await bridge.attach_workflow_recovery(app)
    assert bridge.get_workflow_recovery_service() is svc
    await bridge.detach_workflow_recovery(app)
    assert bridge.get_workflow_recovery_service() is None


def test_no_service_hooks_are_noops(no_service):
    assert hooks.is_active() is False
    assert hooks.holds(EXEC_ID) is False
    assert hooks.create_record(EXEC_ID) == "unmanaged"
    assert hooks.manual_resume_claim(EXEC_ID) == hooks.ClaimOutcome("unmanaged")
    assert hooks.operator_resume_claim(EXEC_ID, 1) == hooks.ClaimOutcome("unmanaged")
    assert hooks.is_owned_by_running_pod(EXEC_ID) is False
    hooks.record_progress(EXEC_ID)
    hooks.release_terminal(EXEC_ID, "SUCCEEDED")
    hooks.release_interruption(EXEC_ID)


def test_create_record_results(service):
    service.create.return_value = CreateResult.CREATED
    assert hooks.create_record(EXEC_ID) == "created"
    service.create.assert_called_once_with(EXEC_ID)
    service.create.return_value = CreateResult.ALREADY_EXISTS
    assert hooks.create_record(EXEC_ID) == "exists"


def test_forwarding(service):
    hooks.record_progress(EXEC_ID)
    service.record_progress.assert_called_once_with(EXEC_ID, checkpoint=True)
    hooks.release_terminal(EXEC_ID, "FAILED")
    service.release_terminal.assert_called_once_with(EXEC_ID, "FAILED")
    hooks.release_interruption(EXEC_ID)
    service.release_interruption.assert_called_once_with(EXEC_ID)


def test_manual_resume_claim_results(service):
    service.manual_resume.return_value = ResumeResult(RecordResult.APPLIED, 2)
    assert hooks.manual_resume_claim(EXEC_ID) == hooks.ClaimOutcome("applied", 2)
    service.manual_resume.return_value = ResumeResult(RecordResult.NOT_APPLIED)
    assert hooks.manual_resume_claim(EXEC_ID) == hooks.ClaimOutcome("not_applied")


def test_manual_resume_claim_returns_the_claimed_generation(service):
    service.manual_resume.return_value = ResumeResult(RecordResult.APPLIED, 4)
    assert hooks.manual_resume_claim(EXEC_ID) == hooks.ClaimOutcome("applied", 4)


def test_manual_resume_claim_error_is_not_unmanaged(service, log):
    service.manual_resume.side_effect = RuntimeError("boom")
    assert hooks.manual_resume_claim(EXEC_ID) == hooks.ClaimOutcome("error")


def test_operator_resume_claim_is_one_call_that_holds_the_next_generation(service):
    service.operator_resume.return_value = ResumeResult(RecordResult.APPLIED, 4)
    assert hooks.operator_resume_claim(EXEC_ID, 3) == hooks.ClaimOutcome("applied", 4)
    service.operator_resume.assert_called_once_with(EXEC_ID, 3)
    service.claim.assert_not_called()


def test_operator_resume_claim_refused(service):
    service.operator_resume.return_value = ResumeResult(RecordResult.NOT_APPLIED)
    assert hooks.operator_resume_claim(EXEC_ID, 3) == hooks.ClaimOutcome("not_applied")
    service.claim.assert_not_called()


def test_operator_resume_claim_error_releases_nothing(service, log):
    service.operator_resume.side_effect = RuntimeError("boom")
    assert hooks.operator_resume_claim(EXEC_ID, 3) == hooks.ClaimOutcome("error")
    service.claim.assert_not_called()
    service.release_interruption.assert_not_called()
    assert log.warning.call_count == 1


@pytest.mark.parametrize(
    "call, attr, expected",
    [
        (lambda: hooks.create_record(EXEC_ID), "create", "unmanaged"),
        (lambda: hooks.manual_resume_claim(EXEC_ID), "manual_resume", hooks.ClaimOutcome("error")),
        (lambda: hooks.record_progress(EXEC_ID), "record_progress", None),
        (lambda: hooks.release_terminal(EXEC_ID, "SUCCEEDED"), "release_terminal", None),
        (lambda: hooks.release_interruption(EXEC_ID), "release_interruption", None),
    ],
)
def test_record_error_logs_one_warning_without_secret(service, log, call, attr, expected):
    getattr(service, attr).side_effect = RecoveryRecordError(f"boom {SECRET}")
    assert call() == expected
    assert log.warning.call_count == 1
    text = log.warning.call_args.args[0]
    assert EXEC_ID in text and "RecoveryRecordError" in text
    assert "sekret" not in text and "redis://" not in text


@pytest.mark.parametrize(
    "call, attr, expected",
    [
        (lambda: hooks.create_record(EXEC_ID), "create", "unmanaged"),
        (lambda: hooks.manual_resume_claim(EXEC_ID), "manual_resume", hooks.ClaimOutcome("error")),
        (lambda: hooks.holds(EXEC_ID), "held_generation", False),
    ],
)
def test_any_exception_is_fail_open(service, log, call, attr, expected):
    getattr(service, attr).side_effect = RuntimeError(f"boom {SECRET}")
    assert call() == expected
    assert log.warning.call_count == 1
    assert "RuntimeError" in log.warning.call_args.args[0] and "sekret" not in log.warning.call_args.args[0]


def test_held_generation(service, log):
    service.held_generation.return_value = 4
    assert hooks.held_generation(EXEC_ID) == 4
    service.held_generation.return_value = None
    assert hooks.held_generation(EXEC_ID) is None
    service.held_generation.side_effect = RuntimeError("boom")
    assert hooks.held_generation(EXEC_ID) is None
    assert log.warning.call_count == 1


def test_is_active_and_holds(service):
    assert hooks.is_active() is True
    service.held_generation.return_value = 3
    assert hooks.holds(EXEC_ID) is True
    service.held_generation.return_value = None
    assert hooks.holds(EXEC_ID) is False


def _record(owner):
    rec = MagicMock(spec=RecoveryRecord)
    rec.owner_pod_id = owner
    return rec


def _stored(service, value):
    service._store.return_value.get.return_value = value


def test_owned_by_another_pod_with_a_fresh_heartbeat(service, reader):
    _stored(service, _record("pod-a"))
    assert hooks.is_owned_by_running_pod(EXEC_ID) is True
    reader.is_stale.assert_called_once_with("pod-a")


def test_owner_with_a_stale_or_missing_heartbeat_is_not_running(service, reader):
    _stored(service, _record("pod-a"))
    reader.is_stale.return_value = True  # is_stale is True for a missing heartbeat key too
    assert hooks.is_owned_by_running_pod(EXEC_ID) is False


@pytest.mark.parametrize("held, expected", [(2, True), (None, False)])
def test_owner_is_this_pod_counts_only_when_held(service, reader, held, expected):
    _stored(service, _record(THIS_POD))
    service.held_generation.return_value = held
    assert hooks.is_owned_by_running_pod(EXEC_ID) is expected
    reader.is_stale.assert_not_called()


@pytest.mark.parametrize("value", [_record(None), None, MagicMock(spec=Malformed)])
def test_no_owner_no_record_or_malformed_is_not_owned(service, reader, value):
    _stored(service, value)
    assert hooks.is_owned_by_running_pod(EXEC_ID) is False


def test_no_heartbeat_reader_is_not_owned(service, monkeypatch):
    monkeypatch.setattr(bridge, "_heartbeat_reader", None)
    _stored(service, _record("pod-a"))
    assert hooks.is_owned_by_running_pod(EXEC_ID) is False


@pytest.mark.parametrize("failing", ["get", "is_stale"])
@pytest.mark.parametrize("error", [RecoveryRecordError(SECRET), HeartbeatReadError(SECRET), RuntimeError(SECRET)])
def test_owner_read_error_warns_and_false(service, reader, log, failing, error):
    _stored(service, _record("pod-a"))
    if failing == "get":
        service._store.return_value.get.side_effect = error
    else:
        reader.is_stale.side_effect = error
    assert hooks.is_owned_by_running_pod(EXEC_ID) is False
    assert log.warning.call_count == 1 and "sekret" not in log.warning.call_args.args[0]


@pytest.mark.parametrize(
    "previous, terminal", [("SUCCEEDED", True), ("ABORTED", True), ("INTERRUPTED", False), (None, False)]
)
def test_safe_release_claim_by_previous_status(service, previous, terminal):
    hooks.safe_release_claim(EXEC_ID, previous)
    if terminal:
        service.release_terminal.assert_called_once_with(EXEC_ID, previous)
        service.release_interruption.assert_not_called()
    else:
        service.release_interruption.assert_called_once_with(EXEC_ID)
        service.release_terminal.assert_not_called()


def test_safe_release_claim_never_raises(service, log):
    service.release_interruption.side_effect = RuntimeError("release broke")
    hooks.safe_release_claim(EXEC_ID, "INTERRUPTED")
    assert log.warning.call_count == 1


def test_flag_off_sequence_makes_no_redis_call(no_service, monkeypatch):
    """Holder None (flag off, no package, failed start): create-progress-release touches no Redis."""
    import redis

    from_url = MagicMock()
    monkeypatch.setattr(redis.Redis, "from_url", from_url)
    monkeypatch.setattr(redis, "Redis", MagicMock(from_url=from_url))
    assert hooks.create_record(EXEC_ID) == "unmanaged"
    hooks.record_progress(EXEC_ID)
    assert hooks.manual_resume_claim(EXEC_ID) == hooks.ClaimOutcome("unmanaged")
    assert hooks.is_owned_by_running_pod(EXEC_ID) is False
    hooks.release_terminal(EXEC_ID, "SUCCEEDED")
    hooks.release_interruption(EXEC_ID)
    from_url.assert_not_called()
