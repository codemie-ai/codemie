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


"""The workspace send's admission limit: bounded concurrency, a queue time, and no leaked slots."""

import asyncio
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from codemie.configs.config import Config
from codemie.core.hosted_applications.errors import HostedApplicationError
from codemie.service.hosted_applications import send_admission


@pytest.fixture
def settings(monkeypatch):
    values = SimpleNamespace(HOSTED_APPS_WORKSPACE_SEND_MAX_CONCURRENT=2, HOSTED_APPS_WORKSPACE_SEND_QUEUE_SECONDS=5)
    monkeypatch.setattr(send_admission, "config", values)
    monkeypatch.setattr(send_admission, "_slots", send_admission._Slots())
    return values


def test_the_defaults_allow_two_sends_and_a_thirty_second_queue():
    assert Config.model_fields["HOSTED_APPS_WORKSPACE_SEND_MAX_CONCURRENT"].default == 2
    assert Config.model_fields["HOSTED_APPS_WORKSPACE_SEND_QUEUE_SECONDS"].default == 30


@pytest.mark.parametrize(
    "name", ["HOSTED_APPS_WORKSPACE_SEND_MAX_CONCURRENT", "HOSTED_APPS_WORKSPACE_SEND_QUEUE_SECONDS"]
)
def test_the_limits_must_be_positive(name):
    with pytest.raises(ValidationError):
        Config(**{name: 0})


@pytest.mark.asyncio
async def test_never_more_sends_than_the_limit_run_at_once(settings):
    running = peak = 0

    async def send():
        nonlocal running, peak
        async with send_admission.admitted():
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.01)
            running -= 1

    await asyncio.gather(*(send() for _ in range(8)))
    assert peak == 2 and running == 0


@pytest.mark.asyncio
async def test_a_waiting_send_starts_once_a_slot_frees(settings):
    settings.HOSTED_APPS_WORKSPACE_SEND_MAX_CONCURRENT = 1
    release = asyncio.Event()
    started = asyncio.Event()

    async def holder():
        async with send_admission.admitted():
            started.set()
            await release.wait()

    async def waiter():
        async with send_admission.admitted():
            return "ran"

    first = asyncio.create_task(holder())
    await started.wait()
    second = asyncio.create_task(waiter())
    await asyncio.sleep(0.02)
    assert not second.done()
    release.set()
    assert await second == "ran"
    await first


@pytest.mark.asyncio
async def test_a_send_that_waits_past_the_queue_time_is_refused_as_busy(settings):
    settings.HOSTED_APPS_WORKSPACE_SEND_MAX_CONCURRENT = 1
    settings.HOSTED_APPS_WORKSPACE_SEND_QUEUE_SECONDS = 0.05
    release = asyncio.Event()
    started = asyncio.Event()

    async def holder():
        async with send_admission.admitted():
            started.set()
            await release.wait()

    first = asyncio.create_task(holder())
    await started.wait()
    with pytest.raises(HostedApplicationError) as error:
        async with send_admission.admitted():
            pytest.fail("a busy process must not admit the send")
    assert (error.value.status, error.value.code) == (429, "SEND_BUSY")
    release.set()
    await first


@pytest.mark.asyncio
async def test_a_failing_send_gives_its_slot_back(settings):
    settings.HOSTED_APPS_WORKSPACE_SEND_MAX_CONCURRENT = 1
    settings.HOSTED_APPS_WORKSPACE_SEND_QUEUE_SECONDS = 0.05
    for _ in range(3):
        with pytest.raises(RuntimeError):
            async with send_admission.admitted():
                raise RuntimeError("the send failed")
    async with send_admission.admitted():
        pass


@pytest.mark.asyncio
async def test_a_cancelled_waiter_leaves_the_slots_intact(settings):
    settings.HOSTED_APPS_WORKSPACE_SEND_MAX_CONCURRENT = 1
    release = asyncio.Event()
    started = asyncio.Event()

    async def holder():
        async with send_admission.admitted():
            started.set()
            await release.wait()

    async def waiter():
        async with send_admission.admitted():
            pytest.fail("cancelled before it was admitted")

    first = asyncio.create_task(holder())
    await started.wait()
    second = asyncio.create_task(waiter())
    await asyncio.sleep(0.02)
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second
    release.set()
    await first
    async with send_admission.admitted():
        pass


@pytest.mark.asyncio
async def test_a_changed_limit_applies_to_the_next_send(settings):
    async with send_admission.admitted():
        pass
    settings.HOSTED_APPS_WORKSPACE_SEND_MAX_CONCURRENT = 3
    running = peak = 0

    async def send():
        nonlocal running, peak
        async with send_admission.admitted():
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.01)
            running -= 1

    await asyncio.gather(*(send() for _ in range(9)))
    assert peak == 3
