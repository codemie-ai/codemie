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

"""A share recipient holds only a token: the share read and the token file download are theirs, every other route
with a conversation id refuses them and changes nothing (EPMCDME-19144)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from codemie.rest_api.main import app
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service.live_wake import hub as live_hub
from tests.codemie.rest_api.routers.conversation.test_read_before_expansion import ROUTES as BASE_ROUTES

client = TestClient(app)
OWNER = User(id="u-owner", username="owner", name="Owner")
RECIPIENT = User(id="u-recipient", username="recipient", name="Recipient")

EXTRA_ROUTES = [
    ("PUT", "/v1/conversations/c-1", {"name": "x"}),
    ("POST", "/v1/conversations/c-1/decisions", {"item_id": "i-1", "action": "allow"}),
    ("GET", "/v1/conversations/c-1/events", None),
    ("POST", "/v1/conversations/c-1/feedback", {"author": "user", "mark": "correct"}),
    ("POST", "/v1/conversations/c-1/messages", {"text": "x"}),
    ("GET", "/v1/conversations/c-1/state", None),
    ("POST", "/v1/conversations/c-1/stop", None),
    ("GET", "/v1/assistants/metrics/c-1", None),
]
ROUTES = BASE_ROUTES + EXTRA_ROUTES

# What the recipient may call: the share read and the token file download.
RECIPIENT_ALLOWED = {"/v1/share/conversations/{token}"}
# Refused in their own suite (tests/codemie/rest_api/routers/test_agent_workspace_refusals.py).
COVERED_ELSEWHERE = {"/v1/workspaces/conversations/{conversation_id}"}


@pytest.fixture
def as_recipient(monkeypatch):
    owned = Conversation(id="c-1", conversation_id="c-1", user_id=OWNER.id)
    monkeypatch.setattr(Conversation, "find_owner_ref", classmethod(lambda cls, id_: owned if id_ == "c-1" else None))
    monkeypatch.setattr(Conversation, "find_by_id", classmethod(lambda cls, id_: owned if id_ == "c-1" else None))
    monkeypatch.setattr(Conversation, "get_by_id", classmethod(lambda cls, id_: owned if id_ == "c-1" else None))
    # Rows are looked up by the caller's own user id: a recipient owns none.
    monkeypatch.setattr(
        Conversation,
        "get_by_fields",
        classmethod(lambda cls, fields: owned if fields.get("user_id") == OWNER.id else None),
    )
    monkeypatch.setattr(live_hub, "feed_live", lambda hub: True)
    app.dependency_overrides[authenticate] = lambda: RECIPIENT
    yield
    app.dependency_overrides = {}


@pytest.mark.parametrize(("method", "url", "body"), ROUTES)
def test_recipient_is_refused(as_recipient, method, url, body):
    response = client.request(method, url, json=body)

    assert response.status_code in (401, 403, 404), (response.status_code, response.text)


def _covered(path: str) -> bool:
    return any(path == template for template in _templates())


def _templates() -> set[str]:
    covered = set()
    for _, url, _ in ROUTES:
        path = url.split("?")[0]
        for route in app.routes:
            route_path = getattr(route, "path", "")
            if route_path.count("/") == path.count("/") and _matches(route_path, path):
                covered.add(route_path)
    return covered


def _matches(template: str, path: str) -> bool:
    return all(t == p or (t.startswith("{") and t.endswith("}")) for t, p in zip(template.split("/"), path.split("/")))


def test_every_conversation_route_is_in_the_table_or_allowed():
    """A new route with a conversation id fails here until it is added to the table above."""
    uncovered = []
    for route in app.routes:
        path = getattr(route, "path", "")
        if (
            "{conversation_id}" not in path
            or path.startswith("/v1/admin/")
            or path in RECIPIENT_ALLOWED | COVERED_ELSEWHERE
        ):
            continue
        if not _covered(path):
            uncovered.append(path)
    assert not uncovered
