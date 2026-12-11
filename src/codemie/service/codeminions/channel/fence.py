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


"""Send-path fence: a task-local predicate saying whether this pod may still talk to the router.

The session poller sets it for its task from the owner's lease deadlines; `ChannelClient` checks it before every
call, so a lapsed owner never reaches the transport. This is the first line of defence; cancelling the owner's tasks
is the second. Unset means allowed, so request-path sends (admin) are unaffected. The predicate is a view of the
owner's deadlines, never a copy. This module imports nothing from the client, routing or poller.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_FENCE: ContextVar[Callable[[], bool] | None] = ContextVar("codeminions_fence", default=None)


class OwnershipLapsed(Exception):
    """Local stop: this pod's lease deadline passed. Not a router answer."""


@contextmanager
def fenced(may_send: Callable[[], bool]) -> Iterator[None]:
    token = _FENCE.set(may_send)
    try:
        yield
    finally:
        _FENCE.reset(token)


def may_send() -> bool:
    """True when no fence is set; otherwise the predicate's current value."""
    predicate = _FENCE.get()
    return True if predicate is None else bool(predicate())


def check() -> None:
    if not may_send():
        raise OwnershipLapsed("ownership lapsed: lease deadline passed")
