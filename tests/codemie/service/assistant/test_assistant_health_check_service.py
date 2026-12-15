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

from unittest.mock import MagicMock, patch

from codemie.chains.base import GenerationResult
from codemie.rest_api.models.assistant import AssistantHealthCheckError
from codemie.service.assistant.assistant_health_check_service import AssistantHealthCheckService


class TestAssistantHealthCheckService:
    def test_test_assistant_execution_reports_failure_when_generate_fails(self):
        """_test_assistant_execution() must observe agent.generate()'s real success status,
        not assume healthy once generate() doesn't raise."""
        mock_agent = MagicMock()
        mock_agent.generate.return_value = GenerationResult(
            success=False,
            generated="boom",
            time_elapsed=None,
            input_tokens_used=None,
            tokens_used=None,
        )

        with (
            patch(
                "codemie.service.assistant.assistant_health_check_service.AssistantService.build_agent",
                return_value=mock_agent,
            ),
            patch.object(AssistantHealthCheckService, "_extract_expected_tool_names", return_value=set()),
            patch.object(AssistantHealthCheckService, "_extract_actual_tool_names", return_value=(set(), 0)),
            patch.object(AssistantHealthCheckService, "_validate_tools_match", return_value=(True, set(), None)),
        ):
            result = AssistantHealthCheckService._test_assistant_execution(
                assistant=MagicMock(), user=MagicMock(), version=None, raw_request=None
            )

        assert result[0] is False
        assert isinstance(result[-1], AssistantHealthCheckError)
