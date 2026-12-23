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

"""Stop policy: the single grace test deciding whether a limit stop waits, stops quietly or interrupts."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from codemie.rest_api.models.codeminions import SessionState
from codemie.service.codeminions.quota.policy import StopDecision, as_utc, stop_policy

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
GRACE_S = 600


def _session(state: SessionState, stop_requested_at: datetime | None):
    return SimpleNamespace(state=state, stop_requested_at=stop_requested_at)


@pytest.mark.parametrize(
    ("state", "stop_requested_at", "quiet", "expected"),
    [
        (SessionState.WORK, NOW - timedelta(seconds=1), True, StopDecision.STOP_QUIET),
        (SessionState.WORK, None, True, StopDecision.STOP_QUIET),
        (SessionState.SUSPENDED, None, False, StopDecision.STOP_QUIET),
        (SessionState.SUSPENDED, NOW - timedelta(hours=1), False, StopDecision.STOP_QUIET),
        (SessionState.WORK, NOW - timedelta(seconds=GRACE_S - 1), False, StopDecision.WAIT),
        (SessionState.WORK, NOW, False, StopDecision.WAIT),
        (SessionState.WORK, NOW - timedelta(seconds=GRACE_S), False, StopDecision.STOP_INTERRUPT),
        (SessionState.WORK, NOW - timedelta(seconds=GRACE_S + 1), False, StopDecision.STOP_INTERRUPT),
        (SessionState.WORK, None, False, StopDecision.WAIT),
        (SessionState.STARTING, NOW - timedelta(hours=1), True, StopDecision.STOP_INTERRUPT),
        (SessionState.STARTING, NOW - timedelta(seconds=1), True, StopDecision.WAIT),
        (SessionState.STARTING, None, True, StopDecision.WAIT),
        (SessionState.STARTING, NOW - timedelta(seconds=1), False, StopDecision.WAIT),
    ],
)
def test_stop_policy_table(state, stop_requested_at, quiet, expected):
    assert stop_policy(_session(state, stop_requested_at), NOW, GRACE_S, quiet) == expected


def test_stop_policy_zero_grace_interrupts_at_stamp():
    assert stop_policy(_session(SessionState.WORK, NOW), NOW, 0, False) == StopDecision.STOP_INTERRUPT


@pytest.mark.parametrize(
    ("stamp", "now"),
    [
        (NOW.replace(tzinfo=None) - timedelta(seconds=GRACE_S), NOW),  # naive stamp, aware now
        (NOW - timedelta(seconds=GRACE_S), NOW.replace(tzinfo=None)),  # aware stamp, naive now
        (NOW.replace(tzinfo=None) - timedelta(seconds=GRACE_S), NOW.replace(tzinfo=None)),
    ],
)
def test_stop_policy_accepts_mixed_naive_and_aware_times(stamp, now):
    assert stop_policy(_session(SessionState.WORK, stamp), now, GRACE_S, False) == StopDecision.STOP_INTERRUPT


def test_stop_policy_mixed_times_still_wait_inside_the_grace():
    stamp = NOW.replace(tzinfo=None) - timedelta(seconds=GRACE_S - 1)
    assert stop_policy(_session(SessionState.WORK, stamp), NOW, GRACE_S, False) == StopDecision.WAIT


def test_as_utc_reads_a_naive_time_as_utc_and_keeps_an_aware_one():
    naive = datetime(2026, 12, 21, 12, 0)
    assert as_utc(naive) == NOW
    assert as_utc(naive).tzinfo is UTC
    assert as_utc(NOW) is NOW
