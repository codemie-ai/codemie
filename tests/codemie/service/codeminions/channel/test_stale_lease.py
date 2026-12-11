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

"""The owner lease epoch on the wire (contract 257a937): ``lease_epoch`` on every ``hello`` and message, and the two
``409 stale_lease`` branches decided by the lease row (user decision "Failure with alarm")."""

from __future__ import annotations

import pytest
from sqlalchemy import delete
from sqlmodel import Session

from codemie.repository.codeminions_lease_repository import LeaseLost, OwnerToken, writing_as_owner
from codemie.rest_api.models.codeminions import CodeMinionsOwnerLease, OutboxState, SessionState, utcnow
from codemie.service.codeminions.channel import hello as hello_module
from codemie.service.codeminions.channel.errors import StaleLease
from codemie.service.codeminions.channel.hello import HelloOutcome, stale_lease_impossible
from codemie.repository.codeminions_lease_repository import LeaseRow
from tests.codemie.service.codeminions.channel.test_hello import World, engine, kms, router  # noqa: F401 - fixtures

pytestmark = pytest.mark.asyncio

POD = "pod-a"


@pytest.fixture
def world(engine, router):  # noqa: F811 - the fixtures above
    return World(engine, router)


def _lease(world: World, owner: str, epoch: int) -> None:
    with Session(world.engine) as db:
        db.exec(delete(CodeMinionsOwnerLease).where(CodeMinionsOwnerLease.session_id == world.sid))
        db.add(CodeMinionsOwnerLease(session_id=world.sid, owner_id=owner, expires_at=utcnow(), epoch=epoch))
        db.commit()


def _as(world: World, epoch: int, owner: str = POD):
    return writing_as_owner(OwnerToken(world.sid, owner, epoch=lambda: epoch))


async def test_hello_and_messages_carry_the_owner_epoch_in_its_poll_task(world):
    _lease(world, POD, 4)
    world.open_position([])
    world.add("m-1")
    with _as(world, 4):
        assert await world.runner.run_hello(world.sid, takeover=True) == HelloOutcome.CLAIMED
        await world.channel.deliver(world.sid)

    [hello] = world.host.calls_of("hello")
    [message] = world.host.calls_of("messages")
    assert hello.body["lease_epoch"] == message.body["lease_epoch"] == 4
    assert all("lease_epoch" not in (c.body or {}) for c in world.host.calls_of("ack"))
    assert world.host.lease_epoch == 4


async def test_a_delivery_off_the_poll_task_carries_the_lease_rows_epoch(world):
    _lease(world, "pod-b", 6)
    world.open_position([])
    world.add("m-1")

    await world.channel.deliver(world.sid)

    assert world.host.calls_of("messages")[0].body["lease_epoch"] == 6
    assert world.states() == {"m-1": OutboxState.ACCEPTED}


async def test_a_session_with_no_lease_row_sends_epoch_one(world):
    world.open_position([])
    world.add("m-1")

    await world.channel.deliver(world.sid)

    assert world.host.calls_of("messages")[0].body["lease_epoch"] == 1


async def test_an_owner_that_dropped_its_lease_sends_nothing(world):
    world.open_position([])
    world.add("m-1")
    with writing_as_owner(OwnerToken(world.sid, POD, epoch=lambda: None)), pytest.raises(LeaseLost):
        await world.channel.deliver(world.sid)

    assert world.host.calls_of("messages") == []
    assert world.states() == {"m-1": OutboxState.PENDING}


async def test_confirmed_stale_lease_on_hello_backs_off_quietly(world):
    """The row shows another owner: the lease is lost. No retry, no Host moved, no failure, no hello due."""
    _lease(world, "pod-b", 5)
    world.open_position([])
    world.host.lease_epoch = 5
    with _as(world, 3):
        outcome = await world.runner.run_hello(world.sid, takeover=True)

    assert outcome == HelloOutcome.LOST
    assert len(world.host.calls_of("hello")) == 1
    assert world.session().state == SessionState.WORK
    assert world.position().generation == 1


async def test_confirmed_stale_lease_on_a_send_leaves_the_row_pending(world):
    """A delivery off the poll task sent the row's epoch, which a newer owner's hello has since passed on the host."""
    _lease(world, "pod-b", 3)
    world.open_position([])
    world.host.lease_epoch = 5
    world.add("m-1")

    result = await world.channel.deliver(world.sid)

    assert isinstance(result.error, StaleLease)
    assert (result.error.sent_epoch, result.error.lease_epoch) == (3, 5)
    assert await world.runner.on_stale_lease(world.sid, result.error) == HelloOutcome.LOST
    assert world.states() == {"m-1": OutboxState.PENDING}
    assert world.session().state == SessionState.WORK


async def test_impossible_stale_lease_fails_the_session_with_an_alarm(world, monkeypatch):
    """The row still shows this pod at the epoch it sent, yet the host has accepted a higher one."""
    metrics, errors = [], []
    monkeypatch.setattr(
        hello_module.BaseMonitoringService, "send_count_metric", lambda name, **kw: metrics.append((name, kw))
    )
    monkeypatch.setattr(hello_module.logger, "error", errors.append)
    _lease(world, POD, 3)
    world.open_position([])
    world.host.lease_epoch = 9
    with _as(world, 3):
        outcome = await world.runner.run_hello(world.sid, takeover=True)

    assert outcome == HelloOutcome.FAILED
    assert world.session().state == SessionState.FAILED
    assert [name for name, _ in metrics] == [hello_module.STALE_LEASE_IMPOSSIBLE_METRIC]
    assert metrics[0][1]["attributes"] == {"session": world.sid}
    [line] = errors
    assert world.sid in line and "sent_epoch=3" in line and "host_epoch=9" in line and "lease_epoch=3" in line


@pytest.mark.parametrize(
    ("row", "sent", "host", "impossible"),
    [
        (None, 3, 5, False),  # no row: nobody holds it
        (LeaseRow("pod-b", 5), 3, 5, False),  # another owner
        (LeaseRow(POD, 4), 3, 5, False),  # this pod, re-claimed above its view and still below the host
        (LeaseRow(POD, 3), 3, 5, True),  # this pod at the epoch sent: the session's epoch went back
        (LeaseRow(POD, 5), 3, 5, True),  # this pod at the host's epoch: the host should have taken it
        (LeaseRow(POD, 7), 3, 5, True),  # this pod above the host's epoch
    ],
)
def test_the_lease_row_decides_confirmed_or_impossible(row, sent, host, impossible):
    assert stale_lease_impossible(row, POD, sent, host) is impossible


def test_no_owner_in_context_is_never_impossible():
    assert stale_lease_impossible(LeaseRow(POD, 3), None, 3, 5) is False
