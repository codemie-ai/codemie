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

"""Smart ON lookup gates: tools that the manual path adds only under a condition are blocked otherwise."""

from unittest.mock import Mock, patch

import pytest
from codemie_tools.data_management.workspace.tools_vars import GENERATE_WORKSPACE_IMAGE_TOOL_V2

from codemie.configs import config
from codemie.core.models import AssistantChatRequest
from codemie.rest_api.models.assistant import Assistant
from codemie.service.tools.smart_toolkit_universe import gated_tool_names

IMAGE_TOOL = GENERATE_WORKSPACE_IMAGE_TOOL_V2.name


def _assistant(enable_image_generation):
    assistant = Mock(spec=Assistant)
    assistant.enable_image_generation = enable_image_generation
    return assistant


def _request(enable_image_generation):
    request = Mock(spec=AssistantChatRequest)
    request.enable_web_search = None
    request.enable_code_interpreter = None
    request.enable_image_generation = enable_image_generation
    return request


class TestImageGenerationGate:
    @pytest.mark.parametrize("request_flag", [None, True])
    def test_image_tool_allowed_when_assistant_enables_it_and_request_does_not_disable(self, request_flag):
        assert IMAGE_TOOL not in gated_tool_names(_request(request_flag), _assistant(True))

    @pytest.mark.parametrize("assistant_flag", [False, None])
    def test_image_tool_blocked_when_assistant_does_not_enable_it(self, assistant_flag):
        assert IMAGE_TOOL in gated_tool_names(_request(True), _assistant(assistant_flag))

    def test_image_tool_blocked_when_request_explicitly_disables_it(self):
        assert IMAGE_TOOL in gated_tool_names(_request(False), _assistant(True))

    def test_image_tool_blocked_without_request(self):
        assert IMAGE_TOOL in gated_tool_names(None, _assistant(True))


class TestStandaloneGates:
    """Smart ON follows the same availability helpers as the manual path, so standalone gating holds on both."""

    @staticmethod
    def _web_search_request():
        request = _request(None)
        request.enable_web_search = True
        return request

    @staticmethod
    def _code_request():
        request = _request(None)
        request.enable_code_interpreter = True
        return request

    @pytest.mark.parametrize(
        ("google", "tavily", "blocked"),
        [
            ("", "", {"google_search_tool_json", "tavily_search_results_json"}),
            ("", "t", {"google_search_tool_json"}),
            ("g", "t", set()),
        ],
    )
    def test_standalone_web_tools_need_their_api_key(self, google, tavily, blocked):
        with (
            patch("codemie.service.tools.smart_toolkit_universe.customer_config") as customer,
            patch.object(config, "STANDALONE", True),
            patch.object(config, "GOOGLE_SEARCH_API_KEY", google),
            patch.object(config, "TAVILY_API_KEY", tavily),
        ):
            customer.is_feature_enabled.return_value = True
            names = gated_tool_names(self._web_search_request(), _assistant(None))

        assert names & set(config.DYNAMIC_WEB_SEARCH_TOOLS) == blocked

    def test_outside_standalone_web_tools_need_no_key(self):
        with (
            patch("codemie.service.tools.smart_toolkit_universe.customer_config") as customer,
            patch.object(config, "STANDALONE", False),
            patch.object(config, "GOOGLE_SEARCH_API_KEY", ""),
            patch.object(config, "TAVILY_API_KEY", ""),
        ):
            customer.is_feature_enabled.return_value = True
            names = gated_tool_names(self._web_search_request(), _assistant(None))

        assert not names & set(config.DYNAMIC_WEB_SEARCH_TOOLS)

    @pytest.mark.parametrize(("available", "gated"), [(True, False), (False, True)])
    def test_code_executor_follows_code_executor_available(self, available, gated):
        with (
            patch("codemie.service.tools.smart_toolkit_universe.code_executor_available", return_value=available),
            patch(
                "codemie_tools.data_management.file_system.toolkit.FileSystemToolkit.is_code_executor_enabled",
                return_value=True,
            ),
        ):
            names = gated_tool_names(self._code_request(), _assistant(None))

        assert ("code_executor" in names) is gated
