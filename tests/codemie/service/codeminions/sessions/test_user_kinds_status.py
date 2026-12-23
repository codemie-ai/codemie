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

"""The pure status mapping: one event per edge of the state machine, ``recovering`` vs ``waking``, bounded fields."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from codemie.rest_api.models.codeminions import SessionState
from codemie.service.codeminions.sessions import states
from codemie.service.codeminions.sessions.user_kinds import (
    FAILURE_MESSAGES,
    RECOVERED_REASON,
    FailureReason,
    revoked_shape,
    status_event_for,
    status_of,
)

SNAP = datetime(2026, 11, 1, 10, 0, tzinfo=UTC)
LATER = datetime(2026, 11, 1, 10, 5, tzinfo=UTC)
UNTIL = datetime(2026, 11, 8, 10, 0, tzinfo=UTC)

# The ALLOWED table as of this task: the status mapping must cover exactly these edges.
ALLOWED_SNAPSHOT = {
    SessionState.STARTING: {SessionState.WORK, SessionState.STOPPING, SessionState.FAILED},
    SessionState.WORK: {SessionState.SUSPENDING, SessionState.STOPPING, SessionState.FAILED, SessionState.RESUMING},
    SessionState.SUSPENDING: {SessionState.SUSPENDED, SessionState.WORK, SessionState.FAILED},
    SessionState.SUSPENDED: {SessionState.RESUMING, SessionState.STOPPING, SessionState.FAILED},
    SessionState.RESUMING: {SessionState.WORK, SessionState.FAILED},
    SessionState.STOPPING: {SessionState.STOPPED, SessionState.FAILED, SessionState.WORK},
    SessionState.STOPPED: {SessionState.RESUMING},
    SessionState.FAILED: {SessionState.RESUMING},
}

# Status each edge emits when the write carries no recovery data, no reason, no continue_until.
EXPECTED_STATUS = {
    (SessionState.STARTING, SessionState.WORK): "working",
    (SessionState.STARTING, SessionState.STOPPING): "stopping",
    (SessionState.STARTING, SessionState.FAILED): "failed",
    (SessionState.WORK, SessionState.SUSPENDING): "falling_asleep",
    (SessionState.WORK, SessionState.STOPPING): "stopping",
    (SessionState.WORK, SessionState.FAILED): "failed",
    (SessionState.WORK, SessionState.RESUMING): "waking",
    (SessionState.SUSPENDING, SessionState.SUSPENDED): "sleeping",
    (SessionState.SUSPENDING, SessionState.WORK): "working",
    (SessionState.SUSPENDING, SessionState.FAILED): "failed",
    (SessionState.SUSPENDED, SessionState.RESUMING): "waking",
    (SessionState.SUSPENDED, SessionState.STOPPING): "stopping",
    (SessionState.SUSPENDED, SessionState.FAILED): "failed",
    (SessionState.RESUMING, SessionState.WORK): "working",
    (SessionState.RESUMING, SessionState.FAILED): "failed",
    (SessionState.STOPPING, SessionState.STOPPED): "stopped",
    (SessionState.STOPPING, SessionState.WORK): "working",  # a limit stop given up on a busy checkpoint
    (SessionState.STOPPING, SessionState.FAILED): "failed",
    (SessionState.STOPPED, SessionState.RESUMING): "waking",
    (SessionState.FAILED, SessionState.RESUMING): "waking",
}

EDGES = [(old, new) for old, targets in states.ALLOWED.items() for new in sorted(targets, key=lambda s: s.value)]


def test_allowed_is_unchanged():
    assert {old: set(targets) for old, targets in states.ALLOWED.items()} == ALLOWED_SNAPSHOT


def test_expected_table_covers_every_edge():
    assert set(EXPECTED_STATUS) == set(EDGES)


@pytest.mark.parametrize(("old", "new"), EDGES)
def test_every_edge_emits_one_event(old, new):
    event = status_event_for(old, new, None, None, None)
    assert event == {"status": EXPECTED_STATUS[(old, new)]}


@pytest.mark.parametrize("state", list(SessionState))
def test_a_state_that_did_not_change_emits_nothing(state):
    assert status_event_for(state, state, SNAP, None, FailureReason.AGENT_FAILED) is None


def test_strings_are_accepted_for_states():
    assert status_event_for("work", "suspending", None, None, None) == {"status": "falling_asleep"}


@pytest.mark.parametrize("reason", list(FailureReason))
def test_failed_carries_the_reason(reason):
    assert status_event_for(SessionState.WORK, SessionState.FAILED, None, None, reason) == {
        "status": "failed",
        "reason": reason.value,
    }
    assert status_event_for(SessionState.WORK, SessionState.FAILED, None, None, reason.value) == {
        "status": "failed",
        "reason": reason.value,
    }


def test_failed_without_a_reason_has_none():
    assert status_event_for(SessionState.WORK, SessionState.FAILED, None, None, None) == {"status": "failed"}


def test_a_reason_outside_the_enum_is_refused():
    with pytest.raises(ValueError):
        status_event_for(SessionState.WORK, SessionState.FAILED, None, None, "free text")


def test_only_failed_carries_a_reason():
    assert status_event_for(SessionState.WORK, SessionState.SUSPENDING, None, None, FailureReason.AGENT_FAILED) == {
        "status": "falling_asleep"
    }


def test_every_reason_has_a_fixed_message():
    assert set(FAILURE_MESSAGES) == set(FailureReason)
    assert all(isinstance(text, str) and text for text in FAILURE_MESSAGES.values())


def test_stopped_carries_continue_until():
    event = status_event_for(SessionState.STOPPING, SessionState.STOPPED, None, None, None, continue_until=UNTIL)
    assert event == {"status": "stopped", "continue_until": UNTIL.isoformat()}


def test_continue_until_is_only_for_stopped():
    assert status_event_for(SessionState.WORK, SessionState.STOPPING, None, None, None, continue_until=UNTIL) == {
        "status": "stopping"
    }


def test_lost_path_emits_recovering_with_snapshot_time():
    event = status_event_for(SessionState.WORK, SessionState.RESUMING, SNAP, None, None)
    assert event == {"status": "recovering", "snapshot_time": SNAP.isoformat()}


def test_recovery_completion_emits_working_recovered_with_snapshot_time():
    event = status_event_for(SessionState.RESUMING, SessionState.WORK, SNAP, LATER, None)
    assert event == {"status": "working", "reason": RECOVERED_REASON, "snapshot_time": SNAP.isoformat()}


def test_a_plain_wake_is_waking_even_with_stale_recovery_columns():
    # the snapshot time of an older recovery stays on the row; only the lost path's own write is "recovering"
    assert status_event_for(SessionState.SUSPENDED, SessionState.RESUMING, SNAP, None, None) == {"status": "waking"}
    assert status_event_for(SessionState.FAILED, SessionState.RESUMING, SNAP, None, None) == {"status": "waking"}
    assert status_event_for(SessionState.RESUMING, SessionState.WORK, None, None, None) == {"status": "working"}


def test_naive_times_are_read_as_utc():
    event = status_event_for(SessionState.WORK, SessionState.RESUMING, SNAP.replace(tzinfo=None), None, None)
    assert event == {"status": "recovering", "snapshot_time": SNAP.isoformat()}


def test_two_recoveries_in_a_row_each_show_recovering():
    second_snap = datetime(2026, 11, 1, 11, 0, tzinfo=UTC)
    first = [
        status_event_for(SessionState.WORK, SessionState.RESUMING, SNAP, None, None),
        status_event_for(SessionState.RESUMING, SessionState.WORK, SNAP, LATER, None),
    ]
    second = [
        status_event_for(SessionState.WORK, SessionState.RESUMING, second_snap, None, None),
        status_event_for(SessionState.RESUMING, SessionState.WORK, second_snap, LATER, None),
    ]
    assert [e["status"] for e in first + second] == ["recovering", "working", "recovering", "working"]
    assert second[0]["snapshot_time"] == second_snap.isoformat()


@pytest.mark.parametrize(
    ("snapshot", "recovered", "status"),
    [
        (SNAP, None, "recovering"),
        (SNAP, LATER, "waking"),
        (None, None, "waking"),
        (None, LATER, "waking"),
    ],
)
def test_status_of_resuming(snapshot, recovered, status):
    assert status_of(SessionState.RESUMING, snapshot, recovered) == status
    assert status_of(SessionState.RESUMING.value, snapshot, recovered) == status


@pytest.mark.parametrize("state", [s for s in SessionState if s != SessionState.RESUMING])
def test_recovery_columns_matter_only_for_resuming(state):
    assert status_of(state, SNAP, None) == status_of(state)


REVOKED = {"status": "stopped", "reason": "revoked"}


@pytest.mark.parametrize("new", [SessionState.STOPPED, SessionState.FAILED])
@pytest.mark.parametrize("old", list(SessionState))
def test_revoked_stop_says_revoked_without_a_window(old, new):
    # a revoked session ends as stopped with reason revoked, even for an unchanged state and with a window passed
    event = status_event_for(old, new, None, None, FailureReason.AGENT_FAILED, UNTIL, revoked=True)
    assert event == REVOKED


@pytest.mark.parametrize("new", [s for s in SessionState if s not in (SessionState.STOPPED, SessionState.FAILED)])
def test_revoked_move_to_any_other_state_emits_nothing(new):
    # no "stopping" (or other) note follows the revoke's "stopped"
    assert status_event_for(SessionState.WORK, new, None, None, None, revoked=True) is None


def test_revoked_shape_is_none_for_a_session_that_is_not_revoked():
    row = SimpleNamespace(revoked=False, revoked_at=None, state_since=SNAP)

    assert revoked_shape(row) is None


def test_revoked_shape_is_stopped_revoked_since_the_revoke():
    row = SimpleNamespace(revoked=True, revoked_at=LATER, state_since=SNAP)

    shape = revoked_shape(row)

    assert (shape.status, shape.stop_reason, shape.since) == ("stopped", "revoked", LATER)


def test_revoked_shape_falls_back_to_state_since_without_a_revoke_time():
    row = SimpleNamespace(revoked=True, revoked_at=None, state_since=SNAP)

    assert revoked_shape(row).since == SNAP
