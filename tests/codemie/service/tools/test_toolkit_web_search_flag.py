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

from unittest.mock import Mock, patch

import pytest
from codemie_tools.base.models import Tool, ToolKit, ToolSet
from codemie_tools.data_management.code_executor.tools_vars import CODE_EXECUTOR_TOOL
from codemie_tools.research.tools_vars import GOOGLE_SEARCH_RESULTS_TOOL, TAVILY_SEARCH_TOOL, WEB_SCRAPPER_TOOL

from codemie.configs.component_resolution import clear_snapshot, publish_snapshot
from codemie.core.models import AssistantChatRequest
from codemie.rest_api.security.user import User
from codemie.service.tools.toolkit_service import ToolkitService


@pytest.fixture(autouse=True)
def reset_snapshot():
    clear_snapshot()
    yield
    clear_snapshot()


@pytest.fixture
def request_with_web_search():
    request = Mock(spec=AssistantChatRequest)
    request.enable_web_search = True
    request.enable_code_interpreter = None
    request.enable_image_generation = None
    request.image_generation_model = None
    request.tools_config = []
    return request


@pytest.fixture
def user():
    mock_user = Mock(spec=User)
    mock_user.id = "test-user-id"
    mock_user.is_admin = False
    return mock_user


@pytest.fixture
def assistant():
    mock_assistant = Mock()
    mock_assistant.name = "test-assistant"
    return mock_assistant


def _augment(request, assistant, user):
    return ToolkitService._augment_toolkits_with_feature_flags([], request, assistant, user, "gpt-4", "test-uuid")


def test_research_toolkit_is_added_when_the_flag_is_on(request_with_web_search, assistant, user):
    toolkits = _augment(request_with_web_search, assistant, user)
    assert ToolSet.RESEARCH in {tk.toolkit for tk in toolkits}


def test_the_override_removes_the_research_toolkit(request_with_web_search, assistant, user):
    publish_snapshot({"features:webSearch": {"enabled": False}})
    toolkits = _augment(request_with_web_search, assistant, user)
    assert ToolSet.RESEARCH not in {tk.toolkit for tk in toolkits}


def test_declaration_exists_for_the_pilot_flag():
    from codemie.service.customer_config_declarations import by_component_id

    declaration = by_component_id("features:webSearch")
    assert declaration is not None
    assert {field.name for field in declaration.fields} == {"enabled"}


@pytest.mark.parametrize(
    "standalone,google,tavily,expected",
    [
        (True, "", "", 1),
        (True, "", "t", 2),
        (True, "g", "t", 3),
        (False, "", "", 3),
    ],
)
def test_research_tools_follow_key_availability(
    request_with_web_search, assistant, user, standalone, google, tavily, expected
):
    from codemie.configs import config

    with (
        patch.object(config, "STANDALONE", standalone),
        patch.object(config, "GOOGLE_SEARCH_API_KEY", google),
        patch.object(config, "TAVILY_API_KEY", tavily),
    ):
        toolkits = _augment(request_with_web_search, assistant, user)
    research = next(tk for tk in toolkits if tk.toolkit == ToolSet.RESEARCH)
    assert len(research.tools) == expected
    assert WEB_SCRAPPER_TOOL.name in {t.name for t in research.tools}


# Smart ON (review fix #7): a same-name lookup toolkit must not block the feature-flag tools.


def _flag_request(*, web_search=None, code_interpreter=None):
    request = Mock(spec=AssistantChatRequest)
    request.enable_web_search = web_search
    request.enable_code_interpreter = code_interpreter
    return request


def _augment_with_flags_on(toolkits, request, assistant, user, **kwargs):
    from codemie.configs.customer_config import CustomerConfig

    with (
        patch.object(CustomerConfig, "is_feature_enabled", return_value=True),
        patch.object(CustomerConfig, "configured_feature_enabled", return_value=True),
        patch(
            "codemie_tools.data_management.file_system.toolkit.FileSystemToolkit.is_code_executor_enabled",
            return_value=True,
        ),
    ):
        return ToolkitService._augment_toolkits_with_feature_flags(
            toolkits, request, assistant, user, "gpt-4", "test-uuid", **kwargs
        )


def _tool_names_of(toolkits, toolset):
    matching = [tk for tk in toolkits if tk.toolkit == toolset]
    assert len(matching) == 1
    return [tool.name for tool in matching[0].tools]


def test_smart_on_code_interpreter_added_when_lookup_returns_file_system_without_executor(assistant, user):
    lookup = [ToolKit(toolkit=ToolSet.FILE_SYSTEM, tools=[Tool(name="read_file", description="r")])]

    toolkits = _augment_with_flags_on(
        lookup, _flag_request(code_interpreter=True), assistant, user, smart_tool_selection_enabled=True
    )

    assert _tool_names_of(toolkits, ToolSet.FILE_SYSTEM) == ["read_file", CODE_EXECUTOR_TOOL.name]
    assert lookup[0].tools[0].name == "read_file" and len(lookup[0].tools) == 1


def test_smart_on_research_added_when_lookup_returns_research_without_web_search(assistant, user):
    lookup = [ToolKit(toolkit=ToolSet.RESEARCH, tools=[Tool(name="wikipedia_search", description="w")])]

    toolkits = _augment_with_flags_on(
        lookup, _flag_request(web_search=True), assistant, user, smart_tool_selection_enabled=True
    )

    assert _tool_names_of(toolkits, ToolSet.RESEARCH) == [
        "wikipedia_search",
        GOOGLE_SEARCH_RESULTS_TOOL.name,
        TAVILY_SEARCH_TOOL.name,
        WEB_SCRAPPER_TOOL.name,
    ]


def test_smart_off_existing_file_system_still_blocks_code_interpreter(assistant, user):
    manual = [ToolKit(toolkit=ToolSet.FILE_SYSTEM, tools=[Tool(name="read_file", description="r")])]

    toolkits = _augment_with_flags_on(manual, _flag_request(code_interpreter=True), assistant, user)

    assert _tool_names_of(toolkits, ToolSet.FILE_SYSTEM) == ["read_file"]


def test_smart_on_flag_tools_are_not_merged_into_an_author_settings_entry(assistant, user):
    from codemie.rest_api.models.assistant import ToolDetails, ToolKitDetails
    from codemie.rest_api.models.settings import SettingsBase

    pinned = SettingsBase.model_construct(id="pinned-int", project_name="test-project")
    author_entry = ToolKitDetails(
        toolkit=ToolSet.RESEARCH, tools=[ToolDetails(name="wikipedia_search")], settings=pinned
    )

    toolkits = _augment_with_flags_on(
        [author_entry], _flag_request(web_search=True), assistant, user, smart_tool_selection_enabled=True
    )

    research = [tk for tk in toolkits if tk.toolkit == ToolSet.RESEARCH]
    assert len(research) == 2
    assert research[0] is author_entry
    assert type(research[1]) is ToolKit
    assert [tool.name for tool in research[1].tools] == [
        GOOGLE_SEARCH_RESULTS_TOOL.name,
        TAVILY_SEARCH_TOOL.name,
        WEB_SCRAPPER_TOOL.name,
    ]


def test_smart_on_lookup_with_only_web_scrapper_still_gets_the_search_tools(assistant, user):
    lookup = [ToolKit(toolkit=ToolSet.RESEARCH, tools=[Tool.from_metadata(WEB_SCRAPPER_TOOL)])]

    toolkits = _augment_with_flags_on(
        lookup, _flag_request(web_search=True), assistant, user, smart_tool_selection_enabled=True
    )

    assert _tool_names_of(toolkits, ToolSet.RESEARCH) == [
        WEB_SCRAPPER_TOOL.name,
        GOOGLE_SEARCH_RESULTS_TOOL.name,
        TAVILY_SEARCH_TOOL.name,
    ]


def test_smart_on_web_search_tool_in_another_toolkit_does_not_block_the_others(assistant, user):
    lookup = [ToolKit(toolkit="custom", tools=[Tool.from_metadata(TAVILY_SEARCH_TOOL)])]

    toolkits = _augment_with_flags_on(
        lookup, _flag_request(web_search=True), assistant, user, smart_tool_selection_enabled=True
    )

    assert _tool_names_of(toolkits, ToolSet.RESEARCH) == [GOOGLE_SEARCH_RESULTS_TOOL.name, WEB_SCRAPPER_TOOL.name]
