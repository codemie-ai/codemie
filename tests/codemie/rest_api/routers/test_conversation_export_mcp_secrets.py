# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

"""The JSON conversation export never carries inline MCP secrets of the exported assistants."""

import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from codemie.rest_api.main import app
from codemie.rest_api.models.assistant import Assistant, MCPServerDetails
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User

MASK = "********"
H = {"Authorization": "Bearer t"}
EXPORT_PATH = "/v1/conversations/c1/export?export_format=json"
HEADER_SECRET = "Bearer header-secret-value"
ENV_SECRET = "env-secret-value"
TOKEN_SECRET = "auth-token-secret-value"
CLIENT_SECRET = "client-secret-value"
SETTINGS_SECRET = "settings-secret-value"
CONNECT_SECRET = "connect-secret-value"
REAL_VALUES = (HEADER_SECRET, ENV_SECRET, TOKEN_SECRET, CLIENT_SECRET, SETTINGS_SECRET, CONNECT_SECRET)


def _server(name: str = "srv") -> MCPServerDetails:
    return MCPServerDetails.model_validate(
        {
            "name": name,
            "config": {
                "url": "https://mcp.example.com/sse",
                "headers": {"Authorization": HEADER_SECRET},
                "env": {"API_KEY": ENV_SECRET, "HOST": "plain-host"},
                "auth_token": TOKEN_SECRET,
                "auth_config": {
                    "token_url": "https://auth.example.com/token",
                    "client_id": "client-id",
                    "client_secret": CLIENT_SECRET,
                },
            },
            "settings": {
                "project_name": "p",
                "credential_type": "Jira",
                "credential_values": [{"key": "TOK", "value": SETTINGS_SECRET}],
            },
            "mcp_connect_auth_token": {
                "project_name": "p",
                "credential_type": "Jira",
                "credential_values": [{"key": "CT", "value": CONNECT_SECRET}],
            },
        }
    )


def _assistant(assistant_id: str, servers: list[MCPServerDetails] | None) -> Assistant:
    return Assistant(
        id=assistant_id,
        name=assistant_id,
        description="d",
        system_prompt="prompt",
        project="p",
        mcp_servers=servers or [],
    )


@pytest.fixture(autouse=True)
def override_dependency():
    app.dependency_overrides[authenticate] = lambda: User(id="123", username="testuser", name="Test User")
    yield
    app.dependency_overrides = {}


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def conversation():
    return Conversation(id="c1", conversation_id="c1", name="Conv", assistant_ids=["a-1", "a-2"], history=[])


def _export(client, conversation, assistants, path=EXPORT_PATH):
    with (
        patch("codemie.rest_api.models.conversation.Conversation.find_by_id", return_value=conversation),
        patch("codemie.rest_api.models.conversation.Conversation.get_by_id", return_value=conversation),
        patch("codemie.core.ability.Ability.can", return_value=True),
        patch("codemie.rest_api.models.assistant.Assistant.get_by_ids", return_value=assistants),
    ):
        return client.get(path, headers=H)


def test_json_export_masks_every_mcp_secret_kind(client, conversation):
    resp = _export(client, conversation, [_assistant("a-1", [_server()])])

    assert resp.status_code == 200
    for value in REAL_VALUES:
        assert value not in resp.text
    server = json.loads(resp.content)["assistants"][0]["mcp_servers"][0]
    assert server["config"]["headers"] == {"Authorization": MASK}
    assert server["config"]["env"] == {"API_KEY": MASK, "HOST": MASK}
    assert server["config"]["auth_token"] == MASK
    assert server["config"]["auth_config"]["client_secret"] == MASK
    assert server["settings"]["credential_values"] == [{"key": "TOK", "value": MASK}]
    assert server["mcp_connect_auth_token"]["credential_values"] == [{"key": "CT", "value": MASK}]


def test_json_export_keeps_non_secret_fields(client, conversation):
    resp = _export(client, conversation, [_assistant("a-1", [_server()])])

    server = json.loads(resp.content)["assistants"][0]["mcp_servers"][0]
    assert server["name"] == "srv"
    assert server["config"]["url"] == "https://mcp.example.com/sse"
    assert server["config"]["auth_config"]["token_url"] == "https://auth.example.com/token"
    assert server["config"]["auth_config"]["client_id"] == "client-id"


def test_json_export_masks_every_exported_assistant(client, conversation):
    resp = _export(client, conversation, [_assistant("a-1", [_server("one")]), _assistant("a-2", [_server("two")])])

    assistants = json.loads(resp.content)["assistants"]
    assert [a["mcp_servers"][0]["name"] for a in assistants] == ["one", "two"]
    for value in REAL_VALUES:
        assert value not in resp.text


def test_json_export_does_not_touch_the_loaded_assistant(client, conversation):
    assistant = _assistant("a-1", [_server()])

    _export(client, conversation, [assistant])

    assert assistant.mcp_servers[0].config.headers == {"Authorization": HEADER_SECRET}
    assert assistant.mcp_servers[0].config.auth_token == TOKEN_SECRET


def test_json_export_without_mcp_servers_is_unchanged(client, conversation):
    resp = _export(client, conversation, [_assistant("a-1", None)])

    assert resp.status_code == 200
    assert json.loads(resp.content)["assistants"][0]["mcp_servers"] == []


def test_paginated_json_export_masks_too(client, conversation):
    assistants = [_assistant("a-1", [_server()])]
    with patch(
        "codemie.service.conversation_service.ConversationService.get_conversation_history_slice",
        return_value=(conversation, 0, None, None),
    ):
        resp = _export(client, conversation, assistants, path=EXPORT_PATH + "&page=0&per_page=10")

    assert resp.status_code == 200
    for value in REAL_VALUES:
        assert value not in resp.text
