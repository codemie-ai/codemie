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

"""The user session view of the lifecycle states: status and the stored failure reason. A recovery is shown in the
chat as a platform note (``session.status`` with reason ``recovered``), not on the view."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from codemie.rest_api.models.codeminions import CodeMinionsSession, SessionState
from codemie.service.codeminions.sessions.user_kinds import FAILURE_MESSAGES, FailureReason
from codemie.service.codeminions_chat.user_sessions import UserSessionView, _build

SNAPSHOT = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)
RECOVERED = SNAPSHOT + timedelta(minutes=5)


def view(state: SessionState, setups: dict | None = None, **fields):
    session = CodeMinionsSession(id="s1", state=state.value, **fields, size="standard")
    return _build(session, 0, 0, None, setups or {})


def test_recovering_view():
    result = view(SessionState.RESUMING, recovery_snapshot_time=SNAPSHOT)

    assert result.status == "recovering"


def test_recovered_view_is_working():
    result = view(SessionState.WORK, recovery_snapshot_time=SNAPSHOT, recovered_at=RECOVERED)

    assert result.status == "working"
    assert result.failure is None


def test_view_has_no_recovery_or_unpushed_work_fields():
    assert "recovered_from" not in UserSessionView.model_fields
    assert "unpushed_work_notice" not in UserSessionView.model_fields


@pytest.mark.parametrize("reason", list(FailureReason))
def test_failure_from_stored_reason(reason):
    result = view(SessionState.FAILED, failure_reason=reason.value)

    assert result.failure.reason == reason.value
    assert result.failure.message == FAILURE_MESSAGES[reason]


def test_setup_failed_keeps_the_bounded_setup_result():
    setup = type("E", (), {"payload": {"result": "exit 2: npm broke"}})()

    result = view(SessionState.FAILED, setups={"s1": setup}, failure_reason=FailureReason.SETUP_FAILED.value)

    assert result.failure.reason == "setup_failed"
    assert "npm broke" in result.failure.message


def test_legacy_null_row_keeps_todays_derivation():
    setup = type("E", (), {"payload": {"result": "exit 2: npm broke"}})()

    assert view(SessionState.FAILED).failure.reason == "unrecoverable"
    legacy_setup = view(SessionState.FAILED, setups={"s1": setup})
    assert legacy_setup.failure.reason == "setup_failed"


def test_non_failed_has_no_failure():
    assert view(SessionState.WORK, failure_reason="agent_failed").failure is None
