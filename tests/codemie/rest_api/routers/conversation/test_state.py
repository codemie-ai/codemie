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

"""GET /v1/conversations/{conversation_id}/state: the ``conversation_state`` item ``/events`` sends, on demand (AC15)."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from codemie.rest_api.main import app
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service.conversation import assistant_turns, decisions, feed_sources, turns
from codemie.service.conversation.decisions import OpenItems, PendingDecision
from codemie.service.live_wake import hub as live_hub
from codemie.service.live_wake.hub import WakeHub

client = TestClient(app)
OWNER = User(id="u-owner", username="owner", name="Owner")
STRANGER = User(id="u-other", username="other", name="Other")
URL = "/v1/conversations/c-1/state"


@pytest.fixture
def as_user():
    def _as(user: User) -> None:
        app.dependency_overrides[authenticate] = lambda: user

    yield _as
    app.dependency_overrides = {}


@pytest.fixture(autouse=True)
def assistant_source(monkeypatch):
    """The assistant source over an idle turn row and no open decision."""
    monkeypatch.setattr(feed_sources, "_SOURCES", {"assistant": assistant_turns.AssistantFeedSource()})
    monkeypatch.setattr(turns, "read", lambda conversation_id: turns.TurnRow("c-1", None, None, None, False))
    monkeypatch.setattr(turns, "alive", lambda row: False)
    monkeypatch.setattr(
        decisions.DecisionService, "open_items", lambda self, conversation, reader: OpenItems([], None, 0.0)
    )
    monkeypatch.setattr(
        decisions.DecisionService, "closed_since", lambda self, conversation, reader, seen, db_now=None: []
    )


@pytest.fixture
def stored(monkeypatch):
    rows = {"c-1": Conversation(id="c-1", conversation_id="c-1", user_id=OWNER.id)}
    monkeypatch.setattr(Conversation, "find_owner_ref", classmethod(lambda cls, id_: rows.get(id_)))
    return rows


def test_an_idle_conversation_returns_the_idle_state_item(as_user, stored):
    as_user(OWNER)

    response = client.get(URL)

    assert response.status_code == 200
    body = response.json()
    assert body["type"] == "conversation_state"
    assert (body["state"]["reply"], body["state"]["can_stop"], body["state"]["input"]) == ("idle", False, "message")


def test_a_live_turn_returns_running(as_user, stored, monkeypatch):
    as_user(OWNER)
    row = turns.TurnRow("c-1", "r-1", "assistant", 7, False)
    monkeypatch.setattr(turns, "read", lambda conversation_id: row)
    monkeypatch.setattr(turns, "alive", lambda checked: checked is row)

    body = client.get(URL).json()

    assert body["state"]["reply"] == "running"
    assert body["state"]["sources"]["assistant"]["reply"] == "running"


def test_an_open_decision_returns_waiting(as_user, stored, monkeypatch):
    as_user(OWNER)
    pending = PendingDecision.model_construct(item_id="d-1", state="pending", expires_at=None)
    monkeypatch.setattr(
        decisions.DecisionService, "open_items", lambda self, conversation, reader: OpenItems([pending], None, 0.0)
    )

    assert client.get(URL).json()["state"]["reply"] == "waiting"


def test_the_state_equals_the_item_events_sends(as_user, stored, monkeypatch):
    """The same builder: the body is the JSON of the ``conversation_state`` event on a cursor-less stream."""
    from codemie.rest_api.routers.conversation import events as events_router  # noqa: PLC0415

    as_user(OWNER)
    monkeypatch.setattr(events_router, "STREAM_MAX_S", 0.0)
    monkeypatch.setattr(live_hub, "_hub", WakeHub())  # the feed is live
    row = turns.TurnRow("c-1", "r-1", "assistant", 7, False)
    monkeypatch.setattr(turns, "read", lambda conversation_id: row)
    monkeypatch.setattr(turns, "alive", lambda checked: checked is row)

    sent = next(
        line[len("data: ") :]
        for line in client.get("/v1/conversations/c-1/events").text.splitlines()
        if line.startswith("data: ")
    )

    assert client.get(URL).json() == json.loads(sent)


def test_a_missing_conversation_is_404(as_user, stored):
    as_user(OWNER)

    assert client.get("/v1/conversations/nope/state").status_code == 404


def test_a_foreign_conversation_is_404(as_user, stored):
    as_user(STRANGER)

    assert client.get(URL).status_code == 404
