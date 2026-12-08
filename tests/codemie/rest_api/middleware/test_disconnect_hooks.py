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

"""The disconnect hooks: the middleware's and the detached copy a server-side turn runs on set the same request state
attributes (review AR-5), and the detached copy never disconnects."""

from __future__ import annotations

import asyncio

import pytest
from starlette.requests import Request

from codemie.rest_api.middleware.disconnect import DISCONNECT_STATE, detached_request, install_disconnect_hooks


def _request(state: dict | None = None) -> Request:
    async def receive() -> dict:
        return {"type": "http.disconnect"}

    scope = {"type": "http", "method": "POST", "path": "/x", "headers": [], "state": dict(state or {})}
    return Request(scope, receive)


def _hooks(request: Request) -> set[str]:
    return set(request.scope["state"]) - {"uuid"}


def test_the_middleware_and_the_detached_copy_set_the_same_attributes():
    middleware = _request({"uuid": "r-1"})
    install_disconnect_hooks(middleware)

    detached = detached_request(_request({"uuid": "r-1"}))

    assert _hooks(middleware) == _hooks(detached) == set(DISCONNECT_STATE)


def test_the_detached_copy_keeps_the_request_id_and_scope_but_not_the_state_object():
    original = _request({"uuid": "r-1"})
    install_disconnect_hooks(original)

    detached = detached_request(original)

    assert detached.state.uuid == "r-1"
    assert detached.scope["path"] == "/x"
    assert detached.state.on_disconnect is not original.state.on_disconnect


@pytest.mark.asyncio
async def test_the_detached_copy_never_reports_a_disconnect():
    called: list[str] = []
    detached = detached_request(_request())
    detached.state.on_disconnect(lambda: called.append("handler"))

    await detached.state.wait_for_disconnect()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(detached.receive(), 0.05)
    assert called == []


@pytest.mark.asyncio
async def test_the_middleware_hooks_call_the_handler_on_disconnect():
    called: list[str] = []
    request = _request()
    install_disconnect_hooks(request)
    request.state.on_disconnect(lambda: called.append("handler"))

    await request.state.wait_for_disconnect()

    assert called == ["handler"]
