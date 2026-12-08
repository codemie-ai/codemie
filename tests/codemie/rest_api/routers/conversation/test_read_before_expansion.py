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

"""The conversation routes check the Ability on the raw row before any expanding load (history expansion reads
session events and writes the fold cache), so a user without access never makes the server fold another user's
reference turns."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from codemie.rest_api.main import app
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service.conversation import history_materializer
from codemie.service.conversation_service import ConversationService

client = TestClient(app)
OWNER = User(id="u-owner", username="owner", name="Owner")
STRANGER = User(id="u-other", username="other", name="Other")

ROUTES = [
    ("GET", "/v1/conversations/c-1", None),
    ("GET", "/v1/conversations/c-1?page=0&per_page=5", None),
    ("GET", "/v1/conversations/c-1/files", None),
    ("DELETE", "/v1/conversations/c-1", None),
    ("DELETE", "/v1/conversations/c-1/history/0", None),
    ("DELETE", "/v1/conversations/c-1/history", None),
    ("PUT", "/v1/conversations/c-1/history/0", {"message": "x"}),
    ("POST", "/v1/conversations/c-1/finish", None),
    ("PUT", "/v1/conversations/c-1/history", {"assistant_id": "a", "history": [{"role": "User", "message": "x"}]}),
    ("GET", "/v1/conversations/c-1/history/0/0/export?export_format=pdf", None),
    ("POST", "/v1/conversations/c-1/abort", None),
    ("GET", "/v1/conversations/c-1/stream", None),
    ("GET", "/v1/conversations/c-1/export", None),
    ("GET", "/v1/conversations/c-1/export?page=0", None),
    ("PUT", "/v1/conversations/c-1/messages/0/output", {"output": "x", "state_id": "s"}),
]


@pytest.fixture
def loaders(monkeypatch):
    """The raw row belongs to OWNER; every expanding loader records its calls."""
    owned = Conversation(id="c-1", conversation_id="c-1", user_id=OWNER.id)
    monkeypatch.setattr(Conversation, "find_owner_ref", classmethod(lambda cls, id_: owned if id_ == "c-1" else None))
    calls = MagicMock()
    monkeypatch.setattr(Conversation, "find_by_id", classmethod(lambda cls, id_: calls.find_by_id(id_)))
    monkeypatch.setattr(Conversation, "get_by_id", classmethod(lambda cls, id_: calls.get_by_id(id_)))
    monkeypatch.setattr(
        ConversationService, "get_conversation_history_slice", classmethod(lambda cls, **kw: calls.slice(**kw))
    )
    monkeypatch.setattr(history_materializer, "materialize", calls.materialize)
    app.dependency_overrides[authenticate] = lambda: STRANGER
    yield calls
    app.dependency_overrides = {}


@pytest.mark.parametrize(("method", "url", "body"), ROUTES)
def test_a_user_without_access_is_refused_before_any_expanding_load(loaders, method, url, body):
    response = client.request(method, url, json=body)

    # Each route keeps its own refusal: 401 "Access denied" on most, 403 on finish
    assert response.status_code in (401, 403), response.text
    assert response.json()["error"]["message"] == "Access denied"
    assert loaders.mock_calls == []
