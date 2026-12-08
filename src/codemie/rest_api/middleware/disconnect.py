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

"""The client-disconnect hooks a request carries on its ``state``, and the detached copy a server-side turn runs on.

``install_disconnect_hooks`` is what the HTTP middleware sets on every request (``DISCONNECT_STATE``): the handler a
streaming route registers (``on_disconnect``), the task that waits for the disconnect and calls it
(``wait_for_disconnect``) and the registered handler (``disconnect_handler``). ``detached_request`` is a copy of a
request with the same attributes whose disconnect never comes: the generation of a server-side turn
(``assistant_turns``) runs through the same route handlers, whoever reads it. Both live here so a hook added to one is
added to the other (``test_disconnect_hooks`` checks they set the same attributes).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from starlette.requests import Request

DISCONNECT_STATE = ("disconnect_handler", "wait_for_disconnect", "on_disconnect")


def install_disconnect_hooks(request: Request) -> None:
    """Set the disconnect hooks on ``request.state`` (the middleware, for every request)."""

    async def wait_for_disconnect() -> None:
        while True:
            if await request.is_disconnected():
                break
            message = await request.receive()
            if message["type"] == "http.disconnect":
                break
        if request.state.disconnect_handler:
            request.state.disconnect_handler()

    def on_disconnect(handler: Callable[[], Any]) -> None:
        request.state.disconnect_handler = handler
        if request._is_disconnected:
            handler()

    request.state.disconnect_handler = None
    request.state.wait_for_disconnect = wait_for_disconnect
    request.state.on_disconnect = on_disconnect


def detached_request(request: Request) -> Request:
    """A copy of ``request`` whose disconnect never reaches the generation: the turn runs on the server, whoever reads
    it. The scope (headers, path, the request id) is kept; its state is a fresh copy with inert disconnect hooks."""

    async def receive() -> dict[str, Any]:
        await asyncio.Event().wait()  # never a disconnect
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = dict(request.scope)
    scope["state"] = dict(request.scope.get("state") or {})
    detached = Request(scope, receive)

    async def wait_for_disconnect() -> None:
        return None

    detached.state.disconnect_handler = None
    detached.state.wait_for_disconnect = wait_for_disconnect
    detached.state.on_disconnect = lambda handler: None  # noqa: ARG005 - signature fixed by the callback
    return detached
