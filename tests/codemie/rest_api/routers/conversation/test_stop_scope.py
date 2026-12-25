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

"""Focused FastAPI tests for ``POST /v1/conversations/{conversation_id}/stop`` scope handling."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.routers.conversation import send as send_router, streaming as streaming_router
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service.conversation import turn_senders

OWNER = User(id="u-owner", username="owner", name="Owner")


def _app() -> FastAPI:
    app = FastAPI()
    app.include_router(send_router.router, prefix="/v1")
    app.dependency_overrides[authenticate] = lambda: OWNER
    return app


class _StopOnlySender:
    def __init__(self) -> None:
        self.stopped: list[tuple[str, str]] = []

    async def stop(self, conversation_id, user, request):
        self.stopped.append((conversation_id, user.id))


class _InterruptibleSender(_StopOnlySender):
    def __init__(self) -> None:
        super().__init__()
        self.interrupted: list[tuple[str, str]] = []

    async def interrupt(self, conversation_id, user, request):
        self.interrupted.append((conversation_id, user.id))


@pytest.fixture
def stop_client(monkeypatch):
    row = Conversation(id="c-minion", conversation_id="c-minion", user_id=OWNER.id, initial_assistant_id="a-minion")
    monkeypatch.setattr(send_router, "own_conversation_for_write", lambda cid, user: (row, True))
    monkeypatch.setattr(streaming_router, "_abort_the_rest", lambda *_args, **_kwargs: None)
    chat = _StopOnlySender()
    minion = _InterruptibleSender()
    monkeypatch.setattr(turn_senders, "_DEFAULT", [chat])
    monkeypatch.setattr(turn_senders, "_SENDERS", {"CodeMinion": minion})
    return SimpleNamespace(client=TestClient(_app()), chat=chat, minion=minion)


@pytest.mark.parametrize("payload", [None, {}, {"scope": "session"}], ids=["no-body", "empty-body", "session"])
def test_stop_endpoint_session_scope_and_empty_body_calls_stop(stop_client, payload):
    kwargs = {"json": payload} if payload is not None else {}

    response = stop_client.client.post("/v1/conversations/c-minion/stop", **kwargs)

    assert response.status_code == 200
    assert stop_client.chat.stopped == [("c-minion", OWNER.id)]
    assert stop_client.minion.stopped == [("c-minion", OWNER.id)]
    assert stop_client.minion.interrupted == []


def test_stop_endpoint_turn_scope_calls_interrupt_and_falls_back_to_stop(stop_client):
    response = stop_client.client.post("/v1/conversations/c-minion/stop", json={"scope": "turn"})

    assert response.status_code == 200
    assert stop_client.minion.interrupted == [("c-minion", OWNER.id)]
    assert stop_client.minion.stopped == []
    assert stop_client.chat.stopped == [("c-minion", OWNER.id)]


def test_stop_endpoint_invalid_scope_returns_422(stop_client):
    response = stop_client.client.post("/v1/conversations/c-minion/stop", json={"scope": "invalid"})

    assert response.status_code == 422
    assert stop_client.chat.stopped == []
    assert stop_client.minion.stopped == []
    assert stop_client.minion.interrupted == []
