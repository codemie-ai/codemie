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

"""Quota policy: the thresholds, the UTC month boundary and which session states hold a concurrency slot.

``limits_for`` is the only reader of the thresholds, so project overrides can be added here. Customer Config
supplies the same limits for every project.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from codemie.configs import codeminions_limits as quotas
from codemie.rest_api.models.codeminions import SessionState

SECONDS_PER_HOUR = 3600

LIMIT_PENDING_MARGIN_SECONDS = (
    30  # seconds past the limit-stop grace a limit intent may stay pending before it is logged
)

DEFAULT_SIZE = "standard"


@dataclass(frozen=True)
class SizeFactors:
    """What a session size costs: ``compute_coefficient`` multiplies its seconds, ``concurrency_weight`` its slot."""

    compute_coefficient: float
    concurrency_weight: int


_SIZES = {DEFAULT_SIZE: SizeFactors(compute_coefficient=1, concurrency_weight=1)}  # TO-BE-CONFIRMED


def size_factors(size: str) -> SizeFactors:
    """The factors of ``size``; ValueError for a size that is not defined. Remove a size only after every row that
    carries it (sessions and usage) is migrated."""
    try:
        return _SIZES[size]
    except KeyError:
        raise ValueError(f"Unknown session size: {size!r}") from None


SLOT_HOLDING_STATES = frozenset(
    {
        SessionState.STARTING,
        SessionState.WORK,
        SessionState.SUSPENDING,
        SessionState.RESUMING,
        SessionState.STOPPING,
    }
)

# States billed as compute (a separate rule from slot holding: do not alias the two).
COMPUTE_STATES = frozenset(
    {
        SessionState.STARTING,
        SessionState.WORK,
        SessionState.SUSPENDING,
        SessionState.RESUMING,
        SessionState.STOPPING,
    }
)


@dataclass(frozen=True)
class Limits:
    project_concurrency: int
    member_concurrency: int
    project_compute_seconds: int
    member_compute_seconds: int
    warning_ratio: float
    user_live_max: int


def limits_for(project: str | None) -> Limits:  # noqa: ARG001  # every project gets the same limits for now
    """The thresholds that apply to ``project``; every project gets the same ones for now."""
    values = quotas.read_quotas()
    return Limits(
        project_concurrency=values[quotas.PROJECT_CONCURRENCY],
        member_concurrency=values[quotas.MEMBER_CONCURRENCY],
        project_compute_seconds=values[quotas.PROJECT_HOURS] * SECONDS_PER_HOUR,
        member_compute_seconds=values[quotas.MEMBER_HOURS] * SECONDS_PER_HOUR,
        warning_ratio=values[quotas.WARNING_PERCENT] / 100,
        user_live_max=values[quotas.USER_LIVE_MAX],
    )


def period_start(ts: datetime) -> datetime:
    """The first instant of the UTC month ``ts`` falls in, in ``ts``'s own tzinfo (naive stays naive)."""
    return ts.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def holds_slot(state: str, binding_open: bool) -> bool:
    """Whether a session occupies a concurrency slot: it is live, or a sandbox binding is still open."""
    return binding_open or state in SLOT_HOLDING_STATES


def as_utc(stamp: datetime) -> datetime:
    """``stamp`` as an aware UTC time; a naive one (the form the tables store) is read as UTC."""
    return stamp.astimezone(UTC) if stamp.tzinfo is not None else stamp.replace(tzinfo=UTC)


def utc_month_start(now: datetime) -> datetime:
    """The first instant of the UTC month ``now`` falls in, as an aware UTC time (``now`` naive is read as UTC)."""
    return period_start(as_utc(now))


class StopDecision(StrEnum):
    WAIT = "wait"
    STOP_QUIET = "stop_quiet"
    STOP_INTERRUPT = "stop_interrupt"


def stop_policy(
    session,  # noqa: ANN001  # any row with state and stop_requested_at
    now: datetime,
    grace_s: int,
    quiet: bool,
    has_foreground_turn: bool = True,
) -> StopDecision:
    """The only grace test for a limit stop. Pure: the caller computes ``quiet`` (``repo.is_quiet``) and
    ``has_foreground_turn`` (``repo.has_foreground_turn``) and stamps ``stop_requested_at`` first, so a null stamp
    waits when grace applies. A quiet or suspended session stops at once; a WORK session with no foreground turn
    (background work, pending deliveries, or background follow-up turns) interrupts immediately; a STARTING session or
    a WORK session with a foreground turn waits until ``stop_requested_at + grace_s``, then is interrupted."""
    if session.state == SessionState.STARTING:  # never stopped without the grace (the caller then re-checks the cap)
        if session.stop_requested_at is None or as_utc(now) < as_utc(session.stop_requested_at) + timedelta(
            seconds=grace_s
        ):
            return StopDecision.WAIT
        return StopDecision.STOP_INTERRUPT
    if quiet or session.state == SessionState.SUSPENDED:
        return StopDecision.STOP_QUIET
    if session.state != SessionState.WORK:
        return StopDecision.WAIT
    if not has_foreground_turn:
        return StopDecision.STOP_INTERRUPT
    if session.stop_requested_at is None or as_utc(now) < as_utc(session.stop_requested_at) + timedelta(
        seconds=grace_s
    ):
        return StopDecision.WAIT
    return StopDecision.STOP_INTERRUPT
