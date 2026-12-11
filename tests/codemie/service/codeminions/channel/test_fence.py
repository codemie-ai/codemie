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


"""The send-path fence: a task-local may-send predicate that stops calls once ownership lapsed (AR-8)."""

from __future__ import annotations

import asyncio

import pytest

from codemie.service.codeminions.channel import fence
from codemie.service.codeminions.channel.errors import ChannelError


def test_unset_fence_allows_and_check_passes():
    assert fence.may_send() is True
    fence.check()


def test_fenced_true_allows():
    with fence.fenced(lambda: True):
        assert fence.may_send() is True
        fence.check()


def test_fenced_false_blocks_and_check_raises_a_plain_exception():
    with fence.fenced(lambda: False):
        assert fence.may_send() is False
        with pytest.raises(fence.OwnershipLapsed) as raised:
            fence.check()
    assert not isinstance(raised.value, ChannelError)
    assert isinstance(raised.value, Exception)


def test_fence_resets_after_the_context_exits_even_on_error():
    with pytest.raises(RuntimeError):
        with fence.fenced(lambda: False):
            raise RuntimeError("boom")
    assert fence.may_send() is True


def test_nested_fence_restores_the_outer_one():
    with fence.fenced(lambda: True):
        with fence.fenced(lambda: False):
            assert fence.may_send() is False
        assert fence.may_send() is True


def test_predicate_is_a_live_view_not_a_copy():
    state = {"ok": True}
    with fence.fenced(lambda: state["ok"]):
        assert fence.may_send() is True
        state["ok"] = False
        assert fence.may_send() is False


@pytest.mark.asyncio
async def test_fence_is_task_local():
    async def fenced_task(allowed: bool, seen: list[bool]):
        with fence.fenced(lambda: allowed):
            await asyncio.sleep(0)
            seen.append(fence.may_send())

    async def bare_task(seen: list[bool]):
        await asyncio.sleep(0)
        seen.append(fence.may_send())

    blocked, allowed, bare = [], [], []
    await asyncio.gather(fenced_task(False, blocked), fenced_task(True, allowed), bare_task(bare))
    assert (blocked, allowed, bare) == ([False], [True], [True])
