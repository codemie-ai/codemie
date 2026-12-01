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

"""POST /v1/assistants/virtual/model builds a real ORM Assistant, so MCP servers sent inline survive to the toolkit build.

Regression for the MCP-servers-as-rows change: `Assistant.model_construct` has no SQLAlchemy state, which made every
read of `assistant.mcp_servers` raise `UnmappedInstanceError`, with or without servers in the request."""

from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from codemie.rest_api.routers.assistant import execution
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service.tools.toolkit_service import ToolkitService

VIRTUAL_PATH = "/v1/assistants/virtual/model"


@pytest.fixture
def client_and_captured():
    app = FastAPI()
    app.include_router(execution.router, prefix="/v1")
    app.dependency_overrides[authenticate] = lambda: User(id="user-123", username="tester")

    @app.middleware("http")
    async def request_state(request: Request, call_next):
        request.state.wait_for_disconnect = AsyncMock()
        return await call_next(request)

    with (
        patch.object(execution, "_ask_virtual_assistant", return_value=JSONResponse({"response": "ok"})) as virtual,
        patch.object(execution, "validate_model_selection"),
        TestClient(app) as client,
    ):
        yield client, virtual


@pytest.mark.parametrize(
    "mcp_servers",
    [[], [{"name": "srv", "enabled": True, "config": {"command": "npx", "args": ["-y", "tool"]}}]],
    ids=["no-servers", "one-server"],
)
def test_virtual_assistant_http_keeps_mcp_servers_for_toolkit_build(client_and_captured, mcp_servers):
    client, virtual = client_and_captured

    response = client.post(
        VIRTUAL_PATH, json={"text": "hi", "system_prompt": "p", "llm_model_type": "m", "mcp_servers": mcp_servers}
    )

    assert response.status_code == 200, response.text
    assistant = virtual.call_args.args[0]
    assert [s.name for s in assistant.mcp_servers] == [s["name"] for s in mcp_servers]
    merged = ToolkitService._merge_skill_mcp_servers(assistant)
    assert [s.name for s in merged] == [s["name"] for s in mcp_servers]
