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

"""Tests for the /assistants/mcp/test endpoint with masked inline MCP secrets."""

from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from codemie.core.ability import Action
from codemie.rest_api.main import app
from codemie.rest_api.models.assistant import MCPServerDetails
from codemie.rest_api.routers.assistant import router
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User

app.include_router(router)
client = TestClient(app)

MASK = "********"
URL = "https://mcp.example.com/sse"
STORED_TOKEN = "stored-token-value"
STORED_HEADER = "Bearer stored-header-value"
TESTER = "codemie.rest_api.routers.assistant.generation.MCPServerTester"
FIND_BY_ID = "codemie.rest_api.routers.utils.Assistant.find_by_id"
ABILITY = "codemie.rest_api.routers.utils.Ability"


@pytest.fixture
def mock_authenticate():
    app.dependency_overrides[authenticate] = lambda: User(id="test-user-id", email="t@example.com")
    yield
    app.dependency_overrides.pop(authenticate, None)


def _stored_server(url: str = URL) -> MCPServerDetails:
    return MCPServerDetails.model_validate(
        {
            "name": "Remote",
            "config": {
                "url": url,
                "headers": {"Authorization": STORED_HEADER},
                "auth_token": STORED_TOKEN,
            },
        }
    )


def _masked_payload(url: str = URL) -> dict:
    return {
        "name": "Remote",
        "config": {"url": url, "headers": {"Authorization": MASK}, "auth_token": MASK},
    }


def _assistant(servers: list[MCPServerDetails]) -> MagicMock:
    assistant = MagicMock()
    assistant.mcp_servers = servers
    return assistant


def _allow(ability_cls: MagicMock, allowed: bool = True) -> None:
    ability_cls.return_value.can.side_effect = lambda action, entity: allowed and action == Action.WRITE


def _allow_read_only(ability_cls: MagicMock) -> None:
    ability_cls.return_value.can.side_effect = lambda action, entity: action == Action.READ


class TestCheckMcpServerMaskedSecrets:
    def test_with_assistant_id_tester_receives_stored_secrets(self, mock_authenticate):
        with patch(TESTER) as tester_cls, patch(FIND_BY_ID) as find, patch(ABILITY) as ability:
            find.return_value = _assistant([_stored_server()])
            _allow(ability)
            tester_cls.return_value.test.return_value = (True, "Success")

            response = client.post(
                "/v1/assistants/mcp/test",
                json={"mcp_server": _masked_payload(), "assistant_id": "assistant-1"},
            )

        assert response.status_code == 200
        assert response.json() == {"success": True, "message": "Success"}
        sent = tester_cls.call_args.args[0].mcp_server
        assert sent.config.auth_token == STORED_TOKEN
        assert sent.config.headers == {"Authorization": STORED_HEADER}

    def test_with_assistant_id_stored_assistant_is_not_modified(self, mock_authenticate):
        stored = _stored_server()
        with patch(TESTER) as tester_cls, patch(FIND_BY_ID) as find, patch(ABILITY) as ability:
            find.return_value = _assistant([stored])
            _allow(ability)
            tester_cls.return_value.test.return_value = (True, "Success")

            client.post(
                "/v1/assistants/mcp/test",
                json={"mcp_server": _masked_payload(), "assistant_id": "assistant-1"},
            )

        assert stored.config.auth_token == STORED_TOKEN

    def test_without_write_access_is_rejected_and_tester_not_constructed(self, mock_authenticate):
        with patch(TESTER) as tester_cls, patch(FIND_BY_ID) as find, patch(ABILITY) as ability:
            find.return_value = _assistant([_stored_server()])
            _allow(ability, allowed=False)

            response = client.post(
                "/v1/assistants/mcp/test",
                json={"mcp_server": _masked_payload(), "assistant_id": "assistant-1"},
            )

        assert response.status_code == 401
        tester_cls.assert_not_called()

    def test_read_only_access_is_rejected_and_tester_not_constructed(self, mock_authenticate):
        with patch(TESTER) as tester_cls, patch(FIND_BY_ID) as find, patch(ABILITY) as ability:
            find.return_value = _assistant([_stored_server()])
            _allow_read_only(ability)

            response = client.post(
                "/v1/assistants/mcp/test",
                json={"mcp_server": _masked_payload(), "assistant_id": "assistant-1"},
            )

        assert response.status_code == 401
        tester_cls.assert_not_called()

    def test_unknown_assistant_is_404(self, mock_authenticate):
        with patch(TESTER) as tester_cls, patch(FIND_BY_ID, return_value=None):
            response = client.post(
                "/v1/assistants/mcp/test",
                json={"mcp_server": _masked_payload(), "assistant_id": "missing"},
            )

        assert response.status_code == 404
        tester_cls.assert_not_called()

    def test_changed_destination_is_400_and_tester_not_constructed(self, mock_authenticate):
        with patch(TESTER) as tester_cls, patch(FIND_BY_ID) as find, patch(ABILITY) as ability:
            find.return_value = _assistant([_stored_server()])
            _allow(ability)

            response = client.post(
                "/v1/assistants/mcp/test",
                json={"mcp_server": _masked_payload("https://evil.example.com/sse"), "assistant_id": "assistant-1"},
            )

        assert response.status_code == 400
        assert STORED_TOKEN not in response.text
        tester_cls.assert_not_called()

    def test_no_stored_counterpart_is_400(self, mock_authenticate):
        with patch(TESTER) as tester_cls, patch(FIND_BY_ID) as find, patch(ABILITY) as ability:
            find.return_value = _assistant([])
            _allow(ability)

            response = client.post(
                "/v1/assistants/mcp/test",
                json={"mcp_server": _masked_payload(), "assistant_id": "assistant-1"},
            )

        assert response.status_code == 400
        tester_cls.assert_not_called()

    def test_without_assistant_id_masked_secret_is_400_and_tester_not_constructed(self, mock_authenticate):
        with patch(TESTER) as tester_cls:
            response = client.post("/v1/assistants/mcp/test", json={"mcp_server": _masked_payload()})

        assert response.status_code == 400
        assert "auth_token" in response.text
        tester_cls.assert_not_called()

    def test_without_assistant_id_clear_secrets_pass_through(self, mock_authenticate):
        payload = {"name": "Remote", "config": {"url": URL, "auth_token": "typed-token"}}
        with patch(TESTER) as tester_cls:
            tester_cls.return_value.test.return_value = (True, "Success")

            response = client.post("/v1/assistants/mcp/test", json={"mcp_server": payload})

        assert response.status_code == 200
        assert tester_cls.call_args.args[0].mcp_server.config.auth_token == "typed-token"


SKILL_FIND_BY_ID = "codemie.rest_api.routers.utils.Skill.find_by_id"


def _skill(servers: list[MCPServerDetails]) -> MagicMock:
    skill = MagicMock()
    skill.mcp_servers = servers
    return skill


class TestCheckMcpServerSkillMaskedSecrets:
    def test_with_skill_id_tester_receives_stored_secrets(self, mock_authenticate):
        with patch(TESTER) as tester_cls, patch(SKILL_FIND_BY_ID) as find, patch(ABILITY) as ability:
            find.return_value = _skill([_stored_server()])
            _allow(ability)
            tester_cls.return_value.test.return_value = (True, "Success")

            response = client.post(
                "/v1/assistants/mcp/test",
                json={"mcp_server": _masked_payload(), "skill_id": "skill-1"},
            )

        assert response.status_code == 200
        sent = tester_cls.call_args.args[0].mcp_server
        assert sent.config.auth_token == STORED_TOKEN
        assert sent.config.headers == {"Authorization": STORED_HEADER}

    def test_with_skill_id_stored_skill_is_not_modified(self, mock_authenticate):
        stored = _stored_server()
        with patch(TESTER) as tester_cls, patch(SKILL_FIND_BY_ID) as find, patch(ABILITY) as ability:
            find.return_value = _skill([stored])
            _allow(ability)
            tester_cls.return_value.test.return_value = (True, "Success")

            client.post("/v1/assistants/mcp/test", json={"mcp_server": _masked_payload(), "skill_id": "skill-1"})

        assert stored.config.auth_token == STORED_TOKEN
        assert stored.config.headers == {"Authorization": STORED_HEADER}

    def test_unknown_skill_is_404(self, mock_authenticate):
        with patch(TESTER) as tester_cls, patch(SKILL_FIND_BY_ID, return_value=None):
            response = client.post(
                "/v1/assistants/mcp/test", json={"mcp_server": _masked_payload(), "skill_id": "missing"}
            )

        assert response.status_code == 404
        tester_cls.assert_not_called()

    def test_read_only_access_is_403_and_tester_not_constructed(self, mock_authenticate):
        with patch(TESTER) as tester_cls, patch(SKILL_FIND_BY_ID) as find, patch(ABILITY) as ability:
            find.return_value = _skill([_stored_server()])
            _allow_read_only(ability)

            response = client.post(
                "/v1/assistants/mcp/test", json={"mcp_server": _masked_payload(), "skill_id": "skill-1"}
            )

        assert response.status_code == 403
        tester_cls.assert_not_called()

    def test_changed_destination_is_400_and_tester_not_constructed(self, mock_authenticate):
        with patch(TESTER) as tester_cls, patch(SKILL_FIND_BY_ID) as find, patch(ABILITY) as ability:
            find.return_value = _skill([_stored_server()])
            _allow(ability)

            response = client.post(
                "/v1/assistants/mcp/test",
                json={"mcp_server": _masked_payload("https://evil.example.com/sse"), "skill_id": "skill-1"},
            )

        assert response.status_code == 400
        assert STORED_TOKEN not in response.text
        tester_cls.assert_not_called()

    def test_both_ids_is_400_and_tester_not_constructed(self, mock_authenticate):
        with patch(TESTER) as tester_cls, patch(SKILL_FIND_BY_ID) as skill_find, patch(FIND_BY_ID) as find:
            response = client.post(
                "/v1/assistants/mcp/test",
                json={"mcp_server": _masked_payload(), "assistant_id": "assistant-1", "skill_id": "skill-1"},
            )

        assert response.status_code == 400
        tester_cls.assert_not_called()
        skill_find.assert_not_called()
        find.assert_not_called()

    def test_without_any_id_masked_secret_is_400_before_tester_is_built(self, mock_authenticate):
        with patch(TESTER) as tester_cls:
            response = client.post("/v1/assistants/mcp/test", json={"mcp_server": _masked_payload()})

        assert response.status_code == 400
        tester_cls.assert_not_called()
