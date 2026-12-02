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

"""EPMCDME-16625 final review AR-4: virtual assistants keep their project for credentials and are billed as asset-less
to the user's default project unless the caller names a project."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from codemie.rest_api.models.assistant import MCPServerDetails, VirtualAssistantChatRequest
from codemie.rest_api.security.user import User
from codemie.service.llm_service.utils import _bills_as_asset_less


def _user() -> User:
    return User(id="u-1", username="carol", name="Carol", email="carol@example.com", project_names=["alpha", "carol"])


def _raw_request() -> MagicMock:
    raw = MagicMock()
    raw.state = SimpleNamespace(uuid="req-1", wait_for_disconnect=AsyncMock())
    return raw


async def _ide_assistant(project: str | None):
    from codemie.core.models import VirtualIdeChatRequest
    from codemie.rest_api.routers import ide

    request = VirtualIdeChatRequest(text="hi", virtual_assistant_id="v1", llm_model="m", project=project)
    with (
        patch.object(ide, "get_request_handler") as get_handler,
        patch.object(ide.assistant_user_interaction_service, "record_usage"),
        patch.object(ide.request_summary_manager, "create_request_summary"),
        patch.object(ide.asyncio, "to_thread", new=AsyncMock(return_value="ok")),
        patch.object(ide.asyncio, "create_task"),
        # No saved conversation exists for the auto-generated conversation_id; model-retention's
        # lookup must find nothing, not whatever a mocked DB session chain returns by default.
        patch("codemie.rest_api.models.conversation.Conversation.find_by_id", return_value=None),
    ):
        await ide.inference_virtual(_raw_request(), MagicMock(), request, _user())
    return get_handler.call_args.args[0]


@pytest.mark.asyncio
async def test_ide_without_a_project_keeps_the_credentials_project_and_bills_as_asset_less():
    assistant = await _ide_assistant(None)

    assert assistant.project == _user().current_project
    assert _bills_as_asset_less(assistant)


@pytest.mark.asyncio
async def test_ide_with_a_named_project_bills_that_project():
    assistant = await _ide_assistant("alpha")

    assert assistant.project == "alpha"
    assert not _bills_as_asset_less(assistant)


@pytest.mark.asyncio
async def test_inline_assistant_keeps_the_credentials_project_and_bills_as_asset_less():
    from codemie.rest_api.routers.assistant import execution

    # Real request values: the assistant is now a validated ORM instance.
    request = VirtualAssistantChatRequest(system_prompt="p", text="hi", llm_model_type="m")
    with (
        patch.object(execution, "run_in_assistant_chat_executor", new=AsyncMock(return_value="ok")) as to_thread,
        patch.object(execution.asyncio, "create_task"),
        patch.object(execution.MCPAccessControlService, "sanitize_for_save", return_value=[]),
    ):
        await execution.ask_virtual_assistant(_raw_request(), MagicMock(), request, _user())

    assistant = to_thread.call_args.args[1]
    assert assistant.project == _user().current_project
    assert _bills_as_asset_less(assistant)


@pytest.mark.asyncio
@pytest.mark.parametrize("servers", [[], [MCPServerDetails(name="srv", enabled=True)]])
async def test_inline_assistant_reads_mcp_servers_without_orm_state_errors(servers):
    """The inline assistant must be a real ORM instance: `mcp_servers` is a property over the rows relationship."""
    from codemie.rest_api.routers.assistant import execution
    from codemie.service.tools.toolkit_service import ToolkitService

    request = VirtualAssistantChatRequest(system_prompt="p", text="hi", mcp_servers=servers, llm_model_type="m")
    with (
        patch.object(execution, "run_in_assistant_chat_executor", new=AsyncMock(return_value="ok")) as to_thread,
        patch.object(execution.asyncio, "create_task"),
        patch.object(execution.MCPAccessControlService, "sanitize_for_save", return_value=servers),
    ):
        await execution.ask_virtual_assistant(_raw_request(), MagicMock(), request, _user())

    assistant = to_thread.call_args.args[1]
    assert [s.name for s in assistant.mcp_servers] == [s.name for s in servers]
    assert [s.name for s in ToolkitService._merge_skill_mcp_servers(assistant)] == [s.name for s in servers]
