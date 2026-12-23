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

"""Quota policy: the thresholds, the UTC month boundary and which session states hold a concurrency slot."""

from datetime import UTC, datetime

import pytest

from codemie.configs import config
from codemie.rest_api.models.codeminions import SessionState
from codemie.service.codeminions.quota.policy import (
    DEFAULT_SIZE,
    Limits,
    SizeFactors,
    holds_slot,
    limits_for,
    period_start,
    size_factors,
    utc_month_start,
    SLOT_HOLDING_STATES,
    COMPUTE_STATES,
)


def test_limits_for_returns_the_four_thresholds():
    limits = limits_for("demo")

    assert limits == Limits(
        project_concurrency=10,
        member_concurrency=3,
        project_compute_seconds=1000 * 3600,
        member_compute_seconds=200 * 3600,
        warning_ratio=0.8,
        user_live_max=config.CODEMINIONS_USER_LIVE_MAX,
    )


def test_period_start_mid_month():
    ts = datetime(2026, 12, 16, 10, 30, 5, tzinfo=UTC)

    assert period_start(ts) == datetime(2026, 12, 1, tzinfo=UTC)


def test_period_start_last_second_of_month():
    ts = datetime(2026, 2, 28, 23, 59, 59, tzinfo=UTC)

    assert period_start(ts) == datetime(2026, 2, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    ("state", "binding_open", "expected"),
    [
        (SessionState.STARTING, False, True),
        (SessionState.WORK, False, True),
        (SessionState.SUSPENDING, False, True),
        (SessionState.RESUMING, False, True),
        (SessionState.STOPPING, False, True),
        (SessionState.SUSPENDED, False, False),
        (SessionState.STOPPED, False, False),
        (SessionState.FAILED, False, False),
        (SessionState.STARTING, True, True),
        (SessionState.WORK, True, True),
        (SessionState.SUSPENDING, True, True),
        (SessionState.RESUMING, True, True),
        (SessionState.STOPPING, True, True),
        (SessionState.SUSPENDED, True, True),
        (SessionState.STOPPED, True, True),
        (SessionState.FAILED, True, True),
    ],
)
def test_holds_slot(state, binding_open, expected):
    assert holds_slot(state, binding_open) is expected


def test_size_factors_of_the_default_size():
    assert size_factors(DEFAULT_SIZE) == SizeFactors(compute_coefficient=1, concurrency_weight=1)


def test_size_factors_of_an_unknown_size_raises():
    with pytest.raises(ValueError, match="nope"):
        size_factors("nope")


def test_compute_states_are_the_billed_states_and_exclude_suspended():
    from codemie.service.codeminions.quota.policy import COMPUTE_STATES

    assert {
        SessionState.STARTING,
        SessionState.WORK,
        SessionState.SUSPENDING,
        SessionState.RESUMING,
        SessionState.STOPPING,
    } == COMPUTE_STATES
    assert SessionState.SUSPENDED not in COMPUTE_STATES


def test_utc_month_start_normalises_naive_and_offset_times():
    from datetime import timedelta, timezone

    expected = datetime(2026, 12, 1, tzinfo=UTC)
    assert utc_month_start(datetime(2026, 12, 16, 10, 5)) == expected
    assert utc_month_start(datetime(2027, 1, 1, 1, 0, tzinfo=timezone(timedelta(hours=2)))) == expected


def _held_by_sql(state: SessionState) -> bool:
    """Whether ``held_weight`` counts a session in ``state`` that has no binding (the SQL mirror of holds_slot)."""
    from sqlmodel import Session, SQLModel

    from codemie.rest_api.models.codeminions import (
        CodeMinionsBinding,
        CodeMinionsSession,
        CodeMinionsSessionSnapshot,
        SessionPhase,
    )
    from codemie.service.codeminions.quota.admission import held_weight
    from tests.codemie.sqlite_harness import constrained_sqlite_engine

    engine = constrained_sqlite_engine()
    try:
        SQLModel.metadata.create_all(
            engine,
            tables=[CodeMinionsSession.__table__, CodeMinionsBinding.__table__, CodeMinionsSessionSnapshot.__table__],
        )
        with Session(engine) as db:
            db.add(
                CodeMinionsSession(
                    size="standard",
                    user_id="u",
                    task="t",
                    configuration={},
                    project="p",
                    state=state,
                    phase=SessionPhase.SETUP if state == SessionState.STARTING else SessionPhase.WORK,
                )
            )
            db.commit()
            return bool(held_weight(db, "p"))
    finally:
        engine.dispose()


@pytest.mark.parametrize("state", list(SessionState))
def test_every_state_is_pinned_across_the_slot_and_compute_state_sets(state):
    from codemie.service.codeminions.quota.enforcement import _EXHAUSTED_STATES
    from codemie.repository.codeminions_session_repository import STOP_INTENT_STATES

    holding = state in {"starting", "work", "suspending", "resuming", "stopping"}
    assert holds_slot(state, False) is holding
    assert (state in SLOT_HOLDING_STATES) is holding
    assert (state in COMPUTE_STATES) is holding
    assert _held_by_sql(state) is holding
    # exhausted and stop-intent states: live or suspended ones; a stopping, stopped or failed session is never stopped
    stoppable = state in {"starting", "work", "suspending", "resuming", "suspended"}
    assert (state in _EXHAUSTED_STATES) is stoppable
    assert (state in STOP_INTENT_STATES) is stoppable
